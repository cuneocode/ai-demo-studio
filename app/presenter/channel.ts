/**
 * Present mode's presenter view: a second browser window that carries the talk track, timer, agenda,
 * readiness and fallback guidance, so the shared screen shows only the demo.
 *
 * The audience window owns the presentation. It publishes state over a same-origin BroadcastChannel and
 * applies the commands the presenter view sends back. Nothing leaves the browser.
 */

const PRESENTER_CHANNEL = "ai-demo-studio.v1:presenter";
export const PRESENTER_PATH = "/presenter";
const PRESENTER_WINDOW = "ai-demo-studio-presenter";
/** The presenter view announces itself this often; the audience treats it as closed after two misses. */
export const PRESENTER_HEARTBEAT_MS = 2000;
export const PRESENTER_TIMEOUT_MS = 5000;

export type TalkLine = { label: string; text: string };

export type PresenterMoment = {
  id: string;
  title: string;
  category: string;
  /** Planned minutes when the story outline gives one. */
  minutes?: number;
  ready: boolean;
  readiness: string;
};

export type PresenterState = {
  appId: string | null;
  appName: string;
  index: number;
  moments: PresenterMoment[];
  talk: TalkLine[];
  /** What to do if this moment's live dependency fails, derived from its actual modes. */
  fallback: string;
  /** The next moment's opening problem line, for the transition. */
  nextProblem: string | null;
  startedAt: number;
  momentStartedAt: number;
  canGuide: boolean;
  guiding: boolean;
};

export type AudienceMessage = { type: "state"; state: PresenterState } | { type: "ended" };
export type PresenterCommand = "next" | "prev" | "exit" | "guide" | "goto";
export type ConsoleMessage = { type: "hello" } | { type: "heartbeat" } | { type: "closed" } | { type: "command"; command: PresenterCommand; index?: number };

export function createPresenterSessionId(): string {
  // getRandomValues also works when Studio is served over HTTP.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export function openPresenterChannel(sessionId: string): BroadcastChannel | null {
  if (!sessionId || typeof BroadcastChannel === "undefined") return null;
  return new BroadcastChannel(`${PRESENTER_CHANNEL}:${sessionId}`);
}

/** Opens or focuses the presenter window for this Studio tab. */
export function openPresenterWindow(sessionId: string): boolean {
  const opened = window.open(`${PRESENTER_PATH}#${sessionId}`, `${PRESENTER_WINDOW}-${sessionId}`, "popup,width=1280,height=820");
  opened?.focus();
  return Boolean(opened);
}

export function formatElapsed(ms: number) {
  const total = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${minutes}:${seconds.toString().padStart(2, "0")}`;
}
