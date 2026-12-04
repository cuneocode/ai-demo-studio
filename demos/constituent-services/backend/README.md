# DMV assistant API

The supported LangChain agent runs on LangGraph with two local tools:
`search_guidance` reads SQLite FTS5 and `get_program` reads authoritative program
checklists. The package's small synthetic guidance seeds the index on startup.
The application validates exact retrieved quotes and complete checklist entries.

## Source operation

```sh
npm run constituent:install
demos/constituent-services/backend/.venv/bin/python -m uvicorn server:app --app-dir demos/constituent-services/backend --host 127.0.0.1 --port 8027
```

Docker operation uses the independent package Compose stack through Studio
Settings. The API container has a one CPU / 1 GiB limit. Reserve 2 GiB disk as a
planning allowance for its lightweight image, environment and data. It loads no
model weights. See the [demo requirements](../README.md#system-requirements).

`CONSTITUENT_DATA_DIR` overrides the ignored `.cache` directory for source runs.
The container's `.cache` is a named volume. `CONSTITUENT_FIXTURES_DIR` can select
another reviewed guidance fixture. `CONSTITUENT_AIDEFENSE_MODE` selects `enforce`,
`monitor` or `off`; it inherits `AIDEFENSE_MODE` and defaults to enforce when keyed.
The shared hosted-egress policy can force enforcement. Secrets remain in Studio's
ignored root `.env` and scoped runtime environment, outside images.
Host data and fixture path overrides are excluded from the container environment;
the package supplies its own container paths.

## API

All endpoints are under `/api/constituent`.

| Endpoint | Behavior |
| --- | --- |
| `GET /health` | Model reachability, configured inspection/tracing and storage readiness |
| `GET /guidance` | Versioned synthetic sources, programs and example questions |
| `POST /sessions`, `GET /sessions/{id}` | Create or restore a local conversation |
| `POST /runs` | Start a question using UUID session and request IDs; returns HTTP 202 |
| `GET /runs`, `GET /runs/{id}?after=0` | Saved run history, result and cursor-based event journal |
| `POST /runs/{id}/cancel` | Request cancellation and release the conversation for another turn |
| `POST /runs/{id}/handoff` | Require a completed cited answer, `confirmed: true` and review reason |
| `GET /cases` | Latest synthetic local staff cases |

Request retries return the original run. Case retries with the same reason return
the original receipt. A changed reason for an existing case returns HTTP 409.
SQLite transactions prevent overlapping turns and duplicate case writes. Source
tool functions are asynchronous so parallel LangGraph tool calls serialize their
small local journal writes on the event loop.

## Integration evidence

`ProtectedModel` inspects untrusted input and model output before use. AI Defense
verdicts determine continuation, and inspection errors fail closed. Events retain
actual verdict IDs when the service supplies them. Provider calls retain measured
latency and reported token usage.

Galileo callbacks and local tool spans attach to an existing configured project
and stream. `async_flush` acknowledgement determines recorded delivery. Configuration
and delivery states remain separate. Normal startup creates no tenant resources. The explicit setup_controls.py command creates and binds only the three owned DMV controls.

`record_capture.py` explicitly exercises all five real scenarios and confirmed
local handoffs, then writes the portable capture bundle. It refuses to publish a
failed or uncited service answer, missing expected block, or unacknowledged trace. Browser playback uses that bundle through the same request
contract and operates with this API stopped.

## Hosted Agent Control

The raw request passes AI Defense before a protected scope judge. Hosted Agent Control enforces its boolean verdict before the guidance agent runs. After exact source and checklist validation, protected quality judges assess grounding and issuance claims against actual tool evidence. Hosted denial or unavailable enforcement prevents release. Only safe, cited answers enter model history or qualify for confirmed local case creation.

All judges use shared Studio routing and ProtectedModel. Model usage includes judge calls. Hosted execution IDs are retained in guardrail events and result.controls. Control spans join the model/tool trace through the supported Galileo bridge. The result separately reports SDK upload acknowledgement.

Review runtime_controls.definitions(), then run `.venv/bin/python setup_controls.py` explicitly or the registered Settings action. Routine installs, tests and startup only load bindings. The runtime verifies the complete scope, condition and deny action.
