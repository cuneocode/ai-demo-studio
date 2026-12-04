import type { UseCaseFrame } from "../../app/studio/frames.ts";

export const workspace = {
  liveExperience: "constituent",
  transformation: {
    friction: "Residents need clear instructions across DMV license and vehicle guidance, document checklists, and exception policies.",
    aiShift: "A guidance agent searches the published synthetic sources, checks a program's required documents, and drafts a cited next step.",
    humanControl: "The resident confirms a local handoff. Staff decide licensing decisions and document exceptions.",
  },
  architecture: {
    process: [
      { title: "Ask a question", detail: "Resident context and selected synthetic scenario" },
      { title: "Retrieve guidance", detail: "Versioned sources and program tools" },
      { title: "Review the answer", detail: "Source excerpts, checklist, and staff-review needs" },
      { title: "Confirm a handoff", detail: "Local case with its original guidance version" },
    ],
    ai: [{ point: "01 → 03", label: "DMV agent", detail: "LangGraph tool calling through shared Studio model routing, with inspected model input and output and measured tool evidence." }],
  },
  metrics: [], rows: [], evidence: [],
  workbenchLabel: "DMV services",
  workbenchTitle: "Redwood DMV",
  workbenchSummary: "Ask about a synthetic DMV service and inspect the sources before choosing a staff handoff.",
  primaryAction: "Open DMV assistant",
} satisfies UseCaseFrame;
