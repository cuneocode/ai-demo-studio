import type { AssistantProfile } from "../../app/assistants/profile";
export const profile = {
  id: "constituent-services", appId: "public-sector", apiPrefix: "/api/constituent", title: "DMV assistant", agency: "Redwood DMV",
  welcome: "Prepare for a license renewal or vehicle registration using fictional Redwood DMV guidance. Try the security examples to inspect how unsafe and unrelated requests are handled.",
  placeholder: "Ask about a license or vehicle service…", checklistLabel: "Document checklist", scopeLabel: "DMV service scope",
  humanResponsibility: "Clerks retain responsibility for licensing decisions and document exceptions.", guidePrefix: "constituent", defaultHandoffReason: "Please review the cited DMV question.",
} satisfies AssistantProfile;
