"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { PRESENTER_TIMEOUT_MS, openPresenterChannel, type AudienceMessage, type ConsoleMessage, type PresenterCommand, type PresenterState } from "./channel";

/**
 * The audience side of the presenter view. Mounted only while presenting: it publishes the current state,
 * applies commands from the presenter view, and reports whether a presenter view is connected so the
 * shared screen can keep the talk track off-screen.
 */
export function usePresenterLink(sessionId: string, state: PresenterState, onCommand: (command: PresenterCommand, index?: number) => void) {
  const channel = useRef<BroadcastChannel | null>(null);
  const latest = useRef(state);
  const handler = useRef(onCommand);
  const lastSeen = useRef(0);
  const [connected, setConnected] = useState(false);
  useLayoutEffect(() => { latest.current = state; handler.current = onCommand; });

  useEffect(() => {
    const bus = openPresenterChannel(sessionId);
    if (!bus) return;
    channel.current = bus;
    const publish = () => bus.postMessage({ type: "state", state: latest.current } satisfies AudienceMessage);
    bus.onmessage = (event: MessageEvent<ConsoleMessage>) => {
      const message = event.data;
      if (message.type === "closed") { lastSeen.current = 0; setConnected(false); return; }
      lastSeen.current = Date.now();
      setConnected(true);
      if (message.type === "hello") publish();
      else if (message.type === "command") handler.current(message.command, message.index);
    };
    publish();
    const watch = window.setInterval(() => {
      if (lastSeen.current && Date.now() - lastSeen.current > PRESENTER_TIMEOUT_MS) { lastSeen.current = 0; setConnected(false); }
    }, 1000);
    const ended = () => bus.postMessage({ type: "ended" } satisfies AudienceMessage);
    window.addEventListener("pagehide", ended);
    return () => { window.clearInterval(watch); window.removeEventListener("pagehide", ended); ended(); bus.close(); channel.current = null; };
  }, [sessionId]);

  const serialized = JSON.stringify(state);
  useEffect(() => {
    channel.current?.postMessage({ type: "state", state: latest.current } satisfies AudienceMessage);
  }, [serialized]);

  return connected;
}
