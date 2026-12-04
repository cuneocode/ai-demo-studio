import type { AssistantProfile } from "../../app/assistants/profile";

export const profile = {
  "id": "enterprise-knowledge",
  "appId": "horizontal",
  "apiPrefix": "/api/knowledge",
  "title": "Enterprise knowledge assistant",
  "agency": "Cedar Company",
  "welcome": "Find a cited next step for business travel, laptop replacement or a policy exception. Cedar Company and its employee policies are fictional.",
  "placeholder": "Ask about a workplace policy or request\u2026",
  "checklistLabel": "Request checklist",
  "scopeLabel": "Enterprise knowledge scope",
  "humanResponsibility": "The relevant policy owner retain responsibility for decisions and exceptions.",
  "guidePrefix": "knowledge"
} satisfies AssistantProfile;
