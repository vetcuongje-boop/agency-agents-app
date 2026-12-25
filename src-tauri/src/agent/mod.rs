//! On-device agent engine.
//!
//! This module is what makes an installed persona *run* on the device
//! itself instead of only being a file another CLI tool consumes:
//!
//! - A chat **session** binds a catalog persona (`slug`), a provider
//!   (OpenAI-compatible API, Anthropic Messages API, or — Phase 2 — an
//!   on-device llama.cpp engine behind the `llama` cargo feature), and
//!   a workspace directory.
//! - The persona body becomes the system prompt.
//! - [`run_agent_loop`] drives a multi-step tool-calling loop: the model
//!   may call `list_files` / `read_file` / `write_file` / `run_command`,
//!   the tools execute **locally in this process** (no shell bridge is
//!   exposed to the frontend — the only caller is the loop, on behalf
//!   of the model, inside a session the user explicitly started), and
//!   tool results feed back until the model answers.
//!
//! Safety posture (stricter than the desktop installer, because the
//! model drives these tools):
//! - File tools are confined to allowlisted roots (session workspace,
//!   app-data dir, and — on jailbroken iOS only — the real `/var/mobile`
//!   home). `..` escapes and symlink escapes are rejected.
//! - `run_command` takes an argv array (never a shell string), resolves
//!   a bare program name against [`crate::platform::binary_dirs`]
//!   (Procursus paths on jailbroken iOS), runs with a cleared
//!   environment + fixed `PATH`, a 15 s timeout, and capped output.
//!   It is only offered when a shell actually exists on the device.
//! - Every send passes the paranoid-mode network gate
//!   (`AppState::require_network`) before any provider call.
//! - API keys live in the OS keychain via the same `KeychainSlot`
//!   abstraction the GitHub token uses; they never cross IPC back out
//!   and are never written to a file by this module.

use std::path::{Path, PathBuf};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tauri::{AppHandle, State};

use crate::corpus;
use crate::error::AppError;
use crate::github::auth::{KeychainSlot, SystemKeychain};
use crate::platform;
use crate::state::AppState;
use crate::util::fs::atomic_write;
use crate::util::process::headless_tokio_command;

/// Hard cap on tool steps per user message. Stops a confused model
/// from looping forever (and stops the API bill with it).
const MAX_STEPS: usize = 8;
/// Byte cap for `read_file` results fed back to the model.
const MAX_READ_BYTES: usize = 64 * 1024;
/// Char cap per stream (stdout / stderr) for `run_command` results.
const MAX_CMD_OUTPUT_CHARS: usize = 32 * 1024;
/// Wall-clock cap for one `run_command` invocation.
const CMD_TIMEOUT: Duration = Duration::from_secs(15);
/// Provider HTTP timeout (slow networks on mobile included).
const HTTP_TIMEOUT: Duration = Duration::from_secs(120);

// =============================================================
// Wire types
// =============================================================

/// LLM backend a session talks to.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum ProviderKind {
    /// Any endpoint speaking the OpenAI `chat/completions` schema
    /// (OpenAI, OpenRouter, Together, a LAN LM Studio/Ollama, ...).
    OpenAiCompat,
    /// Anthropic Messages API.
    Anthropic,
    /// On-device llama.cpp. Phase 2 — see [`LocalLlamaProvider`].
    LocalLlama,
}

impl ProviderKind {
    fn keychain_account(&self) -> &'static str {
        match self {
            ProviderKind::OpenAiCompat => "agent-api-key-openai-compat",
            ProviderKind::Anthropic => "agent-api-key-anthropic",
            ProviderKind::LocalLlama => "agent-api-key-local",
        }
    }

    fn default_base_url(&self) -> &'static str {
        match self {
            ProviderKind::OpenAiCompat => "https://api.openai.com/v1",
            ProviderKind::Anthropic => "https://api.anthropic.com",
            ProviderKind::LocalLlama => "",
        }
    }

    fn default_model(&self) -> &'static str {
        match self {
            ProviderKind::OpenAiCompat => "gpt-4o-mini",
            ProviderKind::Anthropic => "claude-sonnet-4-5",
            ProviderKind::LocalLlama => "",
        }
    }

    /// Env-var fallbacks for headless/dev use (never the primary path —
    /// the keychain is). Checked only when no keychain entry exists.
    fn env_api_key(&self) -> Option<String> {
        let names: &[&str] = match self {
            ProviderKind::OpenAiCompat => &["OPENAI_API_KEY", "AGENCY_AGENT_API_KEY"],
            ProviderKind::Anthropic => &["ANTHROPIC_API_KEY", "AGENCY_AGENT_API_KEY"],
            ProviderKind::LocalLlama => &[],
        };
        names
            .iter()
            .find_map(|n| std::env::var(n).ok().filter(|v| !v.trim().is_empty()))
    }
}

/// Parse a provider name coming from the frontend.
fn parse_provider_kind(raw: &str) -> Result<ProviderKind, AppError> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "openai" | "openai-compat" | "openaicompat" | "openai_compat" => {
            Ok(ProviderKind::OpenAiCompat)
        }
        "anthropic" | "claude" => Ok(ProviderKind::Anthropic),
        "local" | "llama" | "local-llama" | "localllama" => Ok(ProviderKind::LocalLlama),
        other => Err(AppError::InvalidArgument {
            message: format!("unknown agent provider: {other}"),
        }),
    }
}

/// One model-requested tool invocation.
#[derive(Debug, Clone, PartialEq)]
pub struct ToolCall {
    pub id: String,
    pub name: String,
    pub arguments: Value,
}

/// One assistant turn: optional text plus zero or more tool calls.
/// `tool_calls` empty ⇒ final answer.
#[derive(Debug, Clone, PartialEq)]
pub struct AssistantTurn {
    pub text: String,
    pub tool_calls: Vec<ToolCall>,
}

/// Provider-neutral conversation in wire form.
#[derive(Debug, Clone)]
pub enum WireMessage {
    System(String),
    User(String),
    Assistant {
        text: String,
        tool_calls: Vec<ToolCall>,
    },
    ToolResult {
        id: String,
        name: String,
        content: String,
    },
}

/// A tool offered to the model. `parameters` is a JSON Schema object.
#[derive(Debug, Clone)]
pub struct ToolSpec {
    pub name: &'static str,
    pub description: &'static str,
    pub parameters: Value,
}

/// The tool surface. `run_command` is only advertised when a shell
/// exists on this device (jailbroken iOS with Procursus, or desktop).
#[must_use]
pub fn tool_specs(allow_shell: bool) -> Vec<ToolSpec> {
    let mut specs = vec![
        ToolSpec {
            name: "list_files",
            description: "List entries of a directory inside the workspace. Path is optional (defaults to the workspace root).",
            parameters: json!({
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path, absolute (must be inside an allowed root) or relative to the workspace."}
                }
            }),
        },
        ToolSpec {
            name: "read_file",
            description: "Read a text file inside the workspace (capped at 64 KB).",
            parameters: json!({
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path, absolute (inside an allowed root) or relative to the workspace."}
                },
                "required": ["path"]
            }),
        },
        ToolSpec {
            name: "write_file",
            description: "Write (create or overwrite) a text file inside the workspace. Parent directories are created.",
            parameters: json!({
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path, absolute (inside an allowed root) or relative to the workspace."},
                    "content": {"type": "string", "description": "Full file content to write."}
                },
                "required": ["path", "content"]
            }),
        },
    ];
    if allow_shell {
        specs.push(ToolSpec {
            name: "run_command",
            description: "Run a program installed on this device (e.g. git, ls, cat) with an argument array. No shell is involved: `program` must be a bare binary name, arguments are passed verbatim. Runs in the workspace with a 15 second timeout.",
            parameters: json!({
                "type": "object",
                "properties": {
                    "program": {"type": "string", "description": "Bare binary name, e.g. \"git\" (no path separators)."},
                    "args": {"type": "array", "items": {"type": "string"}, "description": "Argument array, may be empty."},
                    "cwd": {"type": "string", "description": "Working directory inside an allowed root. Optional."}
                },
                "required": ["program"]
            }),
        });
    }
    specs
}

// =============================================================
// Tool executor (runs locally, on this device)
// =============================================================

/// Executes tool calls against allowlisted filesystem roots.
pub struct ToolExecutor {
    roots: Vec<PathBuf>,
    allow_shell: bool,
    binary_dirs: Vec<PathBuf>,
}

impl ToolExecutor {
    #[must_use]
    pub fn new(roots: Vec<PathBuf>, allow_shell: bool) -> Self {
        ToolExecutor {
            roots,
            allow_shell,
            binary_dirs: platform::binary_dirs(),
        }
    }

    #[must_use]
    pub fn tool_specs(&self) -> Vec<ToolSpec> {
        tool_specs(self.allow_shell)
    }

    fn workspace(&self) -> PathBuf {
        self.roots
            .first()
            .cloned()
            .unwrap_or_else(|| std::env::temp_dir())
    }

    /// Resolve `raw` (absolute or workspace-relative) and verify it
    /// stays inside an allowed root — including after resolving the
    /// deepest existing ancestor (symlink/`..` escape defence).
    fn resolve_allowed(&self, raw: &str) -> Result<PathBuf, String> {
        if raw.trim().is_empty() {
            return Err("empty path".to_string());
        }
        let raw_path = Path::new(raw);
        let joined = if raw_path.is_absolute() {
            raw_path.to_path_buf()
        } else {
            self.workspace().join(raw_path)
        };

        // Canonicalize the deepest existing ancestor, then re-apply
        // the not-yet-existing suffix (write_file creates new files).
        let mut ancestor = joined.clone();
        let mut suffix: Vec<std::ffi::OsString> = Vec::new();
        loop {
            if ancestor.exists() {
                break;
            }
            match ancestor.file_name() {
                Some(name) => suffix.push(name.to_os_string()),
                None => return Err(format!("invalid path: {raw}")),
            }
            if !ancestor.pop() {
                return Err(format!("invalid path: {raw}"));
            }
        }
        let canon_ancestor = ancestor
            .canonicalize()
            .map_err(|e| format!("cannot resolve path {raw}: {e}"))?;

        let canon_roots: Vec<PathBuf> = self
            .roots
            .iter()
            .filter_map(|r| r.canonicalize().ok())
            .collect();
        if !canon_roots.iter().any(|r| canon_ancestor.starts_with(r)) {
            return Err(format!(
                "path {raw} is outside the allowed workspace roots"
            ));
        }
        let mut resolved = canon_ancestor;
        for part in suffix.iter().rev() {
            resolved.push(part);
        }
        Ok(resolved)
    }

    /// Execute one tool call. Returns `(rendered_result, ok)` — errors
    /// are model-readable strings, never propagated as AppError, so the
    /// loop can hand the failure back to the model to recover from.
    pub async fn execute(&self, call: &ToolCall) -> (String, bool) {
        match call.name.as_str() {
            "list_files" => self.list_files(&call.arguments).await,
            "read_file" => self.read_file(&call.arguments).await,
            "write_file" => self.write_file(&call.arguments).await,
            "run_command" => self.run_command(&call.arguments).await,
            other => (format!("error: unknown tool {other}"), false),
        }
    }

    async fn list_files(&self, args: &Value) -> (String, bool) {
        let raw = arg_str(args, "path").unwrap_or_default();
        let dir = if raw.is_empty() {
            self.workspace()
        } else {
            match self.resolve_allowed(&raw) {
                Ok(p) => p,
                Err(e) => return (format!("error: {e}"), false),
            }
        };
        let mut rd = match tokio::fs::read_dir(&dir).await {
            Ok(rd) => rd,
            Err(e) => return (format!("error: cannot list {}: {e}", dir.display()), false),
        };
        let mut lines = Vec::new();
        while let Ok(Some(entry)) = rd.next_entry().await {
            let name = entry.file_name().to_string_lossy().into_owned();
            let ft = entry.file_type().await.ok();
            let kind = if ft.map(|f| f.is_dir()).unwrap_or(false) {
                "/"
            } else {
                ""
            };
            lines.push(format!("{name}{kind}"));
            if lines.len() >= 200 {
                lines.push("…[truncated at 200 entries]");
                break;
            }
        }
        lines.sort();
        (
            if lines.is_empty() {
                "(empty directory)".to_string()
            } else {
                lines.join("\n")
            },
            true,
        )
    }

    async fn read_file(&self, args: &Value) -> (String, bool) {
        let Some(raw) = arg_str(args, "path") else {
            return ("error: read_file requires a path".to_string(), false);
        };
        let path = match self.resolve_allowed(&raw) {
            Ok(p) => p,
            Err(e) => return (format!("error: {e}"), false),
        };
        match tokio::fs::read(&path).await {
            Ok(bytes) => {
                let truncated = bytes.len() > MAX_READ_BYTES;
                let slice = &bytes[..bytes.len().min(MAX_READ_BYTES)];
                let mut text = String::from_utf8_lossy(slice).into_owned();
                if truncated {
                    text.push_str("\n…[truncated at 64 KB]");
                }
                (text, true)
            }
            Err(e) => (
                format!("error: cannot read {}: {e}", path.display()),
                false,
            ),
        }
    }

    async fn write_file(&self, args: &Value) -> (String, bool) {
        let (Some(raw), Some(content)) = (arg_str(args, "path"), arg_str(args, "content")) else {
            return (
                "error: write_file requires path and content".to_string(),
                false,
            );
        };
        let path = match self.resolve_allowed(&raw) {
            Ok(p) => p,
            Err(e) => return (format!("error: {e}"), false),
        };
        if let Some(parent) = path.parent() {
            if let Err(e) = tokio::fs::create_dir_all(parent).await {
                return (format!("error: cannot create {}: {e}", parent.display()), false);
            }
        }
        match atomic_write(&path, content.as_bytes()).await {
            Ok(()) => (format!("wrote {} bytes to {}", content.len(), path.display()), true),
            Err(e) => (format!("error: cannot write {}: {e}", path.display()), false),
        }
    }

    async fn run_command(&self, args: &Value) -> (String, bool) {
        if !self.allow_shell {
            return (
                "error: shell execution is not available on this device".to_string(),
                false,
            );
        }
        let Some(program) = arg_str(args, "program") else {
            return ("error: run_command requires a program".to_string(), false);
        };
        let Some(binary) = platform::resolve_binary_in(&program, &self.binary_dirs) else {
            return (
                format!("error: program {program:?} not found in binary search path"),
                false,
            );
        };
        let argv: Vec<String> = match args.get("args") {
            None | Some(Value::Null) => Vec::new(),
            Some(Value::Array(items)) => {
                let mut out = Vec::with_capacity(items.len());
                for item in items {
                    match item.as_str() {
                        Some(s) => out.push(s.to_string()),
                        None => return ("error: run_command args must be strings".to_string(), false),
                    }
                }
                out
            }
            Some(_) => return ("error: run_command args must be an array".to_string(), false),
        };
        let cwd = match arg_str(args, "cwd") {
            Some(raw) => match self.resolve_allowed(&raw) {
                Ok(p) => p,
                Err(e) => return (format!("error: {e}"), false),
            },
            None => self.workspace(),
        };

        let mut cmd = headless_tokio_command(&binary);
        cmd.args(&argv)
            .current_dir(&cwd)
            .env_clear()
            .env("PATH", join_path_list(&self.binary_dirs))
            .env("HOME", self.workspace());
        // stdin closed: an agent command must never block on a terminal.
        cmd.stdin(std::process::Stdio::null());

        match tokio::time::timeout(CMD_TIMEOUT, cmd.output()).await {
            Ok(Ok(output)) => {
                let mut text = String::new();
                let stdout = String::from_utf8_lossy(&output.stdout).into_owned();
                let stderr = String::from_utf8_lossy(&output.stderr).into_owned();
                if !stdout.trim().is_empty() {
                    text.push_str(&stdout);
                }
                if !stderr.trim().is_empty() {
                    if !text.is_empty() {
                        text.push('\n');
                    }
                    text.push_str(&format!("[stderr]\n{stderr}"));
                }
                if text.trim().is_empty() {
                    text = "(no output)".to_string();
                }
                let capped = truncate_chars(&text, MAX_CMD_OUTPUT_CHARS);
                match output.status.code() {
                    Some(0) => (capped, true),
                    Some(code) => (format!("exit code {code}\n{capped}"), false),
                    None => (format!("terminated by signal\n{capped}"), false),
                }
            }
            Ok(Err(e)) => (format!("error: failed to run {program}: {e}"), false),
            Err(_) => (
                format!("error: {program} timed out after {}s", CMD_TIMEOUT.as_secs()),
                false,
            ),
        }
    }
}

fn arg_str(args: &Value, key: &str) -> Option<String> {
    args.get(key).and_then(Value::as_str).map(ToString::to_string)
}

fn truncate_chars(s: &str, max: usize) -> String {
    if s.chars().count() <= max {
        s.to_string()
    } else {
        let mut out: String = s.chars().take(max).collect();
        out.push_str("\n…[truncated]");
        out
    }
}

fn join_path_list(dirs: &[PathBuf]) -> std::ffi::OsString {
    let joined: Vec<PathBuf> = dirs.to_vec();
    std::env::join_paths(joined).unwrap_or_default()
}

// =============================================================
// Providers
// =============================================================

#[async_trait::async_trait]
pub trait LlmProvider: Send + Sync {
    async fn turn(
        &self,
        messages: &[WireMessage],
        tools: &[ToolSpec],
    ) -> Result<AssistantTurn, AppError>;
}

fn http_client() -> Result<reqwest::Client, AppError> {
    reqwest::Client::builder()
        .timeout(HTTP_TIMEOUT)
        .build()
        .map_err(|e| AppError::Io {
            message: format!("failed to build HTTP client: {e}"),
        })
}

fn trim_base(base: &str) -> &str {
    base.trim_end_matches('/')
}

// ---------- OpenAI-compatible ----------

pub struct OpenAiCompatProvider {
    client: reqwest::Client,
    base_url: String,
    model: String,
    api_key: Option<String>,
}

impl OpenAiCompatProvider {
    pub fn new(base_url: String, model: String, api_key: Option<String>) -> Result<Self, AppError> {
        Ok(Self {
            client: http_client()?,
            base_url,
            model,
            api_key: api_key.filter(|k| !k.trim().is_empty()),
        })
    }
}

fn openai_messages(wire: &[WireMessage]) -> Vec<Value> {
    wire.iter()
        .map(|m| match m {
            WireMessage::System(s) => json!({"role": "system", "content": s}),
            WireMessage::User(s) => json!({"role": "user", "content": s}),
            WireMessage::Assistant { text, tool_calls } => {
                let mut msg = json!({
                    "role": "assistant",
                    "content": if text.is_empty() { Value::Null } else { json!(text) },
                });
                if !tool_calls.is_empty() {
                    msg["tool_calls"] = Value::Array(
                        tool_calls
                            .iter()
                            .map(|c| {
                                json!({
                                    "id": c.id,
                                    "type": "function",
                                    "function": {
                                        "name": c.name,
                                        "arguments": c.arguments.to_string(),
                                    },
                                })
                            })
                            .collect(),
                    );
                }
                msg
            }
            WireMessage::ToolResult { id, content, .. } => json!({
                "role": "tool",
                "tool_call_id": id,
                "content": content,
            }),
        })
        .collect()
}

fn openai_tools(tools: &[ToolSpec]) -> Vec<Value> {
    tools
        .iter()
        .map(|t| {
            json!({
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            })
        })
        .collect()
}

fn parse_openai_turn(v: &Value) -> Result<AssistantTurn, AppError> {
    let message = v
        .get("choices")
        .and_then(Value::as_array)
        .and_then(|c| c.first())
        .and_then(|c| c.get("message"))
        .ok_or_else(|| AppError::Io {
            message: "provider response missing choices[0].message".to_string(),
        })?;
    let text = message
        .get("content")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let mut tool_calls = Vec::new();
    if let Some(calls) = message.get("tool_calls").and_then(Value::as_array) {
        for (i, call) in calls.iter().enumerate() {
            let Some(name) = call
                .get("function")
                .and_then(|f| f.get("name"))
                .and_then(Value::as_str)
            else {
                continue;
            };
            let id = call
                .get("id")
                .and_then(Value::as_str)
                .map(ToString::to_string)
                .unwrap_or_else(|| format!("call-{i}"));
            let arguments = call
                .get("function")
                .and_then(|f| f.get("arguments"))
                .and_then(Value::as_str)
                .and_then(|s| serde_json::from_str::<Value>(s).ok())
                .unwrap_or_else(|| json!({}));
            tool_calls.push(ToolCall {
                id,
                name: name.to_string(),
                arguments,
            });
        }
    }
    Ok(AssistantTurn { text, tool_calls })
}

#[async_trait::async_trait]
impl LlmProvider for OpenAiCompatProvider {
    async fn turn(
        &self,
        messages: &[WireMessage],
        tools: &[ToolSpec],
    ) -> Result<AssistantTurn, AppError> {
        let url = format!("{}/chat/completions", trim_base(&self.base_url));
        let body = json!({
            "model": self.model,
            "messages": openai_messages(messages),
            "tools": openai_tools(tools),
            "tool_choice": "auto",
        });
        let mut req = self.client.post(&url).json(&body);
        if let Some(key) = &self.api_key {
            req = req.bearer_auth(key);
        }
        let resp = req.send().await.map_err(|e| AppError::Network {
            url: url.clone(),
            message: e.to_string(),
        })?;
        let status = resp.status();
        if !status.is_success() {
            let text = resp.text().await.unwrap_or_default();
            return Err(AppError::Network {
                url,
                message: format!("provider returned HTTP {}: {}", status.as_u16(), truncate_chars(&text, 500)),
            });
        }
        let v: Value = resp.json().await.map_err(|e| AppError::Io {
            message: format!("provider returned invalid JSON: {e}"),
        })?;
        parse_openai_turn(&v)
    }
}

// ---------- Anthropic ----------

pub struct AnthropicProvider {
    client: reqwest::Client,
    base_url: String,
    model: String,
    api_key: String,
}

impl AnthropicProvider {
    pub fn new(base_url: String, model: String, api_key: Option<String>) -> Result<Self, AppError> {
        Ok(Self {
            client: http_client()?,
            base_url,
            model,
            api_key: api_key.unwrap_or_default(),
        })
    }
}

/// Split wire messages into (system prompt, Anthropic messages).
/// Consecutive tool results merge into ONE user message (Anthropic
/// requires alternating roles and groups tool_result blocks).
fn anthropic_messages(wire: &[WireMessage]) -> (String, Vec<Value>) {
    let mut system_parts: Vec<String> = Vec::new();
    let mut out: Vec<Value> = Vec::new();
    for m in wire {
        match m {
            WireMessage::System(s) => system_parts.push(s.clone()),
            WireMessage::User(s) => {
                out.push(json!({"role": "user", "content": [{"type": "text", "text": s}]}));
            }
            WireMessage::Assistant { text, tool_calls } => {
                let mut blocks: Vec<Value> = Vec::new();
                if !text.is_empty() {
                    blocks.push(json!({"type": "text", "text": text}));
                }
                for c in tool_calls {
                    blocks.push(json!({
                        "type": "tool_use",
                        "id": c.id,
                        "name": c.name,
                        "input": c.arguments,
                    }));
                }
                out.push(json!({"role": "assistant", "content": blocks}));
            }
            WireMessage::ToolResult { id, content, .. } => {
                let block = json!({"type": "tool_result", "tool_use_id": id, "content": content});
                let merge = matches!(out.last(), Some(last) if last.get("role").and_then(Value::as_str) == Some("user")
                    && last.get("content").and_then(Value::as_array).is_some_and(|blocks| blocks.iter().all(|b| b.get("type").and_then(Value::as_str) == Some("tool_result"))));
                if merge {
                    if let Some(last) = out.last_mut() {
                        if let Some(blocks) = last.get_mut("content").and_then(Value::as_array_mut) {
                            blocks.push(block);
                        }
                    }
                } else {
                    out.push(json!({"role": "user", "content": [block]}));
                }
            }
        }
    }
    (system_parts.join("\n\n"), out)
}

fn parse_anthropic_turn(v: &Value) -> Result<AssistantTurn, AppError> {
    let blocks = v
        .get("content")
        .and_then(Value::as_array)
        .ok_or_else(|| AppError::Io {
            message: "anthropic response missing content blocks".to_string(),
        })?;
    let mut text = String::new();
    let mut tool_calls = Vec::new();
    for block in blocks {
        match block.get("type").and_then(Value::as_str) {
            Some("text") => {
                if let Some(t) = block.get("text").and_then(Value::as_str) {
                    text.push_str(t);
                }
            }
            Some("tool_use") => {
                let id = block
                    .get("id")
                    .and_then(Value::as_str)
                    .unwrap_or("tool")
                    .to_string();
                let name = block
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                if !name.is_empty() {
                    tool_calls.push(ToolCall {
                        id,
                        name,
                        arguments: block.get("input").cloned().unwrap_or_else(|| json!({})),
                    });
                }
            }
            _ => {}
        }
    }
    Ok(AssistantTurn { text, tool_calls })
}

#[async_trait::async_trait]
impl LlmProvider for AnthropicProvider {
    async fn turn(
        &self,
        messages: &[WireMessage],
        tools: &[ToolSpec],
    ) -> Result<AssistantTurn, AppError> {
        if self.api_key.trim().is_empty() {
            return Err(AppError::InvalidArgument {
                message: "missing API key for the Anthropic provider; save one in the Agent view".to_string(),
            });
        }
        let url = format!("{}/v1/messages", trim_base(&self.base_url));
        let (system, msgs) = anthropic_messages(messages);
        let mut body = json!({
            "model": self.model,
            "max_tokens": 4096,
            "messages": msgs,
            "tools": tools.iter().map(|t| json!({
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters,
            })).collect::<Vec<_>>(),
        });
        if !system.is_empty() {
            body["system"] = json!(system);
        }
        let resp = self
            .client
            .post(&url)
            .header("x-api-key", &self.api_key)
            .header("anthropic-version", "2023-06-01")
            .json(&body)
            .send()
            .await
            .map_err(|e| AppError::Network {
                url: url.clone(),
                message: e.to_string(),
            })?;
        let status = resp.status();
        if !status.is_success() {
            let text = resp.text().await.unwrap_or_default();
            return Err(AppError::Network {
                url,
                message: format!("provider returned HTTP {}: {}", status.as_u16(), truncate_chars(&text, 500)),
            });
        }
        let v: Value = resp.json().await.map_err(|e| AppError::Io {
            message: format!("provider returned invalid JSON: {e}"),
        })?;
        parse_anthropic_turn(&v)
    }
}

// ---------- Local llama.cpp (Phase 2 stub) ----------

/// On-device inference via llama.cpp (GGUF, Metal backend).
///
/// Not compiled in yet: the `llama` cargo feature is reserved for
/// vendoring llama.cpp and linking it for `aarch64-apple-ios`. On an
/// iPhone Xs Max (A12, 4 GB RAM, jetsam-limited) the realistic ceiling
/// is a 1.5–3B Q4_K_M model at 2–4k context — usable for short agent
/// tasks, not a desktop-class coder. Until the feature lands, sessions
/// pinned to this provider fail loudly instead of silently falling
/// back to a cloud call the user did not ask for.
pub struct LocalLlamaProvider;

#[async_trait::async_trait]
impl LlmProvider for LocalLlamaProvider {
    async fn turn(
        &self,
        _messages: &[WireMessage],
        _tools: &[ToolSpec],
    ) -> Result<AssistantTurn, AppError> {
        Err(AppError::InvalidArgument {
            message: "on-device llama.cpp engine is not compiled into this build yet \
                      (cargo feature `llama`); configure a cloud provider in the Agent view — \
                      see docs/IOS_PORT_ASSESSMENT.md"
                .to_string(),
        })
    }
}

fn build_provider(
    kind: ProviderKind,
    base_url: &str,
    model: &str,
    api_key: Option<String>,
) -> Result<Box<dyn LlmProvider>, AppError> {
    let base = if base_url.trim().is_empty() {
        kind.default_base_url().to_string()
    } else {
        base_url.trim().to_string()
    };
    let model = if model.trim().is_empty() {
        kind.default_model().to_string()
    } else {
        model.trim().to_string()
    };
    Ok(match kind {
        ProviderKind::OpenAiCompat => Box::new(OpenAiCompatProvider::new(base, model, api_key)?),
        ProviderKind::Anthropic => Box::new(AnthropicProvider::new(base, model, api_key)?),
        ProviderKind::LocalLlama => Box::new(LocalLlamaProvider),
    })
}

// =============================================================
// Agent loop
// =============================================================

/// One executed tool step, surfaced to the UI as a trace entry.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TraceStep {
    pub tool: String,
    pub arguments: Value,
    pub result: String,
    pub ok: bool,
}

/// A persisted, UI-visible chat message.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChatMessage {
    pub role: String, // "user" | "assistant"
    pub content: String,
}

/// Outcome of one `send`: final reply + every tool step taken.
pub struct AgentRunOutcome {
    pub reply: String,
    pub trace: Vec<TraceStep>,
}

/// Drive the model↔tool loop until a final answer or `max_steps`
/// tool rounds. Tool errors are fed back to the model (not fatal);
/// transport/provider errors are fatal.
pub async fn run_agent_loop(
    provider: &dyn LlmProvider,
    executor: &ToolExecutor,
    system_prompt: &str,
    history: &[ChatMessage],
    user_message: &str,
    max_steps: usize,
) -> Result<AgentRunOutcome, AppError> {
    let mut wire: Vec<WireMessage> = vec![WireMessage::System(system_prompt.to_string())];
    for m in history {
        match m.role.as_str() {
            "user" => wire.push(WireMessage::User(m.content.clone())),
            "assistant" => wire.push(WireMessage::Assistant {
                text: m.content.clone(),
                tool_calls: Vec::new(),
            }),
            _ => {}
        }
    }
    wire.push(WireMessage::User(user_message.to_string()));

    let specs = executor.tool_specs();
    let mut trace: Vec<TraceStep> = Vec::new();
    for _ in 0..max_steps {
        let turn = provider.turn(&wire, &specs).await?;
        if turn.tool_calls.is_empty() {
            let reply = if turn.text.trim().is_empty() {
                "(the model returned an empty response)".to_string()
            } else {
                turn.text
            };
            return Ok(AgentRunOutcome { reply, trace });
        }
        wire.push(WireMessage::Assistant {
            text: turn.text.clone(),
            tool_calls: turn.tool_calls.clone(),
        });
        for call in &turn.tool_calls {
            let (result, ok) = executor.execute(call).await;
            trace.push(TraceStep {
                tool: call.name.clone(),
                arguments: call.arguments.clone(),
                result: result.clone(),
                ok,
            });
            wire.push(WireMessage::ToolResult {
                id: call.id.clone(),
                name: call.name.clone(),
                content: result,
            });
        }
    }
    Err(AppError::InvalidArgument {
        message: format!(
            "agent stopped after {max_steps} tool steps without a final answer; try a narrower request"
        ),
    })
}

/// Build the session system prompt from a catalog persona.
#[must_use]
pub fn build_system_prompt(agent: &crate::types::Agent, allow_shell: bool) -> String {
    let persona = if agent.body.trim().is_empty() {
        agent.description.clone()
    } else {
        agent.body.clone()
    };
    let shell_note = if allow_shell {
        "You also have run_command: run programs installed on this device by bare name with an argument array (for example git, ls, cat). There is no shell — no pipes, redirects or `&&`; pass each argument separately."
    } else {
        "run_command is not available on this device; work with list_files, read_file and write_file only."
    };
    format!(
        "You are {name} — an autonomous agent running directly on the user's device. \
You work through the tools provided: list_files, read_file and write_file operate \
inside the session workspace. {shell_note} Prefer acting with tools over describing \
what you would do, verify results by reading files back when it matters, and finish \
with a concise summary of what you did.\n\n\
Persona:\n{persona}",
        name = agent.name,
        persona = persona.trim(),
    )
}

// =============================================================
// Sessions (persisted under app-data)
// =============================================================

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AgentSession {
    pub id: String,
    pub slug: String,
    pub agent_name: String,
    pub system_prompt: String,
    pub provider: ProviderKind,
    pub base_url: String,
    pub model: String,
    pub workspace: String,
    pub messages: Vec<ChatMessage>,
    pub created_at: String,
    pub updated_at: String,
}

/// Small row for the session list (no prompt, no transcript).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AgentSessionSummary {
    pub id: String,
    pub slug: String,
    pub agent_name: String,
    pub provider: ProviderKind,
    pub model: String,
    pub message_count: usize,
    pub updated_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AgentSendResult {
    pub session: AgentSession,
    pub reply: String,
    pub trace: Vec<TraceStep>,
}

fn sessions_path(app: &AppHandle) -> Result<PathBuf, AppError> {
    Ok(corpus::app_data_dir(app)?.join("agent-sessions.json"))
}

async fn load_sessions(app: &AppHandle) -> Result<Vec<AgentSession>, AppError> {
    match tokio::fs::read(sessions_path(app)?).await {
        Ok(bytes) => serde_json::from_slice(&bytes).map_err(|e| AppError::Io {
            message: format!("parse agent-sessions.json: {e}"),
        }),
        Err(_) => Ok(Vec::new()),
    }
}

async fn save_sessions(app: &AppHandle, sessions: &[AgentSession]) -> Result<(), AppError> {
    let path = sessions_path(app)?;
    if let Some(parent) = path.parent() {
        tokio::fs::create_dir_all(parent).await.map_err(|e| AppError::Io {
            message: format!("create agent state dir {}: {e}", parent.display()),
        })?;
    }
    let bytes = serde_json::to_vec_pretty(sessions).map_err(|e| AppError::Io {
        message: format!("serialize agent-sessions.json: {e}"),
    })?;
    atomic_write(&path, &bytes).await
}

fn now_iso() -> String {
    chrono::Utc::now().to_rfc3339()
}

fn resolve_api_key(kind: ProviderKind) -> Option<String> {
    let keychain = SystemKeychain;
    if let Ok(Some(key)) = keychain.read(kind.keychain_account()) {
        if !key.trim().is_empty() {
            return Some(key);
        }
    }
    kind.env_api_key()
}

// =============================================================
// Tauri commands
// =============================================================

/// Host capabilities for the Agent view (jailbreak, shell, binary dirs).
#[tauri::command]
pub fn agent_device_info() -> Result<platform::DeviceInfo, AppError> {
    Ok(platform::detect())
}

/// Store a provider API key in the OS keychain. Empty key deletes it.
/// The key never travels frontend-ward again (`agent_has_api_key` is
/// the only read the UI can do, and it returns a bool).
#[tauri::command]
pub fn agent_set_api_key(provider: String, api_key: String) -> Result<(), AppError> {
    let kind = parse_provider_kind(&provider)?;
    let account = kind.keychain_account();
    let kc = SystemKeychain;
    if api_key.trim().is_empty() {
        kc.delete(account)
    } else {
        kc.write(account, api_key.trim())
    }
}

/// Whether an API key is stored for `provider` (keychain or env).
#[tauri::command]
pub fn agent_has_api_key(provider: String) -> Result<bool, AppError> {
    let kind = parse_provider_kind(&provider)?;
    Ok(resolve_api_key(kind).is_some())
}

#[tauri::command]
pub async fn agent_sessions_list(app: AppHandle) -> Result<Vec<AgentSessionSummary>, AppError> {
    let sessions = load_sessions(&app).await?;
    Ok(sessions
        .iter()
        .map(|s| AgentSessionSummary {
            id: s.id.clone(),
            slug: s.slug.clone(),
            agent_name: s.agent_name.clone(),
            provider: s.provider,
            model: s.model.clone(),
            message_count: s.messages.len(),
            updated_at: s.updated_at.clone(),
        })
        .collect())
}

#[tauri::command]
pub async fn agent_session_get(app: AppHandle, id: String) -> Result<AgentSession, AppError> {
    load_sessions(&app)
        .await?
        .into_iter()
        .find(|s| s.id == id)
        .ok_or_else(|| AppError::InvalidArgument {
            message: format!("unknown agent session: {id}"),
        })
}

/// Start a session: persona `slug` from the catalog becomes the system
/// prompt; `workspace` defaults to `<app_data>/agent-workspace`.
#[allow(clippy::too_many_arguments)]
#[tauri::command]
pub async fn agent_session_create(
    app: AppHandle,
    state: State<'_, AppState>,
    slug: String,
    provider: String,
    model: Option<String>,
    base_url: Option<String>,
    workspace: Option<String>,
) -> Result<AgentSession, AppError> {
    let kind = parse_provider_kind(&provider)?;
    let corpus = corpus::ensure_corpus(&app, &state).await?;
    let agent = corpus.get(&slug).ok_or_else(|| AppError::InvalidArgument {
        message: format!("unknown agent slug: {slug}"),
    })?;

    let adir = corpus::app_data_dir(&app)?;
    let workspace_path = match workspace.filter(|w| !w.trim().is_empty()) {
        Some(w) => {
            let p = PathBuf::from(w.trim());
            if p.is_absolute() {
                p
            } else {
                adir.join(p)
            }
        }
        None => adir.join("agent-workspace"),
    };
    tokio::fs::create_dir_all(&workspace_path)
        .await
        .map_err(|e| AppError::Io {
            message: format!("create agent workspace {}: {e}", workspace_path.display()),
        })?;

    let shell_available = platform::detect().shell_available;
    let now = now_iso();
    let session = AgentSession {
        id: uuid::Uuid::new_v4().to_string(),
        slug: agent.slug.clone(),
        agent_name: agent.name.clone(),
        system_prompt: build_system_prompt(&agent, shell_available),
        provider: kind,
        base_url: base_url
            .filter(|b| !b.trim().is_empty())
            .unwrap_or_else(|| kind.default_base_url().to_string()),
        model: model
            .filter(|m| !m.trim().is_empty())
            .unwrap_or_else(|| kind.default_model().to_string()),
        workspace: workspace_path.to_string_lossy().into_owned(),
        messages: Vec::new(),
        created_at: now.clone(),
        updated_at: now,
    };

    let mut sessions = load_sessions(&app).await?;
    sessions.push(session.clone());
    save_sessions(&app, &sessions).await?;
    Ok(session)
}

#[tauri::command]
pub async fn agent_session_delete(app: AppHandle, id: String) -> Result<bool, AppError> {
    let mut sessions = load_sessions(&app).await?;
    let before = sessions.len();
    sessions.retain(|s| s.id != id);
    let removed = sessions.len() != before;
    if removed {
        save_sessions(&app, &sessions).await?;
    }
    Ok(removed)
}

/// Send one user message: runs the tool loop on-device and returns the
/// final reply plus the full tool trace for display.
#[tauri::command]
pub async fn agent_send(
    app: AppHandle,
    state: State<'_, AppState>,
    session_id: String,
    message: String,
) -> Result<AgentSendResult, AppError> {
    // Paranoid-mode gate first — an agent send always hits the network.
    state.require_network("agent_chat").await?;
    if message.trim().is_empty() {
        return Err(AppError::InvalidArgument {
            message: "empty agent message".to_string(),
        });
    }
    if message.chars().count() > 32_000 {
        return Err(AppError::InvalidArgument {
            message: "agent message too long (32k char cap)".to_string(),
        });
    }

    let mut sessions = load_sessions(&app).await?;
    let idx = sessions
        .iter()
        .position(|s| s.id == session_id)
        .ok_or_else(|| AppError::InvalidArgument {
            message: format!("unknown agent session: {session_id}"),
        })?;
    let session = sessions[idx].clone();

    let api_key = resolve_api_key(session.provider);
    let provider = build_provider(
        session.provider,
        &session.base_url,
        &session.model,
        api_key,
    )?;

    // Allowed roots: the session workspace first (relative paths land
    // there), then app-data, then — jailbroken iOS only — the real
    // mobile home so the agent can work on actual device files.
    let mut roots = vec![PathBuf::from(&session.workspace)];
    let adir = corpus::app_data_dir(&app)?;
    if !roots.contains(&adir) {
        roots.push(adir);
    }
    if platform::is_jailbroken_ios() {
        if let Some(home) = platform::real_home_dir() {
            if !roots.contains(&home) {
                roots.push(home);
            }
        }
    }
    let executor = ToolExecutor::new(roots, platform::detect().shell_available);

    let outcome = run_agent_loop(
        provider.as_ref(),
        &executor,
        &session.system_prompt,
        &session.messages,
        &message,
        MAX_STEPS,
    )
    .await?;

    sessions[idx].messages.push(ChatMessage {
        role: "user".to_string(),
        content: message,
    });
    sessions[idx].messages.push(ChatMessage {
        role: "assistant".to_string(),
        content: outcome.reply.clone(),
    });
    sessions[idx].updated_at = now_iso();
    let updated = sessions[idx].clone();
    save_sessions(&app, &sessions).await?;

    Ok(AgentSendResult {
        session: updated,
        reply: outcome.reply,
        trace: outcome.trace,
    })
}

// =============================================================
// Tests
// =============================================================

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex as StdMutex;

    /// Scripted provider: pops one canned turn per call.
    struct MockProvider {
        turns: StdMutex<Vec<AssistantTurn>>,
    }

    impl MockProvider {
        fn new(turns: Vec<AssistantTurn>) -> Self {
            Self {
                turns: StdMutex::new(turns),
            }
        }
    }

    #[async_trait::async_trait]
    impl LlmProvider for MockProvider {
        async fn turn(
            &self,
            _messages: &[WireMessage],
            _tools: &[ToolSpec],
        ) -> Result<AssistantTurn, AppError> {
            let mut guard = self.turns.lock().expect("mock lock");
            if guard.is_empty() {
                return Err(AppError::Io {
                    message: "mock provider exhausted".to_string(),
                });
            }
            Ok(guard.remove(0))
        }
    }

    fn call(name: &str, arguments: Value) -> ToolCall {
        ToolCall {
            id: format!("call-{name}"),
            name: name.to_string(),
            arguments,
        }
    }

    #[tokio::test]
    async fn loop_executes_write_then_reads_back() {
        let dir = tempfile::tempdir().expect("tempdir");
        let executor = ToolExecutor::new(vec![dir.path().to_path_buf()], false);
        let provider = MockProvider::new(vec![
            AssistantTurn {
                text: String::new(),
                tool_calls: vec![call(
                    "write_file",
                    json!({"path": "note.txt", "content": "hello from the agent"}),
                )],
            },
            AssistantTurn {
                text: "done — wrote the note".to_string(),
                tool_calls: Vec::new(),
            },
        ]);

        let outcome = run_agent_loop(
            &provider,
            &executor,
            "test system prompt",
            &[],
            "write a note",
            8,
        )
        .await
        .expect("loop succeeds");

        assert_eq!(outcome.reply, "done — wrote the note");
        assert_eq!(outcome.trace.len(), 1);
        assert!(outcome.trace[0].ok, "write_file step should succeed");
        let written = std::fs::read_to_string(dir.path().join("note.txt")).expect("file written");
        assert_eq!(written, "hello from the agent");
    }

    #[tokio::test]
    async fn loop_blocks_workspace_escape() {
        let dir = tempfile::tempdir().expect("tempdir");
        let outside = dir.path().parent().expect("parent").join("evil-marker.txt");
        let _ = std::fs::remove_file(&outside);
        let executor = ToolExecutor::new(vec![dir.path().to_path_buf()], false);
        let provider = MockProvider::new(vec![
            AssistantTurn {
                text: String::new(),
                tool_calls: vec![call(
                    "write_file",
                    json!({"path": "../evil-marker.txt", "content": "pwned"}),
                )],
            },
            AssistantTurn {
                text: "I cannot write there".to_string(),
                tool_calls: Vec::new(),
            },
        ]);

        let outcome = run_agent_loop(&provider, &executor, "sys", &[], "escape", 8)
            .await
            .expect("loop completes with tool error fed back");

        assert_eq!(outcome.trace.len(), 1);
        assert!(!outcome.trace[0].ok, "escape attempt must fail");
        assert!(!outside.exists(), "no file may be written outside the workspace");
    }

    #[tokio::test]
    async fn run_command_requires_shell() {
        let dir = tempfile::tempdir().expect("tempdir");
        let executor = ToolExecutor::new(vec![dir.path().to_path_buf()], false);
        // Tool is not even advertised without a shell...
        assert!(
            executor.tool_specs().iter().all(|t| t.name != "run_command"),
            "run_command must not be offered when shell is unavailable"
        );
        // ...and executing it anyway fails closed.
        let (result, ok) = executor
            .execute(&call("run_command", json!({"program": "ls"})))
            .await;
        assert!(!ok);
        assert!(result.contains("not available"));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn run_command_executes_real_binary() {
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::write(dir.path().join("a.txt"), "x").expect("seed file");
        let executor = ToolExecutor::new(vec![dir.path().to_path_buf()], true);
        let (result, ok) = executor
            .execute(&call("run_command", json!({"program": "ls"})))
            .await;
        assert!(ok, "ls should succeed: {result}");
        assert!(result.contains("a.txt"), "unexpected ls output: {result}");
    }

    #[tokio::test]
    async fn loop_stops_at_max_steps() {
        let dir = tempfile::tempdir().expect("tempdir");
        let executor = ToolExecutor::new(vec![dir.path().to_path_buf()], false);
        let provider = MockProvider::new(vec![AssistantTurn {
            text: String::new(),
            tool_calls: vec![call("list_files", json!({}))],
        }; MAX_STEPS + 2]);
        let err = run_agent_loop(&provider, &executor, "sys", &[], "go", MAX_STEPS)
            .await
            .expect_err("must bail out at max steps");
        assert!(err.to_string().contains("tool steps"), "unexpected error: {err}");
    }

    #[test]
    fn parses_openai_turn_with_tool_calls() {
        let v = json!({
            "choices": [{
                "message": {
                    "content": null,
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{\"path\":\"a.txt\"}"}
                    }]
                }
            }]
        });
        let turn = parse_openai_turn(&v).expect("parse");
        assert_eq!(turn.tool_calls.len(), 1);
        assert_eq!(turn.tool_calls[0].name, "read_file");
        assert_eq!(turn.tool_calls[0].arguments["path"], "a.txt");
    }

    #[test]
    fn parses_anthropic_turn_blocks() {
        let v = json!({
            "content": [
                {"type": "text", "text": "working on it"},
                {"type": "tool_use", "id": "toolu_1", "name": "list_files", "input": {}}
            ]
        });
        let turn = parse_anthropic_turn(&v).expect("parse");
        assert_eq!(turn.text, "working on it");
        assert_eq!(turn.tool_calls.len(), 1);
        assert_eq!(turn.tool_calls[0].id, "toolu_1");
    }

    #[test]
    fn anthropic_merges_consecutive_tool_results() {
        let wire = vec![
            WireMessage::System("sys".to_string()),
            WireMessage::User("do it".to_string()),
            WireMessage::Assistant {
                text: String::new(),
                tool_calls: vec![
                    call("list_files", json!({})),
                    call("read_file", json!({"path": "a.txt"})),
                ],
            },
            WireMessage::ToolResult {
                id: "call-list_files".to_string(),
                name: "list_files".to_string(),
                content: "a.txt".to_string(),
            },
            WireMessage::ToolResult {
                id: "call-read_file".to_string(),
                name: "read_file".to_string(),
                content: "contents".to_string(),
            },
        ];
        let (system, msgs) = anthropic_messages(&wire);
        assert_eq!(system, "sys");
        // user, assistant(tool_use x2), ONE user message with 2 tool_results
        assert_eq!(msgs.len(), 3);
        let blocks = msgs[2]["content"].as_array().expect("blocks");
        assert_eq!(blocks.len(), 2);
        assert_eq!(blocks[0]["type"], "tool_result");
        assert_eq!(blocks[1]["type"], "tool_result");
    }

    #[test]
    fn local_llama_stub_fails_loudly() {
        // build_provider must wire LocalLlama to the stub (no silent
        // cloud fallback) and defaults must be empty, not a cloud URL.
        assert_eq!(ProviderKind::LocalLlama.default_base_url(), "");
        let provider = build_provider(ProviderKind::LocalLlama, "", "", None).expect("builds");
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let err = rt
            .block_on(provider.turn(&[], &[]))
            .expect_err("stub must error");
        assert!(err.to_string().contains("llama"));
    }

    #[test]
    fn system_prompt_carries_persona() {
        let agent = crate::types::Agent {
            slug: "frontend-developer".to_string(),
            name: "Frontend Developer".to_string(),
            description: "desc".to_string(),
            category: "engineering".to_string(),
            emoji: None,
            color: None,
            vibe: None,
            body: "You build delightful UIs.".to_string(),
        };
        let prompt = build_system_prompt(&agent, false);
        assert!(prompt.contains("Frontend Developer"));
        assert!(prompt.contains("You build delightful UIs."));
        assert!(prompt.contains("not available on this device"));
    }
}
