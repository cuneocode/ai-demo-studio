import type { AssistantProfile } from "../../app/assistants/profile";

export const profile = {
  "id": "shopping-assistant",
  "appId": "retail",
  "apiPrefix": "/api/shopping",
  "title": "Shopping assistant",
  "agency": "Northstar Outfitters",
  "welcome": "Find store guidance for choosing a daypack, collecting an order, or reviewing a return. Northstar Outfitters uses a small fictional catalog and store policy.",
  "placeholder": "Ask about products, collection or returns\u2026",
  "checklistLabel": "Shopping checklist",
  "scopeLabel": "Shopping scope",
  "humanResponsibility": "Store associates retain responsibility for decisions and exceptions.",
  "guidePrefix": "shopping"
} satisfies AssistantProfile;
