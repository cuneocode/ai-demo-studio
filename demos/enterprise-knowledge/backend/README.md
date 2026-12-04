# Enterprise knowledge assistant API

See the [package guide](../README.md) for requirements, source commands and controls. The package bootstraps `services/assistants/assistant_api.py` with its own `demo_profile.py`, fixtures, data and run journals.

All routes use `/api/knowledge`: `GET /health`, `GET /guidance`, `POST /sessions`, `GET /sessions/{id}`, `POST /runs`, `GET /runs`, `GET /runs/{id}?after=0`, `POST /runs/{id}/cancel`, `POST /runs/{id}/handoff`, `GET /cases`. Turns use UUID session/request IDs. Same-request retries reuse the original run; changed inputs conflict. Case creation requires a completed cited answer, explicit confirmation and a review reason. Same-reason retries preserve the receipt. Blocked and failed turns stay outside model history.

The shared runtime performs actual AI Defense inspection, protected scope and quality judging, hosted Agent Control enforcement and awaited Galileo trace flush. Normal startup only loads existing policies. Run `setup_controls.py` explicitly to create and bind only this package's named policies. `record_capture.py` captures actual exchanges and refuses missing required outcomes. Shared backend tests use temporary databases and mocked integrations. Live captures and UI checks provide separate real-execution evidence.
