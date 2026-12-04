import type { DemoDefinition } from "../../config/demo-contract.ts";

export const definition = {
  id: "enterprise-knowledge",
  title: "Enterprise knowledge assistant",
  description: "Help employees review cited Cedar Company guidance with inspected model calls, hosted controls and confirmed staff review.",
  outcome: "A cited next step and a resident-confirmed local staff case.",
  iconKey: "Boxes",
  accent: "blue",
  solutions: ["AI Defense", "Splunk Observability", "AI Infrastructure"],
  signal: "Grounded guidance and staff review",
  stage: "Interactive",
  mode: "live",
  emulated: true,
  architectureId: "enterprise-knowledge",
  runtimeId: "knowledge",
  workspaceKey: "knowledge",
  model: { calls: "Enterprise knowledge assistant and policy judges", applies: "Next question", clientData: true },
  assets: {
    ui: "demos/enterprise-knowledge/ui/Workspace.tsx",
    narrative: "demos/enterprise-knowledge/narrative.ts",
    presenter: "demos/enterprise-knowledge/presenter-notes.ts",
  },
} satisfies DemoDefinition;
