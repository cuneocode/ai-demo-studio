import type { DemoNarrative } from "../../app/demo-narratives.ts";
export const narrative = {
 headline: "Give operators a cited next step",
 sections: [
  { title: "Prepare the request with the right evidence", paragraphs: ["Operators need clear maintenance request guidance and a complete preparation checklist. Missing information and exceptions can create repeat questions and delay human review."]},
  { title: "Connect guidance, controls and human review", paragraphs: ["Alder Works is a fictional organization. Its assistant searches versioned synthetic guidance and checks the preparation checklist. The user inspects cited passages and explicitly confirms a local staff request. Qualified maintenance staff own decisions and exceptions.", "Cisco AI Defense inspects untrusted requests, retrieved content and model output. Protected application judges assess service scope, grounding and execution claims. Hosted Agent Control enforces their typed verdicts, while Splunk Agent Observability records model, tool and control spans with upload acknowledgement."], option: { label: "Deployment option", text: "Private model serving on Cisco AI Infrastructure is a proposed option. Each run identifies its actual configured endpoint separately from proposed placement." } },
  { title: "Retain a reviewable outcome", paragraphs: ["The intended outcome is a clearer next step and a synthetic local case containing the original question, cited answer and guidance version. Emulated preserves actual responses and integration evidence while the live stack is stopped."] },
 ], references: [{ id: "maintenance-assistant-blueprint", evidence: "The demo adapts the grounded assistant and human-review pattern using local synthetic tools and shared Studio integrations." }],
} satisfies DemoNarrative;
