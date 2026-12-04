import { at, inspect, spans, type PlatformDefinition } from "../../../app/map/drawio/platform-contract.ts";

export const platform: PlatformDefinition = {
  modelConsumers: [at("workload", "agent"), at("workload", "scope-judge"), at("workload", "quality-judge")], inspectModelIO: true,
  callSources: ["platform.maintenance-agent", "platform.maintenance-controls"], traceSource: "platform.maintenance-trace",
  runtimeDetail: "CPU-only Python service with local SQLite persistence. No local model weights or external domain accounts are required.",
  policyCaller: { scopeId: "workload", label: "Service enforcement", detail: "The application sends typed scope, grounding and execution verdicts to hosted Agent Control and applies its decision before release.", source: "platform.maintenance-controls" },
  beforeRouting: ({ describe }) => {
    describe("workload", "scope-judge", "Service scope judge", "service", undefined, ["platform.maintenance-controls"]);
    describe("workload", "quality-judge", "Answer quality judge", "service", undefined, ["platform.maintenance-controls"]);
    describe("workload", "agent", "Guidance agent", "agent");
    describe("workload", "search", "Search guidance", "tool", undefined, ["platform.maintenance-tools"]);
    describe("workload", "program", "Get program", "tool", undefined, ["platform.maintenance-tools"]);
    describe("workload", "verify", "Answer validation", "service", undefined, ["platform.maintenance-validation"]);
    describe("workload", "cases", "Local staff queue", "database", undefined, ["platform.maintenance-handoff"]);
  },
  connections: { status: "implemented", inspection: "application", connections: [
    ...["scope-judge", "quality-judge"].flatMap(id => [
      inspect(at("workload", id), at("defense", "guards"), ["platform.maintenance-inspection", "platform.maintenance-controls"], "Judge I/O / verdict"),
      inspect(at("workload", id), at("workload", "policy-check"), ["platform.maintenance-controls"], "Typed verdict / decision"),
      spans(at("workload", id), at("observe", "trace"), ["platform.maintenance-controls", "platform.maintenance-trace"]),
    ]),
    spans(at("workload", "policy-check"), at("observe", "trace"), ["platform.maintenance-controls"], "Control execution spans"),
    inspect(at("workload", "agent"), at("defense", "guards"), ["platform.maintenance-inspection"], "Untrusted I/O / verdict"),
    spans(at("workload", "agent"), at("observe", "trace"), ["platform.maintenance-trace", "platform.maintenance-delivery"]),
    spans(at("workload", "search"), at("observe", "trace"), ["platform.maintenance-tools"]),
    spans(at("workload", "program"), at("observe", "trace"), ["platform.maintenance-tools"]),
  ] },
};
