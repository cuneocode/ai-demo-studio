"use client";

import { useEffect, useState } from "react";
import { ArrowLeft, ArrowRight, CircleAlert, Clock3, CornerDownRight, MonitorCheck, PanelBottom, PictureInPicture2 } from "lucide-react";
import { formatElapsed, type TalkLine } from "./channel";
import "./notes-panel.css";

export type NotesTiming = { startedAt: number; momentStartedAt: number; minutes?: number; totalMinutes?: number };

/** Wall-clock time that ticks once a second; 0 until the first tick so server and client render alike. */
export function useNow() {
  const [now, setNow] = useState(0);
  useEffect(() => {
    const tick = () => setNow(Date.now());
    const first = window.setTimeout(tick, 0);
    const every = window.setInterval(tick, 1000);
    return () => { window.clearTimeout(first); window.clearInterval(every); };
  }, []);
  return now;
}

type Props = {
  mode: "docked" | "floating";
  index: number; total: number; title: string;
  talk: TalkLine[]; fallback?: string; nextTitle?: string | null; timing?: NotesTiming;
  onPopOut?: () => void; onDock?: () => void; onPrev?: () => void; onNext?: () => void;
};

/**
 * The presenter's notes for one moment: the original talk track plus timers, a fallback and the next moment.
 * Docked, it sits in the presenter bar as before. Floating, it fills an always-on-top window that a
 * window or tab share does not capture.
 */
export default function NotesPanel({ mode, index, total, title, talk, fallback, nextTitle, timing, onPopOut, onDock, onPrev, onNext }: Props) {
  const now = useNow();
  const momentMs = timing && now ? now - timing.momentStartedAt : 0;
  const totalMs = timing && now ? now - timing.startedAt : 0;
  const over = Boolean(timing?.minutes && momentMs > timing.minutes * 60_000);
  const floating = mode === "floating";
  return (
    <section className={`presenter-notes-panel ${mode}`} aria-label="Presenter notes">
      <header className="pn-head">
        {floating ? <span className="pn-moment"><small>Moment {index + 1} of {total}</small><strong>{title}</strong></span> : null}
        {timing ? <>
          <span className={`pn-timer${over ? " over" : ""}`} role="timer" aria-label="Time on this moment"><Clock3 size={15} aria-hidden="true" /><strong>{formatElapsed(momentMs)}</strong><small>{timing.minutes ? `of ${timing.minutes} min${over ? " · over" : ""}` : "this moment"}</small></span>
          <span className="pn-timer total" role="timer" aria-label="Total presentation time"><strong>{formatElapsed(totalMs)}</strong><small>{timing.totalMinutes ? `of ${timing.totalMinutes} min total` : "total"}</small></span>
        </> : null}
        {onPopOut ? <button type="button" className="secondary-button pn-action" onClick={onPopOut} title="Float the notes in a separate window that stays on top. Share only the Studio window or tab and the audience will not see it."><PictureInPicture2 size={15} aria-hidden="true" /> Pop out</button> : null}
      </header>
      <ul className="presenter-notes" aria-label="Talk track">{talk.map((line) => <li key={line.label}><b>{line.label}</b>{line.text}</li>)}</ul>
      {fallback || nextTitle ? <div className="pn-extra">
        {fallback ? <p className="pn-fallback"><b><CircleAlert size={14} aria-hidden="true" /> If it fails</b><span>{fallback}</span></p> : null}
        {nextTitle ? <p className="pn-next"><b><CornerDownRight size={14} aria-hidden="true" /> Next</b><span>{nextTitle}</span></p> : null}
      </div> : null}
      {floating ? <footer className="pn-foot">
        <span className="pn-share"><MonitorCheck size={15} aria-hidden="true" /> Share only the Studio window or tab to keep this hidden.</span>
        <span className="pn-nav">
          {onDock ? <button type="button" className="secondary-button pn-dock" onClick={onDock} title="Return the notes to the presenter bar"><PanelBottom size={15} aria-hidden="true" /> Dock</button> : null}
          <button type="button" className="secondary-button" onClick={onPrev} disabled={index === 0}><ArrowLeft size={15} aria-hidden="true" /> Previous</button>
          <button type="button" className="primary-button" onClick={onNext}>{index === total - 1 ? "Finish" : "Next"} <ArrowRight size={15} aria-hidden="true" /></button>
        </span>
      </footer> : null}
    </section>
  );
}

type PictureInPictureApi = { requestWindow(options: { width: number; height: number }): Promise<Window> };

/** Chrome and Edge's Document Picture-in-Picture: an always-on-top window the page can render into. */
export function floatingWindowApi(): PictureInPictureApi | null {
  return typeof window !== "undefined" && "documentPictureInPicture" in window ? (window as unknown as { documentPictureInPicture: PictureInPictureApi }).documentPictureInPicture : null;
}

/** Gives the floating window Studio's theme, fonts and styles so the same components render there. */
export function mirrorDocument(source: Document, target: Document) {
  for (const attribute of Array.from(source.documentElement.attributes)) target.documentElement.setAttribute(attribute.name, attribute.value);
  target.body.className = source.body.className;
  for (const sheet of Array.from(source.styleSheets)) {
    try {
      const style = target.createElement("style");
      style.textContent = Array.from(sheet.cssRules).map((rule) => rule.cssText).join("\n");
      target.head.append(style);
    } catch {
      if (!sheet.href) continue;
      const link = target.createElement("link");
      link.rel = "stylesheet";
      link.href = sheet.href;
      target.head.append(link);
    }
  }
}
