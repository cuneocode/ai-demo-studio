import type { AppId } from "../../config/app-contract";

export type AssistantProfile = {
  id: string; appId: AppId; apiPrefix: string; title: string; agency: string;
  welcome: string; placeholder: string; checklistLabel: string; scopeLabel: string;
  humanResponsibility: string; guidePrefix: string; defaultHandoffReason?: string;
};
