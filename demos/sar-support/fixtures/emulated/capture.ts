import type { EmulatedCapture } from "../../../../app/run/emulated-transport.ts";
import original from "./capture.json" with { type: "json" };
import sourceInputs from "./source-inputs.json" with { type: "json" };
import explained from "./explained-novak.json" with { type: "json" };
import structuring from "./structuring-harbor.json" with { type: "json" };

const capture = original as EmulatedCapture;
const additionalExchanges = [...explained.exchanges, ...structuring.exchanges] as EmulatedCapture["exchanges"];
const additionalRuns = { ...explained.runs, ...structuring.runs };

export default {
  ...capture,
  sourceRuns: [...capture.sourceRuns, ...explained.sourceRuns, ...structuring.sourceRuns],
  exchanges: [...capture.exchanges, ...sourceInputs, ...additionalExchanges],
  runs: { ...capture.runs, ...additionalRuns },
  alternatives: capture.alternatives?.map(alternative => ({
    ...alternative,
    exchanges: [...alternative.exchanges, ...additionalExchanges],
    runs: { ...alternative.runs, ...additionalRuns },
  })),
} as EmulatedCapture;
