import { evidence as knowledge_assistant } from "../../demos/enterprise-knowledge/architecture/evidence.ts";
import { evidence as shopping_assistant } from "../../demos/shopping-assistant/architecture/evidence.ts";
import { evidence as maintenance_assistant } from "../../demos/maintenance-assistant/architecture/evidence.ts";
import { evidence as intake_assistant } from "../../demos/patient-access/architecture/evidence.ts";
import { evidence as constituent } from "../../demos/constituent-services/architecture/evidence.ts";
import { evidence as braheBank } from "../../demos/brahe-bank/architecture/evidence.ts";
import { evidence as fraudModeling } from "../../demos/fraud-modeling/architecture/evidence.ts";
import { evidence as companyBriefing } from "../../demos/company-briefing/architecture/evidence.ts";
import { evidence as marketResearch } from "../../demos/market-research/architecture/evidence.ts";
import { evidence as clientAdvisory } from "../../demos/client-advisory/architecture/evidence.ts";
import { evidence as sarSupport } from "../../demos/sar-support/architecture/evidence.ts";
import { evidence as interbankA2a } from "../../demos/interbank-a2a/architecture/evidence.ts";
import { evidence as codeVulnerability } from "../../demos/code-vulnerability/architecture/evidence.ts";
import { evidence as wealth } from "../../verticals/fsi/wealth/evidence.ts";
import { evidence as studio } from "./shared-evidence.ts";
import type { EvidenceRef } from "./types.ts";

/** Allowlisted excerpts by owner. Line ranges are 1-based and inclusive. */
export const evidenceGroups = [
  { directory: "demos/enterprise-knowledge/architecture", evidence: knowledge_assistant },
  { directory: "demos/shopping-assistant/architecture", evidence: shopping_assistant },
  { directory: "demos/maintenance-assistant/architecture", evidence: maintenance_assistant },
  { directory: "demos/patient-access/architecture", evidence: intake_assistant },
  { directory: "demos/constituent-services/architecture", evidence: constituent },
  { directory: "demos/brahe-bank/architecture", evidence: braheBank },
  { directory: "demos/fraud-modeling/architecture", evidence: fraudModeling },
  { directory: "demos/company-briefing/architecture", evidence: companyBriefing },
  { directory: "demos/market-research/architecture", evidence: marketResearch },
  { directory: "demos/client-advisory/architecture", evidence: clientAdvisory },
  { directory: "demos/sar-support/architecture", evidence: sarSupport },
  { directory: "demos/interbank-a2a/architecture", evidence: interbankA2a },
  { directory: "demos/code-vulnerability/architecture", evidence: codeVulnerability },
  { directory: "verticals/fsi/wealth", evidence: wealth },
  { directory: "app/map", evidence: studio },
];

export const evidence: Record<string, EvidenceRef> = Object.assign({}, ...evidenceGroups.map(group => group.evidence));
