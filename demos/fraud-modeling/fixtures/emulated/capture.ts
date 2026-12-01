import type { EmulatedCapture } from "../../../../app/run/emulated-transport.ts";
import original from "./capture.json" with { type: "json" };
import notes from "./analyst-note.json" with { type: "json" };

const capture = original as EmulatedCapture;

export default {
  ...capture,
  sourceRuns: [...capture.sourceRuns, ...notes.sourceRuns],
  exchanges: [...capture.exchanges, ...notes.exchanges.map(exchange => ({ ...exchange, method: "POST" as const }))],
} satisfies EmulatedCapture;
