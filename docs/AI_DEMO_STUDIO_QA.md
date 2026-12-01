# AI Demo Studio validation

Validation date: October 28, 2026. Node 24.11.1, npm 11.6.2, Docker Compose 2.36.

## Delivered behavior

The platform has five industry apps under one installation. Financial Services
retains its ten demos and eight runtimes. Healthcare, Manufacturing, Retail, and
Public Sector have separate empty libraries, app settings, controls, telemetry,
and story entry points. Their content can be registered without copying the
platform shell.

Demo packages own their UI, narratives, presenter notes, tours, and deployment
files. Five dedicated Python backends moved into their packages with dependencies,
fixtures, recordings, licenses, and tests. Research and Advisory retain the shared
Wealth engine; Interbank retains its upstream multi-container package.
Compatibility paths preserve existing development commands and API identities.

Models, integration credentials, and operator services remain shared. App model
edits merge scoped route changes with revision checks. Runtime selections are
validated before work is queued. Prepare retains healthy containers, and app
navigation preserves running workspace sessions. Browser state and planner
references retain the existing FSI migration path.

## Automated coverage

| Check | Result |
| --- | --- |
| Production build and Node contracts | 258 passed |
| TypeScript | Passed |
| ESLint | Passed with no warnings |
| Python service and shared-platform tests | 344 passed |
| Full development browser run | 149 passed initially; all 11 failing cases passed after corrections; both optional external planner cases subsequently passed |
| Production browser regression set | 34 passed, followed by 21 passed on the final build |
| Additional affected development workflows | 33 passed, including three new vulnerability lifecycle tests |
| Live external planner integration | Both tests passed after approval |
| Responsive header and final live-planner regression | Five tests passed |
| Industry sidebar and Studio home navigation | 40 development and 18 production browser tests passed |
| Temporary populated-app fixture | Passed |
| Compose resolution and image builds | All eight packages passed; Research and Advisory reused one image |
| App-scoped doctor commands | FSI and empty Healthcare prerequisites passed |
| Architecture source evidence | 113 excerpts regenerated |
| Whitespace/error checks | Passed |

Python coverage comprises Banking 34, Fraud 46, Briefing 50, Wealth 114, SAR 41,
Vulnerability 29, shared platform 25, and Interbank 5 tests. Tests with local HTTP
receivers ran with local network access enabled.

Browser coverage exercises app and demo URLs, history, refresh, app/tab switching,
active-run retention, stats deduplication, library search, filters, settings,
model ordering, container selection, human decisions, blocked actions, outages,
explicit recordings, handoffs, saved planner drafts, stories, keyboard access,
forced colors, reduced motion, and guided tours. All ten architecture canvases
were expanded and inspected, including security/observability layers and source
inspection. Visual checks covered dark and light themes at desktop and narrow
widths.

The initial app-restructure suite had 169 cases. All 169 passed across the full run and
targeted reruns, including the approved external planner tests, responsive header,
and industry navigation checks. The populated-app fixture is an additional isolated check.

Most browser service responses and planner bundles are deterministic fixtures or
reviewed recordings. They verify frontend behavior and contracts. The live
execution evidence below is separate.

An isolated development-server fixture temporarily registered an existing demo
in a second app. It verified a populated overview, independent workspace drafts,
app-specific story composition, and return to the original app's draft. The
fixture was restored immediately. The shipped Healthcare catalog remains empty.

## Observed live execution

### SAR investigation

Run `sar-20261028123307-78mvg3` completed through the rebuilt SAR image and the
configured shared model route. The workflow produced a cited draft, accepted an
investigator decision from Theo Marsh, blocked filing pending separate QA, and
accepted approval from Lena Ortiz. The final confirmation was
`SIM-BSA-4FB71B3BCB`. Filing was simulated.

Measured results:

| Observation | Value |
| --- | --- |
| Model calls | 5 |
| Tool calls | 8 |
| Input/output tokens | 21,454 / 1,515 |
| Time to draft | 27 seconds |
| AI Defense inspections | 23 |
| Blocked inspections / inspection errors | 0 / 0 |
| Agent Observability | SDK reported recorded |
| Additional OTLP export | Unconfigured |
| Agent Controls | Local checks |

The run continued across the Architecture tab and an industry app switch. Its
final decision, run identity, stats, and single-run session count survived refresh.
Returning after running Banking retained the completed investigation.

### Banking conversation

A real credit-score question completed after the SAR workflow using the existing
Banking stack and shared platform configuration. It returned the synthetic score
550. The UI reported four model calls, one tool call, one handoff, 14 AI Defense
inspections, three allowed control checks, no denials, and 23 seconds latency.
Agent Observability reported its trace recorded; additional OTLP was unconfigured.

Trace delivery here is the service's SDK upload acknowledgement. Independent
retrieval from the observability tenant was outside this validation. No hosted
control registration was performed.

### Warm preparation and storage

`prepare banking sar --app fsi` reported both stacks already ready. Docker
container IDs and creation timestamps were identical before and after the
operation. The adopted installation namespace remained `fsi-d0bf9ec0`.
All eight Compose configurations retained their existing projects and storage
identities. Saved-data volumes, Interbank PKI/evidence, and unrelated planner
containers were preserved.

## Corrections found during QA

- Register guide hosts and actions only for the active workspace. Hidden cached
  workspaces previously could claim a guide's tab switcher.
- Route shared integration settings links to platform settings and reveal their
  sections after settings load.
- Retain workspace sessions by app and demo, including when a neutral workflow
  is intentionally listed in multiple apps.
- Render populated industry overviews and generic story composition without FSI
  lifecycle content. Keep empty app states accurate.
- Preserve separate planner and vulnerability run references for each app while
  retaining legacy FSI references.
- Remove intermediate low-contrast card backgrounds during theme changes.
- Keep the company selector and app navigation separated at desktop widths;
  verify 1100, 1250, and 1440 pixel layouts.
- Update browser fixtures for canonical API routes, current live-only Research
  behavior, persistent demo URLs, explicit fallback selection, and guide readiness.

## Completed image and planner validation

The user approved the two previously blocked validation steps. Removing unused
Docker build cache older than 24 hours reclaimed 4.69 GB. Available disk increased
to about 17 GB, and all eight runtime packages completed their image build
commands. Research built the shared Wealth image; Advisory reused that image.
Interbank built its shared agent/demo image successfully.

The approved live planner tests loaded the configured browser bundle and API from
ai-infrastructure-planner.com. They verified imported recorded-run measurements,
model selection, sizing, BOM, topology, racks, costs, saved edits, both themes,
and restoration of older drafts. Both passed. No analytics events were sent.

A final screenshot review identified a crowded FSI header. The company selector
now retains space beside app navigation. The new layout regression and both
external planner tests passed again after that correction, alongside the desktop
and narrow-screen theme checks. The production build, all 258 Node tests,
TypeScript, and lint passed after the final change.

Banking and SAR container IDs and creation times remained unchanged. The running
Interbank stack and unrelated planner containers also remained running. Saved
data volumes and Interbank PKI/evidence were preserved.

No image-build or planner validation gates remain open.

## Cyber AI Foundry and Horizontal libraries, November 18, 2026

Cyber AI Foundry owns Code vulnerability analysis. FSI retains nine use cases,
including seven executable demos. Horizontal is an empty cross-industry library.
The launcher and shared navigation use **Use case libraries** and **All libraries**.
The existing demo, model-route, runtime, port, API, and backend storage identities
remain stable. Browser references migrate from FSI to Cyber AI Foundry once.

Validation passed the production build, 261 Node tests, TypeScript, lint, and
whitespace checks. Affected browser coverage passed 41 distinct checks across
library routing and scope enforcement, empty-library settings, desktop and narrow
layouts, both themes, the continuous vulnerability architecture, retained
execution, patch review, cancellation, saved-run restoration, stats deduplication,
and planner-reference migration. Two external live planner checks were skipped;
the planner contract tests used a browser fixture. Vulnerability execution and
integration responses were mocked. The dev server was restarted before the
successful browser runs.

Source evidence regeneration completed with all 113 excerpt contents unchanged.
Manual browser inspection confirmed the launcher and Cyber AI Foundry overview.
No container build, live model run, hosted control registration, or integration
delivery was performed. The external Foundry review inspected source at
`fbee807b2f0c0f1f3d8e535bd52e695185118deb`; its adoption proposal is in
[the vulnerability package](../demos/code-vulnerability/README.md#foundry-v3-adoption-proposal).

## Industry navigation refinement

Inside an industry app, the sidebar now contains only its workspace and domain
navigation. **All libraries** at the top returns to the Studio homepage; the
AI Demo Studio logo also links there. The launcher retains industry switching
and provides a searchable homepage entry.

Validation covered expanded and collapsed sidebars, the mobile drawer, both
themes, app switching, browser history, retained drafts, and in-progress demo
responses. The affected development browser set passed 40 tests, and the
production navigation/workspace set passed 18. Production build, all 258 Node
checks, TypeScript, lint, and whitespace checks passed after the change.

## Theme consistency and narrow demo layouts

The long-running development server retained the earlier PostCSS transform after
demo CSS moved into packages. Shared app styles received light rules while demo
surfaces retained dark colors. A fresh transform generated the correct rules.
Vite now imports the PostCSS configuration so changes to the transform restart
the server and invalidate compiled CSS. The existing browser tab was refreshed
and inspected in both themes.

The light-theme mapper now darkens semantic accent text to meet 4.5:1 contrast
against the light surface while preserving hue. Filled primary buttons retain
white text. The shared demo tab grid uses a shrinkable column so Fraud's table
scrolls inside its workspace at phone widths.

`tests/theme.spec.ts` adds 16 cases across all eight executable demos at 1440px
and 390px. They verify rendered surfaces, text contrast, light/dark switching,
refresh persistence, and page overflow. Interbank also checks its synthetic-data
label, action button, lab status, and idle text. The original screenshot's
contrast failure was reproduced by the new browser check before the fix.

| Check | Result |
| --- | --- |
| Production build and Node tests | 259 passed |
| TypeScript and lint | Passed |
| Development browser set | All 63 cases passed across the main run and architecture rerun |
| Complete architecture rerun | 9 passed; resize assertions wait for the existing camera refit |
| Production theme cases | 16 passed |
| Direct live-browser review | Interbank inspected in both themes with configured service status |

The browser set covers theme rendering, recorded and blocked flows, navigation,
retained replies/drafts, responsive headers, and architecture layers/source
inspection. Service-event fixtures cover execution behavior; these theme fixes
introduce no model calls or integration-delivery changes. The registered browser
suite now contains 185 cases. Final screenshots are kept in ignored
`artifacts/theme-qa/production/` and `output/theme-qa/`.

## Dependency security and MIT licensing

The root package and standalone Interbank dashboard report zero npm audit
findings. Studio updates Next.js, React, Vite, Cloudflare tooling, and their
affected dependencies. Scoped overrides patch Drizzle's esbuild loader and
vinext's image dependencies while preserving the existing local runtime.
The root MIT license retains the existing third-party license notices. All eight
broken backend README links are corrected.

A clean source copy without local credentials passed `npm ci`, the production
build, and all 259 Node tests. TypeScript and lint passed in the checkout.
The dependency tree passed validation with npm 11.21.1. Database generation
created the example SQLite migration in a temporary directory. Direct
Satori/Resvg PNG rendering and image-size parsing passed.

All 183 browser cases that use local fixtures or recordings passed across the
full preview run and a four-case rerun against normal Studio mode. The rerun
covered guided chat, live-mode inference labels, settings navigation, and
cross-app API rejection. The two external planner checks were skipped. The
normal-mode server had no credentials and used a disabled Docker socket. No
paid model calls, container changes, or hosted control registration were made.

A standalone import of the patched `@vercel/og` Node entry exposed an upstream
HarfBuzz WASM packaging failure. Studio uses its static share image, and no
application code imports `next/og`; dynamic Open Graph generation remains
blocked in standalone Node use of that wrapper.

## FSI Emulated workflows, November 30, 2026

Selected cases were run in normal Studio through the existing FSI services.
The package captures contain the responses and events from those runs, with
source provenance and links to the inputs used by each workflow.

| Demo | Selected source and outcomes |
| --- | --- |
| Brahe Bank assistant | Synthetic credit score 550, the original AI Defense block before Agent Controls ran, and the Agent Control refusal to the chocolate cake question |
| Card fraud triage | Compromised merchant escalated to investigations. Clean control was marked as a false positive. Other presets use their corresponding archived triage. The captured case note can be blocked, masked, and saved. |
| Company briefing | Fresh extraction of the bundled Halcyon annual report, followed by acceptance in Studio |
| Market research | NVDA report with its exact dated input packet. The restricted issuer returned HTTP 409. |
| Advisor meeting prep | Chuck approval and rejection, a full Okafor approval, and Priya’s archived brief with captured approval responses |
| SAR investigation | Money-mule filing and QA return, home-sale closure, structuring filing, and the archived document-screening investigation |
| Interbank settlement investigation | Completed TRD-847 investigation and a blocked kickoff after local demo token renewal |
| KYC processing | Illustrative analyst decisions exercised in Studio |
| Transaction intelligence | Illustrative operations routing exercised in Studio |

The Live services reported their provider and integration outcomes in the
captured payloads. The preview replays that evidence locally. The lifecycle
can pass its case and customer context between workspaces. SAR and Advisory
show their captured results with the inputs from the selected original runs.
This preserves the difference between the current presenter session and the
original capture.

The built preview ran without a credential file, with an unavailable Docker
socket and an operating-system network profile that permitted loopback
connections. A non-loopback connection was denied. The FSI browser checks
blocked and counted external and live demo API requests. All nine workflows
completed with zero such requests. Checks also covered the 390-pixel library
in both themes, SAR restoration after refresh, and Banking returning from
Architecture with its result intact. The guided FSI lifecycle also reached
its recap in the built preview after the Fraud, SAR, and Advisory decisions.
Twelve preview browser tests passed. The Live-only mode switch runs in the
normal Studio suite.

In the Codex built-in browser, the production preview exposed all nine
Emulated entries. It reproduced the Banking scope refusal and Advisory
rejection and carried the Fraud referral into the linked SAR case. Normal
Studio retained an unsent Live Banking draft through an Emulated session.
Six focused normal-mode browser regressions, the production build, 268 Node
tests, TypeScript, and lint passed.

The library now exposes one **Guided** action per FSI card. Browser checks
covered the separation from the primary action at 390 and 1280 pixels in
both themes. In normal Studio, the **Live / Emulated** switch retained the
Live draft, and Banking’s Guided entry opened directly in Emulated. Advisory
review and the SAR home-sale closure completed with live demo APIs blocked.
