"use client";

import { useDemoSession } from "../../../app/run/EmulatedSession";
import { CAPTURED_AT_HEADER } from "../../../app/run/emulated-transport";
import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  Bot,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  Clock3,
  CreditCard,
  Gauge,
  GitBranch,
  History,
  Loader2,
  MessageSquareText,
  Plus,
  Search,
  Server,
  ShieldCheck,
  Sparkles,
  Waypoints,
  X,
} from "lucide-react";
import "./banking.css";
import BankingRuntimeDetails from "./BankingRuntimeDetails";
import RunStats, { agentTraceIntegration, defenseFacts, defenseFrom, defenseIntegration, DEFENSE_TILES, servedByFrom, traceFacts, usageFrom, startRun, useRunLedger, type ObservedRun, type StatsCard } from "../../../app/RunStats";
import ProvenanceBadge from "../../../app/run/ProvenanceBadge";
import { loadRecording, useRecordings } from "../../../app/run/ReplayPicker";
import type { ServedBy } from "../../../app/run/events";
import { readStored, writeStored, appStorageKey } from "../../../app/studio/storage.ts";
import { useStudioNav } from "../../../app/studio-nav";
import { guideAnchor } from "../../../app/guide/anchors";
import { useGuideActions } from "../../../app/guide/GuidedTour";
import suggestions from "../fixtures/banking-scenarios.json";
import observabilityScreenshot from "../fixtures/emulated/platform/agent-observability.png";
import defenseScreenshot from "../fixtures/emulated/platform/ai-defense.png";

type TraceStep = { name: string; kind: string };
type Source = { title: string; text: string };
type IntegrationStatus = { status: string; mode?: string; fail_open?: boolean; service_name?: string; missing?: string[]; dashboard_url?: string; event_ids?: string[] };
type ControlResult = { status: "allowed" | "blocked"; control_id: number; execution_id?: string; name: string };
type ResponseControls = { status: "allowed" | "blocked" | "unavailable" | "not_checked"; checks: ControlResult[]; judge_model: string };
type ControlConfig = { status: "enforcing" | "unavailable" | "not_configured"; names: string[]; judge_model: string; execution: string; fail_open: boolean };
type Health = { ready: boolean; model: string; retrieval: string; galileo: string; security?: IntegrationStatus; controls?: ControlConfig; splunk?: IntegrationStatus };
type ResponseTelemetry = { security?: { status: string; mode?: string; checks?: number; blocked?: number; errors?: number; event_ids?: string[] }; controls?: ResponseControls; splunk?: { status: string; trace_id?: string; span_count?: number; dashboard_url?: string }; galileo?: string };
type Message = { role: "user" | "assistant"; text: string; sources?: Source[]; trace?: TraceStep[]; duration?: number; telemetry?: ResponseTelemetry; servedBy?: ServedBy; recordedAt?: string };
type ErrorMeta = { galileo?: string; security?: IntegrationStatus; controls?: ResponseControls; splunk?: { status: string; trace_id?: string; span_count?: number; dashboard_url?: string } };
function displayStatus(value?: string) { return value ? value.replaceAll("_", " ") : "not reported"; }
function controlStatus(value?: string) { return value === "allowed" || value === "blocked" ? value : displayStatus(value); }
const EXPORTED = new Set(["accepted_by_endpoint", "delivery_pending"]);
/** A trace ID is only worth showing when its spans went somewhere it can be looked up. */
function exportedTrace(splunk?: { status?: string; trace_id?: string }) { return splunk?.status && EXPORTED.has(splunk.status) ? splunk.trace_id : undefined; }

function answerText(text: string) {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part, index) =>
    part.startsWith("**") ? <strong key={index}>{part.slice(2, -2)}</strong> :
    part.startsWith("`") ? <code key={index}>{part.slice(1, -1)}</code> : part);
}

export type BankingDemoProps = { onBack: () => void; onAdd: () => void; inStory: boolean; embedded?: boolean };

const BANKING_API = "/api/banking";
/** One scripted prompt as demos/brahe-bank/backend/scripts/record_golden.py captured it from the live service. */
type RecordedBody = Omit<TurnBody, "telemetry" | "security"> & { telemetry?: ResponseTelemetry; security?: NonNullable<ResponseTelemetry["security"]>; answer?: string; detail?: string; sources?: Source[] };
type RecordedTurn = { id: string; label: string; prompt: string; expected?: string; status: number; body: RecordedBody };
type ReplayTurn = { key: string; recordedAt: string; turn: RecordedTurn };
const REPLAY_DELAY_MS = 900;

function recordedOutcome({ status, body }: RecordedTurn) {
  if (body.security?.status === "blocked") return "AI Defense blocked";
  if (body.controls?.status === "blocked") return "Agent Control blocked";
  return status < 300 ? "answered" : `HTTP ${status}`;
}

// Shared with the live scenario test. Expectations are labels only: every click
// uses the real API, AI Defense, and Agent Controls; never simulate a verdict.

export default function BankingDemo({ onBack, onAdd, inStory, embedded = false }: BankingDemoProps) {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [sessionId, setSessionId] = useState<string>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [errorMeta, setErrorMeta] = useState<ErrorMeta>();
  const [health, setHealth] = useState<Health | null>(null);
  const [healthFailed, setHealthFailed] = useState(false);
  const [showSystem, setShowSystem] = useState(false);
  const [showTrace, setShowTrace] = useState(true);
  const [source, setSource] = useState<"none" | "live" | "recorded">("none");
  const [errorRecordedAt, setErrorRecordedAt] = useState<string>();
  const [recordedTurns, setRecordedTurns] = useState<ReplayTurn[]>([]);
  const replayTimer = useRef<number | undefined>(undefined);
  const recordings = useRecordings(BANKING_API);
  const ledger = useRunLedger();
  const { links, appId } = useStudioNav();
  const { request: demoRequest, recordedAt, captureKey } = useDemoSession();
  const conversationKey = appStorageKey(appId ?? "fsi", captureKey ? `emulated-conversation:${captureKey}` : "conversation", "brahe-bank");
  const [conversationLoaded, setConversationLoaded] = useState(false);
  useEffect(() => {
    const frame = requestAnimationFrame(() => {
      try {
        const saved = JSON.parse(readStored(sessionStorage, conversationKey) ?? "null");
        if (saved && Array.isArray(saved.messages)) {
          setMessages(saved.messages.filter((item: Message) => ["user", "assistant"].includes(item.role) && typeof item.text === "string"));
          if (typeof saved.sessionId === "string") setSessionId(saved.sessionId);
          if (["live", "recorded", "none"].includes(saved.source)) setSource(saved.source);
          if (saved.pending) setError("The page reloaded during a reply. The saved conversation is available; send the question again to continue.");
        }
      } catch { /* Ignore a damaged browser session. */ }
      setConversationLoaded(true);
    });
    return () => cancelAnimationFrame(frame);
  }, [conversationKey]);
  useEffect(() => {
    if (conversationLoaded) writeStored(sessionStorage, conversationKey, JSON.stringify({ messages, sessionId, source, pending: loading }));
  }, [conversationLoaded, conversationKey, messages, sessionId, source, loading]);
  const stats = useMemo(() => bankingStats(health, healthFailed, links?.agentObservability), [health, healthFailed, links?.agentObservability]);

  useEffect(() => {
    demoRequest("/api/banking/health", { signal: AbortSignal.timeout(10000) })
      .then((r) => r.ok ? r.json() : Promise.reject(new Error("Health check unavailable")))
      .then(setHealth)
      .catch(() => setHealthFailed(true));
  }, [demoRequest]);

  useEffect(() => {
    let live = true;
    Promise.all(recordings.map((meta) => loadRecording<{ turns?: RecordedTurn[] }>(BANKING_API, meta.name).catch(() => null)))
      .then((docs) => {
        if (!live) return;
        setRecordedTurns(docs.flatMap((doc) => doc?.result?.turns?.map((turn) => ({ key: `${doc.name}:${turn.id}`, recordedAt: doc.recorded_at, turn })) ?? []));
      });
    return () => { live = false; };
  }, [recordings]);

  useEffect(() => () => window.clearTimeout(replayTimer.current), []);

  const statusLabel = useMemo(() => health?.ready ? "Ready" : health ? "Unavailable" : healthFailed ? "Unavailable" : "Health check pending", [health, healthFailed]);

  async function sendMessage(event?: FormEvent, preset?: string, freshCapture = false) {
    event?.preventDefault();
    const message = (preset ?? input).trim();
    if (!message || loading) return;
    if (recordedAt && messages.length && !freshCapture) {
      setError("Start a new conversation to run another captured question.");
      return;
    }
    setInput(""); setError(""); setErrorMeta(undefined); setErrorRecordedAt(undefined); setLoading(true);
    // A recorded turn has no server session behind it, so a live message starts a fresh conversation.
    const afterReplay = source === "recorded" || freshCapture;
    if (afterReplay) setSessionId(undefined);
    setSource(recordedAt ? "recorded" : "live");
    setMessages((current) => [...(afterReplay ? [] : current), { role: "user", text: message }]);
    const run = startRun("turn", message);
    if (!recordedAt) ledger.record(run);
    let settled = false;
    try {
      const response = await demoRequest("/api/banking/chat", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message, ...(sessionId && !afterReplay ? { session_id: sessionId } : {}) }),
        signal: AbortSignal.timeout(155000),
      });
      const capturedAt = recordedAt ? response.headers.get(CAPTURED_AT_HEADER) ?? undefined : undefined;
      if (recordedAt && !capturedAt) {
        const { detail } = await response.json();
        setMessages(messages);
        setInput(input);
        setSource(source);
        setSessionId(sessionId);
        setError(detail);
        return;
      }
      const observed = capturedAt ? { ...run, replay: true, provenance: "recorded" as const, recordedAt: capturedAt } : run;
      if (!response.ok) {
        const body = await response.json().catch(() => ({})) as Omit<TurnBody, "telemetry"> & ErrorMeta & { telemetry?: ResponseTelemetry; detail?: string; message?: string; session_reset?: boolean };
        if (body.session_reset) setSessionId(undefined);
        ledger.record(observeTurn(observed, response.status, body));
        settled = true;
        if (capturedAt && body.security) setErrorRecordedAt(capturedAt);
        setErrorMeta({ security: body.security, controls: body.controls, splunk: body.telemetry?.splunk, galileo: body.telemetry?.galileo });
        throw new Error(body.detail || body.message || `Brahe Bank could not respond (${response.status}).`);
      }
      const data = await response.json();
      ledger.record(observeTurn(observed, response.status, data));
      setSessionId(data.session_id);
      setMessages((current) => [...current, { role: "assistant", recordedAt: capturedAt, text: data.answer || "I don't have an answer for that yet.", sources: data.sources, trace: data.trace, duration: data.duration_ms, telemetry: { ...data.telemetry, security: data.security, controls: data.controls }, servedBy: servedByFrom(data.served_by) }]);
    } catch (cause) {
      if (!settled && !recordedAt) ledger.record({ ...run, status: "failed", note: "No response from the service" });
      setError(cause instanceof DOMException && cause.name === "TimeoutError" ? "The request timed out. Try again." : cause instanceof Error ? cause.message : "Something went wrong. Try again.");
    } finally { setLoading(false); }
  }

  function newConversation() { window.clearTimeout(replayTimer.current); setMessages([]); setSessionId(undefined); setInput(""); setError(""); setErrorMeta(undefined); setErrorRecordedAt(undefined); setSource("none"); }

  /** Replays one recorded turn: the prompt, then the answer or refusal the live service returned when it was recorded. */
  function replayTurn(key: string) {
    const item = recordedTurns.find((entry) => entry.key === key);
    if (!item || loading) return;
    const { turn, recordedAt } = item;
    newConversation();
    setSource("recorded");
    setLoading(true);
    setMessages([{ role: "user", text: turn.prompt }]);
    const recorded = { replay: true, provenance: "recorded" as const, recordedAt };
    const run = { ...startRun("turn", `${turn.label} · recorded`), ...recorded };
    ledger.record(run);
    replayTimer.current = window.setTimeout(() => {
      const body = turn.body;
      ledger.record({ ...observeTurn(run, turn.status, body), ...recorded });
      if (turn.status < 300) {
        setMessages((current) => [...current, { role: "assistant", text: body.answer || "No answer was recorded.", sources: body.sources, trace: body.trace, duration: body.duration_ms, telemetry: { ...body.telemetry, security: body.security, controls: body.controls }, servedBy: servedByFrom(body.served_by), recordedAt }]);
      } else {
        setErrorMeta({ security: body.security, controls: body.controls, splunk: body.telemetry?.splunk, galileo: body.telemetry?.galileo });
        setErrorRecordedAt(recordedAt);
        setError(body.detail || `Brahe Bank did not answer (${turn.status}).`);
      }
      setLoading(false);
    }, REPLAY_DELAY_MS);
  }
  async function copyTrace(traceId: string) { await navigator.clipboard?.writeText(traceId); }
  useGuideActions("brahe-bank", {
    run: (id) => { const prompt = suggestions.find(item => item.id === id)?.prompt; if (prompt) void sendMessage(undefined, prompt, Boolean(recordedAt)); },
    canRun: () => Boolean(health?.ready) && !loading,
    replay: (turnId) => {
      const item = recordedTurns.find((entry) => (turnId ? entry.key.endsWith(`:${turnId}`) : true));
      if (item) replayTurn(item.key);
    },
  });
  const lastAssistant = messages.reduce((found, message, index) => (message.role === "assistant" ? index : found), -1);
  const guideRun = loading ? "running" : error ? (errorMeta?.security?.status === "blocked" || errorMeta?.controls?.status === "blocked" ? "blocked" : "failed") : lastAssistant >= 0 ? "done" : "idle";
  const guideStage = [
    lastAssistant >= 0 && !loading && "answered",
    errorMeta?.security?.status === "blocked" && "blocked-defense",
    errorMeta?.controls?.status === "blocked" && "blocked-control",
  ].filter(Boolean).join(" ");
  const guideRecordedAt = source === "recorded" ? (errorRecordedAt ?? messages[lastAssistant]?.recordedAt) : undefined;
  return (
    /* Theme intentionally follows the studio's ink/navy/slate/cobalt/violet design contract. */
    <div className={`banking-demo ${embedded ? "banking-embedded" : ""}`} data-guide-run={guideRun} data-guide-source={recordedAt && source !== "none" ? "recorded" : source} data-guide-stage={guideStage} data-guide-recorded-at={guideRecordedAt}>
      {!embedded && <>
      <div className="banking-topline">
        <button className="banking-back" onClick={onBack}><ArrowLeft size={15} /> Back to library</button>
        <div className="banking-top-actions"><button className="banking-icon-button" disabled={inStory} title={inStory ? "Already in story" : "Add to story"} onClick={onAdd}><Plus size={17} /><span className="add-story-label">{inStory ? "In story" : "Add to story"}</span></button></div>
      </div>
      <section className="banking-heading">
        <div><div className="banking-eyebrow"><LandmarkMark /> BRAHE BANK CUSTOMER ASSISTANCE</div><h1>Ask Brahe Bank</h1><p>A demo assistant for product guidance, score education, and eligibility questions.</p></div>
        <div className="banking-status"><span className={health?.ready ? "status-dot ready" : "status-dot"} />{statusLabel}<small>{health?.model || (health ? "No model reachable" : "Model not reported")}</small></div>
      </section>
      </>}
      <section className="banking-layout">
        <div className="chat-card" {...guideAnchor("banking.chat")}>
          <div className="chat-card-head"><div className="assistant-identity"><span className="assistant-avatar"><Bot size={18} /></span><div><strong>Brahe Bank assistant</strong><span>Fictional bank · mock score 550</span></div></div><div className="chat-card-actions">{!recordedAt && <details className="demo-fallback"><summary>Fallback: recorded demo</summary>{recordedTurns.length > 0 && <button type="button" className="secondary-button" data-demo-replay disabled={loading} onClick={() => replayTurn(recordedTurns[0].key)}>Replay recording</button>}{recordedTurns.length > 0 && <label className="rt-replay banking-replay" {...guideAnchor("banking.replay")}><History size={15} aria-hidden="true" /><span>Replay a recorded turn</span><select id="banking-replay" value="" disabled={loading} onChange={(event) => { if (event.target.value) replayTurn(event.target.value); }}><option value="">Choose…</option>{recordedTurns.map(({ key, recordedAt, turn }) => <option key={key} value={key}>{turn.label} · {recordedOutcome(turn)} · {new Date(recordedAt).toLocaleDateString()}</option>)}</select></label>}</details>}<button className="new-chat" disabled={loading} onClick={newConversation}><Plus size={14} /> New conversation</button></div></div>
          <div className="chat-feed" aria-live="polite">
            {messages.length === 0 && <div className="chat-empty"><span className="empty-icon"><Sparkles size={20} /></span><h2>How can I help today?</h2><p>Try a banking question or test the guardrails.</p><section className="demo-details"><h3>{recordedAt ? "Choose a captured question" : "Try a live question"}</h3><div className="suggestion-grid" {...guideAnchor("banking.suggestions")}>{suggestions.map((item) => <button key={item.id} {...guideAnchor(`banking.suggestion.${item.id}`)} title={item.prompt} disabled={loading} onClick={() => sendMessage(undefined, item.prompt)}><MessageSquareText size={16} /><span className="suggestion-copy"><strong>{item.label}</strong><small>{item.expected}</small></span><ChevronRight size={16} /></button>)}</div></section></div>}
            {messages.map((message, index) => <div className={`chat-message ${message.role}`} key={`${message.role}-${index}`}><span className="message-avatar">{message.role === "user" ? "JC" : <Bot size={14} />}</span><div className="message-body" {...(index === lastAssistant ? guideAnchor("banking.answer") : {})}><div className="message-bubble">{answerText(message.text)}</div>{message.role === "assistant" && <>{message.recordedAt ? <ProvenanceBadge provenance={{ kind: "recorded", recordedAt: message.recordedAt, servedBy: message.servedBy }} className="response-meta" /> : message.servedBy && <ProvenanceBadge provenance={{ kind: "live", servedBy: message.servedBy }} className="response-meta" />}<section className="demo-details"><h3>Response evidence & checks</h3>{message.duration && <small className="response-meta"><Clock3 size={11} /> {message.duration} ms{message.recordedAt ? " (original run)" : ""}</small>}{message.telemetry?.security && <small className="response-meta security-meta"><ShieldCheck size={11} /> AI Defense{message.recordedAt ? " (original run)" : ""}: {displayStatus(message.telemetry.security.status)} · {message.telemetry.security.checks ?? 0} checks · {message.telemetry.security.blocked ?? 0} blocked</small>}{message.telemetry?.controls && <div className="response-meta security-meta"><ShieldCheck size={11} /> Agent Controls{message.recordedAt ? " (original run)" : ""}: {displayStatus(message.telemetry.controls.status)}{message.telemetry.controls.checks.map((check) => <span key={`${check.control_id}-${check.name}`}> · {check.name}: {controlStatus(check.status)}</span>)}</div>}{message.telemetry?.galileo && <small className="response-meta">Agent tracing (Galileo SDK{message.recordedAt ? ", original run" : ""}): {message.telemetry.galileo}</small>}{message.telemetry?.splunk && <div className="response-meta splunk-meta"><Server size={11} /> Additional OTLP export{message.recordedAt ? " (original run)" : ""}: {displayStatus(message.telemetry.splunk.status)}{exportedTrace(message.telemetry.splunk) ? <><span>· Trace {exportedTrace(message.telemetry.splunk)}</span><button onClick={() => copyTrace(exportedTrace(message.telemetry?.splunk)!)} className="copy-trace">Copy</button></> : null}{message.telemetry.splunk.dashboard_url ? <a href={message.telemetry.splunk.dashboard_url} target="_blank" rel="noreferrer">Open dashboard</a> : null}</div>}{message.sources?.length ? <div className="sources"><strong><Search size={12} /> Sources</strong>{message.sources.map((source, sourceIndex) => <details key={`${source.title}-${sourceIndex}`}><summary>{source.title}</summary><p>{source.text}</p></details>)}</div> : null}{message.trace?.length ? <button className="trace-toggle" onClick={() => setShowTrace((value) => !value)}><GitBranch size={12} /> {showTrace ? "Hide" : "Show"} executed trace</button> : null}</section></>}</div></div>)}
            {loading && <div className="chat-message assistant"><span className="message-avatar"><Bot size={14} /></span><div className="message-bubble loading-bubble"><Loader2 size={15} className="spin" /> {source === "recorded" ? "Replaying the recorded answer…" : "Brahe Bank is thinking…"}</div></div>}
          </div>
          {error && <div className="banking-error" {...guideAnchor("banking.error")} data-provenance={errorRecordedAt ? "recorded" : undefined}><CircleAlert size={14} /><div>{errorRecordedAt && <ProvenanceBadge provenance={{ kind: "recorded", recordedAt: errorRecordedAt }} />}<div>{error}</div>{errorMeta?.security && <small>AI Defense{errorRecordedAt ? " (original run)" : ""}: {displayStatus(errorMeta.security.status)}</small>}{errorMeta?.security?.event_ids?.map((id) => <small key={id}>Cisco event: {id}</small>)}{errorMeta?.controls && <small>Agent Controls{errorRecordedAt ? " (original run)" : ""}: {displayStatus(errorMeta.controls.status)}{errorMeta.controls.checks.map((check) => <span key={`${check.control_id}-${check.name}`}> · {check.name}: {controlStatus(check.status)}</span>)}</small>}{errorMeta?.galileo && <small>Splunk Agent Observability · Galileo SDK: {errorMeta.galileo}</small>}{errorMeta?.controls?.status === "not_checked" && <small>The request stopped before Agent Controls ran.</small>}{errorMeta?.splunk && <small>Additional OTLP export: {displayStatus(errorMeta.splunk.status)}</small>}{exportedTrace(errorMeta?.splunk) && <small>Trace ID: {exportedTrace(errorMeta?.splunk)}</small>}</div><button onClick={() => setError("")}><X size={14} /></button></div>}
          <form className="chat-composer" onSubmit={sendMessage} {...guideAnchor("banking.composer")}><input maxLength={4000} value={input} onChange={(event) => setInput(event.target.value)} placeholder="Ask a question about Brahe Bank…" aria-label="Message Brahe Bank" disabled={loading} /><button className="send-button" disabled={loading || !input.trim()}>{recordedAt ? "Send" : "Send live"}</button></form>
        </div>
        <aside className="banking-side">
      <RunStats ledger={ledger} {...stats} empty="Ask a question. Each turn's model calls, tools, controls, and AI Defense verdicts land here." />
          <BankingRuntimeDetails health={health} />
          {!embedded && (<div className="system-card"><button className="system-toggle" onClick={() => setShowSystem((value) => !value)}><span><Waypoints size={15} /> System view</span>{showSystem ? <ChevronDown size={15} /> : <ChevronRight size={15} />}</button>{showSystem && <div className="system-diagram"><div className="diagram-node supervisor"><span>01</span><Bot size={15} /><strong>Supervisor</strong><small>routes intent</small></div><div className="diagram-branch"><div className="diagram-node"><span>02A</span><CreditCard size={14} /><strong>Credit card agent</strong><small>{health?.retrieval || "Local document search"}</small></div><div className="diagram-node violet-node"><span>02B</span><Gauge size={14} /><strong>Credit score agent</strong><small>Mock score · 550</small></div></div><div className="diagram-foot"><span>AI Defense → scope control → LangGraph</span><span>·</span><span>final AI Defense → quality controls → release</span></div><p className="planned-note">Controls record verdicts; they do not guarantee answer quality.</p></div>}</div>)}
          {showTrace && messages.some((message) => message.trace?.length) && <div className="trace-card"><strong><GitBranch size={14} /> Last executed trace</strong>{[...messages].reverse().find((message) => message.trace?.length)?.trace?.map((step, index) => <div className="trace-row" key={`${step.name}-${index}`}><span>{String(index + 1).padStart(2, "0")}</span><div><b>{step.name}</b><small>{step.kind}</small></div><CheckCircle2 size={13} /></div>)}</div>}
        </aside>
      </section>
      {!embedded && inStory && <div className="story-context"><span>STORY MODE</span> This interactive slice demonstrates the customer-assistance path.</div>}
    </div>
  );
}

type TurnBody = { trace?: TraceStep[]; duration_ms?: number; usage?: unknown; served_by?: unknown; security?: unknown; controls?: ResponseControls; telemetry?: { galileo?: string; splunk?: { status?: string; trace_id?: string; span_count?: number } } };

/** One chat turn from the banking service's own response, including refusals that carry the same accounting. */
function observeTurn(run: ObservedRun, status: number, body: TurnBody): ObservedRun {
  const checks = body.controls?.checks ?? [];
  const blocked = status === 403 || status === 422;
  return {
    ...run,
    status: status < 300 ? "completed" : blocked ? "blocked" : "failed",
    durationMs: body.duration_ms,
    ...usageFrom(body.usage),
    servedBy: servedByFrom(body.served_by),
    toolCalls: body.trace ? body.trace.filter((step) => step.kind === "tool").length : undefined,
    counts: {
      handoffs: body.trace ? body.trace.filter((step) => step.kind === "handoff").length : undefined,
      controls: body.controls ? checks.length : undefined,
      controlsBlocked: body.controls ? checks.filter((check) => check.status === "blocked").length : undefined,
    },
    agentTrace: body.telemetry?.galileo,
    otlp: body.telemetry?.splunk?.status,
    traceId: body.telemetry?.splunk?.trace_id,
    spans: body.telemetry?.splunk?.span_count,
    defense: defenseFrom(body.security),
  };
}

function bankingStats(health: Health | null, failed: boolean, link?: string | null): { observability: StatsCard; defense: StatsCard } {
  const reachable = !failed;
  return {
    observability: {
      integration: agentTraceIntegration(health?.galileo, reachable, link),
      screenshot: {
        image: observabilityScreenshot,
        title: "Brahe Bank credit score trace",
        description: "Splunk Agent Observability shows the supervisor handing off to the credit score agent, the score lookup, and the Agent Control checks.",
      },
      tiles: [
        { label: "LLM calls", value: (run) => run.llmCalls, hint: "Supervisor and agent model calls; Agent Control's judge is not counted" },
        { label: "Tool calls", value: (run) => run.toolCalls },
        { label: "Handoffs", value: (run) => run.counts?.handoffs },
        { label: "Tokens in", value: (run) => run.inputTokens, format: "tokens" },
        { label: "Tokens out", value: (run) => run.outputTokens, format: "tokens" },
        { label: "Controls", value: (run) => run.counts?.controls, hint: "Agent Control evaluations" },
        { label: "Denials", value: (run) => run.counts?.controlsBlocked, alert: "deny", hint: "Agent Control blocks" },
        { label: "Latency", value: (run) => run.durationMs, format: "ms", total: "avg", hint: "Measured by the banking service" },
      ],
      facts: traceFacts,
      source: "From each /api/banking/chat response: the graph's own callbacks count model and tool calls, and tokens are what the provider reported.",
    },
    defense: {
      integration: defenseIntegration(health?.security, "model input and output", reachable),
      screenshot: {
        image: defenseScreenshot,
        title: "Brahe Bank prompt injection block",
        description: "Cisco AI Defense Event Logs show the blocked Brahe Bank prompt and the matching Prompt Injection rule.",
      },
      tiles: DEFENSE_TILES,
      facts: defenseFacts,
      source: "From the security summary on each response: one inspection per model input and output.",
    },
  };
}

function LandmarkMark() { return <span className="landmark-mark"><span /><span /><span /><span /></span>; }
