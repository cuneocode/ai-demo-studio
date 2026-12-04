# DMV assistant interface reference

Status: interface adaptation implemented and checked in Live and Emulated modes.
Reviewed December 3, 2026. The conversation and review steps replace the pilot's
initial split-panel layout.

## Selected interface

Use **GOV.UK Chat** as the conversational interface reference. GDS publishes
desktop and mobile examples with a question/answer thread, follow-up composer
and source links associated with an answer:

- [2024 web design and screens](https://insidegovuk.blog.gov.uk/2024/11/28/how-were-designing-gov-uk-chat/).
  Inspected the lead image's welcome screen, mobile conversation and desktop
  answer with source links in Codex's built-in browser.
- [2026 mobile adaptation](https://insidegovuk.blog.gov.uk/2026/08/19/designing-gov-uk-chat-for-the-gov-uk-app/).
  Reviewed the documented light/dark treatment, compact introduction, loading
  behavior and accessible composer as supporting design guidance.

The local staff-case workflow adds a review and receipt sequence using the
GOV.UK Design System's [check answers](https://design-system.service.gov.uk/patterns/check-answers/)
and [confirmation page](https://design-system.service.gov.uk/patterns/confirmation-pages/)
examples. These supporting patterns supply a reviewable summary, an explicit
submission action, a reference number and next steps. They are additions to the
chat reference for this Studio scenario.

Implement the interaction patterns in Studio's React components. The
[GOV.UK Chat repository](https://github.com/alphagov/govuk-chat) provides an
additional source reference under its [MIT license](https://github.com/alphagov/govuk-chat/blob/main/LICENCE).
Pin exact source revisions and retain notices for any source reused during
implementation. Studio supplies the branding, typography, theme and navigation.

## Studio adaptation

The resident's task is to prepare a DMV visit, prepare its documents, and ask
staff to review an exception. The conversation is the primary work surface.

| Reference element | Studio adaptation |
| --- | --- |
| Welcome and initial question | A short Redwood DMV introduction and suggested driver questions lead directly to the composer. |
| Question and answer thread | Keep resident questions and assistant answers together in a readable conversation. Follow-ups append to the same thread. |
| Source links attached to an answer | Put a source-review action on each answer. Open the supporting passage on demand with its title and guidance version. |
| Follow-up composer and loading state | Retain one composer for subsequent questions, show generation progress, and expose cancellation while running. |
| Contextual document guidance | Add a checklist to the relevant answer when the service tool returns required documents. |
| Check answers pattern | A staff-handoff action opens a review step containing the question, program, reason and supporting sources. Allow return to the conversation before submission. |
| Confirmation pattern | After explicit confirmation, display the local case reference, its status and the next staff-review step. |
| Studio presentation controls | Put scenario selection and Live/Emulated mode in the demo toolbar, above the resident task. |
| Studio execution evidence | Keep shared stats, inspection verdicts and the execution timeline in the existing execution area following the workflow. |

The adaptation uses the existing live API, local guidance, case queue, captured
exchanges and mode-isolated storage. The same task sequence serves Live and
Emulated. Captured questions, source provenance and receipts remain clearly
labelled in Emulated. The reference introduces no additional model, service,
container or deployment requirement.

## Comparison and acceptance

Compare the implemented workspace with the published chat screens and service
review examples. Use desktop and 390 px widths in both Studio themes.

1. The first screen makes the resident question the primary task. The toolbar
   remains visually secondary to the conversation.
2. A completed turn keeps the question, answer, checklist and source access
   associated. Longer conversations retain an accessible follow-up composer.
3. Opening a source preserves the conversation and clearly identifies its
   supporting passage and version.
4. Starting a handoff reveals its review step. Returning preserves the draft;
   confirming produces one local case and a readable receipt.
5. Running, cancelled, blocked and unavailable-service states retain useful
   recovery actions and the relevant conversation.
6. Tab changes, refresh and mode switches preserve the correct conversation,
   receipt, provenance and measured stats.
7. Retain comparison screenshots for the initial conversation, cited answer,
   handoff review and receipt with the affected browser test results. Record
   any deliberate differences from the reference in this brief.

## Implemented differences and evidence

Studio supplies the surrounding navigation, blue/violet accents and existing
themes. The conversation includes a small fictional-agency header and uses the
shared provenance badge on each answer. Suggested resident questions and the
mode selector follows the shared Studio shell; the follow-up composer remains with
the conversation. DMV document checklists are contextual answer content.

Source review expands within the answer. A separate staff-request screen uses
a summary list, an editable Live reason and explicit confirmation. Back preserves
the draft, including across refreshes and mode switches. The receipt shows the
local reference and next steps. Execution stats and the local staff queue follow
the resident workflow in the shared execution area.

`tests/constituent.spec.ts` captures `conversation-start`, `cited-answer`,
`handoff-review` and `handoff-receipt` screenshots for light/dark themes at
1440 px and 390 px. Each test writes its images under the ignored
`artifacts/explorer/test-output/` directory. The same file checks conversation
continuity, earlier-answer handoffs, review persistence, mode isolation and a
real provider conversation with inspection and trace-delivery evidence.

`tests/theme.spec.ts` checks actual surface contrast, theme persistence and
narrow-width overflow. These changes use the existing API and capture bundle;
the package's dependency and resource requirements retain the same CPU and memory limits. The small Agent Control SDK adds hosted enforcement without model weights.

## Reference roles

The [AWS constituent-services design](https://aws.amazon.com/blogs/publicsector/improving-constituent-experience-generative-artificial-intelligence-chatbot/)
remains the workflow and architecture reference for grounded guidance and staff
handoff. Studio Banking supplies conversational integration patterns; SAR
supplies shared source-review and execution components. GOV.UK Chat supplies
the reference interface for the implemented resident workflow.

## DMV security showcase

The Banking assistant supplies the response-level evidence and three-example pattern: a normal service question, an AI Defense prompt-injection test and a hosted service-scope control test. Every verdict and execution ID comes from its integration. Blocked turns stay in the display conversation and are excluded from model history.

Scenario references: [DMV license renewal](https://www.dmv.ca.gov/portal/driver-licenses-identification-cards/driver-license-id-card-online-renewal/) and [private-party vehicle registration](https://www.dmv.ca.gov/portal/vehicle-registration/new-registration/registering-a-vehicle-purchased-from-a-private-party/). Redwood uses its own labelled fictional rules.

The industry rollout shares `app/assistants/AssistantWorkspace.tsx` and the current shell mode switch. DMV routes, runtime, local cases and recorded evidence retain their stable identities.
