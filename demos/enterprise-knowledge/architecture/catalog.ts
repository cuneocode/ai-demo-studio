import { journeyCase } from "../../../app/map/journey.ts";

export const knowledge = journeyCase({
  id: "enterprise-knowledge", title: "Enterprise knowledge assistant",
  purpose: "A user asks about employee policy request, reviews cited guidance and required documents, and confirms a synthetic local handoff for staff judgment.",
  modes: ["implemented", "proposed"],
  environment: ["Cedar Company is a fictional agency. Guidance, user questions and local cases are synthetic.", "Live uses the configured LLM, AI Defense and Splunk. Emulated serves captured API responses with the live stack stopped."],
  steps: [
    { id: "question", label: "Ask about a service", text: "User question and versioned agency guidance", emphasis: "customer" },
    { id: "guidance", label: "Retrieve and check guidance", text: "Agent searches sources and verifies the document checklist", emphasis: "assisted" },
    { id: "review", label: "Review the cited next step", text: "User inspects source excerpts and confirms a local case", emphasis: "customer" },
  ],
});
