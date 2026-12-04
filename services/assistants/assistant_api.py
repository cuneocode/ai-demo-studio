"""Studio API for synthetic assistant guidance and explicit local staff handoffs."""
import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import truststore
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

truststore.inject_into_ssl()
ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "config/studio-models.default.json").is_file())
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT / "services/common"))
sys.path.insert(0, str(ROOT / "services/llm"))

from runs import RunStore, new_run_id  # noqa: E402
from studio_models import apick, ChainUnavailable  # noqa: E402
from assistant_repository import Repository, Conflict  # noqa: E402
from assistant_agent import investigate, defense_health
from assistant_controls import runtime_controls  # noqa: E402

from assistant_settings import profile, setting
PACKAGE = Path(profile["package"])
DATA = Path(setting("DATA_DIR", PACKAGE / "backend/.cache"))
FIXTURES = Path(setting("FIXTURES_DIR", PACKAGE / "fixtures"))
repository = Repository(DATA, FIXTURES / "guidance.json", profile["case_prefix"])
store = RunStore(profile["runtime_id"], component=profile["runtime_id"] + ".agent", cache_dir=DATA / "runs")
tasks: dict[str, asyncio.Task] = {}
capacity = asyncio.Semaphore(1)


@asynccontextmanager
async def lifespan(app):
    yield
    pending = list(tasks.values())
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    import agent_control
    await agent_control.shutdown_observability()


app = FastAPI(title=profile["title"], docs_url=None, redoc_url=None, lifespan=lifespan)
PREFIX = profile["api_prefix"]


class Question(BaseModel):
    session_id: UUID
    request_id: UUID
    question: str = Field(min_length=5, max_length=1600)
    scenario: str | None = Field(default=None, max_length=80)

    @field_validator("question")
    @classmethod
    def clean_question(cls, value):
        if len(value.strip()) < 5:
            raise ValueError("Enter a question of at least five characters.")
        return value.strip()


class Handoff(BaseModel):
    confirmed: bool
    reason: str = Field(min_length=3, max_length=500)


@app.get(PREFIX + "/health")
async def health():
    try:
        selection = await apick(profile["demo_id"])
        model = {"status": "reachable", **selection.served_by()}
    except ChainUnavailable:
        model = {"status": "down", "label": "No model reachable"}
    security = defense_health()
    tracing = "configured" if all(os.getenv(key) for key in ["GALILEO_API_KEY", "GALILEO_PROJECT", "GALILEO_LOG_STREAM"]) else "not_configured"
    controls = runtime_controls.health()
    ready = controls["status"] in {"not_started", "enforcing"} and model["status"] == "reachable" and security["status"] == "configured" and security["mode"] in {"monitor", "enforce"} and tracing == "configured"
    return {
        "ready": ready, "model": model, "security": security, "galileo": tracing, "controls": controls,
        "observability": {"tracing": {"status": tracing, "transport": "Galileo SDK"}},
        "storage": "local SQLite", "synthetic": True,
        "detail": None if ready else "Check the configured model endpoint, AI Defense and Splunk Agent Observability settings and the assistant policy bindings. Emulated remains available.",
    }


@app.get(PREFIX + "/guidance")
async def guidance():
    return repository.guidance


@app.post(PREFIX + "/sessions")
async def create_session():
    return repository.create_session()


@app.get(PREFIX + "/sessions/{session_id}")
async def get_session(session_id: UUID):
    value = repository.session(str(session_id))
    if value is None:
        raise HTTPException(404, "Unknown conversation.")
    return value


async def work(run, question: Question):
    result = None
    with store.bind(run.id):
        try:
            async with capacity:
                store.emit(run.id, "run", profile["title"] + " question started", status="started")
                session = repository.session(str(question.session_id))
                result = await investigate(repository, run.id, question.question, session["messages"])
                outcome = result.get("outcome", "completed")
                store.emit(run.id, "result", "Answer ready" if outcome == "completed" else outcome.capitalize(), status="ok" if outcome == "completed" else "blocked" if outcome == "blocked" else "error", body=result.get("error"))
                store.finish(run.id, outcome, result)
        except asyncio.CancelledError:
            store.emit(run.id, "run", "Question cancelled", status="info")
            store.finish(run.id, "cancelled", {"outcome": "cancelled", "error": "The operation was cancelled."})
        finally:
            repository.finish_turn(str(question.session_id), run.id, question.question, result if result and "answer" in result else None)
            tasks.pop(run.id, None)


@app.post(PREFIX + "/runs", status_code=202)
async def ask(question: Question):
    run_id = new_run_id(profile["runtime_id"])
    try:
        run_id, created = repository.reserve_turn(str(question.session_id), str(question.request_id), question.question, run_id)
    except KeyError:
        raise HTTPException(404, "Unknown conversation.") from None
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    if created:
        run = store.open(run_id, label=profile["title"] + " question", scenario=question.scenario, meta={"session_id": str(question.session_id)})
        tasks[run.id] = asyncio.create_task(work(run, question))
        def release_cancelled(task):
            if task.cancelled() and run.status == "running":
                store.finish(run.id, "cancelled", {"outcome": "cancelled", "error": "The operation was cancelled."})
                repository.finish_turn(str(question.session_id), run.id, question.question, None)
                tasks.pop(run.id, None)
        tasks[run.id].add_done_callback(release_cancelled)
    else:
        run = store.get(run_id)
        if run is None:
            raise HTTPException(409, "The earlier operation was interrupted. Start a new question.")
    return {"run_id": run.id, "run": run.public()}


@app.get(PREFIX + "/runs")
async def history():
    return {"runs": store.runs()}


@app.get(PREFIX + "/runs/{run_id}")
async def get_run(run_id: str, after: int = 0):
    page = store.page(run_id, after)
    if page is None:
        raise HTTPException(404, "Unknown run.")
    return page


@app.post(PREFIX + "/runs/{run_id}/cancel")
async def cancel(run_id: str):
    run = store.get(run_id)
    if run is None:
        raise HTTPException(404, "Unknown run.")
    task = tasks.get(run_id)
    if task is not None:
        task.cancel()
    return {"status": "cancellation_requested" if task else run.status}


@app.post(PREFIX + "/runs/{run_id}/handoff")
async def handoff(run_id: str, request: Handoff):
    run = store.get(run_id)
    if run is None:
        raise HTTPException(404, "Unknown run.")
    if not request.confirmed or run.status != "completed" or not run.result or not run.result.get("citations"):
        raise HTTPException(409, "Confirm a completed, cited answer before creating a local staff case.")
    try:
        case = repository.create_case(run_id, run.result, request.reason)
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    if not any(event["kind"] == "hitl.decision" for event in run.events):
        store.emit(run_id, "hitl.decision", "User confirmed a local staff handoff", status="ok", data={"case_id": case["id"]})
        run.result["case"] = case
        store.finish(run_id, "completed", run.result)
    return {"case": case}


@app.get(PREFIX + "/cases")
async def cases():
    return {"cases": repository.cases()}
