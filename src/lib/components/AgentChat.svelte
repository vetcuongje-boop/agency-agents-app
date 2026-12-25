<script lang="ts">
  import { onMount } from "svelte";
  import Send from "@lucide/svelte/icons/send";
  import KeyRound from "@lucide/svelte/icons/key-round";
  import Plus from "@lucide/svelte/icons/plus";
  import Trash2 from "@lucide/svelte/icons/trash-2";

  import { corpus } from "$lib/stores/corpus.svelte";
  import {
    agentStore,
    type AgentProvider,
  } from "$lib/stores/agent.svelte";
  import { toast } from "$lib/stores/toast.svelte";
  import { i18n } from "$lib/stores/i18n.svelte";
  import { errorText } from "$lib/types";

  const PROVIDER_DEFAULTS: Record<AgentProvider, { model: string; baseUrl: string }> = {
    openAiCompat: { model: "gpt-4o-mini", baseUrl: "https://api.openai.com/v1" },
    anthropic: { model: "claude-sonnet-4-5", baseUrl: "https://api.anthropic.com" },
    localLlama: { model: "", baseUrl: "" },
  };

  let slug = $state("");
  let provider = $state<AgentProvider>("openAiCompat");
  let model = $state(PROVIDER_DEFAULTS.openAiCompat.model);
  let baseUrl = $state("");
  let apiKeyDraft = $state("");
  let hasKey = $state(false);
  let draft = $state("");
  let selectedSessionId = $state("");

  const device = $derived(agentStore.device);
  const messages = $derived(agentStore.current?.messages ?? []);
  const trace = $derived(agentStore.trace);

  async function refreshHasKey() {
    hasKey = await agentStore.hasKey(provider);
  }

  function onProviderChange() {
    const d = PROVIDER_DEFAULTS[provider];
    model = d.model;
    baseUrl = "";
    apiKeyDraft = "";
    void refreshHasKey();
  }

  async function saveKey() {
    try {
      await agentStore.saveKey(provider, apiKeyDraft);
      apiKeyDraft = "";
      await refreshHasKey();
      toast.success(i18n.t("agent.keySaved"));
    } catch (e) {
      toast.error(i18n.t("agent.errorTitle"), errorText(e));
    }
  }

  async function newSession() {
    if (!slug) return;
    try {
      await agentStore.create({ slug, provider, model, baseUrl });
      selectedSessionId = agentStore.current?.id ?? "";
    } catch (e) {
      toast.error(i18n.t("agent.errorTitle"), errorText(e));
    }
  }

  async function openSession(id: string) {
    if (!id) return;
    try {
      await agentStore.open(id);
    } catch (e) {
      toast.error(i18n.t("agent.errorTitle"), errorText(e));
    }
  }

  async function deleteSession() {
    const id = selectedSessionId || agentStore.current?.id;
    if (!id) return;
    try {
      await agentStore.delete(id);
      selectedSessionId = "";
    } catch (e) {
      toast.error(i18n.t("agent.errorTitle"), errorText(e));
    }
  }

  async function send(e: SubmitEvent) {
    e.preventDefault();
    const message = draft.trim();
    if (!message || agentStore.sending) return;
    try {
      if (!agentStore.current) {
        await newSession();
      }
      draft = "";
      await agentStore.send(message);
    } catch (err) {
      toast.error(i18n.t("agent.errorTitle"), errorText(err));
    }
  }

  onMount(async () => {
    await corpus.ensureLoaded();
    if (!slug && corpus.agents.length > 0) {
      slug = corpus.agents[0].slug;
    }
    await agentStore.loadDevice();
    try {
      await agentStore.loadSessions();
    } catch {
      /* backend may lag behind frontend in dev — the view degrades to empty */
    }
    await refreshHasKey();
  });
</script>

<div class="agent">
  <div class="controls">
    <div class="row">
      <label>
        <span>{i18n.t("agent.persona")}</span>
        <select bind:value={slug} disabled={agentStore.sending}>
          {#each corpus.agents as a (a.slug)}
            <option value={a.slug}>{a.name}</option>
          {/each}
        </select>
      </label>
      <label>
        <span>{i18n.t("agent.provider")}</span>
        <select bind:value={provider} onchange={onProviderChange} disabled={agentStore.sending}>
          <option value="openAiCompat">OpenAI-compatible</option>
          <option value="anthropic">Anthropic</option>
          <option value="localLlama">{i18n.t("agent.localLlama")}</option>
        </select>
      </label>
    </div>
    <div class="row">
      <label>
        <span>{i18n.t("agent.model")}</span>
        <input bind:value={model} placeholder={PROVIDER_DEFAULTS[provider].model} disabled={agentStore.sending} />
      </label>
      <label>
        <span>{i18n.t("agent.baseUrl")}</span>
        <input bind:value={baseUrl} placeholder={PROVIDER_DEFAULTS[provider].baseUrl} disabled={agentStore.sending} />
      </label>
    </div>
    <div class="row">
      <label class="grow">
        <span>{i18n.t("agent.apiKey")}</span>
        <span class="key-row">
          <KeyRound size={14} />
          <input
            type="password"
            bind:value={apiKeyDraft}
            autocomplete="off"
            placeholder={hasKey ? i18n.t("agent.keyStored") : ""}
            disabled={agentStore.sending}
          />
          <button type="button" onclick={saveKey} disabled={agentStore.sending || !apiKeyDraft}>
            {i18n.t("agent.saveKey")}
          </button>
        </span>
      </label>
    </div>
    <div class="row meta">
      <span>
        {#if device?.isJailbroken}
          {i18n.t("agent.jailbroken", { kind: device.jailbreakKind ?? "jailbreak" })}
        {:else}
          {i18n.t("agent.notJailbroken")}
        {/if}
      </span>
      <span>
        {device?.shellAvailable ? i18n.t("agent.shellOn") : i18n.t("agent.shellOff")}
      </span>
      <span class="spacer"></span>
      <select
        class="session-select"
        bind:value={selectedSessionId}
        onchange={() => openSession(selectedSessionId)}
        aria-label={i18n.t("agent.sessions")}
      >
        <option value="">{i18n.t("agent.sessions")}</option>
        {#each agentStore.sessions as s (s.id)}
          <option value={s.id}>{s.agentName} · {s.model}</option>
        {/each}
      </select>
      <button type="button" class="icon-btn" onclick={newSession} disabled={!slug || agentStore.sending} title={i18n.t("agent.newSession")}>
        <Plus size={16} />
      </button>
      <button type="button" class="icon-btn" onclick={deleteSession} disabled={agentStore.sending} title={i18n.t("agent.deleteSession")}>
        <Trash2 size={16} />
      </button>
    </div>
  </div>

  <div class="messages">
    {#if messages.length === 0}
      <p class="empty">{i18n.t("agent.empty")}</p>
    {:else}
      {#each messages as m, i (i)}
        <div class="bubble {m.role}">
          <p>{m.content}</p>
        </div>
      {/each}
    {/if}

    {#if trace.length > 0}
      <div class="trace">
        <h3>{i18n.t("agent.trace")}</h3>
        {#each trace as step, i (i)}
          <details class="step" class:failed={!step.ok}>
            <summary>
              <span class="tool-name">{step.tool}</span>
              <span class="ok">{step.ok ? "✓" : "✗"}</span>
            </summary>
            <pre>{JSON.stringify(step.arguments, null, 2)}</pre>
            <pre>{step.result}</pre>
          </details>
        {/each}
      </div>
    {/if}

    {#if agentStore.sending}
      <p class="empty">{i18n.t("agent.sending")}</p>
    {/if}
  </div>

  <form class="composer" onsubmit={send}>
    <textarea
      bind:value={draft}
      rows="2"
      placeholder={i18n.t("agent.placeholder")}
      disabled={agentStore.sending}
    ></textarea>
    <button type="submit" disabled={agentStore.sending || !draft.trim()} aria-label={i18n.t("agent.send")}>
      <Send size={16} />
      <span>{i18n.t("agent.send")}</span>
    </button>
  </form>
</div>

<style>
  .agent {
    display: flex;
    flex-direction: column;
    min-height: 0;
    flex: 1;
    height: 100%;
  }
  .controls {
    flex: none;
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding: var(--space-3) var(--space-4);
    border-bottom: 1px solid var(--color-border);
    background: var(--color-surface-raised);
  }
  .row {
    display: flex;
    gap: var(--space-3);
    align-items: flex-end;
    flex-wrap: wrap;
  }
  .row label {
    display: flex;
    flex-direction: column;
    gap: 4px;
    flex: 1;
    min-width: 160px;
    font-size: var(--text-body-sm);
    color: var(--color-text-secondary);
  }
  .row label.grow {
    flex: 2;
  }
  .row select,
  .row input,
  .composer textarea {
    background: var(--color-surface);
    border: 1px solid var(--color-border);
    border-radius: var(--radius-md);
    color: var(--color-text-primary);
    padding: 6px 8px;
    font-size: var(--text-body);
    min-width: 0;
  }
  .row select:focus,
  .row input:focus,
  .composer textarea:focus {
    outline: none;
    border-color: var(--color-border-focus);
    box-shadow: var(--shadow-focus-ring);
  }
  .key-row {
    display: flex;
    gap: var(--space-2);
    align-items: center;
  }
  .key-row input {
    flex: 1;
  }
  .key-row button,
  .composer button {
    flex: none;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    background: var(--color-brand);
    color: #fff;
    border: none;
    border-radius: var(--radius-md);
    padding: 6px 12px;
    font-size: var(--text-body-sm);
    font-weight: var(--fw-medium);
    cursor: pointer;
  }
  .key-row button:disabled,
  .composer button:disabled {
    opacity: 0.45;
    cursor: default;
  }
  .meta {
    align-items: center;
    font-size: var(--text-body-sm);
    color: var(--color-text-muted);
  }
  .spacer {
    flex: 1;
  }
  .session-select {
    max-width: 220px;
  }
  .icon-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 30px;
    height: 30px;
    border-radius: var(--radius-md);
    border: 1px solid var(--color-border);
    background: var(--color-surface);
    color: var(--color-text-primary);
    cursor: pointer;
  }
  .icon-btn:disabled {
    opacity: 0.45;
    cursor: default;
  }
  .messages {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: var(--space-4);
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  .empty {
    color: var(--color-text-muted);
    font-size: var(--text-body-sm);
    margin: 0;
  }
  .bubble {
    max-width: min(720px, 92%);
    border-radius: var(--radius-md);
    padding: var(--space-2) var(--space-3);
    background: var(--color-surface-sunken);
  }
  .bubble.user {
    align-self: flex-end;
    background: var(--color-surface-raised);
    border: 1px solid var(--color-border);
  }
  .bubble p {
    margin: 0;
    white-space: pre-wrap;
    word-break: break-word;
    font-size: var(--text-body);
    color: var(--color-text-primary);
  }
  .trace {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }
  .trace h3 {
    margin: 0;
    font-size: var(--text-body-sm);
    color: var(--color-text-secondary);
  }
  .step {
    border: 1px solid var(--color-border);
    border-radius: var(--radius-md);
    background: var(--color-surface-raised);
    padding: var(--space-2) var(--space-3);
  }
  .step summary {
    cursor: pointer;
    display: flex;
    gap: var(--space-2);
    align-items: center;
    font-size: var(--text-body-sm);
    color: var(--color-text-primary);
  }
  .step .tool-name {
    font-weight: var(--fw-semibold);
  }
  .step .ok {
    color: var(--color-success);
  }
  .step.failed .ok {
    color: var(--color-danger);
  }
  .step pre {
    margin: var(--space-2) 0 0;
    font-size: 12px;
    white-space: pre-wrap;
    word-break: break-word;
    color: var(--color-text-secondary);
  }
  .composer {
    flex: none;
    display: flex;
    gap: var(--space-3);
    align-items: flex-end;
    padding: var(--space-3) var(--space-4);
    border-top: 1px solid var(--color-border);
    background: var(--color-surface-raised);
  }
  .composer textarea {
    flex: 1;
    resize: vertical;
    font-family: inherit;
  }
  @media (max-width: 640px) {
    .row label {
      min-width: 100%;
    }
    .bubble {
      max-width: 100%;
    }
  }
</style>
