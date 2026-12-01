"use client";

import { createContext, useContext, useMemo, useState, type ReactNode } from "react";
import { appStorageKey, readStored, writeStored } from "../studio/storage";
import { createEmulatedRequest, liveDemoRequest, type DemoRequest, type EmulatedCapture } from "./emulated-transport";

type Input = Record<string, unknown>;
const Session = createContext<{ request: DemoRequest; recordedAt?: string; captureKey?: string; initialInputs?: Input[] }>({ request: liveDemoRequest });

export const useDemoSession = () => useContext(Session);

function sessionStorageOrNull() {
  try { return typeof window === "undefined" ? null : window.sessionStorage; } catch { return null; }
}

export function useEmulatedValue<T>(appId: string, name: string) {
  const key = appStorageKey(appId, `emulated-${name}`);
  const [value, setValue] = useState<T | null>(() => {
    try { return JSON.parse(readStored(sessionStorageOrNull(), key) ?? "null") as T | null; } catch { return null; }
  });
  const store = (next: T | null) => {
    setValue(next);
    writeStored(sessionStorageOrNull(), key, JSON.stringify(next));
  };
  return [value, store] as const;
}

export default function EmulatedSession({ appId, capture, children }: { appId: string; capture: EmulatedCapture; children: ReactNode }) {
  const selectionKey = appStorageKey(appId, `emulated-capture:${capture.recordedAt}`, capture.demoId);
  const [selected, setSelected] = useState(() => readStored(sessionStorageOrNull(), selectionKey) ?? "");
  const alternative = capture.alternatives?.find(item => item.id === selected);
  const captureKey = `${capture.recordedAt}:${alternative?.id ?? "default"}`;
  const value = useMemo(() => {
    const key = appStorageKey(appId, `emulated-exchange:${captureKey}`, capture.demoId);
    const selectedCapture = alternative ? {
      ...capture, ...alternative, exchanges: [...capture.exchanges.filter(entry => !entry.method), ...alternative.exchanges],
    } : capture;
    const initialInputs = selectedCapture.exchanges.flatMap(exchange => exchange.starts && exchange.input ? [exchange.input] : []);
    return {
      request: createEmulatedRequest(selectedCapture, sessionStorageOrNull() ?? undefined, key),
      recordedAt: capture.recordedAt, captureKey, initialInputs,
    };
  }, [appId, alternative, capture, captureKey]);

  return <>
    <p className="demo-status info" role="note"><strong>Emulated · captured Live responses</strong> · {alternative?.instructions ?? capture.instructions}</p>
    {capture.alternatives?.length ? <label className="emulated-scenario">Captured run
      <select value={selected} onChange={event => {
        const id = event.target.value;
        writeStored(sessionStorageOrNull(), selectionKey, id);
        setSelected(id);
      }}>
        <option value="">Approval scenario</option>
        {capture.alternatives.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
      </select>
    </label> : null}
    <Session.Provider key={captureKey} value={value}>{children}</Session.Provider>
  </>;
}
