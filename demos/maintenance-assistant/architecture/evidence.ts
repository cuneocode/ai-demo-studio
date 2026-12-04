import { evidenceRef as ref } from "../../../app/map/evidence-ref.ts";

export const evidence = {
  "platform.maintenance-controls": ref("platform.maintenance-controls", "services/assistants/assistant_controls.py", "RuntimeControls", 92, 166, "Protected application judges assess Service scope and evidence. Hosted Agent Control enforces verified bound policies and records actual execution IDs in the same trace."),
  "platform.maintenance-agent": ref("platform.maintenance-agent", "services/assistants/assistant_agent.py", "investigate", 207, 246, "The supported LangGraph agent uses shared Studio routing, egress admission and protected model invocation."),
  "platform.maintenance-inspection": ref("platform.maintenance-inspection", "services/assistants/assistant_agent.py", "inspect", 52, 88, "The application invokes inspection on untrusted model input and output, applies the actual verdict and stops on unavailable enforced inspection."),
  "platform.maintenance-tools": ref("platform.maintenance-tools", "services/assistants/assistant_agent.py", "tools_for", 134, 159, "Local tools retrieve guidance and authoritative program checklists and emit tool evidence."),
  "platform.maintenance-validation": ref("platform.maintenance-validation", "services/assistants/assistant_agent.py", "validate_answer", 186, 204, "Cited passages must exist in retrieved sources and checklist entries must belong to the selected program."),
  "platform.maintenance-trace": ref("platform.maintenance-trace", "services/assistants/assistant_agent.py", "start_observability", 162, 182, "The runtime resolves an existing configured Galileo project and stream and attaches agent callbacks. investigate awaits trace flush and records delivery acknowledgement."),
  "platform.maintenance-delivery": ref("platform.maintenance-delivery", "services/assistants/assistant_agent.py", "investigate", 282, 297, "The runtime awaits Galileo async_flush and records its actual acknowledgement independently of configuration."),
  "platform.maintenance-handoff": ref("platform.maintenance-handoff", "services/assistants/assistant_api.py", "handoff", 176, 190, "A completed cited answer and user confirmation precede idempotent local case creation and its human decision event."),
};
