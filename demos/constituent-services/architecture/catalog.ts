import { journeyCase } from "../../../app/map/journey.ts";

export const constituent = journeyCase({
  id: "constituent-services", title: "DMV assistant",
  purpose: "A resident asks about license renewal or vehicle registration, reviews cited guidance and required documents, and confirms a synthetic local handoff for staff judgment.",
  modes: ["implemented", "proposed"],
  environment: ["Redwood DMV is a fictional agency. Guidance, resident questions and local cases are synthetic.", "Live uses the configured LLM, AI Defense and Splunk. Emulated serves captured API responses with the live stack stopped."],
  steps: [
    { id: "question", label: "Ask about a service", text: "Resident question and versioned agency guidance", emphasis: "customer" },
    { id: "guidance", label: "Retrieve and check guidance", text: "Agent searches sources and verifies the document checklist", emphasis: "assisted" },
    { id: "review", label: "Review the cited next step", text: "Resident inspects source excerpts and confirms a local case", emphasis: "customer" },
  ],
});
