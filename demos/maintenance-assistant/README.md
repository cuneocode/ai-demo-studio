# Maintenance assistant

Open `/apps/manufacturing/demos/maintenance-assistant`. Emulated is available with this live stack stopped. Review an equipment alert against the plant runbook and prepare an evidence-backed maintenance request. Alder Works and its equipment records are fictional. Qualified maintenance staff own decisions and exceptions.

## References and workflow

[NVIDIA Factory Operations Blueprint](https://developer.nvidia.com/blog/how-nvidia-factory-operations-blueprint-coordinates-ai-agents-to-investigate-production-issues/) supplies the workflow reference. The [interface brief](ui-reference.md) maps the Studio DMV conversation, source review, response checks and confirmed staff receipt into this industry. The shared implementation uses supported LangGraph tools and SQLite FTS5 over six small synthetic sources.

| Scenario | Result |
| --- | --- |
| Review a pump pressure alert | Cited guidance and preparation checklist |
| Review a conveyor stoppage | Cited guidance and preparation checklist |
| Escalate a missing alert code | Staff review with cited evidence |
| AI Defense test | Actual prompt-injection verdict and enforced block |
| Service scope test | Protected application judge with hosted Agent Control denial |

The user inspects source passages and explicitly confirms a local case. Never operate equipment, change PLC settings, bypass an interlock, authorize a restart or claim a repair was completed. Provide only the published non-invasive observation and handoff steps. Qualified technicians own isolation, repair and restart decisions. Collect no real plant credentials or confidential production data.

## System requirements

| Mode | Requirements |
| --- | --- |
| Studio and Emulated | Studio's Node 24 and browser profile. Small bundled JSON capture. No live runtime, credentials, Docker, GPU or model weights needed for playback. |
| Live | One CPU and 1 GiB container limit; one active agent request. Reserve 2 GiB disk for its API image, environment and data. Shared configured LLM, AI Defense and existing Splunk Agent Observability project/stream with this demo's three hosted control bindings. |
| Additional models | None defined. Model images and weights are absent from the repository and startup. Shared routes can use an operator-managed endpoint. |

The disk and memory figures are planning allowances. Studio's Docker operator checks 15 GB free host disk before image operations. Start selected stacks. The four assistants use the same locked SDK versions and compatible dependency layers; each has independent lifecycle and persistence. Forks supply their own shared connections.

## Start and configure

1. Run `npm ci` and `npm run dev:studio`. Configure the shared model, AI Defense and Splunk settings.
2. In Settings, start **Maintenance assistant**. Its API uses port 8023 and `/api/maintenance`.
3. Review `backend/demo_profile.py`, then use the explicit hosted-control command `npm run studio:containers -- controls maintenance`. Normal install, Build, Start and tests never create policies or streams.
4. Select Live using the shell's mode switch. Ask an example, inspect its cited guidance and **Response evidence & checks**, then review and confirm a synthetic local staff request.
5. Use Emulated to replay the reviewed Live exchanges while the service is stopped. No inference, inspection, case write or export occurs during playback.

Stop preserves its named SQLite and run-journal volume. Start/Stop/Restart/Build are scoped to this runtime. No AWS, ServiceNow, EHR, plant-control, payment or corporate system account is required.

## Security and observability

AI Defense checks the raw request, complete untrusted model input, retrieved content, model output and final answer. Hosted inference forces enforcement. Unsafe verdicts and unavailable inspection withhold the answer.

A protected scope judge precedes the agent. After exact citation and checklist checks, a protected quality judge checks grounding and execution claims against retrieved evidence. All model callers use one shared Studio route. Hosted Agent Control enforces `maintenance-service-scope-v1`, `maintenance-evidence-grounding-v1` and `maintenance-no-execution-claims-v1`. Only typed booleans reach the control service. Missing or changed controls, incomplete evaluations and denials stop release.

Splunk Agent Observability receives model, tool and control spans through the Galileo SDK. Each response reports actual control execution IDs, trace ID and SDK upload acknowledgement. The shared Live run stats and timeline retain measured usage and decisions. Configuration and confirmed delivery are distinct.

## Source operation and tests

```sh
cd demos/maintenance-assistant/backend
uv sync --frozen
.venv/bin/python -m uvicorn server:app --host 127.0.0.1 --port 8023
# Explicit hosted registration, after reviewing the policies:
.venv/bin/python setup_controls.py
# Explicit recording against the configured running API:
.venv/bin/python record_capture.py
```

`MAINTENANCE_DATA_DIR` and `MAINTENANCE_FIXTURES_DIR` override ignored source state and reviewed fixture locations. Container paths are package-owned. `MAINTENANCE_AIDEFENSE_MODE` inherits the shared mode. Credentials remain in ignored root `.env`; model routes remain in `.studio/`.

The shared engine lives in `services/assistants/`; domain identity and policies remain in this package. Captures record original run IDs, provider usage, real verdicts, uploaded trace IDs, confirmed receipts and source hashes. Recording refuses failed service answers, missing required blocks and unacknowledged delivery.

Run `npm run assistants:test`, `npm test`, `npm run typecheck`, `npm run lint`, and `npm run test:browser -- tests/industry-assistants.spec.ts`. The browser suite distinguishes capture playback from opt-in `STUDIO_VERIFY_LIVE=1` execution. Test both themes and 390 px layouts through `tests/theme.spec.ts`.

To refresh the published walkthrough from actual Studio interaction, run the opt-in Live UI suite, then `npm run assistants:capture -- maintenance-assistant`. The exporter reads the selected UI responses under ignored `artifacts/explorer/assistant-live-selections/`, verifies all five outcomes, exact sources, three hosted checks and confirmed receipts, then writes the bundle. `record_capture.py` remains an API-level diagnostic capture command.
