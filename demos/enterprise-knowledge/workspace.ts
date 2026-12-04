import type { UseCaseFrame } from "../../app/studio/frames.ts";

export const workspace = {
  liveExperience: "knowledge",
  transformation: {
    friction: "Employees need a clear next step across service guides, preparation checklists and exceptions.",
    aiShift: "A guidance agent searches the published synthetic sources, checks a program's required documents, and drafts a cited next step.",
    humanControl: "The user confirms a local case. The relevant policy owner retain decisions and exceptions.",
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
  workbenchLabel: "Employee knowledge",
  workbenchTitle: "Cedar Company",
  workbenchSummary: "Ask about a synthetic employee policy request and inspect the sources before choosing a staff handoff.",
  primaryAction: "Open enterprise knowledge assistant",
} satisfies UseCaseFrame;
