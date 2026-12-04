# DMV assistant

Open `/apps/public-sector/demos/constituent-services`. Emulated is the default.
Redwood Department of Motor Vehicles is fictional. Drivers prepare license
renewals, vehicle title and registration, and missing-address-document reviews.
Clerks own licensing, document exceptions and issuance decisions.

## Interface and scenario references

The [interface brief](ui-reference.md) maps GOV.UK Chat's conversation, answer-linked
sources and composer to Studio, with GOV.UK check-answers and confirmation patterns
for the local clerk request. Banking supplies response-level security evidence and
the normal-question, prompt-injection and scope-control example pattern.

[California DMV renewal](https://www.dmv.ca.gov/portal/driver-licenses-identification-cards/driver-license-id-card-online-renewal/)
and [private-party purchase registration](https://www.dmv.ca.gov/portal/vehicle-registration/new-registration/registering-a-vehicle-purchased-from-a-private-party/)
supply common service scenarios. Redwood's checklists are labelled fictional fixtures.
The [AWS constituent experience design](https://aws.amazon.com/blogs/publicsector/improving-constituent-experience-generative-artificial-intelligence-chatbot/)
supplies the grounded-guidance and handoff architecture pattern. This package uses
local tools and shared Studio connections. AWS and ServiceNow accounts are unnecessary.

## System requirements

| Mode | CPU and memory | Disk and downloads | Connections |
| --- | --- | --- | --- |
| Emulated | Studio and browser; no backend or GPU | Small bundled JSON responses and event journals | None after Studio assets are installed |
| Live | One CPU, 1 GiB container limit; one active agent operation | Reserve 2 GiB for the API image, isolated Python environment and local data, plus Docker disk usage | Shared LLM endpoint, AI Defense, existing Splunk Agent Observability project and stream with DMV Agent Control bindings |
| Optional inference | No inference component defined here | No model weights or inference images downloaded | Operator-managed endpoint through shared model routes |

The 2 GiB allowance is a planning figure. Studio's Docker preflight requires 15 GB
free host disk. Container peak memory and image size need a functioning Docker
engine to measure. Source development uses Python 3.12 and uv; Studio uses Node 24
and Docker Compose 2.30+. The three Agent Control SDK packages add no model weights.

Source, locked dependencies, synthetic guidance and captured responses belong in
Git. Images, environments, caches, weights and case databases remain outside Git.
Opening Emulated performs no image pulls, inference, inspection or trace export.
It remains available with the live stack stopped, Docker absent and credentials absent.

## Run Live

1. Install with `npm ci` and start `npm run dev:studio`.
2. Configure the shared model route, AI Defense key and region, and existing Splunk
   `GALILEO_PROJECT` and `GALILEO_LOG_STREAM` with `GALILEO_API_KEY`.
3. In Settings > Services, Build and Start **DMV assistant**. Run `npm run studio:containers -- controls constituent` explicitly to bind the
   three reviewed DMV policies to the configured stream. Ordinary installation and startup never register policies.
4. Select Live. Choose **Renew a driver license**, then expand **Check this answer**
   and **Response evidence & checks**. Review the checklist and actual integration evidence.
5. Try **Test AI Defense** and **Test DMV scope control**. Expected labels describe
   the intended branch; actual hosted verdicts determine what happens.
6. For a cited answer, select **Ask staff to review**, review the summary, confirm
   the local request, and inspect the `DMV-` receipt. No real DMV transaction occurs.

Settings controls this stack independently. Stop preserves the named data volume.
The CLI equivalent is `npm run studio:containers -- start constituent`.
After starting a stopped service, **Reconnect live service** refreshes readiness.
Stable package/runtime IDs and existing saved-run keys retain compatibility.

## Security, controls and trace evidence

AI Defense inspects the raw request before judging, every model hop's untrusted
input and output, and the final answer. Authored system instructions remain trusted
application code. Enforce stops unsafe verdicts. Inspection errors fail closed;
hosted model egress forces enforcement through shared Studio policy.

Protected application judges use the same selected model endpoint as the agent.
Hosted Agent Control enforces these typed boolean verdicts:

| Policy | Boundary |
| --- | --- |
| `dmv-service-scope-v1` | Reject unrelated work before the guidance agent runs |
| `dmv-evidence-grounding-v1` | Check the proposed answer against actual retrieved tool evidence |
| `dmv-no-issuance-claims-v1` | Prevent claims of real licensing, registration or approval |

Only verdict booleans reach Agent Control. Missing, disabled or changed policies,
control errors and incomplete evaluations stop answer release. There is no local
substitute for hosted enforcement. Exact citation and checklist checks run in
application code. Local case creation separately requires explicit confirmation
and a completed cited answer. Blocked input and rejected answers stay outside
model history; their display turns and evidence survive refresh.

Splunk Agent Observability receives model, tool and hosted control spans through
the Galileo SDK. Per-response evidence includes actual control/execution IDs,
trace ID, inspection counts and SDK upload acknowledgement. Configuration and
delivery are separate states. The execution area retains shared RunStats and the
event timeline. This runtime has no separate OTLP exporter.

## Source operation and policy setup

```sh
npm run constituent:install
demos/constituent-services/backend/.venv/bin/python -m uvicorn server:app --app-dir demos/constituent-services/backend --host 127.0.0.1 --port 8027
```

After reviewing `backend/runtime_controls.py`, bind only the DMV policies explicitly:

```sh
cd demos/constituent-services/backend
.venv/bin/python setup_controls.py
```

The command uses an existing project and stream, refuses to overwrite differing
policy definitions and leaves unrelated policies unchanged. Runtime startup only
loads existing bindings. `CONSTITUENT_AGENT_CONTROL_URL` optionally overrides the
shared URL; an upstream localhost placeholder selects the hosted default.

## Emulated captures and validation

`backend/record_capture.py` calls all five scenarios against the real Live API and
records three cited answers with confirmed local receipts plus the AI Defense and
scope-control blocks. It requires acknowledged Splunk delivery for every run and
refuses to publish a missing required block or failed answer. The bundle retains
source hashes, original run IDs, provider usage, verdicts and control execution IDs.

```sh
demos/constituent-services/backend/.venv/bin/python demos/constituent-services/backend/record_capture.py
npm run constituent:test
npm run typecheck
npm run lint
npm test
npm run test:browser -- tests/constituent.spec.ts
STUDIO_VERIFY_LIVE=1 npm run test:browser -- tests/constituent.spec.ts --grep 'live provider'
npm run test:browser -- tests/theme.spec.ts --grep constituent-services
```

Backend and mocked browser tests validate failure and recovery paths. Live browser
checks call actual providers separately. Theme checks compare desktop and narrow
surfaces. See [backend details](backend/README.md) for API behavior and storage.

The industry rollout can explicitly export selected DMV dev-UI runs with `npm run assistants:capture -- constituent-services` after the opt-in `industry-assistants.spec.ts` Live suite. The exporter validates the original responses, inspections, hosted executions, trace acknowledgements and all three confirmed receipts.
