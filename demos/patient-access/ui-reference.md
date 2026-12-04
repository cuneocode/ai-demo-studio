# Patient access assistant interface reference

The implemented Studio DMV assistant supplies the reference interface: a continuous conversation, contextual checklist, answer-linked sources, response-level security and trace evidence, followed by a review and confirmed local receipt. The DMV interface was inspected in the built-in Codex browser on December 3, 2026. Its published interaction reference is [GOV.UK Chat](https://insidegovuk.blog.gov.uk/2024/11/28/how-were-designing-gov-uk-chat/), with GOV.UK [check answers](https://design-system.service.gov.uk/patterns/check-answers/) and [confirmation](https://design-system.service.gov.uk/patterns/confirmation-pages/) patterns. Banking supplies the normal question, AI Defense test and scope-control test pattern.

[NVIDIA Ambient Patient](https://github.com/NVIDIA-AI-Blueprints/ambient-patient) supplies the domain workflow and architecture reference, reviewed December 4, 2026. Studio adapts its grounded conversation and human review pattern to small local synthetic tools. Upstream deployment services and model requirements are separate from this package. No upstream UI code or assets are copied.

Patients ask about clinic visit, inspect sources and the visit checklist, and confirm a local staff request when clinic access staff need to review the situation. The shell owns execution mode, story, tabs, model routing and integrations. Scenario selection stays above the conversation; inspection, control IDs and trace acknowledgement stay beside each response.

Acceptance compares desktop and 390 px widths in both themes, a cited answer, the two blocked examples, review and receipt, errors, cancellation, tab changes, refresh and mode isolation. Emulated must work with the live stack stopped and sends no external request.
