"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowLeft, ArrowRight, BookOpen, Building2, Check, CheckCircle2, ChevronDown, FileCheck2, Loader2, MessageSquare, RotateCcw, Send, Settings2, ShieldCheck, Square } from "lucide-react";
import { OperatorWorkspace } from "../OperatorWorkspace";
import RunStats, { DEFENSE_TILES, defenseFacts, defenseFrom, usageFrom, useRunLedger, type ObservedRun, type StatsCard } from "../RunStats";
import RunTimeline from "../run/RunTimeline";
import ProvenanceBadge from "../run/ProvenanceBadge";
import type { RunPage } from "../run/events";
import type { DemoRequest } from "../run/emulated-transport";
import { useStudioNav } from "../studio-nav";
import { appStorageKey, readStored, writeStored } from "../studio/storage";
import { useGuideActions } from "../guide/GuidedTour";
import { guideAnchor } from "../guide/anchors";
import { responseJson as jsonResponse, type ExecutionMode } from "./client";
import { useDemoSession } from "../run/EmulatedSession";
import type { AssistantProfile } from "./profile";
import type { ConstituentRun, Guidance, LocalCase, Result, Session, Snapshot } from "./types";
import "./assistant.css";

const DEFAULT_REASON = "Please review the cited question.";
const empty: Snapshot = { session: null, page: null, cases: [], question: "", scenario: "" };
const key = (profile: AssistantProfile, mode: ExecutionMode) => appStorageKey(profile.appId, `conversation:${mode}`, profile.id);
function restore(profile: AssistantProfile, mode: ExecutionMode): Snapshot {
  try { return typeof window === "undefined" ? empty : JSON.parse(readStored(sessionStorage, key(profile, mode)) ?? "null") ?? empty; } catch { return empty; }
}

function observation(page: RunPage<ConstituentRun>, mode: ExecutionMode, capture?: { recordedAt: string }): ObservedRun {
  const result = page.run.result;
  const modelEvents = page.events.filter(event => event.kind === "llm.call");
  const security = page.events.filter(event => event.kind === "guardrail" && event.data?.integration !== "agent-control");
  const status = ["running", "completed", "blocked", "failed", "cancelled"].includes(page.run.status) ? page.run.status as ObservedRun["status"] : "failed";
  return {
    id: page.run.id, label: "Assistant question", status, startedAt: Date.parse(page.run.started_at),
    provenance: mode === "emulated" ? "recorded" : "live", replay: mode === "emulated", recordedAt: capture?.recordedAt,
    ...(result ? usageFrom(result.usage) : { llmCalls: modelEvents.length, inputTokens: modelEvents.some(e => typeof e.data?.input_tokens === "number") ? modelEvents.reduce((sum, e) => sum + Number(e.data?.input_tokens ?? 0), 0) : undefined, outputTokens: modelEvents.some(e => typeof e.data?.output_tokens === "number") ? modelEvents.reduce((sum, e) => sum + Number(e.data?.output_tokens ?? 0), 0) : undefined }),
    durationMs: result?.duration_ms, toolCalls: result?.tool_calls ?? page.events.filter(e => e.kind === "agent.tool_call").length,
    servedBy: result?.served_by ?? modelEvents.at(-1)?.data?.served_by as ObservedRun["servedBy"],
    defense: result ? defenseFrom(result.security) : { checks: security.filter(e => e.status !== "error").length, blocked: security.filter(e => e.status === "blocked").length, errors: security.filter(e => e.status === "error").length, status: security.at(-1)?.status },
    agentTrace: result?.telemetry?.status, traceId: result?.telemetry?.status === "recorded" ? result.telemetry.trace_id : undefined,
    counts: { controls: result?.controls?.checks.length ?? page.events.filter(e => e.data?.integration === "agent-control").length, controlsBlocked: result?.controls?.checks.filter(c => c.status === "blocked").length ?? page.events.filter(e => e.data?.integration === "agent-control" && e.status === "blocked").length, handoffs: page.events.filter(event => event.kind === "hitl.decision").length },
  };
}

export default function AssistantWorkspace({ profile }: { profile: AssistantProfile }) {
  const nav = useStudioNav();
  const mode: ExecutionMode = nav.emulated ? "emulated" : "live";
  return <div className="assistant-demo"><ResidentWorkspace key={mode} profile={profile} mode={mode} /></div>;
}

const anchorBindings: Record<string, Record<string, () => ReturnType<typeof guideAnchor>>> = {
  constituent: { mode: () => guideAnchor("constituent.mode"), question: () => guideAnchor("constituent.question"), run: () => guideAnchor("constituent.run"), answer: () => guideAnchor("constituent.answer"), handoff: () => guideAnchor("constituent.handoff"), source: () => guideAnchor("constituent.source"), checks: () => guideAnchor("constituent.checks") },
  intake: { mode: () => guideAnchor("intake.mode"), question: () => guideAnchor("intake.question"), run: () => guideAnchor("intake.run"), answer: () => guideAnchor("intake.answer"), handoff: () => guideAnchor("intake.handoff"), source: () => guideAnchor("intake.source"), checks: () => guideAnchor("intake.checks") },
  maintenance: { mode: () => guideAnchor("maintenance.mode"), question: () => guideAnchor("maintenance.question"), run: () => guideAnchor("maintenance.run"), answer: () => guideAnchor("maintenance.answer"), handoff: () => guideAnchor("maintenance.handoff"), source: () => guideAnchor("maintenance.source"), checks: () => guideAnchor("maintenance.checks") },
  shopping: { mode: () => guideAnchor("shopping.mode"), question: () => guideAnchor("shopping.question"), run: () => guideAnchor("shopping.run"), answer: () => guideAnchor("shopping.answer"), handoff: () => guideAnchor("shopping.handoff"), source: () => guideAnchor("shopping.source"), checks: () => guideAnchor("shopping.checks") },
  knowledge: { mode: () => guideAnchor("knowledge.mode"), question: () => guideAnchor("knowledge.question"), run: () => guideAnchor("knowledge.run"), answer: () => guideAnchor("knowledge.answer"), handoff: () => guideAnchor("knowledge.handoff"), source: () => guideAnchor("knowledge.source"), checks: () => guideAnchor("knowledge.checks") },
};
const anchor = (profile: AssistantProfile, name: string) => anchorBindings[profile.guidePrefix][name]();

function SupportingSources({ profile, result, latest = false }: { profile: AssistantProfile; result: Result; latest?: boolean }) {
  if (!result.citations?.length) return null;
  return <details className="assistant-sources" {...(latest ? anchor(profile, "source") : {})}>
    <summary><BookOpen size={16} aria-hidden="true" /><span>Check this answer</span><span className="assistant-source-count">{result.citations.length} sources</span><ChevronDown size={15} className="assistant-chevron" aria-hidden="true" /></summary>
    <div className="assistant-source-list">{result.citations.map((citation, index) => <details className="assistant-source" key={`${citation.source_id}:${index}`} onToggle={event => { if (event.currentTarget.open) event.currentTarget.scrollIntoView({ block: "nearest", behavior: "auto" }); }}>
      <summary><span>{citation.title}<small>{citation.section}</small></span><ChevronDown size={15} className="assistant-chevron" aria-hidden="true" /></summary>
      <div className="assistant-source-content"><span className="assistant-meta">Cited passage · {result.guidance_version}</span><blockquote>{citation.quote}</blockquote><details><summary>Read the full guidance passage</summary><p>{citation.text}</p></details></div>
    </details>)}</div>
  </details>;
}

function ResponseChecks({ profile, result, mode, latest }: { profile: AssistantProfile; result: Result; mode: ExecutionMode; latest: boolean }) {
  const recorded = mode === "emulated";
  return <details className="assistant-checks" {...(latest ? anchor(profile, "checks") : {})}>
    <summary><ShieldCheck size={16} aria-hidden="true" /><span>Response evidence &amp; checks</span><ChevronDown size={15} className="assistant-chevron" aria-hidden="true" /></summary>
    <div className="assistant-checks-content">
      {recorded && <p className="assistant-meta">Evidence from the original Live run. Emulated sends no inspection or trace.</p>}
      <section><h3>Cisco AI Defense</h3><p>{result.security?.status.replaceAll("_", " ") ?? "Not reported"} · {result.security?.mode ?? "unknown"} mode</p><p className="assistant-meta">{result.security?.checks ?? "Unknown"} inspections · {result.security?.blocked ?? "Unknown"} unsafe verdicts · {result.security?.errors ?? "Unknown"} errors</p>{result.security?.event_ids.map(id => <code key={id}>{id}</code>)}</section>
      <section><h3>Agent Control</h3><p>{result.controls?.status.replaceAll("_", " ") ?? "Not reported"} · hosted enforcement</p>{result.controls?.judge_model && <p className="assistant-meta">Application judge: {result.controls.judge_model}</p>}{result.controls?.checks.map((check, i) => <div className="assistant-policy" key={`${check.control_id}:${i}`}><strong>{check.name}: {check.status}</strong><span>Control {check.control_id}</span><span>Execution {check.execution_id ?? "ID not reported"}</span></div>)}</section>
      <section><h3>Splunk Agent Observability</h3><p>{recorded ? "Original trace delivery" : "Trace delivery"}: {result.telemetry?.status ?? "Not reported"}</p>{result.telemetry?.trace_id && <div className="assistant-trace-id"><span>Trace ID</span><code>{result.telemetry.trace_id}</code></div>}<p className="assistant-meta">Executed model, tool and control spans use this trace. Delivery reflects the SDK upload acknowledgement.</p></section>
    </div>
  </details>;
}

function AnswerMessage({ profile, result, runId, latest, mode, recordedAt, onReview }: { profile: AssistantProfile; result: Result; runId: string; latest: boolean; mode: ExecutionMode; recordedAt?: string; onReview: (id: string) => void }) {
  return <article className="assistant-message assistant-answer" aria-label={`${profile.title} answer`} {...(latest ? anchor(profile, "answer") : {})}>
    <header className="assistant-message-heading"><strong>{profile.title}</strong>{mode === "emulated" ? <ProvenanceBadge className="assistant-turn-provenance" provenance={{ kind: "recorded", recordedAt: recordedAt ?? "", servedBy: result.error && result.usage?.llm_calls === 0 ? undefined : result.served_by }} /> : result.error ? <ProvenanceBadge className="assistant-turn-provenance" provenance={{ kind: "none", detail: result.usage?.llm_calls === 0 ? "Live · stopped before inference" : "Live · answer withheld" }} /> : result.served_by && <ProvenanceBadge className="assistant-turn-provenance" provenance={{ kind: "live", servedBy: result.served_by }} />}</header>
    {result.error ? <div className="assistant-run-error" role="alert"><h3>{result.outcome === "blocked" ? result.blocked_by === "agent-control" ? result.controls?.checks.some(check => check.name === profile.scopeLabel && check.status === "blocked") ? "Service scope control blocked the request" : "Agent Control blocked the response" : result.blocked_by === "model-egress" ? "Model route blocked the request" : "AI Defense blocked the request" : result.outcome === "cancelled" ? "Question cancelled" : "Question could not complete"}</h3><p>{result.error}</p><p>You can ask another question or choose an example.</p></div> : <p className="assistant-answer-copy">{result.answer}</p>}
    {Boolean(result.checklist?.length) && <section className="assistant-checklist"><h3><FileCheck2 size={17} aria-hidden="true" />{profile.checklistLabel}</h3><ul>{result.checklist?.map(item => <li key={item}><Check size={15} aria-hidden="true" /><span>{item}</span></li>)}</ul></section>}
    {result.needs_staff && <p className="assistant-staff-note">Staff review is needed for this question.</p>}
    <SupportingSources profile={profile} result={result} latest={latest} />
    <ResponseChecks profile={profile} result={result} mode={mode} latest={latest} />
    {result.answer && <div className="assistant-message-actions" {...(latest ? anchor(profile, "handoff") : {})}>
      {result.case ? <button id={`assistant-review-${runId}`} className="assistant-link-button" onClick={() => onReview(runId)}><CheckCircle2 size={16} aria-hidden="true" />View staff request {result.case.id}<ArrowRight size={14} aria-hidden="true" /></button> : <button id={`assistant-review-${runId}`} className="assistant-link-button" onClick={() => onReview(runId)}><MessageSquare size={16} aria-hidden="true" />Ask staff to review<ArrowRight size={14} aria-hidden="true" /></button>}
    </div>}
  </article>;
}

function ResidentWorkspace({ profile, mode }: { profile: AssistantProfile; mode: ExecutionMode }) {
  const nav = useStudioNav();
  const demoSession = useDemoSession();
  const responseJson = useCallback(<T,>(request: DemoRequest, path: string, input?: unknown) => jsonResponse<T>(request, profile.apiPrefix + path, input), [profile.apiPrefix]);
  const [snapshot, setSnapshot] = useState<Snapshot>(() => restore(profile, mode));
  const snapshotRef = useRef(snapshot);
  const [guidance, setGuidance] = useState<Guidance | null>(null);
  const [client, setClient] = useState<{ request: DemoRequest; capture?: { recordedAt: string } } | null>(null);
  const [ready, setReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [connectionAttempt, setConnectionAttempt] = useState(0);
  const generation = useRef(0);
  const submitting = useRef(false);
  const composer = useRef<HTMLTextAreaElement>(null);
  const transcript = useRef<HTMLDivElement>(null);
  const stepHeading = useRef<HTMLHeadingElement>(null);
  const ledger = useRunLedger(mode);
  const { record } = ledger;
  const captured = mode === "emulated";
  const update = useCallback((fn: (previous: Snapshot) => Snapshot) => {
    const next = fn(snapshotRef.current);
    snapshotRef.current = next;
    setSnapshot(next);
    writeStored(sessionStorage, key(profile, mode), JSON.stringify(next));
  }, [mode, profile]);

  const applyPage = useCallback((page: RunPage<ConstituentRun>, activeClient: NonNullable<typeof client>, preserveSelection = false) => {
    record(observation(page, mode, activeClient.capture));
    update(previous => {
      const result = page.run.result ? { ...page.run.result, question: page.run.result.question || previous.pendingQuestion || "", outcome: page.run.result.outcome ?? page.run.status } : undefined;
      let session = previous.session;
      if (result && session && page.run.status !== "running") {
        const hasTurn = session.messages.some(item => item.run_id === page.run.id && item.role === "assistant");
        const messages: Session["messages"] = hasTurn
          ? session.messages.map(item => item.run_id === page.run.id && item.role === "assistant" ? { ...item, content: result.answer ?? result.error ?? "Operation ended", result } : item)
          : [...session.messages, { role: "user", content: result.question, run_id: page.run.id }, { role: "assistant", content: result.answer ?? result.error ?? "Operation ended", run_id: page.run.id, result }];
        session = { ...session, active_run: page.run.status === "running" ? page.run.id : null, messages: messages.slice(-24) };
      }
      const selected = preserveSelection && previous.page?.run.id !== page.run.id ? previous.page : page;
      return { ...previous, session, page: selected, pendingQuestion: selected?.run.result?.answer ? undefined : previous.pendingQuestion, captureVersion: activeClient.capture?.recordedAt };
    });
  }, [mode, record, update]);

  const poll = useCallback(async (id: string, activeClient: NonNullable<typeof client>, current: number) => {
    while (generation.current === current) {
      const page = await responseJson<RunPage<ConstituentRun>>(activeClient.request, `/runs/${encodeURIComponent(id)}`);
      if (generation.current !== current) return;
      applyPage(page, activeClient);
      if (page.run.status !== "running") { setBusy(false); return; }
      await new Promise(resolve => setTimeout(resolve, 500));
    }
  }, [applyPage, responseJson]);

  useEffect(() => {
    let stopped = false;
    const current = ++generation.current;
    void (async () => {
      try {
        const activeClient = { request: demoSession.request, ...(demoSession.recordedAt ? { capture: { recordedAt: demoSession.recordedAt } } : {}) };
        const data = await responseJson<Guidance>(activeClient.request, "/guidance");
        if (stopped) return;
        setClient(activeClient); setGuidance(data);
        if (mode === "live" && snapshotRef.current.session && snapshotRef.current.guidanceVersion !== data.version) {
          writeStored(sessionStorage, `${key(profile, mode)}:archive:${snapshotRef.current.guidanceVersion ?? "legacy"}`, JSON.stringify(snapshotRef.current));
          update(previous => ({ ...empty, cases: previous.cases, guidanceVersion: data.version }));
        }
        update(previous => ({ ...previous, guidanceVersion: data.version }));
        if (mode === "emulated" && snapshotRef.current.page && snapshotRef.current.captureVersion !== activeClient.capture?.recordedAt) {
          update(() => ({ ...empty, question: data.scenarios[0].question, scenario: data.scenarios[0].id, captureVersion: activeClient.capture?.recordedAt }));
          setError("Captured examples were updated. Choose a question to start this version. Earlier run statistics retain their original provenance.");
        }
        if (mode === "emulated" && !snapshotRef.current.question) update(previous => ({ ...previous, question: data.scenarios[0].question, scenario: data.scenarios[0].id }));
        if (mode === "live") {
          const health = await responseJson<{ ready: boolean; detail?: string }>(activeClient.request, "/health");
          if (stopped) return;
          setReady(health.ready);
          if (!health.ready) setError(health.detail ?? "Check Studio settings.");
          const cases = await responseJson<{ cases: LocalCase[] }>(activeClient.request, "/cases");
          if (stopped) return;
          update(previous => ({ ...previous, cases: cases.cases }));
          const saved = snapshotRef.current.session;
          if (saved) {
            const session = await responseJson<Session>(activeClient.request, `/sessions/${saved.id}`);
            if (stopped) return;
            update(previous => {
              const retained = previous.session?.messages ?? [];
              const ids = new Set(retained.map(item => item.run_id));
              return { ...previous, session: { ...session, messages: [...retained, ...session.messages.filter(item => !ids.has(item.run_id))].slice(-24) } };
            });
            if (session.active_run) { setBusy(true); await poll(session.active_run, activeClient, current); }
          }
        } else setReady(true);
        const savedPage = snapshotRef.current.page;
        if (savedPage && !stopped) {
          if (savedPage.run.status === "running") { setBusy(true); await poll(savedPage.run.id, activeClient, current); }
          else record(observation(savedPage, mode, activeClient.capture));
        }
      } catch (cause) {
        if (!stopped) { setError(mode === "live" ? "Live service unavailable. Start this assistant in Studio settings, or use Emulated." : String(cause instanceof Error ? cause.message : cause)); setBusy(false); }
      }
    })();
    return () => { stopped = true; generation.current += 1; };
  }, [mode, poll, record, update, connectionAttempt, demoSession.request, demoSession.recordedAt, profile, responseJson]);

  const choose = (id: string) => {
    const scenario = guidance?.scenarios.find(item => item.id === id);
    if (scenario) {
      update(previous => ({ ...previous, scenario: id, question: scenario.question }));
      setError("");
      composer.current?.focus({ preventScroll: true });
    }
  };
  const ask = async () => {
    if (!client || busy || submitting.current || !ready || snapshotRef.current.question.trim().length < 5) return;
    const question = snapshotRef.current.question.trim();
    submitting.current = true;
    setBusy(true); setError("");
    update(previous => ({ ...previous, pendingQuestion: question, question: captured ? question : "", handoff: previous.handoff ? { ...previous.handoff, open: false } : undefined }));
    const current = ++generation.current;
    try {
      let session = snapshotRef.current.session;
      if (!session) {
        session = await responseJson<Session>(client.request, "/sessions", {});
        update(previous => ({ ...previous, session }));
      }
      const opened = await responseJson<{ run_id: string; run: ConstituentRun }>(client.request, "/runs", { session_id: session.id, request_id: crypto.randomUUID(), question, scenario: snapshotRef.current.scenario || undefined });
      applyPage({ run: opened.run, events: [], total: 0 }, client);
      await poll(opened.run_id, client, current);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "The question could not be completed.");
      update(previous => ({ ...previous, question: question, pendingQuestion: undefined }));
      setBusy(false);
    } finally { submitting.current = false; }
  };

  const run = snapshot.page?.run;
  const result = run?.result;
  const messages = snapshot.session?.messages ?? [];
  const answerFor = (id: string): Result | undefined => {
    const answer = messages.find(item => item.run_id === id && item.role === "assistant")?.result ?? (run?.id === id ? result : undefined);
    if (!answer) return undefined;
    const receipt = snapshot.cases.find(item => item.run_id === id) ?? answer.case;
    return receipt ? { ...answer, case: receipt } : answer;
  };
  const review = snapshot.handoff;
  const reviewedAnswer = review ? answerFor(review.runId) : undefined;
  const reviewOpen = Boolean(review?.open && reviewedAnswer);
  const latestAnswerId = messages.filter(item => item.role === "assistant").at(-1)?.run_id;
  const openReview = (id: string) => {
    const answer = answerFor(id);
    if (!answer) return;
    update(previous => ({ ...previous, handoff: previous.handoff?.runId === id ? { ...previous.handoff, open: true } : { runId: id, open: true, reason: answer.handoff_reason || profile.defaultHandoffReason || DEFAULT_REASON, confirmed: false } }));
    setError("");
  };
  const closeReview = () => {
    update(previous => ({ ...previous, handoff: previous.handoff ? { ...previous.handoff, open: false } : undefined }));
    requestAnimationFrame(() => document.getElementById(`assistant-review-${review?.runId}`)?.focus());
  };
  const handoff = async () => {
    const draft = snapshotRef.current.handoff;
    if (!client || !draft?.confirmed || submitting.current || draft.reason.trim().length < 3) return;
    submitting.current = true;
    setBusy(true); setError("");
    try {
      const receipt = await responseJson<{ case: LocalCase }>(client.request, `/runs/${encodeURIComponent(draft.runId)}/handoff`, { confirmed: true, reason: draft.reason });
      const page = await responseJson<RunPage<ConstituentRun>>(client.request, `/runs/${encodeURIComponent(draft.runId)}`);
      applyPage(page, client, true);
      update(previous => ({ ...previous, cases: [receipt.case, ...previous.cases.filter(item => item.id !== receipt.case.id)] }));
    } catch (cause) { setError(cause instanceof Error ? cause.message : "The handoff could not be completed."); }
    finally { submitting.current = false; setBusy(false); }
  };
  const newConversation = () => {
    update(previous => ({ ...empty, cases: captured ? [] : previous.cases, guidanceVersion: guidance?.version, question: captured ? guidance?.scenarios[0].question ?? "" : "", scenario: captured ? guidance?.scenarios[0].id ?? "" : "" }));
    setError("");
    requestAnimationFrame(() => composer.current?.focus({ preventScroll: true }));
  };

  useEffect(() => {
    const frame = requestAnimationFrame(() => transcript.current?.scrollTo({ top: transcript.current.scrollHeight, behavior: "auto" }));
    return () => cancelAnimationFrame(frame);
  }, [messages.length, run?.id, run?.status]);
  useEffect(() => {
    if (reviewOpen) {
      stepHeading.current?.scrollIntoView({ block: "start", behavior: "auto" });
      stepHeading.current?.focus({ preventScroll: true });
    }
  }, [reviewOpen, reviewedAnswer?.case?.id]);

  const observability: StatsCard = {
    integration: { provenance: captured ? "recorded" : undefined, state: result?.telemetry?.status === "recorded" || busy || captured ? "on" : "unknown", summary: captured ? "Delivery evidence from the original Live run" : result?.telemetry?.status ?? "Trace delivery is reported by each run" },
    source: captured ? "Captured provider usage and trace acknowledgement. No trace is sent now." : "Provider usage, measured runtime, and Galileo SDK flush acknowledgement.",
    tiles: [{ label: "Model calls", value: r => r.llmCalls }, { label: "Tool calls", value: r => r.toolCalls }, { label: "Input tokens", value: r => r.inputTokens, format: "tokens" }, { label: "Output tokens", value: r => r.outputTokens, format: "tokens" }],
    facts: r => r ? [{ label: "Hosted control checks", value: r.counts?.controls }, { label: "Control denials", value: r.counts?.controlsBlocked }, { label: "Trace delivery", value: captured ? `Original: ${r.agentTrace ?? "unknown"}` : r.agentTrace ?? "In flight" }, { label: "Trace", value: r.traceId, mono: true }, { label: "Confirmed handoffs", value: r.counts?.handoffs }] : [],
  };
  const defense: StatsCard = {
    integration: { provenance: captured ? "recorded" : undefined, state: captured || busy || result?.security?.mode !== "off" && result?.security?.mode !== undefined ? "on" : "unknown", summary: captured ? "Original model input and output verdicts" : "Model input and output inspection at the application client" },
    tiles: DEFENSE_TILES, facts: defenseFacts, source: captured ? "Original Live inspection verdicts. No inspection is made now." : "Actual inspection verdicts and application enforcement.",
  };
  useGuideActions(profile.id, { run: ask, canRun: () => ready && !busy && snapshot.question.trim().length >= 5, selectScenario: choose });
  const pendingQuestion = snapshot.pendingQuestion || result?.question || snapshot.question;
  const currentTurnMissing = !messages.some(item => item.run_id === run?.id && item.role === "assistant");
  const generating = busy && !reviewOpen;
  const stage = result?.error ? "blocked" : reviewOpen ? reviewedAnswer?.case ? "handoff" : "review" : result?.case ? "handoff" : result?.answer ? "answer" : "question";
  const errorNotice = error && <div className="assistant-error" role="alert"><p>{error}</p>{mode === "live" && !busy && <button className="secondary-button" onClick={() => { setError(""); setReady(false); setConnectionAttempt(value => value + 1); }}>Reconnect live service</button>}</div>;

  return <div data-guide-run={busy ? "running" : run?.status === "blocked" ? "blocked" : run?.status === "failed" ? "failed" : result ? "done" : "idle"} data-guide-source={captured ? "recorded" : "live"} data-guide-stage={stage} data-guide-recorded-at={client?.capture?.recordedAt}>
    <header className="assistant-toolbar" aria-label="Demo controls" {...anchor(profile, "mode")}>
      <div className="assistant-scenario-control"><label htmlFor={`${profile.id}-${mode}-scenario`}>{captured ? "Captured question" : "Example question"}</label><select id={`${profile.id}-${mode}-scenario`} disabled={busy || !guidance || reviewOpen} value={snapshot.scenario} onChange={event => choose(event.target.value)}><option value="">Choose an example</option>{guidance?.scenarios.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}</select></div>
      <button className="assistant-settings-button" aria-label="Service settings" title="Service settings" onClick={() => nav.openSettings?.("st-services")}><Settings2 size={17} aria-hidden="true" /></button>
    </header>
    <p className="assistant-mode-note">{captured ? `Captured Live responses${client?.capture?.recordedAt ? ` · ${new Date(client.capture.recordedAt).toLocaleDateString()}` : ""}. Choose an example to explore the conversation.` : "Live conversation using the configured model and integrations."}</p>
    <OperatorWorkspace execution={<>
      <RunStats ledger={ledger} observability={observability} defense={defense} />
      <RunTimeline label={captured ? "Captured execution evidence" : "Execution evidence"} events={snapshot.page?.events ?? []} start={run?.started_at} />
      <details className="assistant-cases"><summary>Local staff queue ({snapshot.cases.length})</summary>{snapshot.cases.length ? <ul>{snapshot.cases.map(item => <li key={item.id}><strong>{item.id}</strong><span>{item.status.replaceAll("_", " ")}</span><p>{item.reason}</p></li>)}</ul> : <p>No local case has been created in this {captured ? "Emulated session" : "live installation"}.</p>}</details>
    </>}>
      <section className="assistant-chat" aria-label="Service conversation">
        <header className="assistant-chat-header"><div className="assistant-agency"><span className="assistant-agency-icon"><Building2 size={21} aria-hidden="true" /></span><div><span className="assistant-meta">SYNTHETIC DEMONSTRATION</span><h2>{profile.agency}</h2></div></div><button className="assistant-link-button" disabled={busy} onClick={newConversation}><RotateCcw size={14} aria-hidden="true" /><span>New conversation</span></button></header>
        {reviewOpen && review && reviewedAnswer ? <section className="assistant-handoff" {...anchor(profile, "handoff")}>
          <button className="assistant-link-button assistant-back" disabled={busy} onClick={closeReview}><ArrowLeft size={15} aria-hidden="true" />Back to conversation</button>
          {reviewedAnswer.case ? <div className="assistant-receipt" role="status">
            <CheckCircle2 className="assistant-receipt-icon" size={32} aria-hidden="true" /><h2 ref={stepHeading} tabIndex={-1}>Your staff request is recorded</h2><p className="assistant-reference-label">Local case reference</p><strong className="assistant-case-reference">{reviewedAnswer.case.id}</strong><span className="assistant-receipt-status">{reviewedAnswer.case.status}</span>
            <h3>What happens next</h3><p>The local staff queue contains your question, its cited guidance and the reason for review. {profile.humanResponsibility}</p><p className="assistant-meta">{captured ? "This receipt belongs to the captured Live run." : "This synthetic request is saved in the demo's local queue."}</p><button className="primary-button" onClick={closeReview}>Return to conversation<ArrowRight size={15} aria-hidden="true" /></button>
          </div> : <form className="assistant-review-form" onSubmit={event => { event.preventDefault(); void handoff(); }}>
            <span className="assistant-meta">STAFF REVIEW</span><h2 ref={stepHeading} tabIndex={-1}>Check your request before sending</h2><p>Review the details to include in your synthetic local staff case.</p>
            <dl className="assistant-review-summary"><div><dt>Your question</dt><dd>{reviewedAnswer.question}</dd></div><div><dt>Service</dt><dd>{guidance?.programs.find(item => item.id === reviewedAnswer.program_id)?.name ?? "Staff review"}</dd></div><div><dt>Guidance version</dt><dd>{reviewedAnswer.guidance_version}</dd></div><div><dt>Supporting guidance</dt><dd>{reviewedAnswer.citations?.map(citation => <span key={citation.source_id}>{citation.title}</span>)}</dd></div></dl>
            <label htmlFor={`${profile.id}-${mode}-reason`}>Reason for review</label><textarea id={`${profile.id}-${mode}-reason`} rows={3} maxLength={500} readOnly={captured} value={review.reason} onChange={event => update(previous => ({ ...previous, handoff: previous.handoff ? { ...previous.handoff, reason: event.target.value } : undefined }))} />
            <p className="assistant-meta">The case will also include the answer and its cited passages.</p><label className="assistant-confirm"><input type="checkbox" checked={review.confirmed} disabled={busy} onChange={event => update(previous => ({ ...previous, handoff: previous.handoff ? { ...previous.handoff, confirmed: event.target.checked } : undefined }))} /><span>I confirm creating a synthetic local staff case.</span></label>
            {errorNotice}<button className="primary-button" disabled={!review.confirmed || busy || review.reason.trim().length < 3} type="submit">{busy ? <Loader2 size={16} className="spin" aria-hidden="true" /> : <Send size={16} aria-hidden="true" />}{busy ? "Saving request" : "Confirm staff request"}</button>
          </form>}
        </section> : <>
          <div ref={transcript} className={`assistant-transcript${messages.length ? " has-messages" : ""}`} role="log" aria-label="Conversation" aria-live="polite" aria-relevant="additions text">
            {!messages.length && !generating && !result?.error && <div className="assistant-welcome"><h2>How can we help?</h2><p>{profile.welcome}</p><div className="assistant-suggestions" aria-label="Suggested questions">{guidance?.scenarios.filter(item => item.showcase).map(item => <button key={item.id} disabled={busy || !ready} onClick={() => { choose(item.id); void ask(); }}><span>{item.title}<small>Expected: {item.expected}</small></span><ArrowRight size={16} aria-hidden="true" /></button>)}</div></div>}
            {messages.map((message, index) => message.role === "user" ? <article key={`${message.run_id}:user:${index}`} className="assistant-message assistant-user" aria-label="Your question"><strong>You</strong><p>{message.content}</p></article> : message.result ? <AnswerMessage profile={profile} key={`${message.run_id}:assistant:${index}`} result={answerFor(message.run_id)!} runId={message.run_id} latest={message.run_id === latestAnswerId} mode={mode} recordedAt={client?.capture?.recordedAt} onReview={openReview} /> : null)}
            {(generating || result?.error) && currentTurnMissing && <>
              <article className="assistant-message assistant-user" aria-label="Your question"><strong>You</strong><p>{pendingQuestion}</p></article>
              {generating ? <div className="assistant-thinking" role="status"><Loader2 size={17} className="spin" aria-hidden="true" /><span>Checking the published guidance…</span></div> : <article className="assistant-run-error" role="alert"><h3>{run?.status === "blocked" ? "Operation blocked" : run?.status === "cancelled" ? "Question cancelled" : "Question could not complete"}</h3><p>{result?.error}</p><p>You can ask another question or choose an example.</p></article>}
            </>}
          </div>
          <form className="assistant-composer assistant-intake" onSubmit={event => { event.preventDefault(); void ask(); }} {...anchor(profile, "question")}>
            {errorNotice}<label htmlFor={`${profile.id}-${mode}-question`}>{captured ? "Captured question" : messages.length ? "Ask a follow-up question" : "Your question"}</label><div className="assistant-composer-input"><textarea ref={composer} id={`${profile.id}-${mode}-question`} aria-label="Question" aria-describedby="assistant-question-help" value={snapshot.question} readOnly={captured} disabled={busy} maxLength={1600} rows={2} placeholder={profile.placeholder} onChange={event => update(previous => ({ ...previous, question: event.target.value, scenario: "" }))} onKeyDown={event => { if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); void ask(); } }} /><div className="assistant-composer-actions" {...anchor(profile, "run")}>
              {generating && !captured && run?.status === "running" ? <button className="secondary-button" type="button" onClick={() => { if (client) void responseJson(client.request, `/runs/${run.id}/cancel`).catch(cause => setError(String(cause))); }}><Square size={14} aria-hidden="true" />Cancel</button> : <button className="primary-button" type="submit" disabled={busy || !ready || snapshot.question.trim().length < 5}><Send size={16} aria-hidden="true" />{captured ? "Ask captured question" : "Ask live"}</button>}
            </div></div><p id="assistant-question-help" className="assistant-meta">{captured ? "Choose a captured question in the demo toolbar. Live accepts your own questions." : "Use fictional details. Leave out personal identifiers and account numbers."}</p>
          </form>
        </>}
      </section>
    </OperatorWorkspace>
  </div>;
}
