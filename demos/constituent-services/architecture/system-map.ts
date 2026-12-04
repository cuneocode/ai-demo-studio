import { box, type ZoomMap } from "../../../app/map/system-map.ts";

export const constituent: ZoomMap = {
  summary: "A LangGraph agent retrieves synthetic DMV guidance, validates cited excerpts and document names, and presents a resident-confirmed local staff handoff.",
  implemented: true,
  note: "Local SQLite tools and versioned guidance. Clerks retain licensing and exception decisions. Emulated plays actual captured responses without live dependencies.",
  cores: [
    box("evidence", "Agency guidance", "Synthetic Redwood DMV sources", "Five versioned sources and two DMV document checklists, indexed with SQLite FTS5.", "store"),
    box("workload", "DMV assistant", "FastAPI · port 8027", "A LangGraph agent calls local search and program tools. Application code validates citations and records a confirmed local staff case."),
    box("model", "Configured model", "Shared Studio routing", "The application selects the configured provider chain. Hosted egress requires enforced AI Defense.", "ai"),
    box("defense", "Cisco AI Defense", "Application client", "Inspects resident input, retrieved tool content and model output. Enforced unsafe or unavailable verdicts stop execution.", "cisco"),
    box("observe", "Splunk Agent Observability", "Galileo SDK", "Model and tool spans are attached to an existing configured project and stream. Each run reports flush acknowledgement.", "cisco"),
  ],
  coreEdges: [
    { from: "evidence", to: "workload", label: "guidance tools" },
    { from: "workload", to: "model", label: "agent model calls" },
    { from: "workload", to: "defense", label: "inspect and enforce", kind: "control" },
    { from: "workload", to: "observe", label: "trace spans", kind: "telemetry" },
  ],
  interiors: {
    evidence: { title: "Versioned guidance", note: "Curated synthetic sources remain in the package. No document downloads or model weights are required.", entities: [box("guides", "Program guides", "Five stable source IDs", "Published synthetic policy passages and document names.", "store"), box("index", "Guidance index", "SQLite FTS5", "The local search tool returns exact source text and IDs.", "store")], edges: [{ from: "guides", to: "index", label: "versioned index" }], stubs: [] },
    workload: {
      title: "DMV service runtime", note: "The model proposes an answer. Code verifies exact cited passages and authoritative checklist entries. The resident confirms any case creation.",
      entities: [
        box("scope-judge", "DMV scope judge", "Protected application client", "Judges the requested work before the agent. Hosted Agent Control enforces its typed verdict.", "ai"),
        box("agent", "Guidance agent", "LangGraph", "Runs the supported LangChain create_agent graph with the configured protected model client.", "ai"),
        box("search", "Search guidance", "Local tool", "Searches the SQLite index and records the retrieved source IDs."),
        box("program", "Get program", "Local tool", "Retrieves an authoritative program description and document checklist."),
        box("verify", "Answer check", "Application check", "Rejects quotes absent from retrieved sources and documents absent from the selected program."),
        box("quality-judge", "Quality judge", "Protected application client", "Judges grounding and issuance claims against the actual retrieved evidence. Hosted Agent Control enforces both verdicts before release.", "ai"),
        box("resident", "Resident review", "Human confirmation", "The resident inspects citations and confirms the staff handoff.", "human"),
        box("cases", "Clerk queue", "SQLite persistence", "Idempotent case creation retains the original question, answer, citations and guidance version. Clerks own licensing decisions.", "store"),
      ],
      edges: [{ from: "scope-judge", to: "agent", label: "scope allowed", kind: "control" }, { from: "agent", to: "search", label: "retrieve sources" }, { from: "agent", to: "program", label: "check documents" }, { from: "agent", to: "verify", label: "draft answer" }, { from: "verify", to: "quality-judge", label: "validated draft" }, { from: "quality-judge", to: "resident", label: "quality allowed", kind: "control" }, { from: "resident", to: "cases", label: "confirmed handoff", kind: "control" }], stubs: [],
    },
    model: { title: "Shared model route", note: "One configured endpoint serves the agent and both policy judges. Proposed private serving is labelled separately.", entities: [box("chain", "Studio route", "Configured provider chain", "First healthy configured endpoint. Actual provider and tokens are retained on each run.", "ai")], edges: [], stubs: [] },
    defense: { title: "Application inspection", note: "Trusted authored instructions remain application code. Untrusted resident and retrieved content plus model output are inspected at every model hop.", entities: [box("guards", "Inspection API", "Cisco AI Defense", "The protected application client invokes inspection before inference and before using model output.", "cisco"), box("stop", "Stopped operation", "Enforced denial or error", "Unsafe enforced verdicts and unavailable inspection stop the answer.", "failure")], edges: [{ from: "guards", to: "stop", label: "deny or unavailable", kind: "control" }], stubs: [] },
    observe: { title: "Agent tracing", note: "Only existing configured destinations are used. Hosted Agent Control evaluates typed judge verdicts; the supported Galileo bridge records control spans in the same trace. No separate OTLP exporter is configured.", entities: [box("controls", "Agent Control", "Hosted policy service", "Enforces DMV scope, grounding and no-issuance verdicts. Missing policies, errors and denying decisions stop answer release.", "cisco"), box("trace", "Galileo SDK", "Agent and tool spans", "Callbacks and local tool spans record the execution, followed by an awaited flush."), box("destination", "Splunk AO", "Configured project and stream", "The run reports actual upload acknowledgement or unavailable delivery.", "cisco")], edges: [{ from: "trace", to: "destination", label: "flush acknowledgement", kind: "telemetry" }], stubs: [] },
  },
};
