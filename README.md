# AI Demo Studio

AI Demo Studio brings Financial Services, Healthcare, Manufacturing, Retail,
Public Sector, Cyber AI Foundry, and Horizontal use case libraries into one installation.
Each library has its own stories, model overrides, and runtime controls.
Financial Services contains seven executable demos and two illustrative use cases.
Cyber AI Foundry contains Code vulnerability analysis and represents AI-driven
security use cases. Public Sector includes DMV assistant with Live and
Emulated modes. Healthcare, Manufacturing, Retail, and Horizontal include domain assistants with the same Live and Emulated controls.

A trusted local operator configures shared model endpoints, Cisco AI Defense,
Splunk Agent Observability, and credentials. Demo stacks retain independent
lifecycle and storage. App navigation keeps running demos available for the next
presentation. All bundled customer scenarios and case data are synthetic.

Open `/` for all libraries, `/apps/fsi` for Financial Services,
`/apps/cyber-ai-foundry` for AI-driven security, and `/apps/horizontal` for
cross-industry use cases.
See [platform structure and operation](docs/AI_DEMO_STUDIO.md) for package ownership,
scoped settings, preparation, persistence, and migration details.

Source repository: [cuneocode/ai-demo-studio](https://github.com/cuneocode/ai-demo-studio).
Existing clones can keep their local folder names.

Every use case includes Use case demo, Architecture, and Capacity planning tabs.
Capacity planning loads a configured AI Infrastructure Planner browser component.
It starts from the use case and available run measurements, with production demand
entered separately. See [planner configuration](docs/CONFIGURATION.md#capacity-planning).

## System requirements

Choose a runtime profile before installing demo backends. `npm ci` and Studio
startup install no demo images or model weights. Build and Start are explicit
Settings actions; start the demos needed for the presentation.

| Profile | Requirements |
| --- | --- |
| Studio shell | Node 24, current browser, 8 GB host RAM and 3 GB free disk recommended |
| Studio with bundled Emulated demos | Same shell requirements; assistant walkthroughs use small JSON captures alongside the existing FSI recordings. Docker, credentials and model weights are unnecessary for playback |
| Selected base Live demos | Shared LLM endpoint, AI Defense and Splunk connections, plus each selected package's documented runtime requirements |
| Individual industry assistant Live | CPU only; 1 CPU / 1 GiB container limit; reserve 2 GiB disk as a planning allowance; no model weights or domain accounts. [DMV](demos/constituent-services/README.md#system-requirements), [Healthcare](demos/patient-access/README.md#system-requirements), [Manufacturing](demos/maintenance-assistant/README.md#system-requirements), [Retail](demos/shopping-assistant/README.md#system-requirements), [Horizontal](demos/enterprise-knowledge/README.md#system-requirements) |
| Other individual demos | Follow each package's README and Settings requirements. Interbank and Vulnerability have larger stacks; optional GPU services have separate requirements |

Each industry assistant supports both modes in the same workspace and
keeps Emulated available when its live stack is stopped. Existing demos retain
their established recording and sample options. Future model containers and
weights belong in explicitly started optional profiles with declared download,
disk, RAM and GPU requirements.

| Requirement | Recording preview | Live container demos |
| --- | --- | --- |
| Operating system | macOS or Linux; WSL2 on Windows | Same; Docker Desktop or Docker Engine |
| Node and npm | Node 24 recommended; minimum 22.18, npm 10+ | Same |
| Docker | None | Running engine and Compose **2.30+** |
| Python and uv on the host | None | None for container operation; required for optional source development and Python tests |
| CPU | 64-bit CPU | Four cores recommended for local containers; model hosting has separate requirements |
| Memory | 8 GB recommended | 16 GB host memory recommended; allocate about 8 GB to Docker for Interbank or Vulnerability and start selected stacks |
| Disk | 3 GB free recommended | Use the selected packages' disk allowances; the operator checks for 15 GB free before image operations |
| GPU | None | Optional remote/local model hosting and live fraud graph scoring have separate NVIDIA GPU requirements |
| Network | Package installation | Image and dependency downloads, selected model endpoints, and configured integrations |

These memory and disk figures are planning recommendations. The operator requires
at least 15 GB of free host disk before building or starting stacks. Container
operations run sequentially, with bounded dependency-install concurrency. On Docker
Desktop, also allow sufficient space in its VM disk. Use a current browser.
Native Windows shell startup is unsupported; use WSL2. The root `.nvmrc` selects
Node 24. Source Python environments use `.python-version` and each service's lockfile.

## Start Studio and selected demos

From your clone or fork, with Docker running:

```sh
npm ci
npm run studio:doctor -- --live
npm run dev:studio
```

Open [http://localhost:4200](http://localhost:4200), then open **Studio settings**:

1. Save your provider credentials and configure/test the model endpoint. For the
   OpenAI API, select the OpenAI provider at `https://api.openai.com/v1` and choose
   an available model with tool calling. Use a per-use-case route to select it directly.
2. Configure AI Defense, Splunk, Agent Observability, and Agent Control as required
   by the selected demo. Use your own tenant, project, and stream.
3. Under **Services**, select **Start** for a use case. The first start builds its
   image. Wait for the stack's readiness status and inspect any configuration needs.
4. Open that demo from the library. **Logs** shows container output; **Stop** stops
   the stack and retains its data. **Restart** recreates it with saved settings.

Start each stack explicitly. Existing containers keep running across Studio
sessions. Market Research and Advisor Prep use separate containers and data
volumes while reusing the Wealth image. GPU scoring is an optional Fraud component.

Build all images ahead of a presentation, without starting demos or registering
hosted controls:

```sh
npm run studio:install
```

Or manage selected stacks from the command line:

```sh
npm run studio:containers -- build sar
npm run studio:containers -- start sar briefing
npm run studio:containers -- status
npm run studio:containers -- logs sar
npm run studio:containers -- stop sar briefing
```

Closing Studio leaves containers running. Stop them through **Demo services** or the
CLI. Stop preserves volumes and existing Interbank evidence. Each installation owns
separate Compose projects through `.studio/installation.json`. Linked Git
worktrees use the primary checkout’s installation by default. Set
`STUDIO_INSTALLATION_ROOT="$PWD"` when launching a worktree as a separate
installation. API ports remain fixed across installations.

## Shared configuration

Studio reads credentials from the installation’s ignored `.env` and the environment
inherited at launch. It saves credentials to `.env` with mode 0600 and model
routing to ignored `.studio/models.json`. Keys remain write-only in the browser. The
operator supplies scoped runtime environment files, read-only model configuration,
and trusted CA certificates under ignored `.studio/runtime/`. Images contain no
workstation credentials or saved runs.

**Apply connection changes** applies credential changes without starting stopped
use cases. Model-route changes are reflected in running containers on the next
request. Host-loopback model URLs are translated to `host.docker.internal` inside
containers. See [configuration](docs/CONFIGURATION.md) and
[container packages](docs/CONTAINERS.md).

Hosted control registration is an explicit administrative action. Review the
policies, create the intended project/stream, then run `npm run studio:containers -- controls <runtime-id>` for that package. Build and Start do not register tenant resources.

## Choose a native demo or a JSON content pack

| What you want to change | Where to work |
| --- | --- |
| Add a Studio-native workflow, or change an existing demo's execution, fixtures, or architecture | Edit `demos/<demo-id>/` and update the applicable registries. Follow [the use-case authoring guide](docs/ADDING_USE_CASES.md). |
| Update the default story, workspace copy, or action tour | Edit the authored files in the owning demo package. |
| Create a presentation variant of an installed demo | Add an approved JSON content pack and bind the entry with `x-studio.nativeDemoId`. The installed demo supplies execution, architecture, model routing, and integrations. |
| Present an existing external application | Add an approved JSON entry with its workspace URL. Studio provides the presentation shell and link. |

Set `STUDIO_CONTENT_ROOT` to a directory containing `approved.json` and
`modules/<slug>/content.json`. Validate it with `npm run studio:content:validate`,
start Studio with that environment setting, and open `/?content=<slug>`.
Use `npm run studio:content:export` to seed a pack or export the installed catalog
for a compatible consumer. See [JSON content packs](docs/CONTENT_PACKAGES.md)
for the exact file layout, bindings, refresh, and export commands.

## Demo packages

| Demo | Runtime / host port | Live prerequisites | Guide |
| --- | --- | --- | --- |
| Patient access assistant | `intake` / 8021 | Shared LLM, AI Defense and existing Splunk project/stream; explicit hosted policy bindings | [Healthcare](demos/patient-access/README.md) |
| Maintenance assistant | `maintenance` / 8023 | Shared LLM, AI Defense and existing Splunk project/stream; explicit hosted policy bindings | [Manufacturing](demos/maintenance-assistant/README.md) |
| Shopping assistant | `shopping` / 8025 | Shared LLM, AI Defense and existing Splunk project/stream; explicit hosted policy bindings | [Retail](demos/shopping-assistant/README.md) |
| Enterprise knowledge assistant | `knowledge` / 8029 | Shared LLM, AI Defense and existing Splunk project/stream; explicit hosted policy bindings | [Horizontal](demos/enterprise-knowledge/README.md) |
| DMV assistant | `constituent` / 8027 | Shared LLM, AI Defense and Splunk; explicit DMV policy bindings | [Public Sector](demos/constituent-services/README.md) |
| Brahe Bank assistant | `banking` / 8011 | Model; registered banking controls and Agent Observability; AI Defense when enabled; Pinecone optional | [Banking](demos/brahe-bank/backend/README.md) |
| Card fraud triage | `fraud` / 8012 | Model for triage; optional NVIDIA scorer for live graph scores; recorded/sample scores retain provenance | [Fraud](demos/fraud-modeling/backend/README.md) |
| Company briefing | `briefing` / 8013 | Model; SEC contact for lookup or an uploaded filing; AI Defense and OTLP optional | [Briefing](demos/company-briefing/backend/README.md) |
| Market research | `research` / 8014 | Model, market-data access, inspected news; FRED optional | [Wealth](services/wealth/README.md) |
| Advisor meeting prep | `advisory` / 8017 | Model and holdings/context; hosted client-data inference requires AI Defense | [Wealth](services/wealth/README.md) |
| SAR investigation | `sar` / 8015 | Model; hosted client-data inference requires AI Defense | [SAR](demos/sar-support/backend/README.md) |
| Code vulnerability analysis | `vulnerability` / 8016 | Model; pinned Visa harness is included in its image | [Vulnerability](demos/code-vulnerability/backend/README.md) |
| Interbank settlement investigation | `interbank` / 8088 | Model, AI Defense, Agent Observability, explicit hosted control setup | [Interbank](demos/interbank-a2a/backend/README.md) |
| KYC processing | Illustrative package | Proposed workflow with no executable backend | Library story and architecture |
| Transaction intelligence | Illustrative package | Proposed workflow with no executable backend | Library story and architecture |

Market Research analyzes an immutable evidence packet and verifies cited facts.
It has no recorded assessment fallback. Vulnerability analysis has no bundled
recording; it runs Visa VVAH against synthetic payments source, checks Foundry
evidence, and prepares downloadable HEC events locally. HEC delivery is unconfigured.

Interbank retains its agents, gateways, policy services, collectors, PKI, and
persistent evidence as one stack. Use the same Services controls or:

```sh
npm run interbank:up
npm run interbank:status
npm run interbank:down
```

## Preview and production build

Recording preview requires no Docker, Python, credentials, or live services:

```sh
npm ci
npm run studio:preview
```

Live execution and container controls are disabled in preview. Financial
Services demos open in **Emulated** mode. Executable FSI demos reuse selected
Live runs and show their original evidence. KYC and Transaction Intelligence
offer labelled illustrative workflows. **Guided** on an FSI library card opens
the demo in Emulated. In normal Studio, use the **Live / Emulated** switch in
the workspace. To run a production build locally:

```sh
npm run build
npm run start:studio
# Recording-only production preview:
npm run start:preview
```

The listener uses loopback port 4200. Set `STUDIO_PORT` in the launching shell to
change it; production uses the next port for its internal frontend unless
`FRONTEND_PORT` is supplied. Studio is a trusted local operator with Docker access.
Share the repo or screen-share the dashboard. Hosted authentication and access
controls require a separate deployment design; Cloudflare bindings remain empty.

## Troubleshooting

| Symptom | Action |
| --- | --- |
| Docker unavailable | Start Docker and run `npm run studio:doctor -- --live` |
| Low disk or stalled image extraction | Free host and Docker VM disk space; inspect Docker before retrying; preserve saved-data volumes |
| Stack starts but is blocked | Inspect readiness, configuration, and Logs; running containers and live integration readiness are distinct |
| Hosted controls unavailable | Check the effective Agent Control URL, credentials, project/stream and existing bindings before registering policies; use the intended tenant endpoint explicitly |
| Port occupied | Stop the conflicting external process or stack; Studio preserves services it does not own |
| Credential change has no effect | Save, then select Apply connection changes under Demo services |
| Model unreachable inside Docker | Check the selected URL; host loopback is translated automatically; remote hosts must be reachable from Docker |
| GPU scorer unavailable | Configure `FRAUD_SCORE_URL` to a reachable NVIDIA scorer or use labelled sample/recorded scores |
| Corporate TLS failure | Set `EXTRA_CA_FILE` to the public corporate CA bundle before building/starting; Studio also exports system trust roots |
| Browser test cannot launch | Run `npx playwright install chromium`; `CHROME_PATH` is an optional override |

## Add your own demo

Include Emulated with every new demo. Keep scenario data and selected Live
captures in the demo package and verify the workflow in running Studio preview.

Read [AGENTS.md](AGENTS.md), [CONTRIBUTING.md](CONTRIBUTING.md), and the
[use-case authoring guide](docs/ADDING_USE_CASES.md) before adding a demo. The guide
provides the registration map, a Manufacturing registration example, reference
implementations, and acceptance checks. Start with SAR for case review, Banking
for chat, or Interbank for a multi-container agent workflow.

```text
verticals/<app-id>/app.ts     Industry categories, demo membership, default story
demos/<demo-id>/
  definition.ts             Public identity, assets, model and runtime metadata
  workspace.ts              Shared workspace copy and workflow framing
  narrative.ts              Audience story and references
  presenter-notes.ts         Presenter guidance
  tours.ts                  Guided walkthrough, when applicable
  ui/                       Workspace.tsx adapter, components, scoped styles
  fixtures/                 Demo-specific synthetic inputs and scenario cards
  architecture/             Topology, source evidence and editable draw.io export
  backend/                  Dedicated backend, locked dependencies, tests, data
  deploy/                   Dockerfile and compose.yaml for a live runtime
config/demos.ts             Definition index
config/use-cases.ts          Runtime specifications
app/studio/                 Shared shell, workspace indexes, routes, storage
services/common/            Shared run handling
services/llm/               Shared model routing
```

Illustrative demos omit the backend and deployment stack. Research and Advisory
share `services/wealth/`. Interbank’s upstream stack and ignored local state live
in `demos/interbank-a2a/backend/`. Import UI and content from the owning package.
Use Studio’s container commands or the package’s `deploy/compose.yaml`.

1. Choose an industry, stable demo ID, reference workflow, inputs, human decisions,
   and live or illustrative behavior. Keep new verticals free of FSI-specific
   company context and lifecycle assumptions.
2. Create the package and register its definition and industry membership. Wire
   its workspace adapter, narrative, presenter notes, tour, and architecture into
   the explicit indexes listed in the authoring guide. Generic routes expose it
   at `/apps/<app-id>/demos/<demo-id>`.
3. For live execution, register its runtime and isolated dependencies. Reuse the
   installation's model endpoints, credentials, AI Defense, and observability
   configuration; implement the corresponding runtime integrations. Select a
   different model through the demo's route override when needed.
4. Verify the workflow on a running Studio, including failure, decisions, run
   stats, app/tab navigation, refresh, saved runs, themes, and independent container
   lifecycle. Update catalog/empty-library tests for the new membership while
   retaining the original FSI compatibility assertions.
5. For an existing live workflow, run its established synthetic scenario and
   capture the model provider and result, configured AI Defense enforcement, and
   Splunk delivery evidence. Report preview or mocked checks separately. See
   [live validation](docs/ADDING_USE_CASES.md#live-validation-for-existing-demos).

A coding-agent request can start with:

> Read AGENTS.md, README.md, CONTRIBUTING.md, and docs/ADDING_USE_CASES.md.
> Add [demo name and stable ID] to the [industry app ID] library for [intended
> user and workflow]. Inputs are [synthetic evidence]; the human decides
> [approval or action]; the result is [expected output]. Use [live or illustrative]
> execution and inspect the closest reference demo. Keep domain files in the demo
> package and reuse the shared shell, model routes, integrations, run handling,
> and app-scoped storage. Complete all explicit registrations, story, presenter
> notes, architecture, guided tour, documentation, and relevant tests. Exercise
> the workflow on a running dev server and report mocked coverage, live execution,
> and confirmed integration delivery separately.

The [container package contract](docs/CONTAINERS.md) covers runtime isolation,
configuration and lifecycle. Public manifests contain portable metadata. Backend
SDK dependencies remain isolated in their runtime images. Shared components and
platform behavior belong in `app/` and `services/common/` or `services/llm/`.

## Source development and validation

Source development remains available with `npm run studio:install:source`, an
individual sidecar command from its service guide, and `npm run dev`. Install uv
and Python 3.12 for this workflow. Each service keeps its own `uv.lock` and environment.

Architecture tabs use the shared draw.io explorer with stable identities, platform
layers, and source evidence. See [architecture maps](ARCHITECTURE_MAPS.md).
Validation includes `npm test`, typecheck, lint, affected browser flows, Python
checks, and real container lifecycle checks. See [setup verification](docs/SETUP_VERIFICATION.md).

Preserve build support in `worker/`, `db/`, `drizzle/`, `build/`, and `.openai/`.

## License

AI Demo Studio is distributed under the [MIT License](LICENSE). Third-party
components retain their own licenses and notices, including
[banking's MIT notice](demos/brahe-bank/backend/LICENSE), the
[draw.io viewer license](public/vendor/drawio/LICENSE), and the
[Carbon symbols license](public/vendor/drawio/carbon/LICENSE).
