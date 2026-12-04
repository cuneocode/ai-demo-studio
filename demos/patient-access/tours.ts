import type { Tour } from "../../app/guide/types";

export const intakeTour: Tour = {
  id: "patient-access", useCaseId: "patient-access", title: "Patient access assistant",
  steps: [
    { id: "intake.mode", kind: "observe", story: true, targets: ["intake.mode"], title: "Choose the execution mode", body: "Emulated serves captured Live responses with the stack stopped. Live uses the configured LLM, AI Defense and Splunk connections. Willowbrook Clinic and its guidance are synthetic." },
    { id: "intake.question", kind: "observe", story: true, targets: ["intake.question"], title: "Prepare the service request", body: "Start with a suggested question or the composer. Choose the missing-paperwork example to explore a residency exception. Live also accepts fictional questions and follow-ups of your own." },
    { id: "intake.run", kind: "act", story: true, targets: ["intake.run"], title: "Retrieve and check the guidance", body: "Ask the question using the selected mode. The agent searches guidance and checks program documents. Hosted controls enforce scope, grounding and execution boundaries.", waitFor: { state: { stage: ["answer", "handoff"] } }, waitingText: "Ask the selected question and wait for its cited answer." },
    { id: "intake.answer", kind: "observe", story: true, targets: ["intake.answer"], title: "Inspect the supporting passages", body: "Each answer keeps its checklist and source links together. Expand Check this answer to inspect the cited guidance. Clinic access staff retain decisions and exceptions." },
    { id: "intake.checks", kind: "observe", story: true, targets: ["intake.checks"], title: "Inspect the enforced decisions", body: "Expand Response evidence & checks for AI Defense verdicts, hosted control execution IDs and Splunk trace delivery. The example selector includes a prompt-injection test and an unrelated recipe request." },
    { id: "intake.handoff", kind: "act", story: true, targets: ["intake.handoff"], title: "Review and confirm a staff request", body: "Select Ask staff to review. Check the request and reason before confirming. Back returns to the conversation with your draft preserved. The receipt shows the local case reference.", waitFor: { state: { stage: ["handoff"] } }, waitingText: "Review the details, then confirm the synthetic local staff request." },
    { id: "intake.evidence", kind: "observe", story: true, targets: ["stats"], title: "Review execution and delivery evidence", body: "Inspect provider usage, tool calls, AI Defense verdicts, hosted control execution IDs and Splunk trace acknowledgement. Emulated labels these as evidence from the original run." },
    { id: "intake.architecture", kind: "observe", tab: "architecture", targets: ["arch.explorer"], title: "Explore the application boundaries", body: "Expand the workflow and use the Security, Observability and AI Infrastructure layers to inspect calling components, source evidence and proposed deployment options." },
  ],
};
