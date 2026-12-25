/**
 * Agent store — front-end for the on-device agent engine
 * (`src-tauri/src/agent/mod.rs`).
 *
 * A session binds a catalog persona to a provider (OpenAI-compatible,
 * Anthropic, or local-llama) and a workspace. Sending a message runs
 * the tool-calling loop *in the Rust backend on this device*; the
 * store only mirrors the resulting transcript + tool trace.
 *
 * API keys never live here: `saveKey` forwards the typed key to the
 * backend keychain and `hasKey` returns a bool. The key itself is
 * never read back into the frontend.
 */

import { invoke } from "@tauri-apps/api/core";

export type AgentProvider = "openAiCompat" | "anthropic" | "localLlama";

export interface AgentDeviceInfo {
  targetOs: string;
  isJailbroken: boolean;
  jailbreakKind: string | null;
  shellAvailable: boolean;
  binaryDirs: string[];
  realHome: string | null;
}

export interface AgentChatMessage {
  role: string; // "user" | "assistant"
  content: string;
}

export interface AgentSession {
  id: string;
  slug: string;
  agentName: string;
  systemPrompt: string;
  provider: AgentProvider;
  baseUrl: string;
  model: string;
  workspace: string;
  messages: AgentChatMessage[];
  createdAt: string;
  updatedAt: string;
}

export interface AgentSessionSummary {
  id: string;
  slug: string;
  agentName: string;
  provider: AgentProvider;
  model: string;
  messageCount: number;
  updatedAt: string;
}

export interface AgentTraceStep {
  tool: string;
  arguments: unknown;
  result: string;
  ok: boolean;
}

export interface AgentSendResult {
  session: AgentSession;
  reply: string;
  trace: AgentTraceStep[];
}

export interface CreateSessionArgs {
  slug: string;
  provider: AgentProvider;
  model: string;
  baseUrl: string;
}

class AgentStore {
  device: AgentDeviceInfo | null = $state(null);
  sessions: AgentSessionSummary[] = $state([]);
  current: AgentSession | null = $state(null);
  /** Tool trace of the most recent send, for display under the reply. */
  trace: AgentTraceStep[] = $state([]);
  sending: boolean = $state(false);

  async loadDevice(): Promise<void> {
    try {
      this.device = await invoke<AgentDeviceInfo>("agent_device_info");
    } catch {
      this.device = null;
    }
  }

  async loadSessions(): Promise<void> {
    this.sessions = await invoke<AgentSessionSummary[]>("agent_sessions_list");
  }

  async create(args: CreateSessionArgs): Promise<AgentSession> {
    this.current = await invoke<AgentSession>("agent_session_create", {
      slug: args.slug,
      provider: args.provider,
      model: args.model.trim() ? args.model : null,
      baseUrl: args.baseUrl.trim() ? args.baseUrl : null,
      workspace: null,
    });
    this.trace = [];
    await this.loadSessions();
    return this.current;
  }

  async open(id: string): Promise<void> {
    this.current = await invoke<AgentSession>("agent_session_get", { id });
    this.trace = [];
  }

  async delete(id: string): Promise<void> {
    await invoke<boolean>("agent_session_delete", { id });
    if (this.current?.id === id) {
      this.current = null;
      this.trace = [];
    }
    await this.loadSessions();
  }

  async send(message: string): Promise<void> {
    if (!this.current || this.sending) return;
    this.sending = true;
    try {
      const result = await invoke<AgentSendResult>("agent_send", {
        sessionId: this.current.id,
        message,
      });
      this.current = result.session;
      this.trace = result.trace;
      await this.loadSessions();
    } finally {
      this.sending = false;
    }
  }

  async saveKey(provider: AgentProvider, apiKey: string): Promise<void> {
    await invoke<void>("agent_set_api_key", { provider, apiKey });
  }

  async hasKey(provider: AgentProvider): Promise<boolean> {
    try {
      return await invoke<boolean>("agent_has_api_key", { provider });
    } catch {
      return false;
    }
  }
}

export const agentStore = new AgentStore();
