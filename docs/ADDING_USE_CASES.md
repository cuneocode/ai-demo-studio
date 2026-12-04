# Adding a use case

## Start with the platform contracts

Read [AGENTS.md](../AGENTS.md), [README.md](../README.md), and
[CONTRIBUTING.md](../CONTRIBUTING.md) first. Use
[AI Demo Studio platform](AI_DEMO_STUDIO.md) for routes, app-scoped APIs, shared
settings, persistence, and compatibility. This guide applies to coding agents
and engineers extending a fresh fork.

Industry manifests own categories and library membership. Each demo owns its
domain files under `demos/<demo-id>/`. The installation owns the shared shell,
model endpoints, credentials, integration defaults, and container operator.
Adding a demo requires several explicit registrations. There is currently no
scaffolder or directory auto-discovery.

```text
demos/<demo-id>/
  definition.ts             DemoDefinition metadata
  workspace.ts              UseCaseFrame copy and workflow framing
  narrative.ts              DemoNarrative content and references
  presenter-notes.ts         Presenter guidance
  tours.ts                  Guided walkthrough, when applicable
  README.md                 Workflow, prerequisites, package ownership
  ui-reference.md           Selected interface, inspected screens, Studio adaptation
  ui/
    Workspace.tsx           Default-exported adapter using WorkspaceProps
    <Component>.tsx         Domain interaction
    <styles>.css            Scoped styles, imported by the component
  fixtures/                 Demo-specific inputs and presentation cards
  architecture/             Catalog, topology, platform paths and source evidence
  backend/                  Dedicated live backend
    pyproject.toml
    uv.lock
    server.py
    tests/
    data/                   Curated synthetic inputs and reviewed recordings
  deploy/                   Live deployment
    Dockerfile
    compose.yaml
```

### Emulated workflow

Every new demo ships an Emulated scenario with its catalog registration. Keep
the manifest and reviewed captures under `demos/<demo-id>/fixtures/emulated/`.
Reference compatible recordings and inputs already in the package. Put any
adapter next to the workspace code. Register its loader in the
[emulation registry](../app/studio/emulated-workspaces.tsx) and use the shared
[request client](../app/run/emulated-transport.ts) from the existing UI.

1. In normal Studio, run the chosen synthetic scenario in Live. Use the real
   service and make the supported decisions. Cover the built-in scenarios,
   including security checks, refusals, and review steps exposed in the workspace.
2. Explicitly export only the selected runs. Keep the inputs, responses,
   source evidence, event order, and outcomes needed for the UI. Record the
   source run, source revision, and capture date. Remove credentials and private
   links during review. Keep raw capture logs outside Git.
3. Use the same workspace actions and response parsing in both modes. Match
   each outcome to its captured input and pending action. Direct uncaptured
   inputs to Live. For proposed workflows, verify the illustrative actions in
   Studio and label their evidence.
4. Complete the scenario in actual Studio preview. Compare visible stages,
   evidence, and terminal results with the selected source run. Check for zero
   live demo API or integration requests in Emulated mode. Verify that **Guided**
   opens Emulated and that switching modes retains the workspace state. Refresh
   affected captures when the Live contract changes.

Illustrative demos have no runtime, backend, or Compose stack. Research and
Advisory share `services/wealth/`. Interbank keeps its upstream multi-container
implementation inside its package’s `backend/`. Use package paths for imports,
source development, and runtime registration.

## Choose interface and Studio integration references

Every new demo needs a named reference interface before workflow UI implementation.
Choose a working application, an upstream demo UI, or a published interaction
design with inspectable screens. Inspect the starting task, interaction sequence,
result, relevant human decisions, and recovery states. Use that interface to
establish the domain workflow and information hierarchy.

Create `demos/<demo-id>/ui-reference.md` with:

- The interface name, source URLs, reviewed version/date, and the exact screens,
  source paths or recording timestamps inspected. Pin the revision and retain
  license notices when reusing source code.
- The intended user and the primary task sequence, including the result and
  decision the reference helps the user reach.
- A mapping from reference screens and interactions to the Studio workspace,
  including retained patterns and deliberate changes.
- Placement of scenario selection, Live/Emulated controls, citations, human
  review and execution evidence within the established Studio experience.
- Desktop and narrow comparison criteria for both themes, loading, errors,
  cancellation, review, confirmation and restoration as applicable.

Identify workflow/architecture references separately from the interface reference.
The [DMV assistant interface brief](../demos/constituent-services/ui-reference.md)
shows this distinction and records the implemented interface adaptation.
Reference inspection adds documentation and small review artifacts to the package;
runtime dependencies continue to follow the demo's existing requirements contract.

Also inspect an established Studio package's adapter, component, backend,
narrative, architecture, and browser tests. These integration references supply
shared components, runtime contracts and platform behavior:

| Workflow | Reference implementation | What to follow |
| --- | --- | --- |
| Case review with source records, findings, and human decisions | [SAR package](../demos/sar-support/README.md), [adapter](../demos/sar-support/ui/Workspace.tsx), [UI](../demos/sar-support/ui/SarInvestigation.tsx), [backend](../demos/sar-support/backend/server.py), [browser flow](../tests/sar.spec.ts) | `OperatorWorkspace`, source inputs, background runs, approvals, stats, recorded fallback |
| Grounded industry assistant | [Patient access package](../demos/patient-access/README.md), [shared conversation](../app/assistants/AssistantWorkspace.tsx), [shared runtime](../services/assistants/assistant_api.py) | Demo-owned profile, synthetic guidance, protected judges, hosted controls, exact citations, confirmed local cases, small real Emulated captures and independent stacks |
| Conversational assistant | [Banking package](../demos/brahe-bank/README.md), [adapter](../demos/brahe-bank/ui/Workspace.tsx), [UI](../demos/brahe-bank/ui/BankingDemo.tsx), [backend](../demos/brahe-bank/backend/server.py), [browser flow](../tests/banking.spec.ts) | Embedded chat, sessions, tool evidence, control verdicts, measured turn stats |
| Agents across service boundaries | [Interbank package](../demos/interbank-a2a/README.md), [UI](../demos/interbank-a2a/ui/InterbankDemo.tsx), [backend guide](../demos/interbank-a2a/backend/README.md), [browser flow](../tests/interbank.spec.ts) | Multiple containers, A2A timeline, shared trace identity, gateway boundaries |

Choose `fsi`, `healthcare`, `manufacturing`, `retail`, `public-sector`,
`cyber-ai-foundry`, or `horizontal` as the owning app. Cyber AI Foundry groups
AI-driven security workflows; Horizontal groups cross-industry workflows. Adding a demo to these apps uses the existing generic routes.
Introducing another industry requires extending `APP_IDS` in
[app-contract.ts](../config/app-contract.ts), adding its manifest/import to
[config/apps.ts](../config/apps.ts), and updating route, enablement, and catalog
tests.

Write down the intended user, synthetic starting evidence, agent actions, human
decisions, result, external integrations, and provenance. Choose stable kebab-case
demo and runtime IDs and a workspace key. For example, SAR's demo/model-route ID
is `sar-support`; its runtime and workspace key are `sar`. Preserve released IDs
because saved runs, routes, tours, and planner drafts use them.

Choose `live` or `illustrative` in `definition.ts`. A live definition currently
requires a runtime, workspace key, and model metadata. Its UI reports missing
dependencies and offers a labelled recording only when one exists. An
illustrative definition omits runtime/model/workspace fields, sets `assets.ui` to
`null`, and retains its story, workspace framing, architecture, and presenter
notes. Planned outputs and proposed integrations remain explicitly labelled.

## Register the demo

Author the package files, then wire the following indexes. Public metadata must
remain free of secrets, Node APIs, SDK imports, and executable React components.
The `assets` paths describe ownership; they do not dynamically import files.

| Area | Required edits |
| --- | --- |
| Definition | Export `definition` satisfying `DemoDefinition` from `demos/<demo-id>/definition.ts`. Import it into `demoDefinitions` in [config/demos.ts](../config/demos.ts). Reuse an `iconKey` from [studio/catalog.ts](../app/studio/catalog.ts), or add its Lucide import/map entry. |
| Industry membership | In `verticals/<app-id>/app.ts`, add the category and `{ demoId, categoryId }` catalog entry. Category IDs must exist in that manifest. Every `defaultStory` ID must belong to its library. Keep `context: null` and `storyId: null` for apps using the generic overview and story builder. FSI's company context and lifecycle are app-specific. |
| Workspace framing | Export `workspace` satisfying `UseCaseFrame` from the package's `workspace.ts`. Import and index it by demo ID in [app/studio/frames.ts](../app/studio/frames.ts). Every demo needs this copy, including illustrative demos. |
| Live workspace adapter | Add the key to `WorkspaceKey` in [demo-contract.ts](../config/demo-contract.ts) and `UseCaseFrame.liveExperience` in [frames.ts](../app/studio/frames.ts). Set the package frame's `liveExperience`. Default-export the package's `ui/Workspace.tsx` using [WorkspaceProps](../app/studio/workspace-contract.ts); add its lazy import to [workspaces.tsx](../app/studio/workspaces.tsx). |
| Runtime | Add a `RuntimeSpec` to `runtimeDefinitions` in [config/use-cases.ts](../config/use-cases.ts) and set the definition's `runtimeId`. Declare source, Dockerfile, image/build identity, Compose file/service, unique loopback port and API prefix, upstream prefix, health route, timeout, model-route ID, narrow environment allowlist, supported shared bindings, storage, and optional components/controls. Follow [CONTAINERS.md](CONTAINERS.md). |
| Model routing and policy | Set `definition.model` with the actual callers, when changes apply, and `clientData` when appropriate. [MODEL_USE_CASES](../app/studio-models.ts) is derived from definitions with model metadata and a workspace key. All callers, including judges, use [shared Python routing](../services/llm/studio_models.py). Align client-data policy with `CLIENT_DATA_POLICY` there and any defaults in [studio-models.default.json](../config/studio-models.default.json). Local provider choices stay in ignored `.studio/models.json`. |
| Settings and readiness | Add the readiness entry and supported fields in [app/studio-settings.ts](../app/studio-settings.ts). Allow needed variables in the runtime contract and add credential-free examples to [.env.example](../.env.example). [studio-status-api.ts](../scripts/studio-status-api.ts) reads registered runtimes; extend its health adapter when the backend reports a different shape. |
| Audience story | Export the package narrative using `DemoNarrative`, then import/index it in `authoredNarratives` in [app/demo-narratives.ts](../app/demo-narratives.ts). Preserve stakeholder need, workflow change with human ownership, and operational outcome in that order. Include Cisco contributions, proposed deployment options, and evidence-backed references. |
| Presenter guidance | Author package `presenter-notes.ts`, then import/index its notes in [app/presenter-notes.ts](../app/presenter-notes.ts). Align the problem, AI workflow, Cisco contributions, and handoffs with actual execution. |
| Guided tour | Author package `tours.ts`, import its tours into `ALL` in [app/guide/tours/index.ts](../app/guide/tours/index.ts), and declare [anchors](../app/guide/anchors.ts). Extend service/action/condition types and handlers when introducing a new runtime or interaction. Existing `LIVE_RUNS` rewriting is specific to existing replay steps; inspect it before reusing those semantics. |
| Architecture | Author `catalog.ts`, `system-map.ts` or custom `pages.ts`, `platform.ts`, and source `evidence.ts` under the demo’s `architecture/`. Register the package in the [catalog](../app/map/catalog.ts), [platform registry](../app/map/drawio/platform-registry.ts), and [evidence index](../app/map/evidence.ts). Follow [ARCHITECTURE_MAPS.md](../ARCHITECTURE_MAPS.md). |
| Offline inputs and recordings | Register explicit canonical directories/paths in `RECORDINGS` and `EXAMPLES` in [scripts/studio-api.ts](../scripts/studio-api.ts). Update example ownership checks for the new runtime. The existing recording-service URL matcher accepts letters only; extend and test it if the runtime ID includes other characters. Preserve app scope, reviewed provenance, and curated synthetic data. Verify access with the live stack stopped. |
| Tests and documentation | Add package/backend guides, backend tests and test command, and meaningful browser flows. Register a new browser filename in [playwright.config.ts](../playwright.config.ts). Update affected catalog/count/empty-library assertions and the root README demo table. Preserve the original FSI compatibility baseline. |

`useCasePackages`, service discovery, container operations, proxies, and model
settings derive from these definitions. `app/page.tsx` is a route wrapper; the
persistent platform shell is [StudioApplication.tsx](../app/studio/StudioApplication.tsx).
A new package should load through the workspace registry. Shared platform changes
belong in shared code when the workflow requires a reusable capability.

For a generic diagram, index the package’s system map in `app/architecture-zoom.ts`.
Declare the runtime description, concrete model consumers, source references, and
inspection, control and telemetry callers in the package’s platform definition.
Use actual scope and cell IDs. Register any captured evidence in
`app/map/source-artifacts.ts` and publish the editable export at
`public/diagrams/<demo-id>.drawio` using a symlink to the package file.

## Example: add a Manufacturing workflow

This registration example uses demo ID `maintenance-triage`, runtime/workspace
key `maintenance`, and the existing Manufacturing app. First extend the two
workspace-key unions and create the package files from the selected reference.
Then add `demos/maintenance-triage/definition.ts`:

```ts
import type { DemoDefinition } from "../../config/demo-contract.ts";

export const definition = {
  id: "maintenance-triage",
  title: "Maintenance triage",
  description: "Review synthetic equipment alerts and prepare a maintenance recommendation.",
  outcome: "A maintenance planner approves a recommendation backed by source records.",
  iconKey: "Factory",
  accent: "blue",
  solutions: ["AI Defense", "Splunk Observability", "AI Infrastructure"],
  signal: "Equipment evidence and human approval",
  stage: "In development",
  mode: "live",
  architectureId: "maintenance-triage",
  runtimeId: "maintenance",
  workspaceKey: "maintenance",
  model: {
    calls: "Maintenance triage agent",
    applies: "Next investigation",
  },
  assets: {
    ui: "demos/maintenance-triage/ui/Workspace.tsx",
    narrative: "demos/maintenance-triage/narrative.ts",
    presenter: "demos/maintenance-triage/presenter-notes.ts",
  },
} satisfies DemoDefinition;
```

Import this definition into `config/demos.ts` and append it to `demoDefinitions`.
In `verticals/manufacturing/app.ts`, retain the existing app identity and set:

```ts
categories: [{ id: "operations", label: "Operations", iconKey: "Factory" }],
catalog: [{ demoId: "maintenance-triage", categoryId: "operations", featured: true }],
defaultStory: [],
context: null,
storyId: null,
```

An empty `defaultStory` lets users compose their own sequence. Set it to
`["maintenance-triage"]` only if this workflow should be preselected. `storyId`
refers to an authored industry story; the existing `lifecycle` story belongs to FSI.
The first demo needs no company-briefing prerequisite or FSI handoff state.

Use `liveExperience: "maintenance"` in package `workspace.ts`, register its frame
by `maintenance-triage`, and add this entry to the lazy workspace map:

```ts
maintenance: lazy(() => import("../../demos/maintenance-triage/ui/Workspace")),
```

Register runtime `maintenance` with `modelUseCase: "maintenance-triage"`, a free
loopback port, and a unique API prefix such as `/api/maintenance`. Its Compose
image must match `buildIdentity`. Complete the remaining story, tour, readiness,
architecture, and test registrations above. The library entry and definition
alone do not provide an executable workflow.

Open `/apps/manufacturing/library`, then
`/apps/manufacturing/demos/maintenance-triage`. Verify that FSI retains its own
library and that the new runtime is rejected from unrelated app-scoped APIs.
A demo intentionally listed in several industries shares its model-route and
runtime identity. Use distinct demo IDs and runtime/storage contracts when the
industries need different data, policies, or lifecycle.

## Build the shared experience

Studio owns the app header, sidebar, use-case heading, story panel and the three
tabs declared in [studio-nav.ts](../app/studio-nav.ts): **Use case demo**,
**Architecture**, **Capacity planning**. Render the demo inside that shell. Use
the existing embedded mode when adapting a component with standalone navigation.

For a case or document workflow, use
[OperatorWorkspace](../app/OperatorWorkspace.tsx). Its work area presents source
records and inputs, findings and the result, then the relevant human decision.
Its optional inbox selects cases. Its execution area holds the shared summary,
timeline, control evidence and live stats. Keep long documents and evidence
bounded and scrollable. Chat and multi-agent demos can retain their established
interaction layout while sharing the shell, stats and provenance components.

Reuse [SourceInputs](../app/SourceInputs.tsx),
[DemoWorkflow](../app/DemoWorkflow.tsx),
[RunTimeline](../app/run/RunTimeline.tsx),
[RunStats](../app/RunStats.tsx),
[ProvenanceBadge](../app/run/ProvenanceBadge.tsx) and
[ReplayPicker](../app/run/ReplayPicker.tsx) where applicable. Extend a shared
component when the new capability should work across demos.

Show useful empty and loading states, clear next actions, recovery after a
failure, and cancellation for long operations. Label inputs and icon buttons.
Keep keyboard focus visible, expose progress and errors accessibly, and include
text alongside status colors. Human approvals must retain their identity and
evidence across refreshes and saved-run restoration.

### App scope and retained execution

Read the owning app/demo from [useStudioNav](../app/studio-nav.ts). Studio retains
each workspace by app and demo while users visit other apps. Keep requests and
run references tied to that owner. Use `active` for visible-surface effects such
as focus and guide anchors while execution continues in the retained workspace.

Pass the stable demo ID to `useRun`; `useRunLedger()` reads its owner from the
workspace navigation context. Use
`appStorageKey(appId, name, demoId)` and the shared read/write/remove helpers in
[storage.ts](../app/studio/storage.ts) for additional persisted state. Avoid new
legacy `fsi-*` keys or unscoped singleton run references. FSI company profiles,
research notes, advisory briefs, and lifecycle handoffs stay in their owning app.

Scope host API requests with the owning `?app=<app-id>` for settings, status,
model overrides, runtime actions, recordings, and examples. Verify membership
rejection for unrelated and disabled apps. Membership also controls lifecycle
selection; adding an app card alone grants no runtime access. Keep the shared
homepage return and industry-local sidebar working.

## Preserve the visual design

[app/globals.css](../app/globals.css) contains the visual contract and semantic
tokens. [operator-workspace.css](../app/operator-workspace.css), shared component
styles and the chosen reference define layout, spacing and control treatment.

- Use `--bg`, `--surface`, `--surface-2`, `--border`, `--text` and `--muted` for
  surfaces and text. Use existing blue/violet accents and semantic success,
  warning and danger colors. Preserve the ink/navy/slate theme and restrained
  surface hierarchy. Avoid cyan and neon treatments.
- Use shared `primary-button` and `secondary-button` classes and existing panel,
  badge and form patterns. Use Lucide icons for application UI. Architecture uses
  the shared Carbon component symbols.
- New metadata, body text and controls use `--font-meta` (14px), `--font-body`
  (15px) and `--font-control` (16px). Keep text readable during screen sharing.
  Reflow long labels, tables and diagrams or provide scrolling when needed.
- Scope service-specific CSS beneath the demo's component classes. Keep shell
  layout and shared controls in their shared stylesheets. Avoid global element
  selectors in a use-case stylesheet. Package styles belong under
  `demos/<demo-id>/ui/`, which the light-theme transform includes.
- Author dark styles as the source. The build's
  [light-theme transform](../scripts/postcss-light-theme.mjs) derives light styles;
  [theme-light.css](../app/theme-light.css) holds necessary exceptions. Verify
  contrast, focus, disabled states and long content in both themes.

Compare the new demo beside the selected external interface at presenter laptop
and narrow widths in both themes. Check the task sequence, primary action,
conversation or record hierarchy, result, source access and human decisions.
Use Studio typography, spacing and surfaces. Record deliberate adaptations and
comparison evidence in the package's `ui-reference.md`.

## Connect execution and configuration

Use [services/common/runs.py](../services/common/runs.py) and the shared
[event contract](../app/run/events.ts) for background operations, or adapt an
upstream stream to that contract. Use [useRun](../app/run/useRun.ts) to follow and
replay events. Preserve run IDs, event IDs, ordering and trace correlation. Actual
cancellation must stop the operation as well as its UI polling.

Feed `useRunLedger` and `RunStats` from reported execution: model/tool calls,
provider token totals, elapsed time, control decisions and trace delivery. Retain
unknown values as unknown and explicit zero as zero. Preserve provenance for
live runs, recordings, cached results and synthetic samples. Restore results and
their measurements together; deduplicate repeated events and polling updates.

Use [shared model routing](../services/llm/README.md) and the engineer's saved
settings. Model callers must use the selected provider URL, key variable and
capabilities. Verify the intended tool-calling workflow with that provider.
Keep credentials server-side and respect the configured hosted-model policy.
Declare extra services, rerankers, embedding endpoints and GPU needs in the
runtime contract. Forks must work without access to the author's workstation,
private checkout, model host or tenant.

Reuse the installation's shared endpoints and integration credentials. Select
per-demo models through route overrides in Studio settings. Rebuild cached SDK
clients or agent graphs when the selected backend's `signature` changes; the
next request must use the updated route. Keep Python dependencies and `uv.lock`
isolated in the package backend. Additional application services belong in the
demo's Compose stack, with explicit readiness and persistence.

`sharedBindings` declares supported capabilities. Implement actual AI Defense
inspection and verdict enforcement at the calling application or gateway, and
instrument each agent with the supported observability SDK/export path. Shared
credentials do not establish either integration. Test the inspected/blocked
path and confirm telemetry delivery with trace/run correlation.

Health and readiness should distinguish a running API, a usable model, required
control availability and configured telemetry. Check effective integration URLs
and the intended project/stream before concluding policies are missing. A model
listing or HTTP 200 health check alone does not verify an agent run. Hosted policy
registration remains an explicit administrative command.

## Inherit Capacity planning

The shell supplies [CapacityPlanning](../app/CapacityPlanning.tsx) for every use
case. Its stable ID, title and outcome initialize the assessment; shared
`RunStats` supplies the latest available observation through
[PlanningRunContext](../app/planning-evidence.ts). New assessments use the
editable GLM 5.3 planning default independently of the demo's inference model.

Keep observations separate from production demand. Follow
[planner configuration](CONFIGURATION.md#capacity-planning) and the existing
[initialization mapper](../app/planner-integration.ts). Additional workload
mapping belongs in shared code when required. Studio builds independently of the
private planner repository; consuming its configured public browser artifact
requires no private package or planner credentials.

## Finish and verify

Register the use case in
[platform-connections.ts](../app/map/drawio/platform-connections.ts). Read the
runtime inspection, policy and telemetry code before declaring its paths. Record
the inspection caller, the component enforcing the verdict, each instrumented
agent or gateway, and its exporter, collector and destination. Use Security
control edges for policy evaluation and Observability telemetry edges for export.
Supply allowlisted source evidence for implemented paths. Illustrative use cases
declare proposed paths; unavailable integrations retain an explicit disabled state.

Platform edges use concrete cross-scope terminals and project to owning groups
when collapsed. Verify the real endpoints after expansion and the summary after
collapse. Extend `tests/platform-connections.test.mjs` and the affected draw.io
browser flow when introducing a new transport or enforcement pattern. The registry
rejects a use case without a platform connection contract.

- Update the initial-release assumptions in
  [studio-apps.test.mjs](../tests/studio-apps.test.mjs): total demo/runtime/model
  counts, FSI-only catalog equality, CLI scope selections, and empty libraries.
  Iterate the frozen [FSI baseline](../tests/fixtures/fsi-compatibility.json) when
  asserting existing identities and add separate assertions for new demos.
  Keep the original baseline intact. In
  [vertical-apps.spec.ts](../tests/vertical-apps.spec.ts), replace the populated
  app's empty-library expectation with its actual library/workspace flow and
  retain empty-state coverage for apps that remain empty. Inspect other explicit
  lists in guide, rendered HTML, container, and architecture tests.
- Confirm matching IDs, catalog entries, readiness, model routing, story, tour
  and architecture. Confirm all three shared tabs and all three architecture
  layers work for the new use case.
- Verify the implemented workflow against its documented interface reference.
  Retain comparison evidence for the initial task, result, source review and
  relevant confirmation states at desktop and narrow widths in both themes.
- Verify launcher to industry library to demo and back to the homepage, plus
  direct deep links and browser Back/Forward. Confirm unrelated libraries and
  scoped APIs exclude the new demo unless membership explicitly includes it.
  Check `npm run studio:doctor -- --live --app <app-id>` and scoped CLI selection.
- Verify the success path and a relevant blocked/failure path, cancellation when
  applicable, tab switching during execution, refresh, saved-run restoration and
  accurate live stats. Verify recorded/illustrative behavior with live services
  stopped and preview blocking with `npm run studio:preview`.
- Check both themes, desktop and narrow layouts, long content, keyboard access,
  focus, accessible labels and status/error text against the reference demo.
- Verify isolated Start/Stop/Restart and saved data after recreation. Keep another
  running package available. Check model and credential changes through Studio.
- Run affected service tests, `npm test`, `npm run typecheck`, `npm run lint` and
  affected browser flows as described in [CONTRIBUTING.md](../CONTRIBUTING.md).
  Use `STUDIO_URL` when Studio uses a different port. Include
  `tests/shell.spec.ts`, `tests/stats.spec.ts` and `tests/planner.spec.ts` when
  changing the shared workspace or measurement mapping.
- When architecture or linked sources change, regenerate with
  `npm run map:drawio` and/or `npm run map:sources`, then run the affected
  architecture checks. Commit the required generated diagram/evidence assets.
- Exercise a real run with the configured model and integrations. Report mocked
  coverage, actual execution and confirmed trace/control delivery separately.
  Use the running development server for the affected workflow and the production
  server for proxy/preview behavior. A startup or health smoke check covers only
  availability. Identify unavailable dependencies directly.
- Review the diff for credentials, workstation paths, private imports and raw
  customer data. Keep local config, saved runs and test artifacts ignored. Retain
  curated synthetic fixtures, lockfiles and upstream notices.

Record the chosen reference, files changed, commands run, results and any remaining
integration dependency in the completion report.

## Live validation for existing demos

Use the demo's documented synthetic scenario and configured installation. Start
the required runtime through Studio and open its native workspace in Codex's
built-in browser. Check the run quality and its evidence:

- Record the scenario, outcome, model provider and model name reported for the
  run. Check required tool calls and the human review or approval step.
- Check AI Defense mode and an actual verdict at the application or gateway
  boundary. Confirm the documented block or withholding behavior where applicable.
- Check the run's own trace acknowledgement, then match its ID in the configured
  Splunk destination when destination access is available. Record Agent
  Observability and optional OTLP separately. A health check or configured badge
  supplies readiness evidence.
- Exercise replay and unavailable states separately. Record blocked prerequisites
  and distinguish live behavior from recorded evidence.

## JSON catalogs and hosted workspaces

For presentation updates or an already deployed external application, follow
[JSON presentation packages](CONTENT_PACKAGES.md). Approved JSON entries use the
existing Studio shell and tabs. Native workspaces, runtimes, action tours, and
draw.io architecture retain the registrations described above.
