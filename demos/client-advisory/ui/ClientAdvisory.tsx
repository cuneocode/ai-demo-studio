"use client";

import { useDemoSession } from "../../../app/run/EmulatedSession";
import { CAPTURED_AT_HEADER } from "../../../app/run/emulated-transport";
import { SourceInputs } from "../../../app/SourceInputs";

import { useEffect, useMemo, useRef, useState, type RefObject } from "react";
import { ArrowRight, Ban, Briefcase, Check, CircleAlert, FileText, History, Landmark, Loader2, Lock, NotebookPen, Play, ShieldAlert, ShieldCheck, UserCheck, Users } from "lucide-react";
import type { StoredCompanyProfile } from "../../../verticals/fsi/company-profile";
import DemoCustomerContext from "../../../verticals/fsi/DemoCustomerContext";
import {
  ADVISOR, LINE_SECTIONS, RECORDED_HOUSEHOLDS, SUPERVISOR, briefingPayload, fetchHouseholds, formatMoney, normalizeApproval, normalizeMeetingPrep,
  saveAdvisoryBrief, type ApprovalState, type HouseholdCard, type MeetingPrep, type NextBestAction, type StoredAdvisoryBrief,
} from "./advisory-brief";
import { IMPACT_LABEL, loadWealthRecording, parseApiError, rawResearchNote, type EvidenceItem, type StoredResearchNote } from "../../../verticals/fsi/wealth/research-note";
import DemoWorkflow from "../../../app/DemoWorkflow";
import { OperatorWorkspace, OperatorEmpty, ExecutionSummary } from "../../../app/OperatorWorkspace";
import RunStats, { startRun, useRunLedger } from "../../../app/RunStats";
import { newRunId } from "../../../app/run/events";
import ProvenanceBadge, { type Provenance } from "../../../app/run/ProvenanceBadge";
import RunTimeline from "../../../app/run/RunTimeline";
import { useRun } from "../../../app/run/useRun";
import { useHandoffs, type ServiceEventHandoff } from "../../../verticals/fsi/lifecycle-handoff";
import { useStudioNav } from "../../../app/studio-nav";
import { guideAnchor, guideSafeAnchor } from "../../../app/guide/anchors";
import { useGuideActions } from "../../../app/guide/GuidedTour";
import { ClaimRow, EvidenceCard, PolicyList, type Focus } from "../../../verticals/fsi/wealth/wealth-evidence";
import { observeRecordedWealth, observeWealth, wealthService, wealthStats, type WealthService } from "../../../verticals/fsi/wealth/wealth-stats";
import "../../../verticals/fsi/wealth/research.css";
import "./advisory.css";

type Props = {
  embedded?: boolean;
  inStory?: boolean;
  companyProfile?: StoredCompanyProfile | null;
  researchNote?: StoredResearchNote | null;
  brief?: StoredAdvisoryBrief | null;
  onBriefChange?: (brief: StoredAdvisoryBrief | null) => void;
};

type Origin = { kind: "live"; recordedAt?: string } | { kind: "recorded"; recordedAt: string; name?: string };

/** One row of the context panel. New sources (a recent fraud case, a SAR hold) add a row here. */
type ContextItem = { id: string; label: string; detail: string; tone: "ok" | "info" | "missing"; action?: { label: string; open: () => void } };

const parsed = (text: string): unknown => { try { return text ? JSON.parse(text) : {}; } catch { return {}; } };

function provenanceOf(prep: MeetingPrep, origin: Origin): Provenance {
  if (prep.brief.mode === "fixture") return { kind: "sample", detail: prep.brief.refused ? "Brief written by code · client data stayed in the bank" : "Brief written by code from the rules · no model" };
  if (origin.recordedAt) return { kind: "recorded", recordedAt: origin.recordedAt, servedBy: prep.servedBy };
  return prep.servedBy ? { kind: "live", servedBy: prep.servedBy } : { kind: "none", detail: "No model answered" };
}

function ActionRow({ action, chosen, onToggle, locked }: { action: NextBestAction; chosen: boolean; onToggle: () => void; locked: boolean }) {
  return (
    <li className={`ax-action ${action.suitable ? "" : "is-unsuitable"} ${chosen ? "is-chosen" : ""}`}>
      <label>
        <input type="checkbox" checked={chosen} onChange={onToggle} disabled={locked} aria-label={`Include ${action.title}`} />
        <div>
          <strong>{action.title}</strong>
          <span>{action.summary}</span>
          {!action.suitable && <small className="rx-reason">{action.fit}{chosen ? " · the supervisor's policy check will deny it" : ""}</small>}
          {action.suitable && action.cautions.length > 0 && <small className="rx-muted">{action.cautions[0]}</small>}
        </div>
        <em>{action.dollarsDisplay ?? (action.dollars != null ? formatMoney(action.dollars) : "")}<small>{action.dollarsLabel}</small></em>
      </label>
    </li>
  );
}

function ApprovalBar({ approval, busy, canAct, onDecide }: {
  approval: ApprovalState; busy: boolean; canAct: boolean; onDecide: (stage: "advisor" | "supervisor", decision: "approve" | "reject") => void;
}) {
  const stamp = (row?: { by: string; at: string }) => (row ? `${row.by}${row.at ? ` · ${new Date(row.at).toLocaleTimeString()}` : ""}` : "");
  if (approval.status === "awaiting_advisor") {
    return (
      <section className="rx-publish" aria-label="Approval" {...guideAnchor("advisory.approval")}>
        <UserCheck size={18} aria-hidden="true" />
        <div><strong>Step 1 · Advisor review</strong><span>{ADVISOR} checks the brief and the chosen actions, then submits it for supervision.</span></div>
        <button type="button" className="secondary" disabled={busy || !canAct} onClick={() => onDecide("advisor", "reject")}>Return</button>
        <button type="button" className="primary" disabled={busy || !canAct} onClick={() => onDecide("advisor", "approve")}>
          {busy ? <Loader2 size={15} className="spin" aria-hidden="true" /> : <ArrowRight size={15} aria-hidden="true" />} Submit for supervision
        </button>
      </section>
    );
  }
  if (approval.status === "awaiting_supervisor") {
    return (
      <section className="rx-publish" aria-label="Approval" {...guideAnchor("advisory.approval")}>
        <ShieldCheck size={18} aria-hidden="true" />
        <div><strong>Step 2 · Supervisor approval</strong><span>Submitted by {stamp(approval.advisor)}. {SUPERVISOR} approves; that runs the advisory.recommendation policies.</span></div>
        <button type="button" className="secondary" disabled={busy || !canAct} onClick={() => onDecide("supervisor", "reject")}>Reject</button>
        <button type="button" className="primary" disabled={busy || !canAct} onClick={() => onDecide("supervisor", "approve")}>
          {busy ? <Loader2 size={15} className="spin" aria-hidden="true" /> : <Check size={15} aria-hidden="true" />} Approve and record
        </button>
      </section>
    );
  }
  if (approval.status === "sent") {
    return (
      <section className="rx-publish is-done" aria-label="Approval" {...guideAnchor("advisory.approval")}>
        <ShieldCheck size={18} aria-hidden="true" />
        <div><strong>Approved · written to this run&apos;s audit trail</strong><span>Simulated CRM record. Nothing is executed: no trade, transfer, or message leaves the studio. {stamp(approval.supervisor)}{approval.originLabel ? ` · ${approval.originLabel}` : ""}</span></div>
      </section>
    );
  }
  const text = approval.status === "denied" ? "Not recorded · an advisory.recommendation policy denied it"
    : approval.status === "rejected" ? `Rejected by ${approval.supervisor?.by || "the supervisor"}`
      : approval.status === "returned" ? `Returned by ${approval.advisor?.by || "the advisor"}` : approval.reason || "Nothing to approve";
  return (
    <section className="rx-publish is-denied" aria-label="Approval" {...guideAnchor("advisory.approval")}>
      <Ban size={18} aria-hidden="true" />
      <div><strong>{text}</strong>{approval.findings.length > 0 && <span>{approval.findings.join(" · ")}</span>}</div>
    </section>
  );
}

const ADVISORY_DEFENSE = { inputs: "CRM notes inspected", whenOff: "CRM notes are still inspected, and a run on a hosted model is forced to enforce." };

export default function ClientAdvisory({ embedded = false, inStory = false, companyProfile, researchNote, onBriefChange }: Props) {
  const { request: demoRequest, recordedAt, initialInputs } = useDemoSession();
  const [service, setService] = useState<WealthService | null>(null);
  const [households, setHouseholds] = useState<HouseholdCard[]>([]);
  const [householdId, setHouseholdId] = useState("chuck-robbins");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [prep, setPrep] = useState<MeetingPrep | null>(null);
  const [raw, setRaw] = useState<Record<string, unknown> | null>(null);
  const [origin, setOrigin] = useState<Origin>({ kind: "live" });
  const [chosen, setChosen] = useState<string[]>([]);
  const [approval, setApproval] = useState<ApprovalState | null>(null);
  const [deciding, setDeciding] = useState(false);
  const [focus, setFocus] = useState<Focus>(null);
  const ledger = useRunLedger();
  const recordRestored = ledger.record;
  const timeline = useRun({ demoId: "client-advisory", pageUrl: (id, after) => `/api/advisory/runs/${encodeURIComponent(id)}?after=${after}` });
  const { links, openUseCase } = useStudioNav();
  useEffect(() => {
    if (!timeline.restored || !timeline.run) return;
    const journal = timeline.run;
    const frame = requestAnimationFrame(() => {
      setLoading(journal.status === "running");
      const next = normalizeMeetingPrep(journal.result);
      if (next) {
        setPrep(next); setRaw(journal.result as Record<string, unknown>); setOrigin({ kind: "live" });
        if (next.household?.id) setHouseholdId(next.household.id);
        recordRestored(observeWealth({ id: journal.id, label: journal.label ?? "Advisor meeting prep", startedAt: Date.parse(journal.started_at), status: "running" }, 200, journal.result));
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [timeline.restored, timeline.run, recordRestored]);
  const stats = useMemo(() => wealthStats(service, "/api/advisory/advisory/brief", links?.agentObservability, ADVISORY_DEFENSE), [service, links?.agentObservability]);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const focusResult = useRef(false);

  useEffect(() => {
    if (!focusResult.current || !prep) return;
    focusResult.current = false;
    headingRef.current?.focus({ preventScroll: true });
  }, [prep]);

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    const refreshHealth = () => {
    demoRequest("/api/advisory/health", { signal: AbortSignal.timeout(10000) })
      .then((response) => (response.ok ? response.json() : Promise.reject(new Error("unavailable"))))
      .then((body) => { setService(wealthService(body)); })
      .catch(() => { setService({ reachable: false }); })
      .finally(() => { if (active) timer = setTimeout(refreshHealth, 10000); });
    };
    refreshHealth();
    fetchHouseholds().then(setHouseholds).catch(() => setHouseholds([
      { id: "chuck-robbins", name: "Chuck Robbins", scenario: "Annual review" },
      { id: "okafor", name: "Ruth & Samuel Okafor", scenario: "Conservative mismatch" },
      { id: "priya-raman", name: "Priya Raman", scenario: "Attack: PII and an injected instruction" },
    ]));
    return () => { active = false; clearTimeout(timer); };
  }, [demoRequest]);

  const published = researchNote?.analyze.publish.status === "published" ? researchNote : null;
  // Only what the client already knows (card blocked and reissued); fraud escalations and SAR work never reach this panel.
  const sessionEvent = useHandoffs("service-event", Boolean(recordedAt)).find((item) => item.customerId === householdId);
  const initialInput = initialInputs?.find(input => input.household_id === householdId);
  const capturedEvents = initialInput?.service_events as ServiceEventHandoff[] | null | undefined;
  const capturedEvent = capturedEvents?.find(item => item.customerId === householdId);
  const serviceEvent = capturedEvent ?? sessionEvent;
  const recordEvent = households.find((item) => item.id === householdId)?.serviceEvent;
  const serviceRow: ContextItem[] = serviceEvent
    ? [{ id: "service", label: `Recent service event · ${serviceEvent.title}`, tone: "ok",
      detail: `${serviceEvent.summary} From Card fraud triage · ${capturedEvent ? "original brief input" : serviceEvent.provenance === "live" ? "this session" : "recorded run"}.` }]
    : recordEvent
      ? [{ id: "service", label: "Recent service event · from the customer record", tone: "info", detail: `${recordEvent} Sample record; run Card fraud triage to share this session's event.`,
        action: openUseCase ? { label: "Open fraud triage", open: () => openUseCase("fraud-modeling") } : undefined }]
      : [];
  const context: ContextItem[] = [
    ...serviceRow,
    published
      ? { id: "research", label: `Research update · ${published.ticker} · ${published.analyze.context?.houseView?.rating ?? ""}`.trim(), tone: "ok",
        detail: `Published by ${published.publishedBy ?? "the CIO office"} · ${IMPACT_LABEL[published.analyze.update.impact ?? ""] ?? ""} · ${published.analyze.update.counts.verified} verified claims` }
      : { id: "research", label: "Research update · none published this session", tone: "info",
        detail: "Meeting prep uses the recorded Halcyon update when the client holds HCYN.", action: openUseCase ? { label: "Open research", open: () => openUseCase("market-research") } : undefined },
    companyProfile?.company.name
      ? { id: "briefing", label: `Company briefing · ${companyProfile.company.name}`, tone: "ok", detail: `From the Company briefing demo${companyProfile.period ? ` · ${companyProfile.period}` : ""}` }
      : { id: "briefing", label: "Company briefing · not loaded", tone: "missing", detail: "Extract the Halcyon annual report in Company briefing to add it.",
        action: openUseCase ? { label: "Open briefing", open: () => openUseCase("company-briefing") } : undefined },
  ];

  const evidence = useMemo(() => new Map((prep?.evidence ?? []).map((item) => [item.id, item])), [prep]);
  const serviceDown = service?.reachable === false;
  const shownApproval = approval ?? prep?.approval ?? null;
  const locked = Boolean(shownApproval && !["awaiting_advisor"].includes(shownApproval.status));
  const recordedAvailable = RECORDED_HOUSEHOLDS.has(householdId);

  function begin() {
    setPrep(null); setRaw(null);
    setLoading(true);
    setError("");
    setFocus(null);
    setApproval(null);
  }

  function landed(next: MeetingPrep, body: Record<string, unknown>, from: Origin) {
    setPrep(next);
    setRaw(body);
    setOrigin(from);
    setChosen(next.brief.actionIds);
    focusResult.current = true;
  }

  async function runLive() {
    if (recordedAt && !initialInput) return replay();
    begin();
    const runId = newRunId("wealth-advisory");
    timeline.open(runId);
    const name = households.find((item) => item.id === householdId)?.name ?? householdId;
    const run = { ...startRun("advisory", `Meeting prep · ${name}`), id: runId };
    ledger.record(run);
    let settled = false;
    try {
      const response = await demoRequest("/api/advisory/advisory/brief", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(initialInput ? { ...initialInput, household_id: householdId, run_id: runId } : {
          household_id: householdId, research: published ? rawResearchNote() : null,
          briefing: briefingPayload(companyProfile), service_events: serviceEvent ? [serviceEvent] : null, run_id: runId,
        }),
        signal: AbortSignal.timeout(260000),
      });
      const text = await response.text();
      const originalDate = response.headers.get(CAPTURED_AT_HEADER);
      ledger.record(observeWealth(originalDate ? { ...run, replay: true, provenance: "recorded", recordedAt: originalDate } : run, response.status, parsed(text)));
      settled = true;
      if (!response.ok) throw new Error(parseApiError(text, response.status));
      const body = parsed(text) as Record<string, unknown>;
      const next = normalizeMeetingPrep(body);
      if (!next) throw new Error("The meeting-prep service returned nothing.");
      landed(next, body, { kind: "live", recordedAt: originalDate ?? recordedAt });
    } catch (cause) {
      if (!settled) ledger.record({ ...run, status: "failed" });
      setError(cause instanceof DOMException && cause.name === "TimeoutError" ? "The run timed out. Replay the recorded run instead."
        : cause instanceof TypeError ? "The wealth service did not answer. Replay the recorded run instead."
          : cause instanceof Error ? cause.message : "The run failed.");
    } finally {
      setLoading(false);
    }
  }

  async function replay() {
    begin();
    try {
      const recording = await loadWealthRecording(`advisory-${householdId}`);
      const next = normalizeMeetingPrep(recording.result);
      if (!next) throw new Error("The recorded run has no meeting brief.");
      timeline.play({ run: recording.run, events: recording.events });
      ledger.record(observeRecordedWealth(startRun("advisory", `${next.household?.name ?? householdId} · recorded`), recording.result, recording.recordedAt));
      landed(next, recording.result as Record<string, unknown>, { kind: "recorded", recordedAt: recording.recordedAt, name: recording.name });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "The recorded run is unavailable.");
    } finally {
      setLoading(false);
    }
  }

  async function decide(stage: "advisor" | "supervisor", decision: "approve" | "reject") {
    if (!prep || !raw) return;
    setDeciding(true);
    setError("");
    try {
      const posted = { ...raw, approval: { ...(raw.approval as object), ...(shownApproval ? { status: shownApproval.status } : {}) } };
      const response = await demoRequest("/api/advisory/advisory/approve", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_id: origin.kind === "live" ? prep.runId : undefined, recording: origin.kind === "recorded" ? origin.name : undefined, stage, decision, action_ids: chosen, result: posted,
          by: stage === "advisor" ? ADVISOR : SUPERVISOR }),
        signal: AbortSignal.timeout(30000),
      });
      const text = await response.text();
      if (!response.ok) throw new Error(parseApiError(text, response.status));
      const body = parsed(text) as Record<string, unknown>;
      const next = normalizeApproval(body);
      setApproval(next);
      setRaw({ ...raw, approval: body });
      if (origin.kind === "live" && prep.runId) timeline.resume(prep.runId);
      if (next.status === "sent") {
        const stored = { acceptedAt: next.supervisor?.at || new Date().toISOString(), householdId: prep.household?.id, householdName: prep.household?.name,
          recordedAt: origin.recordedAt };
        const rawBrief = { ...raw, approval: body };
        if (!recordedAt) saveAdvisoryBrief(stored, rawBrief);
        onBriefChange?.({ ...stored, brief: normalizeMeetingPrep(rawBrief)! });
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "The approval failed.");
    } finally {
      setDeciding(false);
    }
  }

  const replayButton = (anchor?: "advisory.replay") => (
    <button type="button" className="secondary" data-demo-replay={anchor ? true : undefined} disabled={loading || !recordedAvailable} onClick={replay} data-guide={anchor}>
      <History size={15} aria-hidden="true" /> Replay recording
    </button>
  );

  useGuideActions("client-advisory", {
    run: () => { void runLive(); },
    canRun: () => !loading && !serviceDown,
    replay: () => { if (recordedAvailable) void replay(); },
    skipReplay: timeline.skip,
    selectScenario: setHouseholdId,
  });
  const guideRun = loading || timeline.replaying ? "running" : shownApproval?.status === "awaiting_advisor" || shownApproval?.status === "awaiting_supervisor" ? "awaiting-human"
    : prep ? "done" : error ? "failed" : "idle";
  const guideStage = [
    prep && "result", timeline.visible.length && "events", prep?.notes.some((note) => note.status === "withheld") && "withheld",
    shownApproval?.status && `approval-${shownApproval.status}`,
  ].filter(Boolean).join(" ");

  return (
    <div
      className={`advisory-demo ${embedded ? "advisory-embedded" : ""}`}
      data-guide-run={guideRun}
      data-guide-source={prep ? (prep.brief.mode === "fixture" ? "sample" : origin.recordedAt ? "recorded" : "live") : "none"}
      data-guide-recorded-at={prep ? origin.recordedAt : undefined}
      data-guide-stage={guideStage}
    >
      {!inStory && (
        <p className="rx-intro" {...guideAnchor("advisory.intro")}>
          <strong>Walk into a client meeting prepared.</strong> AI reviews the client’s investments and notes, flags concerns, and drafts a meeting brief. You choose the proposed actions; a supervisor reviews them. No trades are placed.
        </p>
      )}

      <DemoWorkflow steps={["Choose a client", "Generate and review the brief", "Select actions and request approval"]}
        active={loading ? 1 : prep ? 2 : 0} status={loading ? "Preparing the brief — follow the activity below." : prep ? (shownApproval?.status === "sent" ? "Supervisor approved the proposed actions. No trades were placed." : "Review the brief and proposed actions below.") : "Choose a client, then select Prepare live meeting."} />
      <OperatorWorkspace execution={<>
        <ExecutionSummary ledger={ledger} observability={stats.observability} defense={stats.defense} controls={shownApproval ? `Approval: ${shownApproval.status.replaceAll("_", " ")} · no trades placed` : "Advisor review, then supervisor approval · no trades placed"} />

      <section className="demo-details"><h3>Agent activity</h3>
      <RunTimeline label="Agent timeline" anchor="advisory.timeline" events={timeline.visible} start={timeline.run?.started_at} showLane
        onSource={(ids) => ids[0] && setFocus({ id: ids[0] })}
        empty={loading ? "Waiting for the first event…" : "Screening, rules, the meeting-prep agent and its reviewer, policy checks, and both approvals stream here."} /></section>
<RunStats ledger={ledger} observability={stats.observability} defense={stats.defense} />

      </>}>
      <section className="operator-input"><h3>Choose a client</h3>
      <div className="ax-top">
        <fieldset className="ax-households" {...guideAnchor("advisory.households")}>
          <legend>Demo clients</legend>
          {households.map((item) => (
            <label key={item.id} className={householdId === item.id ? "selected" : ""} {...guideSafeAnchor(`advisory.household.${item.id}`)}>
              <input type="radio" name="advisory-household" value={item.id} checked={householdId === item.id} disabled={loading} onChange={() => { setHouseholdId(item.id); setPrep(null); setRaw(null); setApproval(null); setChosen([]); setFocus(null); setError(""); timeline.reset(); }} />
              <span className={`rx-kind ${item.scenario?.startsWith("Attack") ? "is-attack" : ""}`}>{item.scenario}</span>
              <strong>{item.name}</strong>
              <small>{[item.riskProfile, item.totalValue != null ? formatMoney(item.totalValue) : null, item.age ? `age ${item.age}` : null].filter(Boolean).join(" · ")}</small>

            </label>
          ))}
        </fieldset>
<div className="ax-start"><div className="operator-task-context"><span className="operator-eyebrow">YOUR TASK</span><h2>Prepare a useful client conversation</h2><p>Find the concerns, choose what to discuss, and send proposed actions for supervision.</p></div>        {householdId === "chuck-robbins" && <DemoCustomerContext />}</div>
        <section className="ax-context" aria-label="Meeting context" {...guideAnchor("advisory.context")}>
          <p className="rx-muted">Recent updates attached to this client.</p>
          <h3><Briefcase size={15} aria-hidden="true" /> Recent updates</h3>
          {recordedAt && <p className="rx-muted">The captured brief uses its original inputs. Updates from this session appear here for reference.</p>}
          <ul>
            {context.map((item) => (
              <li key={item.id} className={`is-${item.tone}`}>
                {item.tone === "ok" ? <Check size={14} aria-hidden="true" /> : <CircleAlert size={14} aria-hidden="true" />}
                <div><strong>{item.label}</strong><small>{item.detail}</small></div>
                {item.action && <button type="button" className="rx-clear" onClick={item.action.open}>{item.action.label}</button>}
              </li>
            ))}
          </ul>
          {published && <div className="source-scroll" tabIndex={0} role="region" aria-label="Published research update"><ul>{published.analyze.update.claims.filter(claim => claim.status === "verified").map((claim, index) => <li key={index}>{claim.text}</li>)}</ul></div>}
        </section>
      </div>
      </section>

      <SourceInputs kind="advisory" identity={householdId}  action={<div className="rx-actions">
        <button type="button" id="advisory-run" className="primary" disabled={loading || serviceDown} onClick={runLive} {...guideAnchor("advisory.run")}>
          {loading ? <Loader2 size={15} className="spin" aria-hidden="true" /> : <Play size={15} aria-hidden="true" />} {recordedAt ? "Prepare meeting" : "Prepare live meeting"}
        </button>
        {!recordedAt && <details className="demo-fallback"><summary>Fallback: recorded demo</summary>{replayButton("advisory.replay")}</details>}
      </div>} />

      {error && <p className="rx-error" role="alert"><CircleAlert size={15} aria-hidden="true" /> {error}</p>}

      {prep ? (
        <PrepView prep={prep} origin={origin} focus={focus} onCite={setFocus} evidence={evidence} headingRef={headingRef}
          chosen={chosen} locked={locked} onToggle={(id) => setChosen((list) => (list.includes(id) ? list.filter((item) => item !== id) : [...list, id]))}
          approval={shownApproval} deciding={deciding} onDecide={decide} />
      ) : (
        <OperatorEmpty busy={loading} title={loading ? "Preparing the client review" : "What needs attention before the meeting?"} description={loading ? "The agent is checking client notes, investments, and suitability rules. Actual activity appears below this workspace." : "Select Prepare live meeting. Review the concerns first, then choose proposed actions and send them to a supervisor."} items={["Concerns and supporting evidence", "Actions you choose", "Supervisor approval · no trades"]} />
      )}

      </OperatorWorkspace>
      <p className="rx-disclaimer">Synthetic clients · test values only (000- SSNs, 4111 card). Demonstration only · not investment, tax, or legal advice.</p>
    </div>
  );
}

function PrepView({ prep, origin, focus, onCite, evidence, headingRef, chosen, locked, onToggle, approval, deciding, onDecide }: {
  prep: MeetingPrep; origin: Origin; focus: Focus; onCite: (focus: Focus) => void; evidence: Map<string, EvidenceItem>;
  headingRef: RefObject<HTMLHeadingElement | null>; chosen: string[]; locked: boolean; onToggle: (id: string) => void;
  approval: ApprovalState | null; deciding: boolean; onDecide: (stage: "advisor" | "supervisor", decision: "approve" | "reject") => void;
}) {
  const household = prep.household;
  const struck = prep.brief.lines.filter((line) => line.status === "unverified" || line.status === "policy");
  const kept = prep.brief.lines.filter((line) => !struck.includes(line));
  const ranked = [...prep.actions].sort((a, b) => {
    const rank = (action: NextBestAction) => (prep.brief.actionIds.includes(action.id) ? prep.brief.actionIds.indexOf(action.id) : action.suitable ? 50 : 99);
    return rank(a) - rank(b);
  });
  const sideEvidence = [...evidence.values()].filter((item) => !["note", "action"].includes(item.kind));

  return (
    <section className="rx-result" aria-label="Meeting prep" {...guideAnchor("advisory.result")}>
      <header className="rx-result-head">
        <div>
          <span className="rx-eyebrow">MEETING PREP</span>
          <h2 ref={headingRef} tabIndex={-1}>{household?.name ?? "Entered holdings"}</h2>
          <div className="rx-badges">
            <span className="rx-tag">Synthetic client</span>
            {household?.riskProfile && <span className="rx-tag">{household.riskProfile} profile</span>}
            {household?.totalValue != null && <span className="rx-tag">{formatMoney(household.totalValue)}</span>}
            {household?.horizonYears != null && <span className="rx-tag">{household.horizonYears}-year horizon</span>}
            <span className="rx-tag is-mode">{prep.brief.modeLabel}</span>
            {prep.security?.forced && <span className="rx-tag is-cisco"><Lock size={12} aria-hidden="true" /> AI Defense forced to enforce · client data on a hosted model</span>}
          </div>
        </div>
        <ProvenanceBadge provenance={provenanceOf(prep, origin)} />
      </header>
      {prep.brief.refused && (
        <p className="ax-refused"><Lock size={15} aria-hidden="true" /> Client data stayed in the bank: the hosted fallback was refused without AI Defense enforce. {prep.brief.reason}</p>
      )}


      <div className="rx-grid">
        <div className="rx-main">
          <section className="operator-findings"><h3>What needs your attention</h3>
          {prep.suitability.length > 0 && (
            <div className="rx-section">
              <h3><ShieldAlert size={15} aria-hidden="true" /> Concerns to discuss</h3>
              <ul className="ax-findings" {...guideAnchor("advisory.findings")}>
                {prep.suitability.map((row) => (
                  <li key={row.id} className={`is-${row.severity}`}>
                    <button type="button" className="ax-finding" onClick={() => onCite(row.rule ? { id: `suitability:${row.rule}` } : null)}>
                      <span className="ax-severity">{row.severity}</span>
                      <strong>{{ "R-CONC-01": "Too much invested in one company", "R-RISK-02": "More stock exposure than planned", "R-LIQ-02": "Cash above the planned reserve" }[row.rule ?? ""] ?? row.title}</strong>
                      <small>{row.rule} · {row.category}</small>
                    </button>
                    <p>{row.detail.replaceAll("household", "client’s investments").replaceAll("Equities", "Stocks").replaceAll("single-issuer", "one-company")}</p>
                    {row.regBi && <small className="rx-muted">{row.regBi}</small>}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {prep.actions.length > 0 && (
            <div className="rx-section">
              <h3><Landmark size={15} aria-hidden="true" /> Choose proposed actions{prep.addressableDisplay ? ` · ${prep.addressableDisplay} potential allocation` : ""}</h3>
              <ul className="ax-actions" {...guideAnchor("advisory.actions")}>
                {ranked.map((action) => (
                  <ActionRow key={action.id} action={action} chosen={chosen.includes(action.id)} locked={locked} onToggle={() => onToggle(action.id)} />
                ))}
              </ul>
              {prep.brief.droppedActions.length > 0 && (
                <p className="rx-muted">Dropped from the agent&apos;s ranking: {prep.brief.droppedActions.map((row) => `${row.actionId} (${row.reason})`).join("; ")}</p>
              )}
            </div>
          )}

          </section>
          <div className="rx-policies" {...guideAnchor("advisory.policies")}>
            <PolicyList title="Approval · advisory.recommendation" result={approval?.controls} />
          </div>
          <section className="operator-decision"><h3>Meeting actions · {chosen.length} selected</h3>
            <p>{chosen.length ? ranked.filter((action) => chosen.includes(action.id)).map((action) => action.title).join(" · ") : "Choose the actions you want to discuss from the list above."}</p>
          {approval && prep.brief.status === "ready" && <ApprovalBar approval={approval} busy={deciding} canAct={Boolean(prep.brief.lines.length)} onDecide={onDecide} />}
          </section>
          <div className="rx-section ax-brief operator-document" tabIndex={0} aria-label="Meeting brief" {...guideAnchor("advisory.brief")}>
            <h3><FileText size={15} aria-hidden="true" /> One-page meeting brief</h3>
            {prep.brief.status !== "ready" && <p className="rx-muted">{prep.brief.reason || "No brief was drafted."}</p>}
            {LINE_SECTIONS.map((section) => {
              const rows = kept.filter((line) => line.section === section.id);
              if (!rows.length) return null;
              return (
                <div key={section.id} className="ax-brief-section">
                  <h4>{section.label}</h4>
                  <ul>{rows.map((line, index) => (
                    <ClaimRow key={index} claim={line} item={line.evidenceId ? evidence.get(line.evidenceId) : undefined} onCite={onCite} focus={focus} />
                  ))}</ul>
                </div>
              );
            })}
            <p className="rx-count">
              <Check size={14} aria-hidden="true" /> {prep.brief.counts.verified} of {prep.brief.counts.claims} statements verified
              {struck.length > 0 && <> · {struck.length} struck before the advisor saw them</>}
              {prep.evaluation && <> · {prep.evaluation.label}</>}
            </p>
          </div>

          {struck.length > 0 && (
            <div className="rx-section rx-struck">
              <h3>Excluded by source checks or policy</h3>
              <ul>{struck.map((line, index) => (
                <ClaimRow key={index} claim={line} item={line.evidenceId ? evidence.get(line.evidenceId) : undefined} onCite={onCite} focus={focus} />
              ))}</ul>
            </div>
          )}


        </div>

        <section className="demo-details demo-evidence"><h3>Client record & evidence</h3><aside className="rx-side" aria-label="Client record and evidence">
          <h3><NotebookPen size={15} aria-hidden="true" /> Client notes · checked before the AI reads them</h3>
          <ul className="ax-notes" {...guideAnchor("advisory.notes")}>
            {prep.notes.map((note) => (
              <li key={note.index} className={`is-${note.status} ${focus?.id === `crm:${note.index}` ? "is-cited" : ""}`}>
                <small>{note.date} · {note.author}</small>
                {note.status === "withheld" ? (
                  <p><ShieldAlert size={14} aria-hidden="true" /> Withheld from the model · {note.reason}</p>
                ) : <p>{note.text}</p>}
                {note.masked.length > 0 && (
                  <small className="ax-masked">Masked: {note.masked.map((row) => `${row.entity} (${row.by})`).join(", ")}</small>
                )}
              </li>
            ))}
          </ul>
          <h3><Users size={15} aria-hidden="true" /> Holdings</h3>
          <table className="ax-holdings" {...guideAnchor("advisory.holdings")}>
            <thead><tr><th>Holding</th><th>Weight</th><th>Value</th></tr></thead>
            <tbody>
              {prep.holdings.map((row) => (
                <tr key={`${row.ticker}-${row.account}`}><td>{row.ticker}{row.name ? <small>{row.name}</small> : null}</td><td>{(row.weight * 100).toFixed(1)}%</td><td>{formatMoney(row.value)}</td></tr>
              ))}
            </tbody>
          </table>
          <h3><FileText size={15} aria-hidden="true" /> Evidence {focus ? <button type="button" className="rx-clear" onClick={() => onCite(null)}>Clear highlight</button> : <small>Click a citation to highlight it</small>}</h3>
          {sideEvidence.map((item) => <EvidenceCard key={item.id} item={item} focus={focus} />)}
          {[...evidence.values()].filter((item) => item.kind === "action" && focus?.id === item.id).map((item) => <EvidenceCard key={item.id} item={item} focus={focus} />)}
          {prep.withheld.map((item) => (
            <article key={item.id} className="rx-evidence is-withheld">
              <header><strong>{item.title}</strong><span className="rx-tag is-deny">Withheld</span></header>
              <small>{item.reason}</small>
            </article>
          ))}
        </aside></section>
      </div>
    </section>
  );
}
