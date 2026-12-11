"use client";

import { isAssistantDemo } from "../assistants/profiles";

import { readStored, writeStored, appStorageKey } from "./storage.ts";


import { Activity as WorkspaceActivity, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, lazy, Suspense, type ComponentProps, type KeyboardEvent as ReactKeyboardEvent } from "react";
import DemoCustomerContext from "../../verticals/fsi/DemoCustomerContext";
const CompanyBriefing = lazy(() => import("../../demos/company-briefing/ui/CompanyBriefing"));
import { vulnerabilityStory } from "../../demos/code-vulnerability/narrative.ts";
import ArchitectureMap from "../ArchitectureMap";
import CapacityPlanning from "../CapacityPlanning";
import StudioSettings from "../StudioSettings";
import InferenceIndicator from "../InferenceIndicator";
import DemoNarrativeLayout from "../DemoNarrative";
import { demoNarratives } from "../demo-narratives";
import { ControlsPage, HelpDrawer, PresenterBar, ServiceBell, TelemetryPage } from "../StudioShell";
import { PRESENTER_PATH, createPresenterSessionId, openPresenterWindow, type PresenterCommand, type PresenterState } from "../presenter/channel";
import { usePresenterLink } from "../presenter/usePresenterLink";
const PresenterConsole = lazy(() => import("../presenter/PresenterConsole"));
import { presenterNotes } from "../presenter-notes";
import { momentReady, platformSummary, presenterStatus, useStudioStatus, type StudioStatus, type Tone } from "../studio-status";
import { StudioNavContext, useStudioNav, USE_CASE_TABS, type UseCaseTab as CaseTab } from "../studio-nav";
import { IllustrativeRunStats, type ObservedRun } from "../RunStats";
import { PlanningRunContext } from "../planning-evidence";
import { setTheme, useTheme } from "../theme";
import { loadCompanyProfile, type StoredCompanyProfile } from "../../verticals/fsi/company-profile";
import { loadResearchNote, switcherContextLabel, type StoredResearchNote } from "../../verticals/fsi/wealth/research-note";
import { loadAdvisoryBrief, type StoredAdvisoryBrief } from "../../demos/client-advisory/ui/advisory-brief";
import { GuidedTourProvider, useGuide, useGuideControls, useGuideHost, type GuideControl } from "../guide/GuidedTour";
import { guideAnchor } from "../guide/anchors";
import { LIFECYCLE_TOUR_ID, TOURS, mainTourFor } from "../guide/tours";
import type { LucideIcon } from "lucide-react";
import {
  Activity,
  ArrowDown,
  ArrowLeft,
  ArrowRight,
  ArrowUp,
  ArrowUpRight,
  BrainCircuit,
  Building2,
  Check,
  ChevronDown,
  CircleGauge,
  CircleHelp,
  Compass,
  Grid2X2,
  Home,
  Library,
  Menu,
  Moon,
  Network,
  PanelLeftClose,
  PanelLeftOpen,
  Play,
  Plus,
  Radio,
  Search,
  ServerCog,
  Settings2,
  Shield,
  ShieldCheck,
  Sparkles,
  Sun,
  Trash2,
  Workflow,
  X,
} from "lucide-react";

import { useRouter } from "next/navigation";
import Link from "next/link";
import { useStudioLocation } from "./location";
import { apps, appById, appForDemo } from "../../config/apps.ts";
import { lifecycleStory } from "../../verticals/fsi/stories.ts";
import { allUseCases, resolvedCatalogForApp, iconFor, type UseCase, type Category } from "./catalog";
import { useCaseFrames, type UseCaseFrame } from "./frames";
import { parseStudioRoute, studioPath as bundledStudioPath, type StudioView as View } from "./route";
import { AppHome, EmptyApp } from "./AppHome";
import DemoWorkspace from "./workspaces";
import EmulatedWorkspace, { hasEmulatedDemo } from "./emulated-workspaces";
import { useEmulatedValue } from "../run/EmulatedSession";
import IllustrativeDecisions from "./IllustrativeDecisions";
import KeepAliveWorkspace from "./KeepAliveWorkspace";
import "./studio-apps.css";
import { ContentReview, ContentStatus, StudioContentProvider, useStudioContent, useContentAudience, withModule } from "./content/ContentProvider";
import ExternalWorkspace from "./content/ExternalWorkspace";
import { contentNarrative, contentPresenter, frameFor } from "./content/presentation";
const useCases = allUseCases;

export const storySteps = lifecycleStory.steps.map(step => ({ ...step, icon: iconFor(step.iconKey) }));

/** Present mode's three acts for a moment, falling back to the frame's copy, then what is live right now. */
function presenterTalk(item: UseCase, status: StudioStatus | null) {
  const note = contentPresenter(item.content?.presenter) ?? presenterNotes[item.id];
  const frame = frameFor(item);
  return [
    { label: "Problem", text: note?.problem ?? frame.transformation.friction },
    { label: "AI changes", text: note?.ai ?? frame.transformation.aiShift },
    { label: "Cisco value", text: note?.cisco ?? frame.transformation.humanControl },
    ...(note?.lifecycle ? [{ label: "In the story", text: note.lifecycle }] : []),
    { label: "Right now", text: item.content && !item.content.nativeDemoId ? "External application. Execution readiness and integration delivery are unreported to Studio." : presenterStatus(status, item.id, Boolean(frame.liveExperience)) },
  ];
}

/** Wall-clock time for presenter timers, read only in event handlers. */
const clock = () => Date.now();

/** What the presenter does if this moment's live dependency fails, from the modes the moment actually has. */
function presenterFallback(item: UseCase, appId: string | null, status: StudioStatus | null) {
  if (item.content && !item.content.nativeDemoId) return "External application: Studio cannot replace it. Return to the story builder and present the next moment.";
  if (!useCaseFrames[item.id]?.liveExperience) return "Nothing here depends on a live service. Present it as a proposed workflow with illustrative data.";
  if (status?.mode === "emulated" || status?.mode === "preview") return "Live services are off in this Studio, so this moment plays captured or recorded evidence. Say so when you show results.";
  if (hasEmulatedDemo(appId, item.id)) return "Switch the workspace to Emulated and say the responses were captured from a Live run. Model calls, inspections and trace export do not run during playback.";
  return "Replay the labelled recording from the workspace's recording menu and say it is a recorded run, not this session's execution.";
}

const baseNavItems: { id: View; label: string; icon: LucideIcon }[] = [
  { id: "overview", label: "Overview", icon: Home },
  { id: "briefing", label: "Company briefing", icon: Building2 },
  { id: "library", label: "Use case library", icon: Library },
  { id: "stories", label: "Story builder", icon: Workflow },
  { id: "settings", label: "Studio settings", icon: Settings2 },
];

const shellPages: { id: View; label: string; icon: LucideIcon }[] = [
  { id: "controls", label: "Controls", icon: Shield },
  { id: "telemetry", label: "Telemetry", icon: Activity },
];

const COLLAPSED_KEY = "fsi-studio.sidebar-collapsed";
const OUTLINE_MINUTES: Record<string, number> = { "kyc-processing": 3, "fraud-modeling": 6, "sar-support": 5, "client-advisory": 5 };

type Solution = "AI Defense" | "Splunk observability" | "AI Infrastructure";
const SOLUTIONS: Solution[] = ["AI Defense", "Splunk observability", "AI Infrastructure"];
const solutionOf = (name: string): Solution | null =>
  name.includes("AI Defense") ? "AI Defense" : name.includes("AI Infrastructure") ? "AI Infrastructure" : /Splunk|Galileo/.test(name) ? "Splunk observability" : null;

type LiveExperience = NonNullable<UseCaseFrame["liveExperience"]>;
type SessionMode = "live" | "emulated";
type DemoContext = Pick<ComponentProps<typeof DemoWorkspace>, "companyProfile" | "onCompanyProfileChange" | "researchNote" | "onResearchNoteChange" | "advisoryBrief" | "onAdvisoryBriefChange">;

function changeMode(mode: SessionMode) {
  const url = new URL(window.location.href);
  url.searchParams.set("mode", mode);
  window.history.pushState(window.history.state, "", url);
  window.dispatchEvent(new Event("studio:navigate"));
}

/** Catalog maturity is independent of live-service readiness and replay availability. */
function liveExperienceStatus(useCaseId: string, experience: UseCaseFrame["liveExperience"], status: StudioStatus | null): { label: string; tone: Tone; title: string } {
  const stage = useCases.find((item) => item.id === useCaseId)?.stage;
  if (stage === "Planned" || !experience) return { label: "Planned", tone: "amber", title: "Planned experience; illustrative example only, with no live service or measured results" };
  const { ready, reason } = momentReady(status, useCaseId, true);
  if (!ready && useCases.find(item => item.id === useCaseId)?.emulated) return { label: "Emulated available", tone: "blue", title: `${reason}. Open the captured walkthrough without starting the service.` };
  return { label: ready ? "Ready" : "Live unavailable", tone: ready ? "mint" : "blue", title: `${reason}.${useCaseId === "code-vulnerability" ? " Live analysis uses the configured model." : " Recorded fallback available."}` };
}

/** Each demo's section and the control its header CTA should focus. */
const FOCUS_TARGETS: Record<LiveExperience, { section: string; control: string }> = {
  intake: { section: "assistant-demo", control: "textarea[aria-label=Question]" },
  maintenance: { section: "assistant-demo", control: "textarea[aria-label=Question]" },
  shopping: { section: "assistant-demo", control: "textarea[aria-label=Question]" },
  knowledge: { section: "assistant-demo", control: "textarea[aria-label=Question]" },
  constituent: { section: "assistant-demo", control: "textarea[aria-label=Question]" },
  banking: { section: "banking-experience", control: ".chat-composer input" },
  fraud: { section: "fraud-experience", control: "#triage-queue" },
  briefing: { section: "briefing-experience", control: "#company-briefing-query" },
  research: { section: "research-experience", control: "#research-run" },
  advisory: { section: "advisory-experience", control: "input[name='advisory-household']:checked" },
  interbank: { section: "interbank-experience", control: "#interbank-kickoff" },
  sar: { section: "sar-experience", control: "#sar-investigate" },
  vulnerability: { section: "vulnerability-experience", control: "#vulnerability-run" },
};
const FOCUSABLE = "input, select, textarea, button, [href], [tabindex]:not([tabindex='-1'])";

const focusable = (element: Element | null): element is HTMLElement =>
  element instanceof HTMLElement && !element.matches(":disabled, [aria-disabled='true']") && element.getClientRects().length > 0;

/** Scrolls to the demo and focuses its first control, or the first enabled control when that one is disabled. */
function focusLiveExperience(experience: LiveExperience) {
  const target = FOCUS_TARGETS[experience];
  const section = Array.from(document.querySelectorAll<HTMLElement>(`#${target.section}`)).find(element => element.getClientRects().length > 0);
  if (!section) return;
  section.scrollIntoView({ behavior: "smooth" });
  const preferred = section.querySelector(target.control);
  const control = focusable(preferred) ? preferred : Array.from(section.querySelectorAll(FOCUSABLE)).find(focusable);
  control?.focus({ preventScroll: true });
}

/** Brings the tab row back below the top bar when a switch left it scrolled off screen. */
function scrollTabsIntoView(tablist: HTMLElement | null) {
  if (!tablist) return;
  const topbar = document.querySelector(".topbar")?.getBoundingClientRect().bottom ?? 0;
  const top = tablist.getBoundingClientRect().top;
  if (top < topbar) window.scrollTo({ top: Math.max(0, window.scrollY + top - topbar - 12), behavior: "instant" });
}

function CiscoMark() {
  return (
    <span className="cisco-mark" aria-hidden="true">
      {[7, 12, 17, 11, 7, 13, 8].map((height, index) => (
        <span key={index} style={{ height }} />
      ))}
    </span>
  );
}

function StatusDot({ tone = "mint" }: { tone?: "mint" | "blue" | "violet" | "amber" }) {
  return <span className={`status-dot ${tone}`} aria-hidden="true" />;
}

function UseCaseCard({ useCase, onOpen, status }: { status: StudioStatus | null; useCase: UseCase; onOpen: (item: UseCase, mode?: SessionMode) => void }) {
  const Icon = useCase.icon;
  const { appId } = useStudioNav();
  const developmentStage = useCase.stage === "Interactive" ? null : useCase.stage;
  const availability = useCase.content && !useCase.content.nativeDemoId ? { label: "External workspace", tone: "amber" as Tone, title: "Runtime readiness is reported by the external application." } : liveExperienceStatus(useCase.id, useCaseFrames[useCase.id]?.liveExperience, status);
  const guide = useGuideControls();
  const tour = mainTourFor(useCase.id);

  return (
    <article
      className={`use-case-card accent-${useCase.accent}${developmentStage ? " in-development" : ""}`}
    >
      <div className="card-topline">
        <span className="category-label">{useCase.category}</span>
        <span className="stage-label" title={availability.title}><StatusDot tone={availability.tone} />{availability.label}</span>
      </div>
      <div className="use-case-heading">
        <span className="use-case-icon"><Icon size={21} strokeWidth={1.8} /></span>
        <div>
          <span className="signal-label">{useCase.signal}</span>
          <h3>{useCase.title}</h3>
        </div>
      </div>
      <p>{useCase.description}{useCase.credit ? <>{" "}<a href={useCase.credit.href} target="_blank" rel="noreferrer">{useCase.credit.label}</a></> : null}</p>
      <div className="outcome-row">
        <ArrowUpRight size={15} />
        <span>{useCase.outcome}</span>
      </div>
      <div className="solution-pills" aria-label="Supporting Cisco solutions">
        {useCase.solutions.map((solution) => <span key={solution}>{solution}</span>)}
      </div>
      <div className="case-card-footer">
        <button type="button" className="card-action" aria-label={`Open ${useCase.title} experience${developmentStage ? `, ${developmentStage.toLowerCase()}` : ""}`} onClick={() => onOpen(useCase)}>
          Explore AI experience <ArrowRight size={16} />
        </button>
        {tour && guide && (
          <button type="button" className="card-guide" aria-label={`Guided: ${useCase.title}`} {...guideAnchor(`library.guide.${useCase.id}`)} onClick={() => guide.start(tour.id, { cut: true, emulated: hasEmulatedDemo(appId, useCase.id) })}>
            <Compass size={14} aria-hidden="true" /> Guided
          </button>
        )}
      </div>
      {developmentStage && <div className="card-dev-overlay"><span>{developmentStage}</span></div>}
    </article>
  );
}

function PlatformRail() {
  const capabilities = [
    {
      title: "Cisco AI Defense",
      label: "Runtime protection",
      description: "Policy, model, and data protection across each AI interaction.",
      icon: ShieldCheck,
      tone: "blue" as const,
    },
    {
      title: "Splunk Agent Observability",
      label: "End-to-end visibility",
      description: "Trace agent actions, tool calls, latency, quality, and outcomes.",
      icon: Activity,
      tone: "violet" as const,
    },
    {
      title: "Cisco AI Infrastructure",
      label: "Built to scale",
      description: "Secure compute, networking, and operations for AI workloads.",
      icon: ServerCog,
      tone: "mint" as const,
    },
  ];
  const mapped = useCases.filter((item) => new Set(item.solutions.map(solutionOf).filter(Boolean)).size >= 2).length;

  return (
    <aside className="platform-rail">
      <div className="rail-heading">
        <div>
          <span className="eyebrow">PLATFORM CONTROL PLANE</span>
          <h2>Cisco platform</h2>
        </div>
        <span className="live-chip">Architecture mapping</span>
      </div>
      <p className="rail-intro">Security, observability, and infrastructure mapped to each demo.</p>
      <div className="capability-list">
        {capabilities.map((capability, index) => {
          const Icon = capability.icon;
          return (
            <div className="capability-row" key={capability.title}>
              <div className={`capability-icon ${capability.tone}`}><Icon size={18} /></div>
              <div className="capability-copy">
                <span>{capability.label}</span>
                <strong>{capability.title}</strong>
                <p>{capability.description}</p>
              </div>
              <span className="capability-index">0{index + 1}</span>
            </div>
          );
        })}
      </div>
      <div className="rail-footer">
        <div className="coverage-ring"><span>{mapped}/{useCases.length}</span><small>mapped</small></div>
        <div><strong>Platform coverage</strong><p>{mapped} of {useCases.length} demos map to two or more Cisco capabilities. Architecture mapping, not a measured deployment.</p></div>
      </div>
    </aside>
  );
}

function StoryMap() {
  return (
    <div className="story-map">
      {storySteps.map((step, index) => {
        const Icon = step.icon;
        return (
          <div className="story-segment" key={step.title}>
            <div className={`story-node ${step.color}`}>
              <span className="node-number">0{index + 1}</span>
              <Icon size={22} />
            </div>
            <div className="story-label">
              <strong>{step.title}</strong>
              <span>{step.label}</span>
            </div>
            {index < storySteps.length - 1 && <div className="story-connector"><span /></div>}
          </div>
        );
      })}
    </div>
  );
}

type ExampleStats = { observability: { label: string; value: string }[]; defense: { label: string; value: string }[] };
const exampleDefense = (checks: number, blocked: number) => [
  { label: "Inspections", value: String(checks) }, { label: "Blocked", value: String(blocked) }, { label: "Errors", value: "0" }, { label: "Event IDs", value: String(checks) },
];
const ILLUSTRATIVE_STATS: Record<string, ExampleStats> = {
  "kyc-processing": {
    observability: [{ label: "LLM calls", value: "6" }, { label: "Tool calls", value: "9" }, { label: "Input tokens", value: "14.2k" }, { label: "Output tokens", value: "1.8k" }, { label: "Latency", value: "18 s" }],
    defense: exampleDefense(4, 0),
  },
  "transaction-llm": {
    observability: [{ label: "LLM calls", value: "3" }, { label: "Tool calls", value: "4" }, { label: "Input tokens", value: "5.6k" }, { label: "Output tokens", value: "620" }, { label: "Latency", value: "7 s" }],
    defense: exampleDefense(2, 0),
  },
};

function UseCaseWorkspace({
  useCase,
  inStory,
  onBack,
  onAdd,
  companyProfile,
  onCompanyProfileChange,
  researchNote,
  onResearchNoteChange,
  advisoryBrief,
  onAdvisoryBriefChange,
  status,
  routeTab,
  routeMode,
  emulatedContext,
  active,
  onTabChange,
}: {
  useCase: UseCase;
  inStory: boolean;
  onBack: () => void;
  onAdd: () => void;
  companyProfile: StoredCompanyProfile | null;
  onCompanyProfileChange: (profile: StoredCompanyProfile | null) => void;
  researchNote: StoredResearchNote | null;
  onResearchNoteChange: (note: StoredResearchNote | null) => void;
  advisoryBrief: StoredAdvisoryBrief | null;
  onAdvisoryBriefChange: (brief: StoredAdvisoryBrief | null) => void;
  status: StudioStatus | null;
  active: boolean;
  routeTab?: CaseTab;
  routeMode?: SessionMode;
  emulatedContext: DemoContext;
  onTabChange?: (tab: CaseTab) => void;
}) {
  const audience = useContentAudience();
  const content = useCase.content;
  const frame = frameFor(useCase);
  const external = Boolean(content && !content.nativeDemoId);
  const navigation = useStudioNav();
  const appId = navigation.appId ?? "fsi";
  const hasCapture = hasEmulatedDemo(appId, useCase.id);
  const preview = status?.mode === "preview";
  const requestedMode = !hasCapture ? "live" : !frame.liveExperience || preview ? "emulated"
    : routeMode ?? (status ? "live" : null);
  const [lastMode, setLastMode] = useState<SessionMode | null>(requestedMode);
  const mode = active ? requestedMode : lastMode;
  const [visitedModes, setVisitedModes] = useState<SessionMode[]>([]);
  useEffect(() => {
    if (!mode || !active) return;
    const frame = requestAnimationFrame(() => {
      setLastMode(mode);
      setVisitedModes(previous => previous.includes(mode) ? previous : [...previous, mode]);
    });
    return () => cancelAnimationFrame(frame);
  }, [active, mode]);
  const nativeNarrative = useCase.id === "code-vulnerability" ? vulnerabilityStory : demoNarratives[useCase.id];
  const narrative = contentNarrative(content, audience) ?? nativeNarrative;
  const liveStatus = external ? { label: "External workspace", tone: "amber" as Tone, title: "Execution and integrations are reported by the owning application." } : liveExperienceStatus(useCase.id, frame.liveExperience, status);
  const Icon = useCase.icon;
  const [selectedRow, setSelectedRow] = useState(0);
  const row = frame.rows[selectedRow];
  // The frame's workbench copy describes its first queue item; other items show their queue fields.
  const workbench = selectedRow === 0 || !row
    ? { title: frame.workbenchTitle, summary: frame.workbenchSummary, evidence: frame.evidence }
    : { title: row.name, summary: `${row.stage}: ${row.signal}.`, evidence: [row.stage, row.signal, `Status: ${row.status}`] };
  const scrollTo = (id: string) => document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" });

  // Panels stay mounted so runs and diagrams survive tab switches.
  // The explorer mounts on first open, when it can measure.
  const [tab, setTab] = useState<CaseTab>(routeTab ?? "demo");
  const [architectureOpened, setArchitectureOpened] = useState(routeTab === "architecture");
  const [capacityOpened, setCapacityOpened] = useState(routeTab === "capacity");
  const [planningRun, setPlanningRun] = useState<ObservedRun>();
  const tabScroll = useRef<Partial<Record<CaseTab, number>>>({});
  const revealTabs = useRef(false);
  const shownTab = useRef<CaseTab>("demo");
  const tablistRef = useRef<HTMLDivElement>(null);
  const selectTab = (next: CaseTab, options: { reveal?: boolean; syncUrl?: boolean } = {}) => {
    if (options.syncUrl !== false) onTabChange?.(next);
    revealTabs.current = Boolean(options.reveal);
    if (next === "architecture") setArchitectureOpened(true);
    if (next === "capacity") setCapacityOpened(true);
    if (next === tab) {
      if (options.reveal) scrollTabsIntoView(tablistRef.current);
      return;
    }
    tabScroll.current[tab] = window.scrollY;
    setTab(next);
  };
  const selectTabRef = useRef(selectTab);
  useLayoutEffect(() => { selectTabRef.current = selectTab; });
  useEffect(() => {
    if (!routeTab) return;
    const frame = requestAnimationFrame(() => selectTabRef.current(routeTab, { syncUrl: false }));
    return () => cancelAnimationFrame(frame);
  }, [routeTab]);
  useLayoutEffect(() => {
    if (shownTab.current === tab) return;
    shownTab.current = tab;
    const saved = tabScroll.current[tab];
    if (revealTabs.current || saved === undefined) scrollTabsIntoView(tablistRef.current);
    else window.scrollTo({ top: saved, behavior: "instant" });
    revealTabs.current = false;
  }, [tab]);
  const onTabKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    const index = USE_CASE_TABS.findIndex(({ id }) => id === tab);
    const next = event.key === "ArrowRight" ? USE_CASE_TABS[(index + 1) % USE_CASE_TABS.length].id
      : event.key === "ArrowLeft" ? USE_CASE_TABS[(index + USE_CASE_TABS.length - 1) % USE_CASE_TABS.length].id
      : event.key === "Home" ? USE_CASE_TABS[0].id
      : event.key === "End" ? USE_CASE_TABS[USE_CASE_TABS.length - 1].id
      : null;
    if (!next) return;
    event.preventDefault();
    selectTab(next);
    document.getElementById(`case-tab-${next}`)?.focus({ preventScroll: true });
  };
  useGuideHost(useCase.id, tab, (next) => selectTab(next), active);
  const startPrimaryAction = () => {
    const run = () => {
      const replay = document.querySelector<HTMLElement>("#case-panel-demo [data-demo-replay]");
      if (replay) { replay.scrollIntoView({ behavior: "smooth", block: "center" }); replay.focus({ preventScroll: true }); replay.click(); }
      else if (frame.liveExperience) focusLiveExperience(frame.liveExperience);
      else scrollTo("illustrative-experience");
    };
    if (tab === "demo") { run(); return; }
    selectTab("demo");
    requestAnimationFrame(run);
  };

  return (
    <div className="case-frame-page">
      <button className="case-back-button" onClick={onBack}><ArrowLeft size={15} /> Back to library</button>

      <header className="case-frame-heading">
        <div className="case-title-lockup">
          <span className={`case-title-icon ${useCase.accent}`}><Icon size={24} /></span>
          <div>
            <span className="eyebrow">{useCase.category}</span>
            <h1>{useCase.title}</h1>
            <p>{useCase.description}{useCase.credit ? <>{" "}<a href={useCase.credit.href} target="_blank" rel="noreferrer">{useCase.credit.label}</a></> : null}</p>
          </div>
        </div>
        <div className="heading-actions">
          {hasCapture && frame.liveExperience ? (
            <button type="button" className="demo-mode-switch" role="switch" aria-label="Emulated mode" aria-checked={mode === "emulated"}
              disabled={preview || !mode} title={preview ? "Live is available in normal Studio" : "Switch between Live and Emulated"}
              onClick={() => changeMode(mode === "emulated" ? "live" : "emulated")} {...guideAnchor("case.status")}>
              <span>Live</span><span>Emulated</span>
            </button>
          ) : <span className="prototype-chip live-status-chip" title={mode === "emulated" ? "Emulated demo" : liveStatus.title} {...guideAnchor("case.status")}><StatusDot tone={mode === "emulated" ? "violet" : liveStatus.tone} /> {mode === "emulated" ? "Emulated" : liveStatus.label}</span>}
          {appId !== "fsi" && <button className="secondary-button" onClick={onAdd}>{inStory ? <><Check size={16} /> In story</> : <><Plus size={16} /> Add to story</>}</button>}
          {!external && !frame.liveExperience && <button className="primary-button" onClick={startPrimaryAction}>Review example <ArrowRight size={16} /></button>}
        </div>
      </header>

      <PlanningRunContext.Provider value={setPlanningRun}>
      <DemoNarrativeLayout narrative={narrative}>
      <div className="case-tab-row" {...guideAnchor("case.tabs")}>
      <div className="case-tabs" role="tablist" aria-label={`${useCase.title} views`} ref={tablistRef}>
        {USE_CASE_TABS.map(({ id, label }) => (
          <button
            key={id}
            id={`case-tab-${id}`}
            type="button"
            role="tab"
            aria-selected={tab === id}
            aria-controls={`case-panel-${id}`}
            tabIndex={tab === id ? 0 : -1}
            onClick={() => selectTab(id)}
            onKeyDown={onTabKeyDown}
            {...(id === "architecture" ? guideAnchor("case.tab.architecture") : id === "capacity" ? guideAnchor("case.tab.capacity") : {})}
          >
            {label}
          </button>
        ))}
      </div>
      <CaseGuideActions caseId={useCase.id} />
      </div>

      <div className="case-tabpanel" id="case-panel-demo" role="tabpanel" aria-labelledby="case-tab-demo" hidden={tab !== "demo"}>
      {external && content && <ExternalWorkspace entry={content} />}
      {frame.liveExperience && (["live", "emulated"] as const).map(kind => {
        if (kind !== mode && !visitedModes.includes(kind)) return null;
        const shown = kind === mode;
        const context = kind === "emulated" ? emulatedContext : { companyProfile, onCompanyProfileChange, researchNote, onResearchNoteChange, advisoryBrief, onAdvisoryBriefChange };
        const workspace = <DemoWorkspace workspaceKey={frame.liveExperience!} inStory={inStory} onBack={onBack} onAdd={onAdd} {...context} />;
        return <WorkspaceActivity key={kind} mode={shown ? "visible" : "hidden"}>
          <div data-demo-mode={kind}>
            <StudioNavContext.Provider value={{ ...navigation, active: active && shown, emulated: kind === "emulated" }}>
              {kind === "emulated" ? <EmulatedWorkspace id={useCase.id} appId={appId}>{workspace}</EmulatedWorkspace> : workspace}
            </StudioNavContext.Provider>
          </div>
        </WorkspaceActivity>;
      })}

      {!external && !frame.liveExperience ? <>
      <div className="experience-label" id="illustrative-experience" {...guideAnchor("kyc.label")}>
        <div><span className="eyebrow">ILLUSTRATIVE EXPERIENCE</span><h2>How the use case could appear</h2></div>
        <span>{hasCapture ? "Emulated · proposed workflow and illustrative data" : "Frontend and data are prototype-only"}</span>
      </div>

      <section className="case-metrics" aria-label={`${useCase.title} summary metrics`} {...guideAnchor("kyc.metrics")}>
        {frame.metrics.map((metric, index) => (
          <article key={metric.label}>
            <span>0{index + 1}</span>
            <p>{metric.label}</p>
            <strong>{metric.value}</strong>
            <small>{metric.detail} · Illustrative</small>
          </article>
        ))}
      </section>

      <div className="case-workspace-grid">
        <section className="case-queue-panel" {...guideAnchor("kyc.queue")}>
          <div className="case-panel-heading">
            <div><span className="eyebrow">WORK QUEUE</span><h2>Priority items</h2></div>
          </div>
          <div className="case-table" role="grid" aria-label={`${useCase.title} priority work queue`}>
            <div className="case-table-header" role="row">
              <span role="columnheader">Item</span><span role="columnheader">Stage</span><span role="columnheader">Signal</span><span role="columnheader">Status</span><span />
            </div>
            {frame.rows.map((item, index) => (
              <button className={`case-table-row${index === selectedRow ? " selected" : ""}`} role="row" aria-selected={index === selectedRow} key={item.name} onClick={() => setSelectedRow(index)}>
                <strong role="gridcell">{item.name}</strong>
                <span role="gridcell">{item.stage}</span>
                <span role="gridcell">{item.signal}</span>
                <em className={item.tone} role="gridcell"><StatusDot tone={item.tone === "ready" ? "mint" : item.tone === "review" ? "amber" : "violet"} />{item.status}</em>
                <ArrowRight size={15} />
              </button>
            ))}
          </div>
          <div className="queue-footer"><span>Showing highest-priority items · select one to review it</span></div>
        </section>

        <aside className="ai-workbench-panel" {...guideAnchor("kyc.workbench")}>
          <div className="workbench-heading">
            <span className="workbench-icon"><BrainCircuit size={19} /></span>
            <div><span className="eyebrow">AI-ASSISTED REVIEW</span><h2>{frame.workbenchLabel}</h2></div>
            <span className="trace-chip"><Activity size={12} /> Example trace</span>
          </div>
          <div className="workbench-body">
            <span className="workbench-kicker">SELECTED ITEM</span>
            <h3>{workbench.title}</h3>
            <p>{workbench.summary}</p>
            <div className="evidence-list">
              {workbench.evidence.map((item) => <span key={item}><Check size={13} />{item}</span>)}
            </div>
            <div className="workbench-recommendation"><Sparkles size={16} /><div><small>SUGGESTED ACTION</small><strong>{frame.primaryAction}</strong></div></div>
          </div>
          <div className="workbench-actions">
            {hasCapture && <IllustrativeDecisions key={selectedRow} appId={appId} demoId={useCase.id} row={selectedRow} />}
            <button className="secondary-button" onClick={() => selectTab("architecture", { reveal: true })}><Network size={15} /> View evidence in the architecture</button>
          </div>
        </aside>
      </div>

      <IllustrativeRunStats {...(ILLUSTRATIVE_STATS[useCase.id] ?? ILLUSTRATIVE_STATS["transaction-llm"])} />

      </> : null}
      </div>

      <div className="case-tabpanel" id="case-panel-architecture" role="tabpanel" aria-labelledby="case-tab-architecture" hidden={tab !== "architecture"}>
        {architectureOpened && (external ? <section className="studio-external-workspace"><h2>Architecture unavailable</h2><p>This content package supplies an external workspace. Its implementation architecture is maintained by the owning application.</p></section> : <div id="architecture-explorer"><ArchitectureMap key={useCase.id} caseId={useCase.id} title={useCase.title} frame={frame} /></div>)}
      </div>
      <div className="case-tabpanel" id="case-panel-capacity" role="tabpanel" aria-labelledby="case-tab-capacity" hidden={tab !== "capacity"}>
        {capacityOpened && <CapacityPlanning useCaseId={useCase.id} title={useCase.title} objective={useCase.outcome} run={planningRun} />}
      </div>
      </DemoNarrativeLayout>
      </PlanningRunContext.Provider>
    </div>
  );
}

/** The workspace's tour launcher; kept apart so a step change re-renders only these buttons. */
function CaseGuideActions({ caseId }: { caseId: string }) {
  const guide = useGuide();
  const caseTour = mainTourFor(caseId);
  if (!caseTour || !guide) return null;
  const resumable = guide.saved?.tourId === caseTour.id && !guide.active
    ? caseTour.steps.findIndex((step) => step.id === guide.saved?.stepId) : -1;
  return (
    <div className="case-guide-actions">
      {resumable > 0 ? <button type="button" className="case-guide-resume" onClick={() => guide.start(caseTour.id, { stepId: guide.saved?.stepId, resume: true })}>Resume at step {resumable + 1}</button> : null}
      <button type="button" className="case-guide-button" {...guideAnchor("guide.launch")} aria-keyshortcuts="G" onClick={() => guide.start(caseTour.id, { cut: true })}>
        <Compass size={16} aria-hidden="true" /> Guided overview
      </button>
      <button type="button" className="case-guide-resume" onClick={() => guide.start(caseTour.id)}>Full walkthrough</button>
    </div>
  );
}

/** The presenter bar, with "Guide this moment" when the moment has a tour, linked to the presenter view window. */
function GuidedPresenterBar({ caseId, presenterSessionId, presenterState, onGoto, ...props }: Parameters<typeof PresenterBar>[0] & { caseId: string; presenterSessionId: string; presenterState: Omit<PresenterState, "canGuide" | "guiding">; onGoto: (index: number) => void }) {
  const guide = useGuide();
  const tour = mainTourFor(caseId);
  const guiding = Boolean(guide?.active);
  const onGuide = tour && guide ? () => (guiding ? guide.exit() : guide.start(tour.id, { cut: true })) : undefined;
  const consoleConnected = usePresenterLink(presenterSessionId, { ...presenterState, canGuide: Boolean(onGuide), guiding }, (command: PresenterCommand, index?: number) => {
    if (command === "next") props.onNext();
    else if (command === "prev") { if (props.index > 0) props.onPrev(); }
    else if (command === "exit") props.onExit();
    else if (command === "guide") onGuide?.();
    else if (command === "goto" && typeof index === "number") onGoto(index);
  });
  return (
    <PresenterBar
      {...props}
      guiding={guiding}
      onGuide={onGuide}
      consoleConnected={consoleConnected}
      onOpenConsole={() => { openPresenterWindow(presenterSessionId); }}
      timing={{ startedAt: presenterState.startedAt, momentStartedAt: presenterState.momentStartedAt, minutes: presenterState.moments[props.index]?.minutes, totalMinutes: presenterState.moments.reduce((sum, item) => sum + (item.minutes ?? 0), 0) || undefined }}
      fallback={presenterState.fallback}
      nextTitle={presenterState.moments[props.index + 1]?.title ?? null}
    />
  );
}

export default function StudioApplication() {
  const { pathname } = useStudioLocation();
  // The presenter view is a separate window for the presenter's own screen; it renders no Studio shell.
  if (pathname === PRESENTER_PATH) return <Suspense fallback={null}><PresenterConsole /></Suspense>;
  return <StudioContentProvider><StudioSurface /></StudioContentProvider>;
}
function StudioSurface() {
  const { pathname, search } = useStudioLocation();
  const content = useStudioContent();
  const nextRouter = useRouter();
  const router = useMemo(() => ({ ...nextRouter, push: (path: string, options?: { scroll?: boolean }) => nextRouter.push(withModule(path, content.moduleId), options) }), [nextRouter, content.moduleId]);
  const studioPath = useCallback((appId: string | null, view: View = "overview", demoId?: string | null) => withModule(bundledStudioPath(appId, view, demoId, content.entries), content.moduleId), [content.entries, content.moduleId]);
  const route = parseStudioRoute(pathname, search, content.entries);
  const modeParam = new URLSearchParams(search).get("mode");
  const routeMode = modeParam === "emulated" || modeParam === "live" ? modeParam : isAssistantDemo(route.demoId) ? "emulated" : undefined;
  const [enabledApps, setEnabledApps] = useState<string[] | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/studio/catalog", { signal: controller.signal }).then(response => response.ok ? response.json() : null).then(scope => { if (Array.isArray(scope?.appIds)) setEnabledApps(scope.appIds); }).catch(() => {});
    return () => controller.abort();
  }, []);
  const availableApps = apps.filter(app => !enabledApps || enabledApps.includes(app.id));
  const activeApp = appById(route.appId);
  const activeView = activeApp && enabledApps && !enabledApps.includes(activeApp.id) ? "unavailable" : route.view;
  const useCases = resolvedCatalogForApp(activeApp?.id ?? null, content.entries, content.audience);
  const selectedCase = activeView === "unavailable" ? null : useCases.find(item => item.id === route.demoId) ?? null;
  const navItems = activeApp ? baseNavItems.filter(item => item.id !== "briefing" || activeApp.context === "company") : [
    { id: "apps" as View, label: "Use case libraries", icon: Grid2X2 },
    { id: "settings" as View, label: "Studio settings", icon: Settings2 },
  ];
  const storyBuilderInDevelopment = activeApp?.id === "fsi";
  const launcherPages = [...navItems, ...shellPages].filter(item => item.id !== "stories" || !storyBuilderInDevelopment);
  const [hydrated, setHydrated] = useState(false);
  const [cachedCases, setCachedCases] = useState<{ appId: string; demoId: string }[]>(() => route.demoId && route.appId ? [{ appId: route.appId, demoId: route.demoId }] : []);
  const selectedSession = selectedCase && activeApp ? { appId: activeApp.id, demoId: selectedCase.id } : null;
  const workspaceSessions = selectedSession && !cachedCases.some(item => item.appId === selectedSession.appId && item.demoId === selectedSession.demoId) ? [...cachedCases, selectedSession] : cachedCases;
  useEffect(() => {
    if (!route.demoId || !route.appId) return;
    const session = { appId: route.appId, demoId: route.demoId };
    const frame = requestAnimationFrame(() => setCachedCases(previous => previous.some(item => item.appId === session.appId && item.demoId === session.demoId) ? previous : [...previous, session]));
    return () => cancelAnimationFrame(frame);
  }, [route.appId, route.demoId]);
  const [filter, setFilter] = useState<Category>("All");
  const [query, setQuery] = useState("");
  const [launcherOpen, setLauncherOpen] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [appStories, setAppStories] = useState<Record<string, string[]>>({});
  const storyItems = activeApp ? appStories[`${content.moduleId ?? "bundled"}:${activeApp.id}`] ?? [...activeApp.defaultStory] : [];
  const setStoryItems = (update: string[] | ((previous: string[]) => string[])) => {
    if (!activeApp) return;
    setAppStories(previous => {
      const current = previous[`${content.moduleId ?? "bundled"}:${activeApp.id}`] ?? [...activeApp.defaultStory];
      const next = typeof update === "function" ? update(current) : update;
      writeStored(localStorage, appStorageKey(activeApp.id, content.moduleId ? `content:${content.moduleId}:story` : "story"), JSON.stringify(next));
      return { ...previous, [`${content.moduleId ?? "bundled"}:${activeApp.id}`]: next };
    });
  };
  const [companyProfile, setCompanyProfile] = useState<StoredCompanyProfile | null>(null);
  const [researchNote, setResearchNote] = useState<StoredResearchNote | null>(null);
  const [advisoryBrief, setAdvisoryBrief] = useState<StoredAdvisoryBrief | null>(null);
  const [emulatedProfile, setEmulatedProfile] = useEmulatedValue<StoredCompanyProfile>("fsi", "company-profile");
  const [emulatedNote, setEmulatedNote] = useEmulatedValue<StoredResearchNote>("fsi", "research-note");
  const [emulatedBrief, setEmulatedBrief] = useEmulatedValue<StoredAdvisoryBrief>("fsi", "advisory-brief");
  const emulatedContext: DemoContext = {
    companyProfile: emulatedProfile, onCompanyProfileChange: setEmulatedProfile,
    researchNote: emulatedNote, onResearchNoteChange: setEmulatedNote,
    advisoryBrief: emulatedBrief, onAdvisoryBriefChange: setEmulatedBrief,
  };
  const [collapsed, setCollapsed] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const [presenting, setPresenting] = useState<number | null>(null);
  const [presenterSessionId, setPresenterSessionId] = useState<string | null>(null);
  const [presentStartedAt, setPresentStartedAt] = useState(0);
  const [momentStartedAt, setMomentStartedAt] = useState(0);
  const [launcherQuery, setLauncherQuery] = useState("");
  const [liveOnly, setLiveOnly] = useState(false);
  const [solution, setSolution] = useState<Solution | "">("");
  const [editingStory, setEditingStory] = useState(false);
  const [dragging, setDragging] = useState<string | null>(null);
  const emulatedRoute = routeMode === "emulated" && (Boolean(selectedCase && hasEmulatedDemo(activeApp?.id, selectedCase.id)) || (activeApp?.id === "fsi" && activeView === "briefing"));
  const { status } = useStudioStatus(10000, activeApp?.id ?? null, emulatedRoute);
  const theme = useTheme();
  const platform = platformSummary(status);

  useEffect(() => {
    const frame = requestAnimationFrame(() => {
      setHydrated(true);
      setCompanyProfile(loadCompanyProfile());
      setResearchNote(loadResearchNote());
      setAdvisoryBrief(loadAdvisoryBrief());
      setCollapsed(readStored(localStorage, COLLAPSED_KEY) === "1");

    });
    return () => cancelAnimationFrame(frame);
  }, []);

  useEffect(() => {
    if (content.loading || content.error) return;
    const frame = requestAnimationFrame(() => {
      const drafts = Object.fromEntries(apps.map(app => {
        const key = `${content.moduleId ?? "bundled"}:${app.id}`;
        const members = new Set(resolvedCatalogForApp(app.id, content.entries).map(item => item.id));
        try {
          const saved = JSON.parse(readStored(localStorage, appStorageKey(app.id, content.moduleId ? `content:${content.moduleId}:story` : "story")) ?? "null");
          return [key, Array.isArray(saved) ? [...new Set(saved.filter(id => typeof id === "string" && members.has(id)))] : [...app.defaultStory]];
        } catch { return [key, [...app.defaultStory]]; }
      }));
      setAppStories(previous => ({ ...previous, ...drafts }));
    });
    return () => cancelAnimationFrame(frame);
  }, [content.moduleId, content.entries, content.loading, content.error]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setLauncherQuery("");
        setLauncherOpen((open) => !open);
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);

  const toggleCollapsed = () => setCollapsed((value) => {
    writeStored(localStorage, COLLAPSED_KEY, value ? "0" : "1");
    return !value;
  });

  const activeAppId = activeApp ? String(activeApp.id) : null;
  const openUseCase = useCallback((item: UseCase, mode?: SessionMode) => {
    const owner = appById(item.content?.appId) ?? appById(activeAppId) ?? appForDemo(item.id);
    if (!owner || !resolvedCatalogForApp(owner.id, content.entries, content.audience).some(entry => entry.id === item.id)) return;
    const params = new URLSearchParams(window.location.search);
    params.delete("tab");
    params.delete("module");
    if (mode) params.set("mode", mode);
    const suffix = params.toString() ? `?${params.toString()}` : "";
    router.push(`${bundledStudioPath(owner.id, "overview", item.id, content.entries)}${suffix}`, { scroll: false });
    requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo({ top: 0, behavior: "auto" })));
  }, [activeAppId, router, content.entries, content.audience]);

  const filteredCases = (() => {
    const normalized = query.trim().toLowerCase();
    return useCases.filter((item) => {
      const matchesFilter = filter === "All" || item.category === filter;
      const matchesQuery = !normalized || `${item.title} ${item.description} ${item.solutions.join(" ")}`.toLowerCase().includes(normalized);
      const matchesLive = !liveOnly || (Boolean(useCaseFrames[item.id]?.liveExperience) && momentReady(status, item.id, true).ready);
      const matchesSolution = !solution || item.solutions.some((name) => solutionOf(name) === solution);
      return matchesFilter && matchesQuery && matchesLive && matchesSolution;
    });
  })();

  const switchView = useCallback((view: View) => {
    if (view === "briefing" && (routeMode === "emulated" || status?.mode === "preview")) {
      const path = studioPath(activeAppId, "overview", "company-briefing");
      router.push(`${path}${path.includes("?") ? "&" : "?"}mode=emulated`, { scroll: false });
    } else router.push(studioPath(activeAppId, view), { scroll: false });
    setSidebarOpen(false);
    window.scrollTo({ top: 0, behavior: "smooth" });
  }, [activeAppId, router, studioPath, routeMode, status?.mode]);

  const openSettings = useCallback((section?: string) => {
    const shared = section && !["st-models", "st-services"].includes(section);
    const path = studioPath(shared ? null : activeAppId, "settings");
    router.push(`${path}${section ? `#${section}` : ""}`, { scroll: false });
    setSidebarOpen(false);
  }, [activeAppId, router, studioPath]);

  const openCaseById = (id: string) => {
    const item = useCases.find((candidate) => candidate.id === id);
    if (!item) return;
    setSidebarOpen(false);
    // A handoff during Present mode (fraud → SAR) advances the presenter to that step.
    const step = presenting === null ? -1 : storyItems.indexOf(id);
    if (step >= 0 && step !== presenting) { setPresenting(step); setMomentStartedAt(clock()); }
    openUseCase(item);
  };

  const story = storyItems.map((id) => useCases.find((candidate) => candidate.id === id)).filter((item): item is UseCase => Boolean(item));
  const storyStates = story.map((item) => item.content && !item.content.nativeDemoId ? { ready: false, reason: "External application readiness is unreported" } : momentReady(status, item.id, Boolean(useCaseFrames[item.id]?.liveExperience)));
  const storyReady = story.length ? Math.round((storyStates.filter((state, index) => state.ready && useCaseFrames[story[index].id]?.liveExperience).length / story.length) * 100) : 0;

  const present = (index: number) => {
    if (index < 0 || index >= story.length) return;
    setPresenting(index);
    setMomentStartedAt(clock());
    openUseCase(story[index]);
  };
  const startPresenting = () => {
    if (!story.length) return;
    if (!presenterSessionId) setPresenterSessionId(createPresenterSessionId());
    document.documentElement.requestFullscreen?.().catch(() => undefined);
    setPresentStartedAt(clock());
    present(0);
  };
  const stopPresenting = useCallback(() => {
    setPresenting(null);
    if (document.fullscreenElement) document.exitFullscreen().catch(() => undefined);
    switchView("stories");
  }, [switchView]);
  const presenterNext = () => {
    if (presenting === null) return;
    if (presenting === story.length - 1) stopPresenting();
    else present(presenting + 1);
  };
  const openCaseForGuide = useCallback((id: string, emulated?: boolean) => {
    const item = resolvedCatalogForApp(activeAppId, content.entries, content.audience).find((candidate) => candidate.id === id);
    if (!item) return;
    setSidebarOpen(false);
    openUseCase(item, emulated && hasEmulatedDemo(activeAppId, id) ? "emulated" : undefined);
  }, [openUseCase, activeAppId, content.entries, content.audience]);

  const moveStoryItem = (id: string, to: number) => setStoryItems((items) => {
    const from = items.indexOf(id);
    if (from < 0 || to < 0 || to >= items.length) return items;
    const next = [...items];
    next.splice(to, 0, ...next.splice(from, 1));
    return next;
  });

  const [guideControl, setGuideControl] = useState<GuideControl | null>(null);
  const startGuide = useCallback((tourId: string) => guideControl?.start(tourId), [guideControl]);
  const resetForStudioHome = useCallback(() => {
    guideControl?.exit();
    setPresenting(null);
    setSidebarOpen(false);
    setLauncherOpen(false);
    setLauncherQuery("");
    setFilter("All");
    setQuery("");
  }, [guideControl]);
  const openStudioHome = useCallback(() => {
    resetForStudioHome();
    router.push("/");
  }, [resetForStudioHome, router]);
  const launcherResults = (() => {
    const normalized = launcherQuery.trim().toLowerCase();
    if (!normalized) return [];
    const appResults = availableApps.map(app => ({ key: `app-${app.id}`, icon: iconFor(app.iconKey), title: app.name, detail: "Use case library", open: () => { guideControl?.exit(); router.push(`/apps/${app.id}`); } }));
    const pages = [
      ...(activeApp ? [{ key: "studio-home", icon: Grid2X2, title: "All libraries", detail: "Studio home", open: openStudioHome, text: "dashboard home" }] : []),
      ...launcherPages.map((item) => ({ key: `view-${item.id}`, icon: item.icon, title: item.label, detail: "Page", open: () => switchView(item.id) })),
    ];
    const cases = useCases.map((item) => ({ key: `case-${item.id}`, icon: item.icon, title: item.title, detail: `${item.category} · ${liveExperienceStatus(item.id, useCaseFrames[item.id]?.liveExperience, status).label}`, open: () => openUseCase(item), text: `${item.description} ${item.solutions.join(" ")}` }));
    const guides = [
      ...useCases.flatMap((item) => {
        const tour = mainTourFor(item.id);
        return tour ? [{ key: `guide-${tour.id}`, icon: Compass, title: `Guide: ${item.title}`, detail: `Guided tour${tour.label ? ` · ${tour.label}` : " · recorded run"}`, open: () => startGuide(tour.id), text: "guided tour walkthrough" }] : [];
      }),
      ...(activeApp?.storyId === "lifecycle" ? [{ key: `guide-${LIFECYCLE_TOUR_ID}`, icon: Compass, title: `Guide: ${TOURS[LIFECYCLE_TOUR_ID].title}`, detail: "Guided tour across four demos · recorded runs", open: () => startGuide(LIFECYCLE_TOUR_ID), text: "guided tour walkthrough story lifecycle" }] : []),
    ];
    const rank = (item: (typeof pages)[number] | (typeof cases)[number]) => {
      const title = item.title.toLowerCase();
      if (title.startsWith(normalized)) return 0;
      if (title.split(/[^a-z0-9]+/).some((word) => word.startsWith(normalized))) return 1;
      if (title.includes(normalized)) return 2;
      return `${title} ${item.detail} ${"text" in item ? item.text : ""}`.toLowerCase().includes(normalized) ? 3 : -1;
    };
    return [...appResults, ...pages, ...cases, ...guides]
      .map((item, order) => ({ item, order, score: rank(item) }))
      .filter((entry) => entry.score >= 0)
      .sort((a, b) => a.score - b.score || a.order - b.order)
      .slice(0, 8)
      .map((entry) => entry.item);
  })();
  const closeLauncher = () => { setLauncherOpen(false); setLauncherQuery(""); };
  const links = status?.links ?? null;
  const openCaseRef = useRef(openCaseById);
  useLayoutEffect(() => { openCaseRef.current = openCaseById; });
  const openUseCaseById = useCallback((id: string) => openCaseRef.current(id), []);
  const isPresenting = presenting !== null;
  const studioNav = useMemo(() => ({ appId: activeAppId, openSettings, links, openUseCase: openUseCaseById, presenting: isPresenting, preview: status?.mode === "preview", emulated: emulatedRoute }), [activeAppId, openSettings, links, openUseCaseById, isPresenting, status?.mode, emulatedRoute]);

  return (
    <StudioNavContext.Provider value={studioNav}>
    <GuidedTourProvider
      currentCase={selectedCase?.id ?? null}
      openCase={openCaseForGuide}
      presenting={presenting !== null}
      paused={helpOpen || launcherOpen}
      status={status}
      onPresenterNext={presenterNext}
      onControl={setGuideControl}
    >
    <div inert={!hydrated} data-studio-ready={hydrated ? "true" : "false"} className={`app-shell${collapsed ? " sidebar-collapsed" : ""}${presenting !== null ? " presenting" : ""}`}>
      <header className="topbar">
        <div className="brand-lockup">
          <button className="mobile-menu" aria-label="Toggle navigation" onClick={() => setSidebarOpen(!sidebarOpen)}><Menu size={20} /></button>
          <Link href={withModule("/", content.moduleId)} className="studio-brand-home" aria-label="AI Demo Studio home" title="All libraries" onClick={resetForStudioHome}>
            <CiscoMark />
            <div className="brand-copy"><strong>AI Demo Studio</strong><span>Use case libraries</span></div>
          </Link>
          <span className="top-divider" />
          {activeApp?.context === "company" && <button className="tenant-switcher" onClick={() => switchView("briefing")} aria-label="Open company briefing">
            <span>{switcherContextLabel(companyProfile, researchNote, Boolean(advisoryBrief))}</span>
            <ChevronDown size={14} />
          </button>}
        </div>
        <nav className="product-nav" aria-label="Product areas">
          <button className="app-launcher-button" aria-label="Open app launcher" title="Apps and search (⌘K)" onClick={() => setLauncherOpen(true)}><Grid2X2 size={18} /><span>{activeApp?.shortName ?? "Apps"}</span><ChevronDown size={14} /></button>
          <button className={selectedCase || !["controls", "telemetry"].includes(activeView) ? "active" : ""} aria-current={selectedCase || !["controls", "telemetry"].includes(activeView) ? "page" : undefined} aria-label="Studio" onClick={() => switchView("overview")}><CircleGauge size={17} /><span>Studio</span></button>
          <button className={!selectedCase && activeView === "controls" ? "active" : ""} aria-current={!selectedCase && activeView === "controls" ? "page" : undefined} aria-label="Controls" onClick={() => switchView("controls")}><Shield size={17} /><span>Controls</span></button>
          <button className={!selectedCase && activeView === "telemetry" ? "active" : ""} aria-current={!selectedCase && activeView === "telemetry" ? "page" : undefined} aria-label="Telemetry" onClick={() => switchView("telemetry")}><Activity size={17} /><span>Telemetry</span></button>
        </nav>
        <div className="top-actions">
          {selectedCase?.content && !selectedCase.content.nativeDemoId ? <span className="prototype-chip studio-content-external-indicator">External application</span> : <InferenceIndicator useCaseId={selectedCase ? (useCaseFrames[selectedCase.id]?.liveExperience ? selectedCase.id : "prototype") : activeView === "briefing" ? "company-briefing" : undefined} preview={!status || status.mode === "preview"} emulated={emulatedRoute} onOpen={() => openSettings("st-models")} />}
          <button aria-label={theme === "light" ? "Switch to dark theme" : "Switch to light theme"} title={theme === "light" ? "Dark theme" : "Light theme"} onClick={() => setTheme(theme === "light" ? "dark" : "light")}>{theme === "light" ? <Moon size={18} /> : <Sun size={18} />}</button>
          <button aria-label="Help: run this demo" onClick={() => setHelpOpen(true)}><CircleHelp size={18} /></button>
          <ServiceBell status={status} onOpenSettings={() => openSettings("st-services")} />
        </div>
      </header>

      <div className="shell-body">
        <aside className={`sidebar ${sidebarOpen ? "open" : ""}`}>
          <nav className="side-nav" aria-label="Main navigation">
            {activeApp && <Link href={withModule("/", content.moduleId)} className="studio-home-link" aria-label="All libraries" title="All libraries" onClick={resetForStudioHome}><ArrowLeft size={18} /><span>All libraries</span></Link>}
            <span className="nav-group-label">Workspace</span>
            {navItems.map((item) => {
              const Icon = item.icon;
              if (item.id === "stories" && storyBuilderInDevelopment) return (
                <button key={item.id} className="story-builder-unavailable" disabled title="Story builder · In development" aria-label="Story builder, in development">
                  <Icon size={18} /><span>Story builder</span><small className="development-badge">In development</small>
                </button>
              );
              return (
                <button key={item.id} className={!selectedCase && activeView === item.id ? "active" : ""} title={collapsed ? item.label : undefined} onClick={() => switchView(item.id)}>
                  <Icon size={18} /><span>{item.label}</span>
                  {item.id === "stories" && <em>{storyItems.length}</em>}
                </button>
              );
            })}
            {!!activeApp?.categories.length && <><span className="nav-separator" /><span className="nav-group-label">Explore by domain</span>
              {activeApp.categories.map(category => { const Icon = iconFor(category.iconKey); return <button key={category.id} title={collapsed ? category.label : undefined} onClick={() => { setFilter(category.label); switchView("library"); }}><Icon size={18} /><span>{category.label}</span></button>; })}
            </>}
            {!activeApp && <><span className="nav-separator" /><span className="nav-group-label">Use case libraries</span>
              {availableApps.map(app => { const Icon = iconFor(app.iconKey); return <button key={app.id} title={collapsed ? app.name : undefined} onClick={() => { guideControl?.exit(); setFilter("All"); setQuery(""); setPresenting(null); setSidebarOpen(false); router.push(`/apps/${app.id}`); }}><Icon size={18} /><span>{app.name}</span></button>; })}
            </>}
          </nav>

          <div className="sidebar-platform">
            <span className="nav-group-label">Cisco platform</span>
            <button title={`AI Defense: ${platform.defense.detail}`} onClick={() => switchView("controls")}><ShieldCheck size={17} /><span>AI Defense<small>{platform.defense.detail}</small></span><StatusDot tone={platform.defense.tone} /></button>
            <button title={`Agent Observability: ${platform.observability.detail}`} onClick={() => switchView("telemetry")}><Activity size={17} /><span>Agent Observability<small>{platform.observability.detail}</small></span><StatusDot tone={platform.observability.tone} /></button>
            <button title={`AI Infrastructure: ${platform.infrastructure.detail}`} onClick={() => openSettings("st-models")}><ServerCog size={17} /><span>AI Infrastructure<small>{platform.infrastructure.detail}</small></span><StatusDot tone={platform.infrastructure.tone} /></button>
          </div>
          <button className="collapse-button" aria-label={collapsed ? "Expand navigation" : "Collapse navigation"} aria-expanded={!collapsed} onClick={toggleCollapsed}>{collapsed ? <PanelLeftOpen size={17} /> : <PanelLeftClose size={17} />}<span>{collapsed ? "Expand" : "Collapse"}</span></button>
        </aside>

        {sidebarOpen && <button className="sidebar-scrim" aria-label="Close navigation" onClick={() => setSidebarOpen(false)} />}

        <main className="main-content">
          <ContentStatus />
          <ContentReview />
          {activeView === "apps" && <AppHome enabledApps={enabledApps} />}
          {activeView === "unavailable" && !content.loading && !content.error && <section className="industry-empty"><h1>Page unavailable</h1><p>This page or use case is outside the selected app library.</p><button className="primary-button" onClick={() => router.push("/")}>All libraries</button></section>}
          {workspaceSessions.map(session => {
            const id = session.demoId;
            const owner = appById(session.appId)!;
            const item = resolvedCatalogForApp(owner.id, content.entries, content.audience).find(candidate => candidate.id === id);
            if (!item) return null;
            const active = activeApp?.id === owner.id && selectedCase?.id === id;
            return <KeepAliveWorkspace key={`${owner.id}/${id}`} demoId={id} active={active}>
              <StudioNavContext.Provider value={{ ...studioNav, appId: owner.id, demoId: id, active }}>
              <Suspense fallback={<p role="status" className="st-muted">Loading {item.title}…</p>}>
              <UseCaseWorkspace
                useCase={item}
                active={active}
                routeTab={active ? route.tab : undefined}
                routeMode={active ? routeMode : undefined}
                emulatedContext={emulatedContext}
                onTabChange={tab => {
                  if (!active) return;
                  const params = new URLSearchParams(window.location.search);
                  if (tab === "demo") params.delete("tab"); else params.set("tab", tab);
                  const suffix = params.toString();
                  window.history.replaceState(window.history.state, "", `${bundledStudioPath(owner.id, "overview", id, content.entries)}${suffix ? `?${suffix}` : ""}`);
                }}
                inStory={storyItems.includes(id)}
                onBack={() => switchView("library")}
                onAdd={() => setStoryItems(items => items.includes(id) ? items : [...items, id])}
                companyProfile={companyProfile}
                onCompanyProfileChange={setCompanyProfile}
                researchNote={researchNote}
                onResearchNoteChange={setResearchNote}
                advisoryBrief={advisoryBrief}
                onAdvisoryBriefChange={setAdvisoryBrief}
                status={status}
              />
              </Suspense>
              </StudioNavContext.Provider>
            </KeepAliveWorkspace>;
          })}

          {!selectedCase && activeView === "settings" && <StudioSettings key={activeApp?.id ?? "platform"} />}
          {!selectedCase && activeView === "controls" && <ControlsPage status={status} onOpenCase={openCaseById} onOpenSettings={() => openSettings("st-ai-defense")} />}
          {!selectedCase && activeView === "telemetry" && <TelemetryPage status={status} onOpenCase={openCaseById} onOpenSettings={() => openSettings("st-splunk-ao")} />}

          {!selectedCase && activeView === "briefing" && activeApp?.context === "company" && (
            <>
              <div className="page-heading">
                <div>
                  <span className="breadcrumb">AI Demo Studio <span>/</span> {activeApp?.name && <>{activeApp.name} <span>/</span></>} Company briefing</span>
                  <h1>Company briefing</h1>
                  <p>Extract a grounded issuer profile from EDGAR or an uploaded annual report. Studio context is stored only after you accept it.</p>
                </div>
              </div>
              <Suspense fallback={<p role="status">Loading company briefing…</p>}>
                {status?.mode === "preview" || routeMode === "emulated"
                  ? <EmulatedWorkspace id="company-briefing" appId="fsi"><CompanyBriefing profile={emulatedProfile} onProfileChange={setEmulatedProfile} /></EmulatedWorkspace>
                  : status && <CompanyBriefing profile={companyProfile} onProfileChange={setCompanyProfile} />}
              </Suspense>
            </>
          )}

          {!selectedCase && activeView === "overview" && activeApp?.context !== "company" && activeApp && <>
            <div className="page-heading"><div><span className="breadcrumb">AI Demo Studio <span>/</span> {activeApp.name}</span><h1>{activeApp.name}</h1><p>{activeApp.description}</p></div></div>
            {useCases.length ? <section className="use-case-section"><div className="section-heading"><h2>Use cases</h2><button className="text-button" onClick={() => switchView("library")}>Browse library <ArrowRight size={15} /></button></div><div className="use-case-grid">{useCases.map(item => <UseCaseCard status={status} key={item.id} useCase={item} onOpen={openUseCase} />)}</div></section> : <EmptyApp app={activeApp} />}
          </>}
          {!selectedCase && activeView === "overview" && activeApp?.context === "company" && (
            <>
              <div className="page-heading">
                <div>
                  <span className="breadcrumb">AI Demo Studio <span>/</span> {activeApp?.name && <>{activeApp.name} <span>/</span></>} Overview</span>
                  <h1>Financial services AI demos</h1>
                  <p>Modular use cases connected by security, observability, and infrastructure.</p>
                </div>
                <div className="heading-actions">
                  <button className="secondary-button" onClick={() => switchView("library")}><Library size={17} /> Browse use cases</button>
                  <button className="primary-button" onClick={() => guideControl?.start(LIFECYCLE_TOUR_ID, { cut: true })}><Play size={16} fill="currentColor" /> Start guided story</button>
                </div>
              </div>

              <section className="signal-strip" aria-label="Platform summary">
                <div><span className="metric-icon blue"><Library size={18} /></span><p><strong>{String(useCases.length).padStart(2, "0")}</strong><span>Use cases</span></p><small>Modular library</small></div>
                <div><span className="metric-icon violet"><Workflow size={18} /></span><p><strong>03</strong><span>Stories</span></p><small>Flexible sequences</small></div>
                <div><span className="metric-icon mint"><ShieldCheck size={18} /></span><p><strong>03</strong><span>Cisco solutions</span></p><small>Mapped to each demo</small></div>
                <div><span className="metric-icon amber"><Radio size={18} /></span><p><strong>Local</strong><span>Studio runtime</span></p><small>Integration status in each demo</small></div>
              </section>

              <div className="overview-grid">
                <section className="use-case-section">
                  <div className="section-heading">
                    <div><span className="eyebrow">MODULAR DEMO LIBRARY</span><h2>Featured use cases</h2></div>
                    <button className="text-button" onClick={() => switchView("library")}>View all {useCases.length} <ArrowRight size={15} /></button>
                  </div>
                  <div className="use-case-grid">
                    {useCases.map((item) => <UseCaseCard status={status} key={item.id} useCase={item} onOpen={openUseCase} />)}
                  </div>
                </section>
                <PlatformRail />
              </div>
            </>
          )}

          {!selectedCase && activeView === "library" && (
            <>
              <div className="page-heading library-heading">
                <div>
                  <span className="breadcrumb">AI Demo Studio <span>/</span> {activeApp?.name && <>{activeApp.name} <span>/</span></>} Library</span>
                  <h1>Use case library</h1>
                  <p>{storyBuilderInDevelopment ? "Choose a demo to explore." : "Select a standalone demo or add it to a client story."}</p>
                </div>
                {!storyBuilderInDevelopment && <button className="primary-button" onClick={() => switchView("stories")}><Workflow size={17} /> Open story builder <span className="button-count">{storyItems.length}</span></button>}
              </div>
              <section className="library-toolbar">
                <label className="search-box"><Search size={18} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search use cases, outcomes, or Cisco solutions" aria-label="Search use cases" /><kbd title="Search everything">⌘ K</kbd></label>
                <div className="filter-row" aria-label="Use case filters">
                  {(["All", ...new Set([...(activeApp?.categories.map(category => category.label) ?? []), ...useCases.map(item => item.category)])] as Category[]).map((item) => (
                    <button key={item} className={filter === item ? "active" : ""} onClick={() => setFilter(item)}>{item}</button>
                  ))}
                </div>
                <div className="library-extra">
                  <button aria-pressed={liveOnly} onClick={() => setLiveOnly(!liveOnly)}>Live ready</button>
                  <select aria-label="Cisco solution" value={solution} onChange={(event) => setSolution(event.target.value as Solution | "")}>
                    <option value="">All Cisco solutions</option>
                    {SOLUTIONS.map((name) => <option key={name} value={name}>{name}</option>)}
                  </select>
                </div>
              </section>
              <div className="library-summary"><span><strong>{filteredCases.length}</strong> use cases</span><span>Modular and searchable</span></div>
              <section className="library-grid">
                {filteredCases.map((item) => <UseCaseCard status={status} key={item.id} useCase={item} onOpen={openUseCase} />)}
                {useCases.length === 0 && activeApp ? <EmptyApp app={activeApp} /> : filteredCases.length === 0 && <div className="empty-state"><Search size={26} /><h2>No matching use cases</h2><p>Try a broader search or reset the category filter.</p><button className="secondary-button" onClick={() => { setQuery(""); setFilter("All"); setLiveOnly(false); setSolution(""); }}>Reset filters</button></div>}
              </section>
            </>
          )}

          {!selectedCase && activeView === "stories" && activeApp && !useCases.length && <><div className="page-heading"><div><h1>Demo stories</h1><p>{activeApp.name}</p></div></div><EmptyApp app={activeApp} stories /></>}
          {!selectedCase && activeView === "stories" && activeApp && useCases.length > 0 && (
            <>
              <div className="page-heading story-page-heading">
                <div>
                  <span className="breadcrumb">AI Demo Studio <span>/</span> {activeApp?.name && <>{activeApp.name} <span>/</span></>} Story builder</span>
                  <h1>Build a demo story</h1>
                  {storyBuilderInDevelopment && <span className="development-badge">In development</span>}
                  <p>Sequence use cases and choose where to show the supporting technology.</p>
                </div>
                <div className="heading-actions">
                  {activeApp.storyId === "lifecycle" && <button className="secondary-button" onClick={() => startGuide(LIFECYCLE_TOUR_ID)}><Compass size={16} /> Guided story</button>}
                  <button className="primary-button" disabled={!story.length} onClick={startPresenting}><Play size={16} fill="currentColor" /> Present story</button>
                </div>
              </div>

              {activeApp.storyId === "lifecycle" && <section className="story-builder-panel">
                <div className="story-builder-top">
                  <div><span className="eyebrow">GUIDED STORY 01</span><h2>Client lifecycle</h2>
                  <DemoCustomerContext /><p>From onboarding to personalized advice.</p></div>
                  <div className="story-score" title={storyStates.filter((state) => !state.ready).map((state) => state.reason).join("; ") || "Every moment is ready"}><span>Live service readiness</span><strong>{storyReady}%</strong><div><i style={{ width: `${storyReady}%` }} /></div><small>{storyStates.filter((state, index) => state.ready && useCaseFrames[story[index].id]?.liveExperience).length} of {story.length} moments live-ready · recordings and prototypes remain available</small></div>
                </div>
                <StoryMap />
                <div className="story-builder-bottom">
                  <div><BrainCircuit size={18} /><span><strong>Business view</strong> Focus on client and employee outcomes.</span></div>
                  <div><Network size={18} /><span><strong>Platform view</strong> Show security, telemetry, and infrastructure.</span></div>
                </div>
              </section>}

              <div className="builder-grid">
                <section className="story-outline">
                  <div className="section-heading"><div><span className="eyebrow">RUN OF SHOW</span><h2>Story outline</h2></div><button className="text-button" aria-pressed={editingStory} onClick={() => setEditingStory(!editingStory)}>{editingStory ? <><Check size={15} /> Done</> : <>Edit sequence <ArrowRight size={15} /></>}</button></div>
                  {story.map((item, index) => {
                    const Icon = item.icon;
                    const state = storyStates[index];
                    return (
                      <div
                        className={`outline-item${editingStory ? " editing" : ""}${dragging === item.id ? " dragging" : ""}`}
                        key={item.id}
                        draggable={editingStory}
                        onDragStart={(event) => { setDragging(item.id); event.dataTransfer.effectAllowed = "move"; }}
                        onDragOver={(event) => { if (dragging && dragging !== item.id) { event.preventDefault(); event.currentTarget.classList.add("drop-target"); } }}
                        onDragLeave={(event) => event.currentTarget.classList.remove("drop-target")}
                        onDrop={(event) => { event.preventDefault(); event.currentTarget.classList.remove("drop-target"); if (dragging) moveStoryItem(dragging, index); setDragging(null); }}
                        onDragEnd={() => setDragging(null)}
                      >
                        {editingStory ? <span className="drag-handle" aria-hidden="true">⠿</span> : <span />}
                        <span className={`outline-icon ${item.accent}`}><Icon size={18} /></span>
                        <div><small>MOMENT {index + 1}</small><strong>{item.title}</strong><p>{item.outcome}</p><span className={`moment-state ${state.ready ? "ok" : "warn"}`}><StatusDot tone={state.ready ? "mint" : "amber"} />{state.reason}</span></div>
                        {editingStory ? (
                          <span className="outline-edit">
                            <button aria-label={`Move ${item.title} up`} disabled={index === 0} onClick={() => moveStoryItem(item.id, index - 1)}><ArrowUp size={15} /></button>
                            <button aria-label={`Move ${item.title} down`} disabled={index === story.length - 1} onClick={() => moveStoryItem(item.id, index + 1)}><ArrowDown size={15} /></button>
                            <button className="remove" aria-label={`Remove ${item.title} from the story`} onClick={() => setStoryItems((items) => items.filter((id) => id !== item.id))}><Trash2 size={15} /></button>
                          </span>
                        ) : <span className="outline-time">{String(OUTLINE_MINUTES[item.id] ?? 4).padStart(2, "0")} min</span>}
                        {editingStory ? <span /> : <button aria-label={`Open ${item.title}`} onClick={() => openUseCase(item)}><ArrowUpRight size={17} /></button>}
                      </div>
                    );
                  })}
                  <button className="add-frame-button" onClick={() => switchView("library")}><Plus size={18} /> Add a use case from the library</button>
                </section>
                <section className="presenter-panel">
                  <span className="eyebrow">PRESENTER VIEW</span>
                  <h2>Talk track</h2>
                  <div className="presenter-card"><span className="presenter-tag">OPENING</span><p>{activeApp.storyId === "lifecycle" ? "One customer, four teams, one governed AI foundation. Chuck Robbins is Cisco’s Chair and CEO. The banking relationship, portfolio, and incidents are hypothetical. KYC is illustrative; guided runs use saved examples, not a continuous live transaction." : `Introduce the stakeholder and business outcome for this ${activeApp.name} story, then walk through the selected use cases.`}</p></div>
                  <div className="talk-track"><span><Check size={15} /> Explain the business problem, human ownership, and Cisco contributions in each workflow.</span>{activeApp.storyId === "lifecycle" && <span><Check size={15} /> Fraud hands the case to SAR; the advisor sees only the reissued card</span>}<span><Check size={15} /> Identify live, recorded, or sample execution and the model that answered.</span></div>
                  <button className="secondary-button" disabled={!story.length} onClick={startPresenting}><Play size={16} fill="currentColor" /> Present from moment 1</button>
                </section>
              </div>
            </>
          )}
        </main>
      </div>

      {launcherOpen && (
        <div className="launcher-overlay" role="dialog" aria-modal="true" aria-label="App launcher" onKeyDown={(event) => { if (event.key === "Escape") closeLauncher(); }}>
          <button className="launcher-close" onClick={closeLauncher} aria-label="Close app launcher"><X size={22} /></button>
          <div className="launcher-content">
            <label className="launcher-search">
              <Search size={20} />
              <input
                autoFocus
                aria-label="Search demos and pages"
                value={launcherQuery}
                onChange={(event) => setLauncherQuery(event.target.value)}
                onKeyDown={(event) => { if (event.key === "Enter" && launcherResults[0]) { launcherResults[0].open(); closeLauncher(); } }}
                placeholder="Search use cases and pages..."
              />
              <kbd>Esc</kbd>
            </label>
            {launcherQuery.trim() ? (
              <div className="launcher-results" role="list" aria-label="Search results">
                {launcherResults.length === 0 ? <p>No use cases or pages match “{launcherQuery.trim()}”.</p> : launcherResults.map((result, index) => {
                  const Icon = result.icon;
                  return <button key={result.key} role="listitem" className={index === 0 ? "active" : ""} onClick={() => { result.open(); closeLauncher(); }}><Icon size={18} /><span>{result.title}<small>{result.detail}</small></span><ArrowRight size={15} /></button>;
                })}
              </div>
            ) : (
              <div className="launcher-columns">
                <div><h2>Workspace</h2>{activeApp && <button onClick={openStudioHome}><Grid2X2 size={18} /><span>All libraries</span><ArrowRight size={15} /></button>}{launcherPages.map((item) => { const Icon = item.icon; return <button key={item.id} onClick={() => { switchView(item.id); closeLauncher(); }}><Icon size={18} /><span>{item.label}</span><ArrowRight size={15} /></button>; })}</div>
                <div><h2>Use case libraries</h2>{availableApps.map(app => { const Icon = iconFor(app.iconKey); return <button key={app.id} onClick={() => { guideControl?.exit(); router.push(`/apps/${app.id}`); closeLauncher(); }}><Icon size={18} /><span>{app.name}<small className="launcher-detail"> · {app.catalog.length} use cases</small></span><ArrowRight size={15} /></button>; })}</div>
                <div><h2>Cisco solutions</h2>
                  <button onClick={() => { switchView("controls"); closeLauncher(); }}><ShieldCheck size={18} /><span>AI Defense<small className="launcher-detail"> · {platform.defense.detail}</small></span><StatusDot tone={platform.defense.tone} /></button>
                  <button onClick={() => { switchView("telemetry"); closeLauncher(); }}><Activity size={18} /><span>Agent Observability<small className="launcher-detail"> · {platform.observability.detail}</small></span><StatusDot tone={platform.observability.tone} /></button>
                  <button onClick={() => { openSettings("st-models"); closeLauncher(); }}><ServerCog size={18} /><span>AI Infrastructure<small className="launcher-detail"> · {platform.infrastructure.detail}</small></span><StatusDot tone={platform.infrastructure.tone} /></button>
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {helpOpen && <HelpDrawer status={status} guidedStory={storyBuilderInDevelopment} onClose={() => setHelpOpen(false)} onOpenSettings={() => openSettings()} />}

      {presenting !== null && presenterSessionId && story[presenting] && (
        <GuidedPresenterBar
          presenterSessionId={presenterSessionId}
          caseId={story[presenting].id}
          index={presenting}
          total={story.length}
          title={story[presenting].title}
          talk={presenterTalk(story[presenting], status)}
          presenterState={{
            appId: activeAppId,
            appName: activeApp?.name ?? "AI Demo Studio",
            index: presenting,
            moments: story.map((item, index) => ({ id: item.id, title: item.title, category: item.category, minutes: OUTLINE_MINUTES[item.id], ready: storyStates[index].ready, readiness: storyStates[index].reason })),
            talk: presenterTalk(story[presenting], status),
            fallback: presenterFallback(story[presenting], activeAppId, status),
            nextProblem: story[presenting + 1] ? presenterTalk(story[presenting + 1], status)[0].text : null,
            startedAt: presentStartedAt || momentStartedAt,
            momentStartedAt,
          }}
          onGoto={present}
          onPrev={() => present(presenting - 1)}
          onNext={presenterNext}
          onExit={stopPresenting}
        />
      )}

    </div>
    </GuidedTourProvider>
    </StudioNavContext.Provider>
  );
}
