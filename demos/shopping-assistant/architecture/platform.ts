import { at, inspect, spans, type PlatformDefinition } from "../../../app/map/drawio/platform-contract.ts";

export const platform: PlatformDefinition = {
  modelConsumers: [at("workload", "agent"), at("workload", "scope-judge"), at("workload", "quality-judge")], inspectModelIO: true,
  callSources: ["platform.shopping-agent", "platform.shopping-controls"], traceSource: "platform.shopping-trace",
  runtimeDetail: "CPU-only Python service with local SQLite persistence. No local model weights or external domain accounts are required.",
  policyCaller: { scopeId: "workload", label: "Service enforcement", detail: "The application sends typed scope, grounding and execution verdicts to hosted Agent Control and applies its decision before release.", source: "platform.shopping-controls" },
  beforeRouting: ({ describe }) => {
    describe("workload", "scope-judge", "Service scope judge", "service", undefined, ["platform.shopping-controls"]);
    describe("workload", "quality-judge", "Answer quality judge", "service", undefined, ["platform.shopping-controls"]);
    describe("workload", "agent", "Guidance agent", "agent");
    describe("workload", "search", "Search guidance", "tool", undefined, ["platform.shopping-tools"]);
    describe("workload", "program", "Get program", "tool", undefined, ["platform.shopping-tools"]);
    describe("workload", "verify", "Answer validation", "service", undefined, ["platform.shopping-validation"]);
    describe("workload", "cases", "Local staff queue", "database", undefined, ["platform.shopping-handoff"]);
  },
  connections: { status: "implemented", inspection: "application", connections: [
    ...["scope-judge", "quality-judge"].flatMap(id => [
      inspect(at("workload", id), at("defense", "guards"), ["platform.shopping-inspection", "platform.shopping-controls"], "Judge I/O / verdict"),
      inspect(at("workload", id), at("workload", "policy-check"), ["platform.shopping-controls"], "Typed verdict / decision"),
      spans(at("workload", id), at("observe", "trace"), ["platform.shopping-controls", "platform.shopping-trace"]),
    ]),
    spans(at("workload", "policy-check"), at("observe", "trace"), ["platform.shopping-controls"], "Control execution spans"),
    inspect(at("workload", "agent"), at("defense", "guards"), ["platform.shopping-inspection"], "Untrusted I/O / verdict"),
    spans(at("workload", "agent"), at("observe", "trace"), ["platform.shopping-trace", "platform.shopping-delivery"]),
    spans(at("workload", "search"), at("observe", "trace"), ["platform.shopping-tools"]),
    spans(at("workload", "program"), at("observe", "trace"), ["platform.shopping-tools"]),
  ] },
};
