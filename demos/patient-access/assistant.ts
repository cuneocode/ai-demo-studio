import type { AssistantProfile } from "../../app/assistants/profile";

export const profile = {
  "id": "patient-access",
  "appId": "healthcare",
  "apiPrefix": "/api/intake",
  "title": "Patient access assistant",
  "agency": "Willowbrook Clinic",
  "welcome": "Prepare for a clinic visit, find the rescheduling process, or ask the access team to review missing paperwork. Willowbrook Clinic uses fictional administrative guidance.",
  "placeholder": "Ask about preparing for a clinic visit\u2026",
  "checklistLabel": "Visit checklist",
  "scopeLabel": "Patient access scope",
  "humanResponsibility": "Clinic access staff retain responsibility for decisions and exceptions.",
  "guidePrefix": "intake"
} satisfies AssistantProfile;
