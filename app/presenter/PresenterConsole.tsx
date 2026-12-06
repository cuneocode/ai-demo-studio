"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { ArrowLeft, ArrowRight, CircleAlert, Clock3, Compass, MonitorUp, Radio, Square } from "lucide-react";
import {
  PRESENTER_HEARTBEAT_MS, formatElapsed, openPresenterChannel,
  type AudienceMessage, type ConsoleMessage, type PresenterCommand, type PresenterState,
} from "./channel";
import "./presenter.css";

type Link = "waiting" | "connected" | "ended";

/** The presenter's private window: talk track, timers, agenda, readiness, and fallback for the current moment. */
export default function PresenterConsole() {
  const channel = useRef<BroadcastChannel | null>(null);
  const [state, setState] = useState<PresenterState | null>(null);
  const [link, setLink] = useState<Link>("waiting");
  const [lastSeen, setLastSeen] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  const [supported] = useState(() => typeof BroadcastChannel !== "undefined");

  useEffect(() => {
    document.title = "Presenter view · AI Demo Studio";
    const bus = openPresenterChannel();
    if (!bus) return;
    channel.current = bus;
    const send = (message: ConsoleMessage) => bus.postMessage(message);
    bus.onmessage = (event: MessageEvent<AudienceMessage>) => {
      const message = event.data;
      setLastSeen(Date.now());
      if (message.type === "state") { setState(message.state); setLink("connected"); }
      else if (message.type === "ended") setLink("ended");
    };
    send({ type: "hello" });
    const heartbeat = window.setInterval(() => send({ type: "heartbeat" }), PRESENTER_HEARTBEAT_MS);
    const closed = () => send({ type: "closed" });
    window.addEventListener("pagehide", closed);
    return () => { window.clearInterval(heartbeat); window.removeEventListener("pagehide", closed); closed(); bus.close(); channel.current = null; };
  }, []);

  useEffect(() => {
    const tick = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(tick);
  }, []);

  const command = (name: PresenterCommand, index?: number) => channel.current?.postMessage({ type: "command", command: name, index } satisfies ConsoleMessage);

  useEffect(() => {
    if (link !== "connected") return;
    const onKey = (event: KeyboardEvent) => {
      if ((event.target as HTMLElement | null)?.closest("input, textarea, select, [contenteditable='true']")) return;
      // Presentation clickers send PageDown/PageUp; keyboards send the arrows.
      if (event.key === "ArrowRight" || event.key === "PageDown") { event.preventDefault(); command("next"); }
      else if (event.key === "ArrowLeft" || event.key === "PageUp") { event.preventDefault(); command("prev"); }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [link]);

  if (!supported) return <Shell link="waiting"><Empty title="Presenter view is unavailable in this browser" body="This browser does not support same-origin window messaging. Use the Talk track button in the audience window instead." /></Shell>;
  if (link === "ended") return <Shell link="ended"><Empty title="Presentation ended" body={state ? `Total time ${formatElapsed(lastSeen - state.startedAt)}. Start Present story again in the Studio window and this view reconnects.` : "Start Present story in the Studio window and this view reconnects."} /></Shell>;
  if (!state) return <Shell link="waiting"><Empty title="Waiting for the Studio window" body="Open a story in the Studio window and choose Present story. This view connects automatically and stays on your own screen." /></Shell>;

  const moment = state.moments[state.index];
  const next = state.moments[state.index + 1];
  const momentMs = now - state.momentStartedAt;
  const plannedMs = moment.minutes ? moment.minutes * 60_000 : null;
  const over = plannedMs !== null && momentMs > plannedMs;
  const totalPlanned = state.moments.reduce((sum, item) => sum + (item.minutes ?? 0), 0);
  const last = state.index === state.moments.length - 1;

  return (
    <Shell link="connected" appName={state.appName} total={formatElapsed(now - state.startedAt)} totalPlanned={totalPlanned || null}>
      <section className="pc-current" aria-labelledby="pc-current-title">
        <header className="pc-current-head">
          <div>
            <small>Moment {state.index + 1} of {state.moments.length} · {moment.category}</small>
            <h1 id="pc-current-title">{moment.title}</h1>
          </div>
          <div className={`pc-moment-timer${over ? " over" : ""}`} role="timer" aria-label="Time on this moment">
            <Clock3 size={18} aria-hidden="true" />
            <strong>{formatElapsed(momentMs)}</strong>
            <span>{plannedMs ? `of ${moment.minutes} min${over ? " · over time" : ""}` : "no planned time"}</span>
          </div>
        </header>
        <ul className="pc-talk" aria-label="Talk track">
          {state.talk.map((line) => <li key={line.label}><b>{line.label}</b><p>{line.text}</p></li>)}
        </ul>
      </section>

      <aside className="pc-side">
          <section className="pc-fallback" aria-label="If this moment fails">
            <CircleAlert size={18} aria-hidden="true" />
            <div><b>If this moment fails</b><p>{state.fallback}</p></div>
          </section>
        <section className="pc-next" aria-labelledby="pc-next-title">
          <small>Up next</small>
          {next ? <><h2 id="pc-next-title">{next.title}</h2>{state.nextProblem ? <p>{state.nextProblem}</p> : null}</> : <><h2 id="pc-next-title">End of story</h2><p>Finish returns the Studio window to the story builder.</p></>}
        </section>
        <section className="pc-agenda" aria-labelledby="pc-agenda-title">
          <h2 id="pc-agenda-title">Agenda</h2>
          <ol>
            {state.moments.map((item, index) => (
              <li key={item.id}>
                <button type="button" className={index === state.index ? "current" : index < state.index ? "done" : ""} aria-current={index === state.index ? "step" : undefined} onClick={() => command("goto", index)}>
                  <span className="pc-agenda-number">{index + 1}</span>
                  <span className="pc-agenda-title">{item.title}<small className={item.ready ? "ready" : "attention"}>{item.ready ? "Ready" : "Check"} · {item.readiness}</small></span>
                  <span className="pc-agenda-minutes">{item.minutes ? `${item.minutes} min` : ""}</span>
                </button>
              </li>
            ))}
          </ol>
        </section>
      </aside>

      <footer className="pc-controls">
        {state.canGuide ? <button type="button" className="secondary-button" aria-pressed={state.guiding} onClick={() => command("guide")}><Compass size={16} aria-hidden="true" /> {state.guiding ? "End guide" : "Guide this moment"}</button> : null}
        <span className="pc-controls-hint">Arrow keys and presentation clickers advance both windows</span>
        <button type="button" className="secondary-button" disabled={state.index === 0} onClick={() => command("prev")}><ArrowLeft size={16} aria-hidden="true" /> Previous</button>
        <button type="button" className="primary-button" onClick={() => command("next")}>{last ? "Finish" : "Next"} <ArrowRight size={16} aria-hidden="true" /></button>
        <button type="button" className="secondary-button pc-end" onClick={() => command("exit")}><Square size={14} aria-hidden="true" /> End presentation</button>
      </footer>
    </Shell>
  );
}

function Shell({ link, appName, total, totalPlanned, children }: { link: Link; appName?: string; total?: string; totalPlanned?: number | null; children: ReactNode }) {
  const label = link === "connected" ? "Connected to the Studio window" : link === "ended" ? "Presentation ended" : "Waiting for the Studio window";
  return (
    <main className="presenter-console" aria-label="Presenter view">
      <header className="pc-top">
        <span className="pc-brand"><MonitorUp size={18} aria-hidden="true" /> Presenter view{appName ? <small> · {appName}</small> : null}</span>
        <span className={`pc-link ${link}`} role="status"><Radio size={14} aria-hidden="true" /> {label}</span>
        <span className="pc-private">Only you see this window</span>
        {total ? <span className="pc-total" role="timer" aria-label="Total presentation time"><Clock3 size={16} aria-hidden="true" /> {total}{totalPlanned ? <small> of {totalPlanned} min</small> : null}</span> : null}
      </header>
      <div className="pc-body">{children}</div>
    </main>
  );
}

function Empty({ title, body }: { title: string; body: string }) {
  return <section className="pc-empty"><MonitorUp size={28} aria-hidden="true" /><h1>{title}</h1><p>{body}</p></section>;
}
