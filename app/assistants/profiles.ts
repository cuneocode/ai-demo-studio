import { profile as intake } from "../../demos/patient-access/assistant.ts";
import { profile as maintenance } from "../../demos/maintenance-assistant/assistant.ts";
import { profile as shopping } from "../../demos/shopping-assistant/assistant.ts";
import { profile as knowledge } from "../../demos/enterprise-knowledge/assistant.ts";
import { profile as constituent } from "../../demos/constituent-services/assistant.ts";
export const assistantProfiles = [constituent, intake, maintenance, shopping, knowledge];
export const isAssistantDemo = (id: string | null | undefined) => assistantProfiles.some(profile => profile.id === id);
