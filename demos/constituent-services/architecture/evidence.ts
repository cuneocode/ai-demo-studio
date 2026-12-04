import { evidenceRef as ref } from "../../../app/map/evidence-ref.ts";

export const evidence = {
  "platform.constituent-controls": ref("platform.constituent-controls", "demos/constituent-services/backend/runtime_controls.py", "RuntimeControls", 112, 187, "Protected application judges assess DMV scope and evidence. Hosted Agent Control enforces verified bound policies and records actual execution IDs in the same trace."),
  "platform.constituent-agent": ref("platform.constituent-agent", "demos/constituent-services/backend/agent.py", "investigate", 196, 235, "The supported LangGraph agent uses shared Studio routing, egress admission and protected model invocation."),
  "platform.constituent-inspection": ref("platform.constituent-inspection", "demos/constituent-services/backend/agent.py", "inspect", 50, 86, "The application invokes inspection on untrusted model input and output, applies the actual verdict and stops on unavailable enforced inspection."),
  "platform.constituent-tools": ref("platform.constituent-tools", "demos/constituent-services/backend/agent.py", "tools_for", 132, 155, "Local tools retrieve guidance and authoritative program checklists and emit tool evidence."),
  "platform.constituent-validation": ref("platform.constituent-validation", "demos/constituent-services/backend/agent.py", "investigate", 234, 259, "Cited passages must exist in retrieved sources and checklist entries must belong to the selected program."),
  "platform.constituent-trace": ref("platform.constituent-trace", "demos/constituent-services/backend/agent.py", "start_observability", 158, 177, "The runtime resolves an existing configured Galileo project and stream and attaches agent callbacks. investigate awaits trace flush and records delivery acknowledgement."),
  "platform.constituent-delivery": ref("platform.constituent-delivery", "demos/constituent-services/backend/agent.py", "investigate", 271, 292, "The runtime awaits Galileo async_flush and records its actual acknowledgement independently of configuration."),
  "platform.constituent-handoff": ref("platform.constituent-handoff", "demos/constituent-services/backend/server.py", "handoff", 174, 188, "A completed cited answer and resident confirmation precede idempotent local case creation and its human decision event."),
};
