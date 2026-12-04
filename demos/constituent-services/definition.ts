import type { DemoDefinition } from "../../config/demo-contract.ts";

export const definition = {
  id: "constituent-services",
  title: "DMV assistant",
  description: "Prepare driver license and vehicle registration documents with cited guidance, inspected model calls, hosted controls and clerk review.",
  outcome: "A cited next step and a resident-confirmed local staff case.",
  iconKey: "Building2",
  accent: "blue",
  solutions: ["AI Defense", "Splunk Observability", "AI Infrastructure"],
  signal: "DMV guidance and guarded clerk handoff",
  stage: "Interactive",
  mode: "live",
  emulated: true,
  architectureId: "constituent-services",
  runtimeId: "constituent",
  workspaceKey: "constituent",
  model: { calls: "DMV agent and policy judges", applies: "Next question", clientData: true },
  assets: {
    ui: "demos/constituent-services/ui/Workspace.tsx",
    narrative: "demos/constituent-services/narrative.ts",
    presenter: "demos/constituent-services/presenter-notes.ts",
  },
} satisfies DemoDefinition;
