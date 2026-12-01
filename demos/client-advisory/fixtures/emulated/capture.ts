import type { EmulatedCapture } from "../../../../app/run/emulated-transport.ts";
import original from "./capture.json" with { type: "json" };
import okafor from "./okafor.json" with { type: "json" };
import priya from "./priya-approvals.json" with { type: "json" };

const capture = original as EmulatedCapture;
const additionalExchanges = [...okafor.exchanges, ...priya.exchanges] as EmulatedCapture["exchanges"];

export default {
  ...capture,
  sourceRuns: [...capture.sourceRuns, ...okafor.sourceRuns, ...priya.sourceRuns],
  exchanges: [...capture.exchanges, ...additionalExchanges],
  runs: { ...capture.runs, ...okafor.runs },
  alternatives: capture.alternatives?.map(alternative => ({
    ...alternative,
    exchanges: [...alternative.exchanges, ...additionalExchanges.filter(exchange => exchange.method)],
    runs: { ...alternative.runs, ...okafor.runs },
  })),
} as EmulatedCapture;
