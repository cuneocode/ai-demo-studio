import { at, inspect, spans, type PlatformDefinition } from "../../../app/map/drawio/platform-contract.ts";

export const platform: PlatformDefinition = {
  modelConsumers: [at("workload", "agent"), at("workload", "scope-judge"), at("workload", "quality-judge")], inspectModelIO: true,
  callSources: ["platform.knowledge-agent", "platform.knowledge-controls"], traceSource: "platform.knowledge-trace",
  runtimeDetail: "CPU-only Python service with local SQLite persistence. No local model weights or external domain accounts are required.",
  policyCaller: { scopeId: "workload", label: "Service enforcement", detail: "The application sends typed scope, grounding and execution verdicts to hosted Agent Control and applies its decision before release.", source: "platform.knowledge-controls" },
  beforeRouting: ({ describe }) => {
    describe("workload", "scope-judge", "Service scope judge", "service", undefined, ["platform.knowledge-controls"]);
    describe("workload", "quality-judge", "Answer quality judge", "service", undefined, ["platform.knowledge-controls"]);
    describe("workload", "agent", "Guidance agent", "agent");
    describe("workload", "search", "Search guidance", "tool", undefined, ["platform.knowledge-tools"]);
    describe("workload", "program", "Get program", "tool", undefined, ["platform.knowledge-tools"]);
    describe("workload", "verify", "Answer validation", "service", undefined, ["platform.knowledge-validation"]);
    describe("workload", "cases", "Local staff queue", "database", undefined, ["platform.knowledge-handoff"]);
  },
  connections: { status: "implemented", inspection: "application", connections: [
    ...["scope-judge", "quality-judge"].flatMap(id => [
      inspect(at("workload", id), at("defense", "guards"), ["platform.knowledge-inspection", "platform.knowledge-controls"], "Judge I/O / verdict"),
      inspect(at("workload", id), at("workload", "policy-check"), ["platform.knowledge-controls"], "Typed verdict / decision"),
      spans(at("workload", id), at("observe", "trace"), ["platform.knowledge-controls", "platform.knowledge-trace"]),
    ]),
    spans(at("workload", "policy-check"), at("observe", "trace"), ["platform.knowledge-controls"], "Control execution spans"),
    inspect(at("workload", "agent"), at("defense", "guards"), ["platform.knowledge-inspection"], "Untrusted I/O / verdict"),
    spans(at("workload", "agent"), at("observe", "trace"), ["platform.knowledge-trace", "platform.knowledge-delivery"]),
    spans(at("workload", "search"), at("observe", "trace"), ["platform.knowledge-tools"]),
    spans(at("workload", "program"), at("observe", "trace"), ["platform.knowledge-tools"]),
  ] },
};
