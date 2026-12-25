#!/usr/bin/env python3
"""Agency Agents — no-build iOS edition.

A single-file, stdlib-only Python server that runs on a jailbroken
iPhone (Dopamine / dopamine-roothide, Procursus `python3`) and serves:

- the agent catalog (282 bundled personas) over HTTP + a small web UI
- deterministic per-tool renders / installs (port of the Rust
  `render/` module — byte-identical templates)
- an on-device agent engine: persona system prompt + tool-calling
  loop whose tools (list/read/write files, run_command) execute
  locally on the phone. Inference is cloud (OpenAI-compatible or
  Anthropic); the *actions* happen on-device.

Binds to 127.0.0.1 by default. No third-party packages required.

    python3 agency_agents_server.py --port 4787
    # then open http://127.0.0.1:4787/ in Safari
"""

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "0.3.3"
MAX_STEPS = 8
MAX_READ_BYTES = 64 * 1024
MAX_CMD_OUTPUT_CHARS = 32 * 1024
CMD_TIMEOUT = 15
HTTP_TIMEOUT = 120

JAILBREAK_MARKERS = [
    ("/.roothide", "roothide"),
    ("/var/jb", "rootless"),
    ("/Library/MobileSubstrate/MobileSubstrate.dylib", "rootful"),
    ("/Applications/Sileo.app", "rootful"),
    ("/var/jb/Applications/Sileo.app", "rootless"),
]


def jailbreak_kind():
    for path, kind in JAILBREAK_MARKERS:
        if Path(path).exists():
            return kind
    return None


def binary_dirs():
    jb = jailbreak_kind()
    dirs = []
    if jb:
        candidates = [
            "/var/jb/usr/local/bin",
            "/var/jb/usr/bin",
            "/var/jb/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
        real = Path("/var/jb").resolve()
        for tail in ("usr/local/bin", "usr/bin", "bin"):
            cand = real / tail
            if cand.exists():
                candidates.insert(0, str(cand))
        seen = set()
        for c in candidates:
            if c not in seen and Path(c).exists():
                seen.add(c)
                dirs.append(Path(c))
        if dirs:
            return dirs
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry:
            dirs.append(Path(entry))
    return dirs


def is_bare_binary_name(name):
    return (
        bool(name)
        and name not in (".", "..")
        and "/" not in name
        and "\\" not in name
        and "\0" not in name
    )


def resolve_binary(name, dirs):
    if not is_bare_binary_name(name):
        return None
    for d in dirs:
        cand = Path(d) / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def real_home(override=None):
    if override:
        return Path(override)
    if jailbreak_kind() and Path("/var/mobile").exists():
        return Path("/var/mobile")
    return Path.home()


def device_info(home_override=None):
    dirs = binary_dirs()
    return {
        "targetOs": platform.system().lower() or "unknown",
        "isJailbroken": jailbreak_kind() is not None,
        "jailbreakKind": jailbreak_kind(),
        "shellAvailable": resolve_binary("sh", dirs) is not None,
        "binaryDirs": [str(d) for d in dirs],
        "realHome": str(real_home(home_override)),
    }


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def sha256_hex(data: bytes):
    return hashlib.sha256(data).hexdigest()


def truncate_chars(s, max_chars):
    if len(s) <= max_chars:
        return s
    return s[:max_chars] + "\n…[truncated]"


# ============================================================
# Frontmatter + renderers (port of Rust render/mod.rs)
# ============================================================

def unquote_scalar(raw):
    v = raw.strip(" \t")
    if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
        return v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(v) >= 2 and v.startswith("'") and v.endswith("'"):
        return v[1:-1].replace("''", "'")
    return v


def source_field(source, field):
    prefix = f"{field}: "
    fences = 0
    value = None
    for line in source.splitlines():
        if line == "---":
            fences += 1
            if fences >= 2:
                break
            continue
        if fences != 1:
            continue
        if value is None:
            if line.startswith(prefix):
                value = line[len(prefix):]
        else:
            rest = line.lstrip(" \t")
            if len(rest) < len(line) and rest:
                value += " " + rest
            else:
                break
    return unquote_scalar(value) if value is not None else ""


def source_body(source):
    fences = 0
    parts = []
    for line in source.splitlines():
        if fences < 2 and line == "---":
            fences += 1
            continue
        if fences >= 2:
            parts.append(line)
    return "\n".join(parts).rstrip("\n")


def slugify(value):
    out = []
    prev_dash = False
    for ch in value:
        for lc in ch.lower():
            if ("a" <= lc <= "z") or ("0" <= lc <= "9"):
                out.append(lc)
                prev_dash = False
            elif out and not prev_dash:
                out.append("-")
                prev_dash = True
    return "".join(out).rstrip("-")


def yaml_quote(value):
    return "'" + value.replace("'", "''") + "'"


_QWEN_TOOL_NAMES = {
    "Read": "read_file",
    "Write": "write_file",
    "Edit": "edit",
    "MultiEdit": "edit",
    "Bash": "run_shell_command",
    "Grep": "grep_search",
    "Glob": "glob",
    "LS": "list_directory",
    "WebFetch": "web_fetch",
    "WebSearch": "web_search",
    "TodoWrite": "todo_write",
    "NotebookEdit": "notebook_edit",
    "Task": "agent",
}


def qwen_tools(tools):
    out = []
    for raw in tools.split(","):
        t = raw.strip(" \t\n\r\x0b\x0c")
        if not t:
            continue
        q = _QWEN_TOOL_NAMES.get(t, t)
        if q not in out:
            out.append(q)
    return ", ".join(out)


_OPENCODE_COLORS = {
    "cyan": "#00FFFF",
    "blue": "#3498DB",
    "green": "#2ECC71",
    "red": "#E74C3C",
    "purple": "#9B59B6",
    "orange": "#F59E0B",
    "teal": "#008080",
    "indigo": "#6366F1",
    "pink": "#E84393",
    "gold": "#EAB308",
    "amber": "#F59E0B",
    "neon-green": "#10B981",
    "neon-cyan": "#06B6D4",
    "metallic-blue": "#3B82F6",
    "yellow": "#EAB308",
    "violet": "#8B5CF6",
    "rose": "#F43F5E",
    "lime": "#84CC16",
    "gray": "#6B7280",
    "fuchsia": "#D946EF",
    "slate": "#64748B",
    "navy": "#000080",
}


def resolve_opencode_color(color):
    c = color.strip().lower()
    mapped = _OPENCODE_COLORS.get(c, c)
    hexpart = mapped[1:] if mapped.startswith("#") else mapped
    if len(hexpart) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in hexpart):
        return "#" + hexpart.upper()
    return "#6B7280"


def toml_escape(s):
    out = []
    for ch in s:
        o = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif o == 0x08:
            out.append("\\b")
        elif o == 0x0C:
            out.append("\\f")
        elif o < 0x20 or o == 0x7F:
            out.append("\\u%04X" % o)
        else:
            out.append(ch)
    return "".join(out)


# kebab id -> tool contract (mirrors src-tauri/data/tools.json).
# supported=False tools are recognized-only (no renderer in Rust either).
TOOLS = {
    "claude-code": {"label": "Claude Code", "format": "identity", "slugFrom": "source", "slugPrefix": "",
                    "user": [".claude/agents/{slug}.md"], "project": [".claude/agents/{slug}.md"], "supported": True},
    "codex": {"label": "Codex", "format": "codex-toml", "slugFrom": "name", "slugPrefix": "",
              "user": [".codex/agents/{slug}.toml"], "project": [".codex/agents/{slug}.toml"], "supported": True},
    "gemini-cli": {"label": "Gemini CLI", "format": "gemini-md", "slugFrom": "name", "slugPrefix": "",
                   "user": [".gemini/agents/{slug}.md"], "project": [".gemini/agents/{slug}.md"], "supported": True},
    "copilot": {"label": "GitHub Copilot", "format": "identity", "slugFrom": "source", "slugPrefix": "",
                "user": [".copilot/agents/{slug}.md", ".github/agents/{slug}.md"],
                "project": [".github/agents/{slug}.md"], "supported": True},
    "qwen": {"label": "Qwen Code", "format": "qwen-md", "slugFrom": "name", "slugPrefix": "",
             "user": [".qwen/agents/{slug}.md"], "project": [".qwen/agents/{slug}.md"], "supported": True},
    "cursor": {"label": "Cursor", "format": "cursor-mdc", "slugFrom": "name", "slugPrefix": "",
               "user": [], "project": [".cursor/rules/{slug}.mdc"], "supported": True},
    "opencode": {"label": "opencode", "format": "opencode-md", "slugFrom": "name", "slugPrefix": "",
                 "user": [".config/opencode/agents/{slug}.md"], "project": [".opencode/agents/{slug}.md"], "supported": True},
    "osaurus": {"label": "Osaurus", "format": "skill-md", "slugFrom": "name", "slugPrefix": "agency-",
                "user": [".osaurus/skills/{slug}/SKILL.md"], "project": [], "supported": True},
    "antigravity": {"label": "Antigravity", "format": "skill-md", "slugFrom": "name", "slugPrefix": "agency-",
                    "user": [".gemini/config/skills/{slug}/SKILL.md"], "project": [".agents/skills/{slug}/SKILL.md"], "supported": True},
    "zcode": {"label": "ZCode", "format": "zcode-md", "slugFrom": "name", "slugPrefix": "",
              "user": [".zcode/agents/{slug}.md"], "project": [".zcode/agents/{slug}.md"], "supported": True},
    "dsh": {"label": "DeepSeek Harness", "format": "skill-md", "slugFrom": "name", "slugPrefix": "agency-",
            "user": [".dsh/skills/{slug}/SKILL.md"], "project": [".dsh/skills/{slug}/SKILL.md"], "supported": True},
    "aider": {"label": "Aider", "format": "aider-conventions", "slugFrom": None, "slugPrefix": "",
              "user": [], "project": ["CONVENTIONS.md"], "supported": False},
    "kimi": {"label": "Kimi", "format": "kimi-agent", "slugFrom": "name", "slugPrefix": "",
             "user": [".config/kimi/agents/{slug}/agent.yaml", ".config/kimi/agents/{slug}/system.md"], "project": [], "supported": False},
    "openclaw": {"label": "OpenClaw", "format": "openclaw-workspace", "slugFrom": "name", "slugPrefix": "",
                 "user": [".openclaw/agency-agents/{slug}/SOUL.md", ".openclaw/agency-agents/{slug}/AGENTS.md", ".openclaw/agency-agents/{slug}/IDENTITY.md"], "project": [], "supported": False},
    "windsurf": {"label": "Windsurf", "format": "windsurf-rules", "slugFrom": None, "slugPrefix": "",
                 "user": [], "project": [".windsurfrules"], "supported": False},
    "hermes": {"label": "Hermes", "format": "hermes-router-plugin", "slugFrom": None, "slugPrefix": "",
               "user": [".hermes/plugins/agency-agents-router"], "project": [], "supported": False},
    "vibe": {"label": "Mistral Vibe", "format": "vibe-toml", "slugFrom": "name", "slugPrefix": "",
             "user": [".vibe/agents/{slug}.toml", ".vibe/prompts/{slug}.md"], "project": [".vibe/agents/{slug}.toml", ".vibe/prompts/{slug}.md"], "supported": False},
}


def output_slug(agent_slug, raw, tool_id):
    meta = TOOLS[tool_id]
    if meta.get("slugFrom") == "source":
        return agent_slug
    return meta.get("slugPrefix", "") + slugify(source_field(raw, "name"))


def render_agent(agent, raw, tool_id):
    meta = TOOLS.get(tool_id)
    if meta is None or not meta["supported"]:
        raise ValueError(f"tool '{tool_id}' is not supported for install yet (multi-file format)")
    name = source_field(raw, "name")
    description = source_field(raw, "description")
    body = source_body(raw)
    slug = slugify(name)
    fmt = meta["format"]
    if fmt == "identity":
        return raw
    if fmt == "cursor-mdc":
        return f"---\ndescription: {yaml_quote(description)}\nglobs: \"\"\nalwaysApply: false\n---\n{body}\n"
    if fmt == "codex-toml":
        return (
            f'name = "{toml_escape(name)}"\n'
            f'description = "{toml_escape(description)}"\n'
            f'developer_instructions = "{toml_escape(body)}"\n'
        )
    if fmt == "gemini-md":
        return f"---\nname: {yaml_quote(slug)}\ndescription: {yaml_quote(description)}\n---\n{body}\n"
    if fmt == "qwen-md":
        tools = qwen_tools(source_field(raw, "tools"))
        if tools:
            return f"---\nname: {yaml_quote(slug)}\ndescription: {yaml_quote(description)}\ntools: {yaml_quote(tools)}\n---\n{body}\n"
        return f"---\nname: {yaml_quote(slug)}\ndescription: {yaml_quote(description)}\n---\n{body}\n"
    if fmt == "zcode-md":
        tools = source_field(raw, "tools")
        if tools:
            return f"---\nname: {yaml_quote(slug)}\ndescription: {yaml_quote(description)}\ntools: {yaml_quote(tools)}\n---\n{body}\n"
        return f"---\nname: {yaml_quote(slug)}\ndescription: {yaml_quote(description)}\n---\n{body}\n"
    if fmt == "skill-md":
        prefix = meta.get("slugPrefix", "")
        return f"---\nname: {yaml_quote(prefix + slug)}\ndescription: {yaml_quote(description)}\n---\n{body}\n"
    if fmt == "opencode-md":
        color = resolve_opencode_color(source_field(raw, "color"))
        return f"---\nname: {yaml_quote(name)}\ndescription: {yaml_quote(description)}\nmode: subagent\ncolor: '{color}'\n---\n{body}\n"
    raise ValueError(f"tool '{tool_id}' is not supported for install yet (multi-file format)")


def dests_for(tool_id, slug, home, project=None):
    meta = TOOLS.get(tool_id)
    if meta is None or not meta["supported"]:
        raise ValueError(f"tool '{tool_id}' is not supported for install yet (multi-file format)")
    if project:
        templates, root = meta["project"], Path(project)
    else:
        templates, root = meta["user"], Path(home)
    if not templates:
        if project is None and meta["project"]:
            raise ValueError(f"tool '{tool_id}' is project-scoped; a project path is required")
        raise ValueError(f"tool '{tool_id}' cannot install in this scope")
    return [root / t.replace("{slug}", slug) for t in templates]


# ============================================================
# Corpus
# ============================================================

class Corpus:
    def __init__(self, root):
        self.root = Path(root)
        self.agents = {}
        if self.root.is_dir():
            for md in sorted(self.root.rglob("*.md")):
                try:
                    raw = md.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                slug = md.stem
                agent = {
                    "slug": slug,
                    "name": source_field(raw, "name") or slug,
                    "description": source_field(raw, "description"),
                    "category": md.parent.name,
                    "emoji": source_field(raw, "emoji") or None,
                    "color": source_field(raw, "color") or None,
                    "vibe": source_field(raw, "vibe") or None,
                    "body": source_body(raw),
                    "raw": raw,
                }
                self.agents[slug] = agent

    def list_public(self):
        return [
            {k: v for k, v in a.items() if k not in ("body", "raw")}
            for a in sorted(self.agents.values(), key=lambda x: (x["category"], x["slug"]))
        ]

    def get(self, slug, with_body=True):
        a = self.agents.get(slug)
        if a is None:
            return None
        out = dict(a)
        if not with_body:
            out.pop("body", None)
        out.pop("raw", None)
        return out

    def categories(self):
        counts = {}
        for a in self.agents.values():
            counts[a["category"]] = counts.get(a["category"], 0) + 1
        return [{"slug": k, "count": counts[k]} for k in sorted(counts)]


# ============================================================
# Tool executor (local, on-device) — port of Rust ToolExecutor
# ============================================================

def tool_specs(allow_shell):
    specs = [
        {"name": "list_files", "description": "List entries of a directory inside the workspace. Path optional (workspace root).",
         "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}},
        {"name": "read_file", "description": "Read a text file inside the workspace (capped at 64 KB).",
         "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
        {"name": "write_file", "description": "Write (create or overwrite) a text file inside the workspace.",
         "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    ]
    if allow_shell:
        specs.append({
            "name": "run_command",
            "description": "Run a program installed on this device by bare name with an argument array (no shell, no pipes). 15s timeout.",
            "parameters": {"type": "object", "properties": {
                "program": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}},
                "cwd": {"type": "string"}}, "required": ["program"]},
        })
    return specs


class ToolExecutor:
    def __init__(self, roots, allow_shell):
        self.roots = [Path(r) for r in roots] or [Path.cwd()]
        self.allow_shell = allow_shell
        self.bin_dirs = binary_dirs()

    def workspace(self):
        return self.roots[0]

    def resolve_allowed(self, raw):
        if not raw or not raw.strip():
            raise ValueError("empty path")
        p = Path(raw)
        joined = p if p.is_absolute() else self.workspace() / p
        # Deepest existing ancestor, canonicalized (symlink/.. defence),
        # then re-apply the non-existing suffix for writes.
        ancestor = joined
        suffix = []
        while not ancestor.exists():
            if ancestor.name in ("", ".", "..") and str(ancestor) != str(joined):
                raise ValueError(f"invalid path: {raw}")
            suffix.append(ancestor.name)
            if ancestor.parent == ancestor:
                raise ValueError(f"invalid path: {raw}")
            ancestor = ancestor.parent
        canon = ancestor.resolve()
        canon_roots = []
        for r in self.roots:
            try:
                canon_roots.append(r.resolve())
            except OSError:
                continue
        if not any(canon == root or root in canon.parents for root in canon_roots):
            raise ValueError(f"path {raw} is outside the allowed workspace roots")
        resolved = canon
        for part in reversed(suffix):
            if part in ("", ".", ".."):
                raise ValueError(f"invalid path: {raw}")
            resolved = resolved / part
        return resolved

    def execute(self, call):
        name, args = call.get("name", ""), call.get("arguments") or {}
        try:
            if name == "list_files":
                return self._list_files(args), True
            if name == "read_file":
                return self._read_file(args), True
            if name == "write_file":
                return self._write_file(args), True
            if name == "run_command":
                return self._run_command(args)
            return f"error: unknown tool {name}", False
        except Exception as e:  # tool errors feed back to the model
            return f"error: {e}", False

    def _list_files(self, args):
        raw = args.get("path") or ""
        d = self.resolve_allowed(raw) if raw else self.workspace()
        lines = []
        for entry in sorted(d.iterdir(), key=lambda p: p.name):
            lines.append(entry.name + ("/" if entry.is_dir() else ""))
            if len(lines) >= 200:
                lines.append("…[truncated at 200 entries]")
                break
        return "\n".join(lines) if lines else "(empty directory)"

    def _read_file(self, args):
        if not args.get("path"):
            raise ValueError("read_file requires a path")
        p = self.resolve_allowed(args["path"])
        data = p.read_bytes()
        truncated = len(data) > MAX_READ_BYTES
        text = data[:MAX_READ_BYTES].decode("utf-8", errors="replace")
        if truncated:
            text += "\n…[truncated at 64 KB]"
        return text

    def _write_file(self, args):
        if not args.get("path") or args.get("content") is None:
            raise ValueError("write_file requires path and content")
        p = self.resolve_allowed(args["path"])
        p.parent.mkdir(parents=True, exist_ok=True)
        content = args["content"]
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(p)
        return f"wrote {len(content.encode('utf-8'))} bytes to {p}"

    def _run_command(self, args):
        if not self.allow_shell:
            return "error: shell execution is not available on this device", False
        program = args.get("program") or ""
        binary = resolve_binary(program, self.bin_dirs)
        if binary is None:
            return f"error: program {program!r} not found in binary search path", False
        argv = args.get("args") or []
        if not all(isinstance(a, str) for a in argv):
            return "error: run_command args must be strings", False
        cwd = self.resolve_allowed(args["cwd"]) if args.get("cwd") else self.workspace()
        env = {
            "PATH": os.pathsep.join(str(d) for d in self.bin_dirs),
            "HOME": str(self.workspace()),
        }
        try:
            proc = subprocess.run(
                [str(binary), *argv],
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=CMD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return f"error: {program} timed out after {CMD_TIMEOUT}s", False
        except OSError as e:
            return f"error: failed to run {program}: {e}", False
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
        text = out
        if err.strip():
            text += ("\n" if text else "") + "[stderr]\n" + err
        if not text.strip():
            text = "(no output)"
        text = truncate_chars(text, MAX_CMD_OUTPUT_CHARS)
        if proc.returncode == 0:
            return text, True
        return f"exit code {proc.returncode}\n{text}", False


# ============================================================
# Providers (OpenAI-compatible + Anthropic)
# ============================================================

def http_json(url, payload, headers):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        raise RuntimeError(f"provider returned HTTP {e.code}: {truncate_chars(body, 500)}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"network error calling {url}: {e.reason}") from e


def openai_messages(wire):
    out = []
    for m in wire:
        role = m.get("role")
        if role in ("system", "user"):
            out.append({"role": role, "content": m.get("content", "")})
        elif role == "assistant":
            msg = {"role": "assistant", "content": m.get("content") or None}
            if m.get("tool_calls"):
                msg["tool_calls"] = [
                    {"id": c["id"], "type": "function",
                     "function": {"name": c["name"], "arguments": json.dumps(c.get("arguments") or {})}}
                    for c in m["tool_calls"]
                ]
            out.append(msg)
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": m["id"], "content": m.get("content", "")})
    return out


def openai_turn(base, model, key, wire, specs):
    headers = {}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    body = http_json(
        base.rstrip("/") + "/chat/completions",
        {"model": model, "messages": openai_messages(wire),
         "tools": [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in specs],
         "tool_choice": "auto"},
        headers,
    )
    msg = body["choices"][0]["message"]
    calls = []
    for i, c in enumerate(msg.get("tool_calls") or []):
        fn = c.get("function") or {}
        if not fn.get("name"):
            continue
        try:
            arguments = json.loads(fn.get("arguments") or "{}")
        except (ValueError, TypeError):
            arguments = {}
        calls.append({"id": c.get("id") or f"call-{i}", "name": fn["name"], "arguments": arguments})
    return {"text": msg.get("content") or "", "tool_calls": calls}


def anthropic_messages(wire):
    system_parts, out = [], []
    for m in wire:
        role = m.get("role")
        if role == "system":
            system_parts.append(m.get("content", ""))
        elif role == "user":
            out.append({"role": "user", "content": [{"type": "text", "text": m.get("content", "")}]})
        elif role == "assistant":
            blocks = []
            if m.get("content"):
                blocks.append({"type": "text", "text": m["content"]})
            for c in m.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c.get("arguments") or {}})
            out.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            block = {"type": "tool_result", "tool_use_id": m["id"], "content": m.get("content", "")}
            last = out[-1] if out else None
            if (last and last.get("role") == "user"
                    and all(b.get("type") == "tool_result" for b in last.get("content", []))):
                last["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
    return "\n\n".join(system_parts), out


def anthropic_turn(base, model, key, wire, specs):
    if not key:
        raise RuntimeError("missing API key for the Anthropic provider; save one in the Agent view")
    system, msgs = anthropic_messages(wire)
    body = {"model": model, "max_tokens": 4096, "messages": msgs,
            "tools": [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in specs]}
    if system:
        body["system"] = system
    resp = http_json(base.rstrip("/") + "/v1/messages", body,
                     {"x-api-key": key, "anthropic-version": "2023-06-01"})
    text, calls = "", []
    for block in resp.get("content") or []:
        if block.get("type") == "text":
            text += block.get("text") or ""
        elif block.get("type") == "tool_use" and block.get("name"):
            calls.append({"id": block.get("id") or "tool", "name": block["name"], "arguments": block.get("input") or {}})
    return {"text": text, "tool_calls": calls}


PROVIDER_DEFAULTS = {
    "openAiCompat": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "anthropic": ("https://api.anthropic.com", "claude-sonnet-4-5"),
    "localLlama": ("", ""),
}
PROVIDER_ALIASES = {
    "openai": "openAiCompat", "openai-compat": "openAiCompat", "openaicompat": "openAiCompat",
    "openai_compat": "openAiCompat", "anthropic": "anthropic", "claude": "anthropic",
    "local": "localLlama", "llama": "localLlama", "local-llama": "localLlama", "localllama": "localLlama",
}


def normalize_provider(raw):
    key = (raw or "").strip().lower()
    if key in PROVIDER_ALIASES:
        return PROVIDER_ALIASES[key]
    raise ValueError(f"unknown agent provider: {raw}")


def provider_turn(kind, base, model, key, wire, specs):
    if kind == "openAiCompat":
        return openai_turn(base, model, key, wire, specs)
    if kind == "anthropic":
        return anthropic_turn(base, model, key, wire, specs)
    raise RuntimeError(
        "on-device llama.cpp engine is not compiled into this build yet; "
        "configure a cloud provider in the Agent view")


def run_agent_loop(turn_fn, executor, system_prompt, history, user_message, max_steps=MAX_STEPS):
    wire = [{"role": "system", "content": system_prompt}]
    for m in history:
        if m.get("role") in ("user", "assistant"):
            wire.append({"role": m["role"], "content": m.get("content", "")})
    wire.append({"role": "user", "content": user_message})
    specs = tool_specs(executor.allow_shell)
    trace = []
    for _ in range(max_steps):
        turn = turn_fn(wire, specs)
        calls = turn.get("tool_calls") or []
        if not calls:
            reply = turn.get("text") or ""
            if not reply.strip():
                reply = "(the model returned an empty response)"
            return reply, trace
        wire.append({"role": "assistant", "content": turn.get("text") or "", "tool_calls": calls})
        for call in calls:
            result, ok = executor.execute(call)
            trace.append({"tool": call["name"], "arguments": call.get("arguments") or {}, "result": result, "ok": ok})
            wire.append({"role": "tool", "id": call["id"], "name": call["name"], "content": result})
    raise RuntimeError(f"agent stopped after {max_steps} tool steps without a final answer; try a narrower request")


def build_system_prompt(agent, allow_shell):
    persona = (agent.get("body") or agent.get("description") or "").strip()
    shell_note = (
        "You also have run_command: run programs installed on this device by bare name with an argument array (for example git, ls, cat). There is no shell — no pipes, redirects or `&&`; pass each argument separately."
        if allow_shell else
        "run_command is not available on this device; work with list_files, read_file and write_file only."
    )
    return (
        f"You are {agent['name']} — an autonomous agent running directly on the user's device. "
        "You work through the tools provided: list_files, read_file and write_file operate "
        f"inside the session workspace. {shell_note} Prefer acting with tools over describing "
        "what you would do, verify results by reading files back when it matters, and finish "
        f"with a concise summary of what you did.\n\nPersona:\n{persona}"
    )


# ============================================================
# Persistent store (sessions, keys, ledger)
# ============================================================

class Store:
    def __init__(self, data_dir):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def _read(self, name, default):
        p = self.dir / name
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _write(self, name, obj, mode=None):
        p = self.dir / name
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
        if mode is not None:
            os.chmod(tmp, mode)
        tmp.replace(p)

    # sessions
    def list_sessions(self):
        with self.lock:
            return self._read("agent-sessions.json", [])

    def save_sessions(self, sessions):
        with self.lock:
            self._write("agent-sessions.json", sessions)

    # api keys (0600 file; never returned to the frontend)
    def get_key(self, provider):
        with self.lock:
            keys = self._read("agent-keys.json", {})
        return keys.get(provider)

    def set_key(self, provider, key):
        with self.lock:
            keys = self._read("agent-keys.json", {})
            if key:
                keys[provider] = key
            else:
                keys.pop(provider, None)
            self._write("agent-keys.json", keys, mode=0o600)

    def env_key(self, provider):
        names = {
            "openAiCompat": ["OPENAI_API_KEY", "AGENCY_AGENT_API_KEY"],
            "anthropic": ["ANTHROPIC_API_KEY", "AGENCY_AGENT_API_KEY"],
        }.get(provider, [])
        for n in names:
            v = os.environ.get(n, "")
            if v.strip():
                return v
        return None

    def resolve_key(self, provider):
        return self.get_key(provider) or self.env_key(provider)

    # install ledger
    def ledger(self):
        with self.lock:
            return self._read("installs.json", [])

    def save_ledger(self, records):
        with self.lock:
            self._write("installs.json", records)


# ============================================================
# HTTP server
# ============================================================

class App:
    def __init__(self, corpus_dir, data_dir, home_override=None):
        self.corpus = Corpus(corpus_dir)
        self.store = Store(data_dir)
        self.home = real_home(home_override)
        self.data_dir = Path(data_dir)


def find_web_dir():
    here = Path(__file__).resolve().parent
    for cand in (here / "web", here.parent / "web", here / "python-agent" / "web"):
        if (cand / "index.html").is_file():
            return cand
    return here / "web"


WEB_DIR = find_web_dir()


class Handler(BaseHTTPRequestHandler):
    server_version = "AgencyAgentsPython/0.3.3"
    app = None  # set in main()

    # -- plumbing --
    def log_message(self, fmt, *args):
        sys.stderr.write("[agency-agents] %s - %s\n" % (self.address_string(), fmt % args))

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, message, status=400):
        self.send_json({"error": str(message)}, status=status)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8")) if raw else {}

    # -- routing --
    def do_GET(self):
        try:
            self.route_get(urllib.parse.urlparse(self.path).path)
        except Exception as e:  # noqa: BLE001 - surface as JSON
            self.send_error_json(e, status=500)

    def do_POST(self):
        try:
            self.route_post(urllib.parse.urlparse(self.path).path)
        except ValueError as e:
            self.send_error_json(e, status=400)
        except Exception as e:  # noqa: BLE001
            self.send_error_json(e, status=500)

    def do_DELETE(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            prefix = "/api/agent/sessions/"
            if path.startswith(prefix):
                sid = path[len(prefix):]
                sessions = [s for s in self.app.store.list_sessions() if s["id"] != sid]
                self.app.store.save_sessions(sessions)
                self.send_json({"ok": True})
            else:
                self.send_error_json("not found", 404)
        except Exception as e:  # noqa: BLE001
            self.send_error_json(e, status=500)

    def route_get(self, path):
        app = self.app
        if path in ("/", "/index.html"):
            index = WEB_DIR / "index.html"
            if index.is_file():
                body = index.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error_json("web UI missing (web/index.html)", 404)
            return
        if path == "/health":
            self.send_json({"ok": True, "version": VERSION, "agents": len(app.corpus.agents),
                            "jailbreak": jailbreak_kind()})
            return
        if path == "/api/device":
            self.send_json(device_info(app.home if app.home != real_home() else None))
            return
        if path == "/api/corpus":
            self.send_json(app.corpus.list_public())
            return
        if path == "/api/categories":
            self.send_json(app.corpus.categories())
            return
        if path.startswith("/api/corpus/"):
            slug = urllib.parse.unquote(path[len("/api/corpus/"):])
            agent = app.corpus.get(slug)
            if agent is None:
                self.send_error_json(f"unknown agent slug: {slug}", 404)
            else:
                self.send_json(agent)
            return
        if path == "/api/tools":
            self.send_json([
                {"id": tid, "label": m["label"], "supported": m["supported"],
                 "user": m["user"], "project": m["project"]}
                for tid, m in TOOLS.items()
            ])
            return
        if path == "/api/installs":
            self.send_json(self.reconcile())
            return
        if path == "/api/agent/sessions":
            summaries = [{
                "id": s["id"], "slug": s["slug"], "agentName": s["agent_name"],
                "provider": s["provider"], "model": s["model"],
                "messageCount": len(s.get("messages", [])), "updatedAt": s["updated_at"],
            } for s in app.store.list_sessions()]
            self.send_json(summaries)
            return
        if path.startswith("/api/agent/sessions/"):
            sid = path[len("/api/agent/sessions/"):]
            for s in app.store.list_sessions():
                if s["id"] == sid:
                    self.send_json(s)
                    return
            self.send_error_json("unknown session", 404)
            return
        if path == "/api/agent/key":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            provider = normalize_provider((qs.get("provider") or [""])[0])
            self.send_json({"hasKey": app.store.resolve_key(provider) is not None})
            return
        self.send_error_json("not found", 404)

    def route_post(self, path):
        app = self.app
        body = self.read_json()
        if path == "/api/install":
            self.send_json(self.install(body))
            return
        if path == "/api/uninstall":
            self.send_json(self.uninstall(body))
            return
        if path == "/api/render/preview":
            agent = app.corpus.agents.get(body.get("slug", ""))
            if agent is None:
                raise ValueError(f"unknown agent slug: {body.get('slug')}")
            self.send_json({"rendered": render_agent(agent, agent["raw"], body.get("tool", ""))})
            return
        if path == "/api/agent/key":
            provider = normalize_provider(body.get("provider", ""))
            app.store.set_key(provider, (body.get("apiKey") or "").strip())
            self.send_json({"ok": True})
            return
        if path == "/api/agent/sessions":
            self.send_json(self.create_session(body), status=201)
            return
        if path.startswith("/api/agent/sessions/") and path.endswith("/send"):
            sid = path[len("/api/agent/sessions/"):-len("/send")]
            self.send_json(self.send_message(sid, body))
            return
        self.send_error_json("not found", 404)

    # -- catalog install --
    def install(self, body):
        app = self.app
        slug, tool = body.get("slug", ""), body.get("tool", "")
        project = body.get("project") or None
        agent = app.corpus.agents.get(slug)
        if agent is None:
            raise ValueError(f"unknown agent slug: {slug}")
        rendered = render_agent(agent, agent["raw"], tool)
        out_slug = output_slug(slug, agent["raw"], tool)
        dests = dests_for(tool, out_slug, app.home, project)
        for d in dests:
            d.parent.mkdir(parents=True, exist_ok=True)
            d.write_text(rendered, encoding="utf-8")
        record = {
            "slug": slug, "tool": tool,
            "scope": "project" if project else "user",
            "dests": [str(d) for d in dests],
            "renderedHash": sha256_hex(rendered.encode("utf-8")),
            "sourceHash": sha256_hex(agent["raw"].encode("utf-8")),
            "installedAt": now_iso(),
        }
        ledger = app.store.ledger()
        ledger = [r for r in ledger if not (r.get("slug") == slug and r.get("tool") == tool)]
        ledger.append(record)
        app.store.save_ledger(ledger)
        return record

    def uninstall(self, body):
        app = self.app
        slug, tool = body.get("slug", ""), body.get("tool", "")
        ledger = app.store.ledger()
        kept, removed = [], 0
        for r in ledger:
            if r.get("slug") == slug and r.get("tool") == tool:
                for d in r.get("dests", []):
                    try:
                        Path(d).unlink()
                    except OSError:
                        pass
                removed += 1
            else:
                kept.append(r)
        app.store.save_ledger(kept)
        return {"removed": removed}

    def reconcile(self):
        app = self.app
        out = []
        for r in app.store.ledger():
            agent = app.corpus.agents.get(r.get("slug", ""))
            dests = r.get("dests", [])
            state = "missing"
            if agent is not None and dests:
                try:
                    current = render_agent(agent, agent["raw"], r["tool"])
                    current_hash = sha256_hex(current.encode("utf-8"))
                except ValueError:
                    current_hash = None
                primary = Path(dests[0])
                if primary.is_file():
                    on_disk = sha256_hex(primary.read_bytes())
                    if current_hash is not None and on_disk == current_hash:
                        state = "current" if current_hash == r.get("renderedHash") else "outdated"
                    else:
                        state = "modified"
            out.append({**r, "state": state})
        return out

    # -- agent sessions --
    def create_session(self, body):
        app = self.app
        slug = body.get("slug", "")
        agent = app.corpus.get(slug)
        if agent is None:
            raise ValueError(f"unknown agent slug: {slug}")
        provider = normalize_provider(body.get("provider", "openAiCompat"))
        def_base, def_model = PROVIDER_DEFAULTS[provider]
        workspace = body.get("workspace") or str(app.data_dir / "agent-workspace")
        ws = Path(workspace)
        if not ws.is_absolute():
            ws = app.data_dir / ws
        ws.mkdir(parents=True, exist_ok=True)
        allow_shell = resolve_binary("sh", binary_dirs()) is not None
        now = now_iso()
        session = {
            "id": uuid.uuid4().hex,
            "slug": slug,
            "agent_name": agent["name"],
            "system_prompt": build_system_prompt(agent, allow_shell),
            "provider": provider,
            "base_url": (body.get("base_url") or def_base).strip(),
            "model": (body.get("model") or def_model).strip(),
            "workspace": str(ws),
            "messages": [],
            "created_at": now,
            "updated_at": now,
        }
        sessions = app.store.list_sessions()
        sessions.append(session)
        app.store.save_sessions(sessions)
        return session

    def send_message(self, sid, body):
        app = self.app
        message = body.get("message", "")
        if not str(message).strip():
            raise ValueError("empty agent message")
        sessions = app.store.list_sessions()
        idx = next((i for i, s in enumerate(sessions) if s["id"] == sid), None)
        if idx is None:
            raise ValueError(f"unknown agent session: {sid}")
        session = dict(sessions[idx])
        provider = session["provider"]
        key = app.store.resolve_key(provider)
        roots = [Path(session["workspace"]), app.data_dir]
        if jailbreak_kind():
            home = real_home()
            if home not in roots:
                roots.append(home)
        executor = ToolExecutor(roots, resolve_binary("sh", binary_dirs()) is not None)

        def turn_fn(wire, specs):
            return provider_turn(provider, session["base_url"], session["model"], key, wire, specs)

        reply, trace = run_agent_loop(
            turn_fn, executor, session["system_prompt"],
            session.get("messages", []), message)
        sessions[idx]["messages"] = list(session.get("messages", [])) + [
            {"role": "user", "content": message},
            {"role": "assistant", "content": reply},
        ]
        sessions[idx]["updated_at"] = now_iso()
        app.store.save_sessions(sessions)
        return {"session": sessions[idx], "reply": reply, "trace": trace}


def default_corpus_dir():
    env = os.environ.get("AGENCY_AGENTS_CORPUS")
    if env:
        return Path(env)
    here = Path(__file__).resolve().parent
    for cand in (
        here / "corpus",
        here.parent / "corpus",
        here.parents[2] / "src-tauri" / "resources" / "corpus-baseline",
    ):
        if cand.is_dir():
            return cand
    return here / "corpus"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4787)
    ap.add_argument("--corpus", default=None)
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--home", default=None, help="override home dir (tests)")
    args = ap.parse_args(argv)

    corpus_dir = Path(args.corpus) if args.corpus else default_corpus_dir()
    data_dir = Path(args.data_dir) if args.data_dir else real_home(args.home) / ".agency-agents-app"
    Handler.app = App(corpus_dir, data_dir, home_override=args.home)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Agency Agents (Python) v{VERSION} — {len(Handler.app.corpus.agents)} agents")
    print(f"listening on http://{args.host}:{args.port}/  (corpus: {corpus_dir}, data: {data_dir})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
