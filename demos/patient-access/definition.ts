import type { DemoDefinition } from "../../config/demo-contract.ts";

export const definition = {
  id: "patient-access",
  title: "Patient access assistant",
  description: "Help patients review cited Willowbrook Clinic guidance with inspected model calls, hosted controls and confirmed staff review.",
  outcome: "A cited next step and a resident-confirmed local staff case.",
  iconKey: "HeartPulse",
  accent: "blue",
  solutions: ["AI Defense", "Splunk Observability", "AI Infrastructure"],
  signal: "Grounded guidance and staff review",
  stage: "Interactive",
  mode: "live",
  emulated: true,
  architectureId: "patient-access",
  runtimeId: "intake",
  workspaceKey: "intake",
  model: { calls: "Patient access assistant and policy judges", applies: "Next question", clientData: true },
  assets: {
    ui: "demos/patient-access/ui/Workspace.tsx",
    narrative: "demos/patient-access/narrative.ts",
    presenter: "demos/patient-access/presenter-notes.ts",
  },
} satisfies DemoDefinition;
