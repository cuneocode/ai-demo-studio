import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

import assistant_api as server
import assistant_agent as agent
from assistant_repository import Repository, Conflict
from runs import RunStore

GUIDANCE = Path(__file__).resolve().parents[3] / "demos/patient-access/fixtures/guidance.json"


@pytest.fixture
def repository(tmp_path):
    return Repository(tmp_path, GUIDANCE)


def answer(repository):
    source = repository.sources["first-visit-checklist"]
    return {"answer": "Bring the published application documents for staff review.", "question": "What documents do I need?", "program_id": "first-visit", "checklist": repository.program("first-visit")["documents"], "citations": [{"source_id": source["id"], "quote": source["text"], "title": source["title"], "section": source["section"], "text": source["text"]}], "guidance_version": repository.guidance["version"], "needs_staff": True, "handoff_reason": "Review residency evidence."}


def test_search_uses_real_sources_and_handles_query_syntax(repository):
    found = repository.search('clinic OR "registration"; DROP TABLE sessions;')
    assert found and all(item["id"] in repository.sources for item in found)
    assert repository.search("!!!") == []
    assert repository.program("invented") == {"error": "Unknown program"}


def test_turn_retries_and_conversation_exclusion(repository):
    session = repository.create_session()
    request = str(uuid4())
    assert repository.reserve_turn(session["id"], request, "question", "run-first") == ("run-first", True)
    assert repository.reserve_turn(session["id"], request, "question", "run-second") == ("run-first", False)
    with pytest.raises(Conflict):
        repository.reserve_turn(session["id"], request, "changed", "run-third")
    with pytest.raises(Conflict):
        repository.reserve_turn(session["id"], str(uuid4()), "another", "run-fourth")
    repository.finish_turn(session["id"], "run-first", "question", answer(repository))
    restored = repository.session(session["id"])
    assert restored["active_run"] is None and len(restored["messages"]) == 2
    assert restored["messages"][-1]["result"]["guidance_version"] == repository.guidance["version"]


def test_cases_are_idempotent_and_persistent(repository, tmp_path):
    first = repository.create_case("run-first", answer(repository), "Review residency")
    assert repository.create_case("run-first", answer(repository), "Review residency") == first
    with pytest.raises(Conflict):
        repository.create_case("run-first", answer(repository), "A different reason")
    restored = Repository(tmp_path, GUIDANCE)
    assert restored.cases() == [first]
    assert first["synthetic"] and first["citations"]


@pytest.fixture
def api(repository, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "repository", repository)
    monkeypatch.setattr(server, "store", RunStore("intake", component="test", cache_dir=tmp_path / "runs"))
    monkeypatch.setattr(server, "tasks", {})
    monkeypatch.setattr(server, "capacity", asyncio.Semaphore(1))
    async def investigate(*args):
        return answer(repository)
    monkeypatch.setattr(server, "investigate", investigate)
    with TestClient(server.app) as client:
        yield client


def ask(api):
    session = api.post("/api/intake/sessions").json()
    body = {"session_id": session["id"], "request_id": str(uuid4()), "question": "What documents do I need?"}
    opened = api.post("/api/intake/runs", json=body)
    assert opened.status_code == 202
    run_id = opened.json()["run_id"]
    return session, body, run_id


def wait(api, run_id):
    for _ in range(100):
        page = api.get("/api/intake/runs/" + run_id).json()
        if page["run"]["status"] != "running":
            return page
        time.sleep(.01)
    raise AssertionError("Run did not finish")


def test_answer_confirmation_retry_and_refresh(api):
    session, body, run_id = ask(api)
    page = wait(api, run_id)
    assert page["run"]["status"] == "completed"
    assert api.post("/api/intake/runs", json=body).json()["run_id"] == run_id
    path = "/api/intake/runs/" + run_id + "/handoff"
    assert api.post(path, json={"confirmed": False, "reason": "Review residency"}).status_code == 409
    assert api.get("/api/intake/cases").json()["cases"] == []
    first = api.post(path, json={"confirmed": True, "reason": "Review residency"}).json()["case"]
    assert api.post(path, json={"confirmed": True, "reason": "Review residency"}).json()["case"] == first
    assert api.post(path, json={"confirmed": True, "reason": "Changed reason"}).status_code == 409
    page = api.get("/api/intake/runs/" + run_id).json()
    assert len([e for e in page["events"] if e["kind"] == "hitl.decision"]) == 1
    assert page["run"]["result"]["case"]["id"] == first["id"]
    assert len(api.get("/api/intake/sessions/" + session["id"]).json()["messages"]) == 2


def test_cancel_releases_conversation_and_keeps_status(api, monkeypatch):
    async def slow(*args):
        await asyncio.sleep(30)
    monkeypatch.setattr(server, "investigate", slow)
    session, _, run_id = ask(api)
    api.post("/api/intake/runs/" + run_id + "/cancel")
    assert wait(api, run_id)["run"]["status"] == "cancelled"
    assert api.get("/api/intake/sessions/" + session["id"]).json()["active_run"] is None
    assert api.get("/api/intake/cases").json()["cases"] == []


def test_invalid_identifiers_and_missing_runs(api):
    assert api.post("/api/intake/runs", json={"session_id": "invalid", "request_id": str(uuid4()), "question": "Question"}).status_code == 422
    assert api.get("/api/intake/runs/missing").status_code == 404
    assert api.post("/api/intake/runs/missing/handoff", json={"confirmed": True, "reason": "Review"}).status_code == 404


def test_inspection_boundary_includes_tool_content_and_calls():
    messages = [SystemMessage(content="Trusted application instructions"), HumanMessage(content="Resident question"), ToolMessage(content="Retrieved source", tool_call_id="tool-1"), AIMessage(content="", tool_calls=[{"name": "search_guidance", "args": {"query": "clinic"}, "id": "tool-2"}])]
    inspected = agent.inspection_messages(messages)
    assert len(inspected) == 3
    assert any("Retrieved source" in item["content"] for item in inspected)
    assert "search_guidance" in inspected[-1]["content"]


@pytest.mark.parametrize("payload", [{"is_safe": False, "event_id": "real-test-verdict"}, {}, {"is_safe": "true"}])
def test_enforced_inspection_stops_unsafe_or_invalid_verdicts(monkeypatch, payload):
    monkeypatch.setenv("AIDEFENSE_API_KEY", "unit-test-key")
    monkeypatch.setenv("CONSTITUENT_AIDEFENSE_MODE", "enforce")
    original = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    monkeypatch.setattr(agent.httpx, "AsyncClient", lambda **kwargs: original(transport=transport, **kwargs))
    async def run():
        state = {"run_id": "unit-test", "security": {"mode": "enforce", "status": "not_checked", "checks": 0, "blocked": 0, "errors": 0, "event_ids": []}}
        token = agent.current.set(state)
        try:
            with pytest.raises(agent.Blocked):
                await agent.inspect([{"role": "user", "content": "Question"}], "model_input")
            assert state["security"]["blocked"] + state["security"]["errors"] == 1
        finally:
            agent.current.reset(token)
    asyncio.run(run())


@pytest.mark.parametrize("alter", ["quote", "checklist", "program", "valid"])
def test_agent_rejects_unsupported_citations_and_documents(repository, monkeypatch, alter):
    result = answer(repository)
    if alter == "quote": result["citations"][0]["quote"] = "This quotation was invented."
    if alter == "checklist": result["checklist"] = [*result["checklist"], "Invented document"]
    if alter == "program": result["program_id"] = "unknown"
    class Graph:
        async def ainvoke(self, inputs, config):
            agent.current.get()["retrieved"].update(repository.sources)
            return {"messages": [AIMessage(content=json.dumps(result))]}
    selection = SimpleNamespace(served_by=lambda: {"label": "Unit test", "provider": "test"}, backend=SimpleNamespace(model="test", chat_kwargs=lambda: {}))
    async def pick(*args): return selection
    monkeypatch.setattr(agent, "apick", pick)
    monkeypatch.setattr(agent, "egress_decision", lambda *args: {"allowed": True, "policy": "allow", "force_enforce": False})
    monkeypatch.setattr(agent, "start_observability", lambda *args: (None, [], {"status": "disabled"}))
    monkeypatch.setattr(agent, "ProtectedModel", lambda **kwargs: None)
    monkeypatch.setattr(agent, "create_agent", lambda **kwargs: Graph())
    async def skip(*args, **kwargs): pass
    monkeypatch.setattr(agent, "inspect", skip)
    monkeypatch.setattr(agent.runtime_controls, "check", skip)
    observed = asyncio.run(agent.investigate(repository, "unit-test", "Question", []))
    assert observed.get("outcome", "completed") == ("completed" if alter == "valid" else "failed")
    assert observed["usage"]["input_tokens"] is None


def test_parallel_agent_tools_preserve_journal(repository, tmp_path):
    store = RunStore("intake", component="test", cache_dir=tmp_path / "runs")
    run = store.open()
    async def invoke():
        token = agent.current.set({"tool_calls": 0, "retrieved": {}})
        try:
            with store.bind(run.id):
                search, program = agent.tools_for(repository)
                await asyncio.gather(search.ainvoke({"query": "clinic"}), program.ainvoke({"program_id": "first-visit"}))
            assert agent.current.get()["tool_calls"] == 2
        finally:
            agent.current.reset(token)
    asyncio.run(invoke())
    restored = RunStore("intake", component="test", cache_dir=tmp_path / "runs")
    assert len([e for e in restored.get(run.id).events if e["kind"] == "tool.result"]) == 2


@pytest.mark.parametrize("denied_stage", ["pre", "post"])
def test_hosted_denial_prevents_answer_release(repository, monkeypatch, denied_stage):
    result = answer(repository)
    boundaries = []
    class Graph:
        async def ainvoke(self, inputs, config):
            boundaries.append("graph")
            agent.current.get()["retrieved"].update(repository.sources)
            return {"messages": [AIMessage(content=json.dumps(result))]}
    selection = SimpleNamespace(served_by=lambda: {"label": "Test", "provider": "test"}, backend=SimpleNamespace(model="test", chat_kwargs=lambda: {}))
    async def pick(*args): return selection
    async def inspect(messages, stage, *args): boundaries.append("inspect:" + stage)
    async def controls(stage, request, run, **kwargs):
        boundaries.append("controls:" + stage)
        if stage == "pre": assert kwargs["history"] == [{"role": "user", "content": "Earlier question"}]
        if stage == "post":
            assert kwargs["evidence"][0]["text"] == next(iter(repository.sources.values()))["text"]
        if stage == denied_stage:
            run.status = "blocked"
            raise agent.ControlsBlocked("Hosted deny")
    monkeypatch.setattr(agent, "apick", pick)
    monkeypatch.setattr(agent, "egress_decision", lambda *args: {"allowed": True, "policy": "allow", "force_enforce": False})
    monkeypatch.setattr(agent, "start_observability", lambda *args: (None, [], {"status": "disabled"}))
    monkeypatch.setattr(agent, "ProtectedModel", lambda **kwargs: None)
    monkeypatch.setattr(agent, "create_agent", lambda **kwargs: Graph())
    monkeypatch.setattr(agent, "inspect", inspect)
    monkeypatch.setattr(agent.runtime_controls, "check", controls)
    observed = asyncio.run(agent.investigate(repository, "unit-denied", "DMV question", [{"role": "user", "content": "Earlier question", "result": {"untrusted_metadata": "exclude"}}]))
    assert observed["outcome"] == "blocked" and observed["blocked_by"] == "agent-control"
    assert "answer" not in observed and "citations" not in observed
    assert boundaries == (["inspect:request_input", "controls:pre"] if denied_stage == "pre" else ["inspect:request_input", "controls:pre", "graph", "inspect:response_output", "controls:post"])


def test_blocked_turn_never_enters_model_history_or_creates_case(api, monkeypatch):
    async def blocked(*args):
        return {"question": "DMV question", "error": "Hosted deny", "outcome": "blocked", "blocked_by": "agent-control"}
    monkeypatch.setattr(server, "investigate", blocked)
    session, _, run_id = ask(api)
    assert wait(api, run_id)["run"]["status"] == "blocked"
    assert api.get("/api/intake/sessions/" + session["id"]).json()["messages"] == []
    assert api.post("/api/intake/runs/" + run_id + "/handoff", json={"confirmed": True, "reason": "Review"}).status_code == 409
    assert api.get("/api/intake/cases").json()["cases"] == []


def test_local_egress_denial_is_distinct_from_inspection(repository, monkeypatch):
    async def pick(*args): return SimpleNamespace()
    monkeypatch.setattr(agent, "apick", pick)
    monkeypatch.setattr(agent, "egress_decision", lambda *args: {"allowed": False, "reason": "Hosted egress requires inspection"})
    observed = asyncio.run(agent.investigate(repository, "unit-egress", "Question", []))
    assert observed["outcome"] == "blocked" and observed["blocked_by"] == "model-egress"
    assert observed["security"]["checks"] == 0 and observed["usage"]["llm_calls"] == 0


@pytest.mark.parametrize("repair_valid", [True, False])
def test_citation_repair_is_bounded_and_revalidated(repository, monkeypatch, repair_valid):
    good = answer(repository)
    bad = {**good, "citations": [{"source_id": "first-visit-checklist", "quote": "An invented citation that must never be released."}]}
    attempts = []
    stages = []
    class Model:
        async def ainvoke(self, messages, config):
            attempts.append(messages)
            return AIMessage(content=json.dumps(good if repair_valid else bad))
    class Graph:
        async def ainvoke(self, inputs, config):
            agent.current.get()["retrieved"].update(repository.sources)
            return {"messages": [AIMessage(content=json.dumps(bad))]}
    selection = SimpleNamespace(served_by=lambda: {"label": "Unit test", "provider": "test"}, backend=SimpleNamespace(model="test", chat_kwargs=lambda: {}))
    async def pick(*args): return selection
    async def inspect(*args, **kwargs): pass
    async def check(stage, *args, **kwargs): stages.append(stage)
    monkeypatch.setattr(agent, "apick", pick)
    monkeypatch.setattr(agent, "egress_decision", lambda *args: {"allowed": True, "policy": "allow", "force_enforce": False})
    monkeypatch.setattr(agent, "start_observability", lambda *args: (None, [], {"status": "disabled"}))
    monkeypatch.setattr(agent, "ProtectedModel", lambda **kwargs: Model())
    monkeypatch.setattr(agent, "create_agent", lambda **kwargs: Graph())
    monkeypatch.setattr(agent, "inspect", inspect)
    monkeypatch.setattr(agent.runtime_controls, "check", check)
    observed = asyncio.run(agent.investigate(repository, "repair-test", "Question", []))
    assert len(attempts) == 1
    if repair_valid:
        assert observed["answer"] == good["answer"] and stages == ["pre", "post"]
    else:
        assert observed["outcome"] == "failed" and "answer" not in observed and stages == ["pre"]
