export type DemoRequest = (path: string, init?: RequestInit) => Promise<Response>;

type Exchange = {
  path: string;
  method?: "POST";
  input?: Record<string, unknown>;
  query?: Record<string, string>;
  status: number;
  body: unknown;
  recordedAt?: string;
  starts?: string;
  run?: string;
  step?: number;
  next?: number;
};

type CapturedRun = {
  events: unknown[];
  pages: Array<{ total: number; run: { id: string; status: string; [key: string]: unknown } }>;
};

export type EmulatedCapture = {
  version: 1;
  demoId: string;
  recordedAt: string;
  sourceRevision: string;
  sourceRuns: string[];
  instructions: string;
  exchanges: Exchange[];
  runs?: Record<string, CapturedRun>;
  alternatives?: Array<{
    id: string;
    label: string;
    instructions: string;
    exchanges: Exchange[];
    runs: Record<string, CapturedRun>;
  }>;
};

export const liveDemoRequest: DemoRequest = (path, init) => fetch(path, init);
export const CAPTURED_AT_HEADER = "X-Studio-Captured-At";
function json(body: unknown, status = 200, recordedAt?: string) {
  const headers = new Headers({ "Content-Type": "application/json" });
  if (recordedAt) headers.set(CAPTURED_AT_HEADER, recordedAt);
  return new Response(JSON.stringify(body), { status, headers });
}
const equal = (first: unknown, second: unknown): boolean => {
  if (first === second) return true;
  if (Array.isArray(first) && Array.isArray(second)) return first.length === second.length && first.every((item, index) => equal(item, second[index]));
  if (!first || !second || typeof first !== "object" || typeof second !== "object" || Array.isArray(first) || Array.isArray(second)) return false;
  const entries = Object.entries(first);
  return entries.length === Object.keys(second).length && entries.every(([key, value]) => equal(value, (second as Record<string, unknown>)[key]));
};

const readInput = (body: RequestInit["body"]): Record<string, unknown> => {
  if (body instanceof FormData) return Object.fromEntries(Array.from(body, ([key, value]) => [key, typeof value === "string" ? value : value.name]));
  if (typeof body !== "string") return {};
  try { return JSON.parse(body) as Record<string, unknown>; } catch { return {}; }
};

export function createEmulatedRequest(capture: EmulatedCapture, storage?: Pick<Storage, "getItem" | "setItem">, key?: string): DemoRequest {
  const state: { aliases: Record<string, string>; steps: Record<string, number> } = { aliases: {}, steps: {} };
  try {
    const saved = storage && key && storage.getItem(key);
    if (saved) Object.assign(state, JSON.parse(saved));
  } catch { /* The capture remains usable without browser storage. */ }

  const resolve = (id: string) => Object.hasOwn(state.aliases, id) ? state.aliases[id] : id;
  const progress = (id: string) => Object.hasOwn(state.steps, id) ? state.steps[id] : undefined;
  const persist = () => {
    try { if (storage && key) storage.setItem(key, JSON.stringify(state)); } catch { /* Storage can be unavailable. */ }
  };
  return async (path, init) => {
    init?.signal?.throwIfAborted();
    const url = new URL(path, "http://studio.invalid");
    if (url.origin !== "http://studio.invalid") return json({ detail: "External requests require Live." }, 422);
    const method = init?.method?.toUpperCase() ?? "GET";
    const runPath = /^(.*\/runs\/)([^/]+)(.*)$/.exec(url.pathname);
    const runId = runPath ? resolve(decodeURIComponent(runPath[2])) : undefined;
    const canonicalPath = runPath ? runPath[1] + encodeURIComponent(runId!) + runPath[3] : url.pathname;

    if (method === "GET" && runId && !runPath?.[3]) {
      const index = progress(runId);
      const journal = Object.hasOwn(capture.runs ?? {}, runId) ? capture.runs?.[runId] : undefined;
      const page = index === undefined ? undefined : journal?.pages[index];
      if (journal && page) {
        const after = Math.max(0, Number(url.searchParams.get("after")) || 0);
        return json({ run: page.run, events: journal.events.slice(after, page.total), total: page.total });
      }
    }

    const input = readInput(init?.body);
    const exchange = capture.exchanges.find(entry =>
      (entry.method ?? "GET") === method && entry.path === canonicalPath
      && Object.entries(entry.query ?? {}).every(([name, value]) => url.searchParams.get(name) === value)
      && Object.entries(entry.input ?? {}).every(([name, value]) =>
        equal(name === "run_id" && typeof input[name] === "string" ? resolve(input[name]) : input[name], value))
      && (!entry.run || progress(entry.run) === entry.step),
    );

    if (exchange) {
      if (exchange.starts) {
        state.steps[exchange.starts] = 0;
        if (typeof input.run_id === "string" && /^[\w.:-]{1,160}$/.test(input.run_id)) state.aliases[input.run_id] = exchange.starts;
        persist();
      }
      if (exchange.run && exchange.next !== undefined) {
        state.steps[exchange.run] = exchange.next;
        persist();
      }
      return json(exchange.body, exchange.status, exchange.recordedAt ?? capture.recordedAt);
    }

    if (method === "GET" && url.origin === "http://studio.invalid" && /^\/api\/studio\/(recordings|examples|architecture-source)\//.test(url.pathname)) {
      return liveDemoRequest(path, init);
    }
    return json({ detail: "This input or action is outside the selected Live captures. Use the listed Emulated examples or switch to Live." }, runPath && method === "GET" ? 404 : 422);
  };
}
