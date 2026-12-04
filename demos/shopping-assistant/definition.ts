import type { DemoDefinition } from "../../config/demo-contract.ts";

export const definition = {
  id: "shopping-assistant",
  title: "Shopping assistant",
  description: "Help shoppers review cited Northstar Outfitters guidance with inspected model calls, hosted controls and confirmed staff review.",
  outcome: "A cited next step and a resident-confirmed local staff case.",
  iconKey: "ShoppingBag",
  accent: "blue",
  solutions: ["AI Defense", "Splunk Observability", "AI Infrastructure"],
  signal: "Grounded guidance and staff review",
  stage: "Interactive",
  mode: "live",
  emulated: true,
  architectureId: "shopping-assistant",
  runtimeId: "shopping",
  workspaceKey: "shopping",
  model: { calls: "Shopping assistant and policy judges", applies: "Next question", clientData: true },
  assets: {
    ui: "demos/shopping-assistant/ui/Workspace.tsx",
    narrative: "demos/shopping-assistant/narrative.ts",
    presenter: "demos/shopping-assistant/presenter-notes.ts",
  },
} satisfies DemoDefinition;
