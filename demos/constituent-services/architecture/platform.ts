import { at, inspect, spans, type PlatformDefinition } from "../../../app/map/drawio/platform-contract.ts";

export const platform: PlatformDefinition = {
  modelConsumers: [at("workload", "agent"), at("workload", "scope-judge"), at("workload", "quality-judge")], inspectModelIO: true,
  callSources: ["platform.constituent-agent", "platform.constituent-controls"], traceSource: "platform.constituent-trace",
  runtimeDetail: "CPU-only Python service with local SQLite persistence. No local model weights or external domain accounts are required.",
  policyCaller: { scopeId: "workload", label: "DMV enforcement", detail: "The application sends typed scope, grounding and issuance verdicts to hosted Agent Control and applies its decision before release.", source: "platform.constituent-controls" },
  beforeRouting: ({ describe }) => {
    describe("workload", "scope-judge", "DMV scope judge", "service", undefined, ["platform.constituent-controls"]);
    describe("workload", "quality-judge", "Answer quality judge", "service", undefined, ["platform.constituent-controls"]);
    describe("workload", "agent", "Guidance agent", "agent");
    describe("workload", "search", "Search guidance", "tool", undefined, ["platform.constituent-tools"]);
    describe("workload", "program", "Get program", "tool", undefined, ["platform.constituent-tools"]);
    describe("workload", "verify", "Answer validation", "service", undefined, ["platform.constituent-validation"]);
    describe("workload", "cases", "Local staff queue", "database", undefined, ["platform.constituent-handoff"]);
  },
  connections: { status: "implemented", inspection: "application", connections: [
    ...["scope-judge", "quality-judge"].flatMap(id => [
      inspect(at("workload", id), at("defense", "guards"), ["platform.constituent-inspection", "platform.constituent-controls"], "Judge I/O / verdict"),
      inspect(at("workload", id), at("workload", "policy-check"), ["platform.constituent-controls"], "Typed verdict / decision"),
      spans(at("workload", id), at("observe", "trace"), ["platform.constituent-controls", "platform.constituent-trace"]),
    ]),
    spans(at("workload", "policy-check"), at("observe", "trace"), ["platform.constituent-controls"], "Control execution spans"),
    inspect(at("workload", "agent"), at("defense", "guards"), ["platform.constituent-inspection"], "Untrusted I/O / verdict"),
    spans(at("workload", "agent"), at("observe", "trace"), ["platform.constituent-trace", "platform.constituent-delivery"]),
    spans(at("workload", "search"), at("observe", "trace"), ["platform.constituent-tools"]),
    spans(at("workload", "program"), at("observe", "trace"), ["platform.constituent-tools"]),
  ] },
};
