import type { DemoDefinition } from "../../config/demo-contract.ts";

export const definition = {
  id: "maintenance-assistant",
  title: "Maintenance assistant",
  description: "Help operators review cited Alder Works guidance with inspected model calls, hosted controls and confirmed staff review.",
  outcome: "A cited next step and a resident-confirmed local staff case.",
  iconKey: "Factory",
  accent: "blue",
  solutions: ["AI Defense", "Splunk Observability", "AI Infrastructure"],
  signal: "Grounded guidance and staff review",
  stage: "Interactive",
  mode: "live",
  emulated: true,
  architectureId: "maintenance-assistant",
  runtimeId: "maintenance",
  workspaceKey: "maintenance",
  model: { calls: "Maintenance assistant and policy judges", applies: "Next question", clientData: true },
  assets: {
    ui: "demos/maintenance-assistant/ui/Workspace.tsx",
    narrative: "demos/maintenance-assistant/narrative.ts",
    presenter: "demos/maintenance-assistant/presenter-notes.ts",
  },
} satisfies DemoDefinition;
