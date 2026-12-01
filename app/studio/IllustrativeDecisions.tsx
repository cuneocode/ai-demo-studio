"use client";

import { useState } from "react";
import { guideAnchor } from "../guide/anchors";
import { appStorageKey, readStored, writeStored } from "./storage";
import kyc from "../../demos/kyc-processing/fixtures/emulated/decisions.json";
import transaction from "../../demos/transaction-llm/fixtures/emulated/decisions.json";

function localStorageOrNull() {
  try { return typeof window === "undefined" ? null : window.localStorage; } catch { return null; }
}

export default function IllustrativeDecisions({ appId, demoId, row }: { appId: string; demoId: string; row: number }) {
  const fixtures = demoId === "kyc-processing" ? kyc : demoId === "transaction-llm" ? transaction : null;
  const [recent, setRecent] = useState("");
  if (!fixtures || !fixtures.actions[row]) return null;
  const key = appStorageKey(appId, `emulated-decision:${fixtures.version}:${row}`, demoId);
  const result = recent || readStored(localStorageOrNull(), key);
  const transactionExample = demoId === "transaction-llm" && row === 0;
  return <>
    {fixtures.actions[row].map(({ label, outcome }) => <button key={label} className="secondary-button" type="button" {...(transactionExample && guideAnchor("transaction.route"))} onClick={() => {
      setRecent(outcome);
      writeStored(localStorageOrNull(), key, outcome);
    }}>{label}</button>)}
    {result && <p role="status" {...(transactionExample && guideAnchor("transaction.outcome"))}>{result}</p>}
  </>;
}
