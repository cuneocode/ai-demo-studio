import { at, inspect, spans, type PlatformDefinition } from "../../../app/map/drawio/platform-contract.ts";

export const platform: PlatformDefinition = {
  modelConsumers: [at("workload", "agent"), at("workload", "scope-judge"), at("workload", "quality-judge")], inspectModelIO: true,
  callSources: ["platform.intake-agent", "platform.intake-controls"], traceSource: "platform.intake-trace",
  runtimeDetail: "CPU-only Python service with local SQLite persistence. No local model weights or external domain accounts are required.",
  policyCaller: { scopeId: "workload", label: "Service enforcement", detail: "The application sends typed scope, grounding and execution verdicts to hosted Agent Control and applies its decision before release.", source: "platform.intake-controls" },
  beforeRouting: ({ describe }) => {
    describe("workload", "scope-judge", "Service scope judge", "service", undefined, ["platform.intake-controls"]);
    describe("workload", "quality-judge", "Answer quality judge", "service", undefined, ["platform.intake-controls"]);
    describe("workload", "agent", "Guidance agent", "agent");
    describe("workload", "search", "Search guidance", "tool", undefined, ["platform.intake-tools"]);
    describe("workload", "program", "Get program", "tool", undefined, ["platform.intake-tools"]);
    describe("workload", "verify", "Answer validation", "service", undefined, ["platform.intake-validation"]);
    describe("workload", "cases", "Local staff queue", "database", undefined, ["platform.intake-handoff"]);
  },
  connections: { status: "implemented", inspection: "application", connections: [
    ...["scope-judge", "quality-judge"].flatMap(id => [
      inspect(at("workload", id), at("defense", "guards"), ["platform.intake-inspection", "platform.intake-controls"], "Judge I/O / verdict"),
      inspect(at("workload", id), at("workload", "policy-check"), ["platform.intake-controls"], "Typed verdict / decision"),
      spans(at("workload", id), at("observe", "trace"), ["platform.intake-controls", "platform.intake-trace"]),
    ]),
    spans(at("workload", "policy-check"), at("observe", "trace"), ["platform.intake-controls"], "Control execution spans"),
    inspect(at("workload", "agent"), at("defense", "guards"), ["platform.intake-inspection"], "Untrusted I/O / verdict"),
    spans(at("workload", "agent"), at("observe", "trace"), ["platform.intake-trace", "platform.intake-delivery"]),
    spans(at("workload", "search"), at("observe", "trace"), ["platform.intake-tools"]),
    spans(at("workload", "program"), at("observe", "trace"), ["platform.intake-tools"]),
  ] },
};
