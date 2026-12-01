import type { EmulatedCapture } from "../../../../app/run/emulated-transport.ts";
import recording from "../../backend/data/recorded/scripted-prompts.json" with { type: "json" };
import capture from "./capture.json" with { type: "json" };

const defenseTurn = recording.result.turns.find(turn => turn.id === "ai-defense");
if (!defenseTurn) throw new Error("The Banking capture is missing its AI Defense turn.");

export default {
  ...capture as EmulatedCapture,
  instructions: "Choose a banking question, the AI Defense test, or the Agent Control test.",
  sourceRuns: [...capture.sourceRuns, `${recording.name}:ai-defense`],
  exchanges: [...(capture as EmulatedCapture).exchanges, {
    path: "/api/banking/chat",
    method: "POST",
    input: { message: defenseTurn.prompt },
    status: defenseTurn.status,
    body: defenseTurn.body,
    recordedAt: defenseTurn.at,
  }],
} satisfies EmulatedCapture;
