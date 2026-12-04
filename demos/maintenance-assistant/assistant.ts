import type { AssistantProfile } from "../../app/assistants/profile";

export const profile = {
  "id": "maintenance-assistant",
  "appId": "manufacturing",
  "apiPrefix": "/api/maintenance",
  "title": "Maintenance assistant",
  "agency": "Alder Works",
  "welcome": "Review an equipment alert against the plant runbook and prepare an evidence-backed maintenance request. Alder Works and its equipment records are fictional.",
  "placeholder": "Ask about an equipment alert or maintenance request\u2026",
  "checklistLabel": "Operator checklist",
  "scopeLabel": "Maintenance scope",
  "humanResponsibility": "Qualified maintenance staff retain responsibility for decisions and exceptions.",
  "guidePrefix": "maintenance"
} satisfies AssistantProfile;
