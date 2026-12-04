"use client";

import { useCallback, useEffect, useId, useMemo, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { ArrowDown, ArrowRight, ArrowUp, ChevronDown, CircleAlert, CircleCheck, Database, KeyRound, Plus, Radio, Server, Shield, SlidersHorizontal, Trash2, X } from "lucide-react";
import { KEY_NAMES, MODEL_USE_CASES, POLICY_LABEL, chainFor, defaultPolicy, policyFor, validateRegistry, type ExternalPolicy, type ModelProvider, type ModelRegistry } from "./studio-models";
import { SETTING_GROUPS, settingProblem, type SettingGroup, type SettingState } from "./studio-settings";
import Link from "next/link";
import { appById, apps } from "../config/apps";
import { runtimeForUseCase } from "../config/use-cases";
import { useStudioNav } from "./studio-nav";
import type { ServicesSnapshot } from "./runtime-contract";
import "./studio-settings.css";
import { useStudioContent, withModule } from "./studio/content/ContentProvider";

const MODELS_API = "/api/studio/models";
const SETTINGS_API = "/api/studio/settings";
const SERVICES_API = "/api/studio/services";

type ProviderHealth = { up: boolean; detail: string };
type Route = { chain: string[]; active: string | null; fallback: boolean };
export type ModelSnapshot = {
  revision?: string; useCases?: typeof MODEL_USE_CASES;
  saved: boolean; problem: string | null; file: string; defaultsFile?: string; registry: ModelRegistry; keys: Record<string, boolean>;
  unconfigured?: Record<string, string>; health?: Record<string, ProviderHealth>; routes?: Record<string, Route>;
};
type SettingsSnapshot = { settings: Record<string, SettingState> };
type Check = { state: "running" } | { state: "done"; ok: boolean; text: string };

async function getJson<T>(url: string): Promise<T> {
  const response = await fetch(url, { cache: "no-store" });
  if (!response.ok) throw new Error(`The studio answered ${response.status}.`);
  return response.json();
}

async function sendJson<T>(url: string, method: "PUT" | "POST" | "PATCH", body: unknown): Promise<T> {
  const response = await fetch(url, { method, headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
  const parsed = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(parsed.error ?? `The studio answered ${response.status}.`);
  return parsed;
}

const without = <T,>(record: Record<string, T>, key: string) => Object.fromEntries(Object.entries(record).filter(([id]) => id !== key));
const loopback = (url: string) => /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(:|\/|$)/.test(url);

function checkText(body: { ok: boolean; detail?: string; count?: number; listed?: boolean; sample?: string[] }, model: string) {
  if (!body.ok) return body.detail ?? "The check failed.";
  if (body.listed) return `Connected. ${model} is available.`;
  const sample = body.sample?.length ? ` It lists ${body.sample.slice(0, 4).join(", ")}${(body.count ?? 0) > 4 ? ", …" : ""}.` : "";
  return `Reachable, but ${model} is not in its model list.${sample}`;
}

function CheckResult({ check }: { check?: Check }) {
  if (check?.state !== "done") return null;
  return <span className={`st-result ${check.ok ? "ok" : "bad"}`} role="status">{check.ok ? <CircleCheck size={16} /> : <CircleAlert size={16} />}{check.text}</span>;
}

const scopedApi = (url: string, appId?: string | null) => `${url}${appId ? `?app=${encodeURIComponent(appId)}` : ""}`;
const credentialLabel = (state?: SettingState) => state?.source === "environment" ? "From environment"
  : state?.source === "file" ? "Set in .env" : state?.set ? "Set" : "Not set";
const stackRunning = (row: ServicesSnapshot["services"][number]) => row.up || row.state === "blocked";
const stateLabels: Record<string, string> = { ready: "Running", stopped: "Stopped", blocked: "Needs attention", building: "Building", starting: "Starting", stopping: "Stopping" };

const integrations = SETTING_GROUPS.filter(group => group.id !== "models");
const connectionDescriptions: Record<string, string> = {
  "splunk-ao": "Agent traces and controls",
  "splunk-otel": "OpenTelemetry traces and metrics",
  "ai-defense": "Prompt and response inspection",
  "data": "SEC EDGAR, FRED, and Pinecone",
};

function SettingsDialog({ title, onClose, children, actions, wide = false, busy = false }: {
  title: string; onClose: () => void; children: ReactNode; actions: ReactNode; wide?: boolean; busy?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const label = useId();
  useEffect(() => {
    const dialog = ref.current;
    const opener = document.activeElement;
    dialog?.showModal();
    return () => {
      dialog?.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus({ preventScroll: true });
    };
  }, []);
  return <dialog ref={ref} className={`st-dialog${wide ? " wide" : ""}`} aria-labelledby={label}
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <header><h2 id={label}>{title}</h2><button className="st-icon" type="button" aria-label="Close editor" disabled={busy} onClick={onClose}><X size={20} /></button></header>
    <div className="st-editor-body"><fieldset className="st-editor-content" disabled={busy}>{children}</fieldset></div>
    <footer>{actions}</footer>
  </dialog>;
}

function SettingsSelect(props: ComponentProps<"select">) {
  return <span className="st-select"><select {...props} /><ChevronDown size={16} className="st-select-icon" aria-hidden="true" /></span>;
}

function ConnectionRow({ id, title, description, status, ready, icon, onEdit }: {
  id?: string; title: string; description: string; status: string; ready?: boolean; icon: ReactNode; onEdit: () => void;
}) {
  return <li className="st-connection" id={id}>
    <span className="st-connection-icon" aria-hidden="true">{icon}</span>
    <span className="st-connection-name"><strong>{title}</strong><small title={description}>{description}</small></span>
    <span className={`st-indicator${ready ? " ready" : ""}`}>{status}</span>
    <button type="button" className="st-action" aria-label={`Edit ${title}`} onClick={onEdit}>Edit <ArrowRight size={15} aria-hidden="true" /></button>
  </li>;
}

export default function StudioSettings() {
  const { appId } = useStudioNav();
  const content = useStudioContent();
  const app = appById(appId);
  const [settings, setSettings] = useState<SettingsSnapshot | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [integration, setIntegration] = useState<SettingGroup | null>(null);
  const loaded = Boolean(settings);

  useEffect(() => {
    getJson<SettingsSnapshot>(scopedApi(SETTINGS_API, appId)).then(setSettings).catch((error: Error) => setLoadError(error.message));
  }, [appId]);

  useEffect(() => {
    if (!loaded) return;
    const reveal = () => {
      const section = window.location.hash.slice(1);
      const group = !appId && integrations.find(item => `st-${item.id}` === section);
      if (group) setIntegration(group);
      else document.getElementById(section)?.scrollIntoView({ block: "start" });
    };
    reveal();
    window.addEventListener("hashchange", reveal);
    return () => window.removeEventListener("hashchange", reveal);
  }, [loaded, appId]);

  const closeIntegration = () => {
    if (window.location.hash === `#st-${integration?.id}`) window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
    setIntegration(null);
  };

  return (
    <div className="st-page">
      <div className="page-heading"><div>
        <span className="breadcrumb">AI Demo Studio <span>/</span> {app ? `${app.shortName} settings` : "Studio settings"}</span>
        <h1>{app ? `${app.name} settings` : "Studio settings"}</h1>
      </div></div>
      {loadError && <p className="st-message error" role="alert">{loadError}</p>}
      {!settings && !loadError && <p className="st-note" role="status">Loading connections…</p>}
      {settings && <ModelsPanel appId={appId} modelKeys={settings.settings} onKeysSaved={setSettings}>
        {app ? <Link className="st-action" href={withModule("/settings#st-models", content.moduleId)}>Manage shared keys and endpoints <ArrowRight size={16} /></Link>
          : integrations.map(group => {
            const secrets = group.fields.filter(field => field.secret);
            const set = secrets.some(field => settings.settings[field.name]?.set);
            const inherited = secrets.length === 1 && settings.settings[secrets[0].name]?.source === "environment";
            const Icon = group.id === "ai-defense" ? Shield : group.id === "data" ? Database : Radio;
            return <ConnectionRow key={group.id} id={`st-${group.id}`} title={group.title}
              description={connectionDescriptions[group.id]} icon={<Icon size={17} />}
              status={inherited ? "From environment" : set ? group.id === "data" ? "Keys set" : "Key set" : group.id === "data" ? "Optional" : "Key needed"}
              ready={set} onEdit={() => setIntegration(group)} />;
          })}
      </ModelsPanel>}
      <ServicesPanel appId={appId} />
      {settings && integration && <SettingsGroupPanel key={integration.id} group={integration} states={settings.settings} onSaved={setSettings} onClose={closeIntegration} />}
    </div>
  );
}

function ServicesPanel({ appId }: { appId?: string | null }) {
  const endpoint = scopedApi(SERVICES_API, appId);
  const generation = useRef(0);
  const [status, setStatus] = useState<ServicesSnapshot | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [requested, setRequested] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [operationError, setOperationError] = useState("");
  const [offline, setOffline] = useState(false);
  const rows = status?.services ?? [];
  const runningJob = rows.some(row => row.job?.state === "running");
  const refresh = useCallback(() => {
    const current = generation.current;
    getJson<ServicesSnapshot>(endpoint).then(snapshot => {
      if (generation.current === current) { setStatus(snapshot); setOffline(false); }
    }).catch(() => { if (generation.current === current) setOffline(true); });
  }, [endpoint]);
  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, runningJob ? 1500 : 4000);
    return () => clearInterval(timer);
  }, [refresh, runningJob]);

  async function act(action: "start" | "stop" | "apply" | "prepare", ids: string[]) {
    generation.current += 1;
    setBusy(true);
    setOperationError("");
    try {
      const next = await sendJson<ServicesSnapshot>(endpoint, "POST", { action, ids });
      const job = action === "apply" ? "restart" : action;
      setRequested(previous => ({ ...previous, ...Object.fromEntries(ids.map(id => [id, job])) }));
      setStatus(next);
    } catch (error) {
      setOperationError((error as Error).message);
    } finally {
      generation.current += 1;
      setBusy(false);
    }
  }

  const hasPortConflict = rows.some(row => row.up && !row.managed);
  const groups = apps.filter(app => !appId || app.id === appId).flatMap(app => {
    const ids = new Set(app.catalog.map(entry => runtimeForUseCase(entry.demoId)?.id));
    const services = rows.filter(row => ids.has(row.id));
    return services.length ? [{ id: app.id, name: app.name, services }] : [];
  });
  const available = status?.docker?.ready !== false && !offline;
  const applyIds = rows.filter(row => row.managed && row.up && row.pending?.length).map(row => row.id);
  const startIds = rows.filter(row => selected.includes(row.id) && !stackRunning(row)).map(row => row.id);
  const stopIds = rows.filter(row => selected.includes(row.id) && row.managed && stackRunning(row)).map(row => row.id);

  return <section className="st-settings-section" aria-labelledby="st-services">
    <div className="st-heading">
      <h2 id="st-services">Demo services</h2>
      <div className="st-toolbar">
        {startIds.length > 0 && <button className="st-action" disabled={!available || busy || runningJob} onClick={() => act("prepare", startIds)}>Start selected ({startIds.length})</button>}
        {stopIds.length > 0 && <button className="st-action" disabled={!available || busy || runningJob} onClick={() => act("stop", stopIds)}>Stop selected ({stopIds.length})</button>}
        {applyIds.length > 0 && <button className="st-action" disabled={!available || busy || runningJob} onClick={() => act("apply", applyIds)}>Apply connection changes</button>}
      </div>
    </div>
    {hasPortConflict && <p className="st-note">A demo marked “Port in use” is using an API port occupied outside this Studio installation.</p>}
    {offline && <p className="st-message error" role="alert">Studio could not load service status. Retrying.</p>}
    {status?.docker?.ready === false && <p className="st-message error" role="alert">{status.docker.detail}</p>}
    {operationError && <p className="st-message error" role="alert">{operationError}</p>}
    {!status && !offline && <p className="st-note" role="status">Loading demo services…</p>}
    {status && !rows.length && <p className="st-note">This library has no live services.</p>}
    {rows.length > 0 && <div role="table" aria-label="Demo services" className="st-service-list">
      {groups.map(group => <div key={group.id} role="rowgroup" aria-label={group.name}>
        {!appId && <div className="st-service-industry" role="row"><span role="columnheader">{group.name}</span></div>}
        {group.services.map(row => {
          const running = stackRunning(row);
          const portConflict = row.up && !row.managed;
          const working = row.job?.state === "running";
          const failed = row.job?.state === "failed" && row.job.operation === requested[row.id];
          const pending = row.managed && row.up && Boolean(row.pending?.length);
          const disabled = !available || busy || working;
          const state = portConflict ? "Port in use" : stateLabels[row.state ?? ""] ?? (running ? "Running" : "Stopped");
          return <div key={row.id} className="st-service" role="row" aria-label={`${row.label} stack`}>
            <span className="st-service-name" role="cell">
              {!portConflict && <input type="checkbox" aria-label={`Select ${row.label}`} disabled={disabled} checked={selected.includes(row.id)}
                onChange={event => setSelected(current => event.target.checked ? [...current, row.id] : current.filter(id => id !== row.id))} />}
              <strong>{row.label}</strong>
            </span>
            <span className={`st-indicator${row.up && !portConflict ? " ready" : ""}`} role="cell">{state}{pending && <small>Changes to apply</small>}</span>
            <span className="st-service-action" role="cell">
              {!portConflict && <button className="st-action" disabled={disabled} onClick={() => act(running ? "stop" : "start", [row.id])}>{running ? "Stop" : "Start"}</button>}
            </span>
            {row.requirements && <span role="cell" className="st-service-requirements"><details><summary aria-label={`${row.label} system requirements`}>System requirements</summary><p>{row.requirements}</p></details></span>}
            {failed && <span role="cell" className="st-service-error"><span role="alert">{row.job?.log.filter(Boolean).at(-1) || "The demo could not complete the requested action."}</span></span>}
          </div>;
        })}
      </div>)}
    </div>}
  </section>;
}

function SettingsGroupPanel({ group, states, onSaved, onClose }: { group: SettingGroup; states: Record<string, SettingState>; onSaved: (next: SettingsSnapshot) => void; onClose: () => void }) {
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [clear, setClear] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [check, setCheck] = useState<Check | undefined>();
  const [saved, setSaved] = useState(false);
  const dirty = Object.keys(draft).length > 0 || clear.length > 0;
  const problem = useMemo(() => Object.entries(draft).map(([name, value]) => settingProblem(name, value.trim())).find(Boolean) ?? null, [draft]);

  const edit = (name: string, value: string) => {
    setSaved(false);
    const saved = states[name]?.value ?? "";
    setDraft((current) => (!group.fields.find((field) => field.name === name)?.secret && value === saved ? without(current, name) : { ...current, [name]: value }));
    setClear((current) => current.filter((item) => item !== name));
    setCheck(undefined);
    setError(null);
  };
  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const set = Object.fromEntries(Object.entries(draft).filter(([, value]) => value.trim()));
      const emptied = Object.entries(draft).filter(([, value]) => !value.trim()).map(([name]) => name);
      onSaved(await sendJson<SettingsSnapshot>(SETTINGS_API, "PUT", { set, clear: [...clear, ...emptied] }));
      setDraft({});
      setClear([]);
      setCheck(undefined);
      setSaved(true);
    } catch (failure) {
      setError((failure as Error).message);
    } finally {
      setSaving(false);
    }
  };
  const runCheck = async () => {
    setCheck({ state: "running" });
    try {
      const values = Object.fromEntries(Object.entries(draft).filter(([, value]) => value.trim()));
      const body = await sendJson<{ ok: boolean; detail: string }>(`${SETTINGS_API}/check`, "POST", { target: group.test, values });
      setCheck({ state: "done", ok: body.ok, text: body.detail });
    } catch (failure) {
      setCheck({ state: "done", ok: false, text: (failure as Error).message });
    }
  };

  return (
    <SettingsDialog title={group.title} onClose={onClose} busy={saving || check?.state === "running"} actions={<>
      {group.test && <button className="st-action" disabled={saving || check?.state === "running" || clear.length > 0 || Boolean(problem)} onClick={runCheck}>{check?.state === "running" ? "Testing…" : "Test connection"}</button>}
      <button className="primary-button" disabled={!dirty || saving || Boolean(problem)} onClick={save}>{saving ? "Saving…" : "Save"}</button>
    </>}>
      <p className="st-note">{group.summary}</p>
      {(error || problem) && <p className="st-message error" role="alert">{error ?? problem}</p>}
      {saved && <p className="st-message" role="status">Saved.</p>}
      <CheckResult check={check} />
        <div className="st-fields">
          {group.fields.map((field) => {
            const state = states[field.name];
            const cleared = clear.includes(field.name);
            return (
              <label key={field.name} className="st-field">
                <span className="st-field-label">
                  {field.label}
                  {field.secret && <em className={cleared ? "warn" : state?.set ? "ok" : "warn"}><KeyRound size={13} />{cleared ? "Will be cleared" : credentialLabel(state)}</em>}
                </span>
                {field.options ? (
                  <SettingsSelect value={draft[field.name] ?? state?.value ?? ""} onChange={(event) => edit(field.name, event.target.value)}>
                    {field.options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                  </SettingsSelect>
                ) : (
                  <span className="st-input-row">
                    <input
                      type={field.secret ? "password" : "text"}
                      autoComplete="off"
                      spellCheck={false}
                      value={draft[field.name] ?? (field.secret ? "" : state?.value ?? "")}
                      placeholder={field.secret ? (state?.set ? "Paste to replace" : "Paste key") : field.placeholder}
                      onChange={(event) => edit(field.name, event.target.value)}
                    />
                    {field.secret && state?.set && state.source !== "environment" && !cleared && <button type="button" className="st-icon" aria-label={`Clear ${field.label}`} onClick={() => { setSaved(false); setClear(current => [...current, field.name]); setDraft(current => without(current, field.name)); }}><Trash2 size={15} /></button>}
                  </span>
                )}
                {field.help && <small>{field.help}</small>}
              </label>
            );
          })}
        </div>
    </SettingsDialog>
  );
}

function ModelsPanel({ appId, modelKeys, onKeysSaved, children }: { appId?: string | null; modelKeys: Record<string, SettingState>; onKeysSaved: (next: SettingsSnapshot) => void; children: ReactNode }) {
  const [snapshot, setSnapshot] = useState<ModelSnapshot | null>(null);
  const [draft, setDraft] = useState<ModelRegistry | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [checks, setChecks] = useState<Record<string, Check>>({});
  const [keyDraft, setKeyDraft] = useState("");
  const [notice, setNotice] = useState("");
  const [demoId, setDemoId] = useState("");
  const [editor, setEditor] = useState<{ type: "provider"; id: string } | { type: "routing" } | null>(null);

  useEffect(() => {
    getJson<ModelSnapshot>(scopedApi(MODELS_API, appId)).then((next) => { setSnapshot(next); setDraft(next.registry); }).catch((error: Error) => setSaveError(error.message));
  }, [appId]);

  const dirty = useMemo(() => Boolean(snapshot && draft && JSON.stringify(snapshot.registry) !== JSON.stringify(draft)), [snapshot, draft]);
  const problem = useMemo(() => {
    if (!draft) return null;
    const result = validateRegistry(draft);
    return "error" in result ? result.error : null;
  }, [draft]);

  if (!snapshot || !draft) return <section className="st-settings-section" aria-labelledby="st-models">
    <div className="st-heading"><h2 id="st-models">API keys &amp; endpoints</h2></div>
    <p className="st-note">{saveError ?? "Loading model endpoints…"}</p>
    {appId ? children : <ul className="st-connections">{children}</ul>}
  </section>;

  const keySet = (name: string) => Boolean(modelKeys[name]?.set);
  const update = (next: ModelRegistry) => { setDraft(next); setSaveError(null); setNotice(""); };
  const openEditor = (next: NonNullable<typeof editor>) => {
    setDraft(snapshot.registry);
    setEditor(next);
    setKeyDraft("");
    setSaveError(null);
    setNotice("");
    setChecks({});
  };
  const closeEditor = () => {
    setEditor(null);
    setKeyDraft("");
    setDraft(snapshot.registry);
  };
  const editProvider = (id: string, patch: Partial<ModelProvider>) => {
    update({ ...draft, providers: { ...draft.providers, [id]: { ...draft.providers[id], ...patch } } });
    setChecks(current => without(current, id));
  };
  const addProvider = () => {
    let index = Object.keys(snapshot.registry.providers).length + 1;
    while (snapshot.registry.providers[`endpoint-${index}`]) index += 1;
    const id = `endpoint-${index}`;
    openEditor({ type: "provider", id });
    setDraft({ ...snapshot.registry, providers: { ...snapshot.registry.providers,
      [id]: { label: `Endpoint ${index}`, kind: "vllm", baseUrl: "http://127.0.0.1:8000/v1", model: "", apiKeyEnv: "", responsesApi: false, private: true } } });
  };
  const removeProvider = (id: string) => {
    const useCases = Object.fromEntries(Object.entries(draft.useCases).map(([useCase, route]) => {
      const chain = route.chain?.filter((item) => item !== id);
      return [useCase, { ...route, chain: chain?.length ? chain : undefined }];
    }));
    update({ ...draft, chain: draft.chain.filter((item) => item !== id), providers: without(draft.providers, id), useCases });
  };
  const setUseCase = (useCase: string, patch: Partial<{ chain: string[] | undefined; externalPolicy: ExternalPolicy | undefined }>, keepChain = false) => {
    const next = { ...draft.useCases[useCase], ...patch };
    if (!keepChain && next.chain && JSON.stringify(next.chain) === JSON.stringify(draft.chain)) delete next.chain;
    if (next.externalPolicy === defaultPolicy(useCase)) delete next.externalPolicy;
    const rest = without(draft.useCases, useCase);
    update({ ...draft, useCases: next.chain || next.externalPolicy ? { ...rest, [useCase]: next } : rest });
  };
  const unconfigured = snapshot.saved ? {} : snapshot.unconfigured ?? {};
  const providerStatus = (id: string) => unconfigured[id] ? { tone: "skip", text: `Skipped: ${unconfigured[id]}` }
    : snapshot.health?.[id] ? { tone: snapshot.health[id].up ? "up" : "down", text: snapshot.health[id].up ? "Answering" : snapshot.health[id].detail } : null;
  const runCheck = async (id: string) => {
    const provider = draft.providers[id];
    setChecks((current) => ({ ...current, [id]: { state: "running" } }));
    try {
      const body = await sendJson<{ ok: boolean; detail?: string; listed?: boolean }>(MODELS_API, "POST", { provider });
      setChecks((current) => ({ ...current, [id]: { state: "done", ok: Boolean(body.ok && body.listed), text: checkText(body, provider.model) } }));
    } catch {
      setChecks((current) => ({ ...current, [id]: { state: "done", ok: false, text: "The studio could not run the check." } }));
    }
  };
  const providerId = editor?.type === "provider" ? editor.id : "";
  const provider = draft.providers[providerId];
  const savedProvider = snapshot.registry.providers[providerId];
  const check = checks[providerId];
  const keyName = provider?.apiKeyEnv ?? "";
  const newKey = keyName ? keyDraft.trim() : "";
  const keyProblem = newKey ? settingProblem(keyName, newKey) : null;
  const useCases = snapshot.useCases ?? MODEL_USE_CASES;
  const useCase = useCases.find(item => item.id === demoId) ?? useCases[0];
  const route = useCase ? chainFor(draft, useCase.id) : null;
  const busy = saving || check?.state === "running";

  const save = async () => {
    setSaving(true);
    setSaveError(null);
    setNotice("");
    try {
      if (dirty) {
        const routes = Object.fromEntries(useCases.filter(item => JSON.stringify(snapshot.registry.useCases[item.id]) !== JSON.stringify(draft.useCases[item.id]))
          .map(item => [item.id, draft.useCases[item.id] ?? null]));
        const body = await sendJson<ModelSnapshot>(scopedApi(MODELS_API, appId), appId ? "PATCH" : "PUT",
          appId ? { revision: snapshot.revision, routes } : { revision: snapshot.revision, registry: draft });
        setSnapshot(body);
        setDraft(body.registry);
      }
      if (newKey) {
        onKeysSaved(await sendJson<SettingsSnapshot>(SETTINGS_API, "PUT", { set: { [keyName]: newKey } }));
        setKeyDraft("");
      }
      if (providerId && !provider) setEditor(null);
      else setNotice("Saved.");
    } catch (error) {
      setSaveError((error as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const feedback = <>
    {(saveError || keyProblem || (dirty && problem)) && <p className="st-message error" role="alert">{saveError || keyProblem || problem}</p>}
    {notice && <p className="st-message" role="status">{notice}</p>}
    <CheckResult check={check} />
  </>;

  return (
    <section className="st-settings-section" aria-labelledby="st-models">
      <div className="st-heading">
        <h2 id="st-models">API keys &amp; endpoints</h2>
        <div className="st-toolbar">
          {(!appId || useCases.length > 0) && <button className="st-action" onClick={() => openEditor({ type: "routing" })}><SlidersHorizontal size={16} /> Model routing</button>}
          {!appId && <button className="st-action" disabled={Object.keys(snapshot.registry.providers).length >= 8} onClick={addProvider}><Plus size={16} /> Add endpoint</button>}
        </div>
      </div>
      {snapshot.problem && <p className="st-message error" role="alert">{snapshot.problem}. Studio is using its default model configuration.</p>}
      {appId ? <div className="st-shared-link">{children}</div> : <ul className="st-connections" aria-label="Connections">
        {Object.entries(snapshot.registry.providers).map(([id, item]) => {
          const hasKey = keySet(item.apiKeyEnv);
          const state = providerStatus(id);
          const connected = state?.tone === "up";
          const label = connected ? "Connected" : modelKeys[item.apiKeyEnv]?.source === "environment" ? "From environment"
            : hasKey ? "Key set" : item.apiKeyEnv ? "Key needed" : "No key configured";
          return <ConnectionRow key={id} title={item.label} description={item.baseUrl} icon={<Server size={17} />}
            status={unconfigured[id] ? "Needs setup" : label} ready={connected} onEdit={() => openEditor({ type: "provider", id })} />;
        })}
        {children}
      </ul>}

      {editor?.type === "provider" && <SettingsDialog title={savedProvider ? `Edit ${savedProvider.label}` : "Add model endpoint"} onClose={closeEditor} busy={busy}
        actions={<>
          {provider && <button className="st-action" disabled={busy || Boolean(newKey)} onClick={() => runCheck(providerId)}>{check?.state === "running" ? "Testing…" : "Test connection"}</button>}
          <button className="primary-button" disabled={busy || (!dirty && !newKey) || Boolean(problem || keyProblem)} onClick={save}>{saving ? "Saving…" : provider ? "Save" : "Remove endpoint"}</button>
        </>}>
        {feedback}
        {provider ? <>
          <div className="st-fields">
            <label className="st-field"><span>Base URL</span><input value={provider.baseUrl} spellCheck={false} onChange={event => editProvider(providerId, { baseUrl: event.target.value })} /></label>
            <label className="st-field"><span>Model</span><input value={provider.model} spellCheck={false} onChange={event => editProvider(providerId, { model: event.target.value })} /></label>
            {keyName && <label className="st-field"><span className="st-field-label">API key <small>{credentialLabel(modelKeys[keyName])}</small></span>
              <input type="password" autoComplete="off" spellCheck={false} aria-label={keySet(keyName) ? `Replace ${keyName}` : `Paste ${keyName}`}
                value={keyDraft} placeholder={keySet(keyName) ? "Paste to replace" : "Paste key"}
                onChange={event => { setKeyDraft(event.target.value); setNotice(""); setSaveError(null); setChecks({}); }} />
              {newKey && <small>Save the API key before testing.</small>}
            </label>}
          </div>
          <fieldset className="st-editor-options">
            <legend>Endpoint settings</legend>
            {unconfigured[providerId] && <p className="st-note">{unconfigured[providerId]}</p>}
            <label className="st-field"><span>Name</span><input value={provider.label} onChange={event => editProvider(providerId, { label: event.target.value })} /></label>
            <div className="st-two-fields">
              <label className="st-field"><span>Type</span><SettingsSelect value={provider.kind} onChange={event => editProvider(providerId, { kind: event.target.value as ModelProvider["kind"] })}>
                <option value="openai">OpenAI API</option><option value="vllm">OpenAI-compatible (vLLM)</option>
              </SettingsSelect></label>
              <label className="st-field"><span>Key variable</span><SettingsSelect value={keyName} onChange={event => { setKeyDraft(""); editProvider(providerId, { apiKeyEnv: event.target.value }); }}>
                <option value="">None</option>{KEY_NAMES.map(name => <option key={name} value={name}>{name}</option>)}
              </SettingsSelect></label>
            </div>
            <label className="st-check"><input type="checkbox" checked={provider.private} onChange={event => editProvider(providerId, { private: event.target.checked })} /> Private infrastructure under your control</label>
            <label className="st-check"><input type="checkbox" checked={provider.responsesApi} onChange={event => editProvider(providerId, { responsesApi: event.target.checked })} /> Responses API with reasoning summaries for Interbank</label>
            {provider.kind === "vllm" && loopback(provider.baseUrl) && <p className="st-note">Interbank connects through <code>host.docker.internal</code>. On Linux, vLLM must listen on the Docker bridge.</p>}
          </fieldset>
          {savedProvider && <button className="st-action st-remove" onClick={() => removeProvider(providerId)}
            disabled={busy || Object.keys(draft.providers).length === 1 || (draft.chain.length === 1 && draft.chain[0] === providerId)}><Trash2 size={15} /> Remove endpoint</button>}
        </> : <p className="st-note">Removing this endpoint also removes it from model routes.</p>}
      </SettingsDialog>}

      {editor?.type === "routing" && <SettingsDialog title="Model routing" onClose={closeEditor} busy={saving}
        actions={<button className="primary-button" disabled={saving || !dirty || Boolean(problem)} onClick={save}>{saving ? "Saving…" : "Save"}</button>} wide>
        {feedback}
        <p className="st-note">Each demo uses the first available model in its chain.</p>
        {!appId && <div className="st-route-block">
          <h3>Default chain</h3>
          <ChainEditor label="Default chain" chain={draft.chain} providers={draft.providers} status={providerStatus} onChange={chain => update({ ...draft, chain })} />
        </div>}
        {useCase && route && <div className="st-route-block">
          <h3>Demo override</h3>
          <label className="st-field"><span>Demo</span><SettingsSelect aria-label="Demo" value={useCase.id} onChange={event => setDemoId(event.target.value)}>
            {useCases.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
          </SettingsSelect></label>
          {route.overridden
            ? <ChainEditor label={`${useCase.title} chain`} chain={route.ids} providers={draft.providers} status={providerStatus} onChange={chain => setUseCase(useCase.id, { chain })} />
            : <p className="st-note">Default chain · {route.providers.map(({ id, provider: item }) => item?.label ?? id).join(" → ")}</p>}
          <button className="st-action" onClick={() => setUseCase(useCase.id, { chain: route.overridden ? undefined : [...draft.chain] }, true)}>
            {route.overridden ? "Use default chain" : "Customize chain"}
          </button>
          <label className="st-field"><span>Hosted models</span>
            <SettingsSelect aria-label={`${useCase.title} hosted models`} value={policyFor(draft, useCase.id)} onChange={event => setUseCase(useCase.id, { externalPolicy: event.target.value as ExternalPolicy })}>
              {(Object.keys(POLICY_LABEL) as ExternalPolicy[]).filter(value => !useCase.clientData || value !== "allow").map(value => <option key={value} value={value}>{POLICY_LABEL[value]}</option>)}
            </SettingsSelect>
            {useCase.clientData && <small>Hosted models require Cisco AI Defense in enforce mode for client data.</small>}
          </label>
        </div>}
      </SettingsDialog>}
    </section>
  );
}

type StatusFn = (id: string) => { tone: string; text: string } | null;

function ChainEditor({ label, chain, providers, status, onChange }: {
  label: string; chain: string[]; providers: Record<string, ModelProvider>; status: StatusFn; onChange: (chain: string[]) => void;
}) {
  const move = (index: number, by: number) => {
    const next = [...chain];
    next.splice(index + by, 0, ...next.splice(index, 1));
    onChange(next);
  };
  const available = Object.entries(providers).filter(([id]) => !chain.includes(id));
  return <>
    <ol className="st-chain" aria-label={label}>
      {chain.map((id, index) => {
        const provider = providers[id];
        const state = status(id);
        return <li className="st-chain-item" key={id}>
          <span className="st-chain-index">{index + 1}</span>
          <span className="st-chain-copy"><strong>{provider?.label ?? id}</strong>{state && <small>{state.text}</small>}</span>
          <span className="st-chain-actions">
            <button className="st-icon" type="button" aria-label={`Move ${provider?.label ?? id} up in ${label}`} disabled={index === 0} onClick={() => move(index, -1)}><ArrowUp size={15} /></button>
            <button className="st-icon" type="button" aria-label={`Move ${provider?.label ?? id} down in ${label}`} disabled={index === chain.length - 1} onClick={() => move(index, 1)}><ArrowDown size={15} /></button>
            <button className="st-icon" type="button" aria-label={`Remove ${provider?.label ?? id} from ${label}`} disabled={chain.length === 1} onClick={() => onChange(chain.filter(item => item !== id))}><X size={15} /></button>
          </span>
        </li>;
      })}
    </ol>
    {available.length > 0 && <SettingsSelect className="st-chain-add" aria-label={`Add a backend to ${label}`} value="" onChange={event => onChange([...chain, event.target.value])}>
      <option value="" disabled>Add fallback…</option>{available.map(([id, provider]) => <option key={id} value={id}>{provider.label}</option>)}
    </SettingsSelect>}
  </>;
}
