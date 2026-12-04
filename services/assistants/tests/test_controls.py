import asyncio
from types import SimpleNamespace

import pytest
import agent_control
from agent_control_models import ControlDefinition

import assistant_agent as agent
import assistant_controls as rc


def test_owned_server_definitions_require_true_boolean_verdicts():
    for name, data in rc.definitions().items():
        ControlDefinition.model_validate(data)
        _, key, step, stage = rc.POLICIES[name]
        assert data["execution"] == "server" and data["enabled"]
        assert data["action"] == {"decision": "deny"}
        assert data["scope"] == {"step_types": ["llm"], "step_names": [step], "stages": [stage]}
        assert data["condition"]["evaluator"]["config"]["json_schema"]["properties"][key] == {"const": True}


@pytest.mark.parametrize("mutation", ["missing", "disabled", "scope", "condition", "action"])
def test_missing_or_changed_hosted_controls_fail_closed(monkeypatch, mutation):
    configured = [{"name": name, "control": data} for name, data in rc.definitions().items()]
    item = configured[0]["control"]
    if mutation == "missing": configured.pop(0)
    if mutation == "disabled": item["enabled"] = False
    if mutation == "scope": item["scope"]["stages"] = ["post"]
    if mutation == "condition": item["condition"]["evaluator"]["config"]["json_schema"]["properties"]["in_scope"] = {"const": False}
    if mutation == "action": item["action"]["decision"] = "allow"
    monkeypatch.setattr(agent_control, "get_server_controls", lambda: configured)
    with pytest.raises(rc.ControlsUnavailable): rc.RuntimeControls().verify_controls()


def logger():
    return SimpleNamespace(current_parent=lambda: SimpleNamespace(id="trace-1", parent=None))


@pytest.mark.parametrize("error", [False, True])
def test_incomplete_or_errored_hosted_evaluation_fails_closed(monkeypatch, error):
    controls = rc.RuntimeControls()
    monkeypatch.setattr(controls, "verify_controls", lambda: None)
    async def evaluate(*args, **kwargs):
        assert kwargs["input"] == {"in_scope": True}
        assert kwargs["trace_id"] == "trace-1"
        return SimpleNamespace(matches=[], non_matches=[], errors=["error"] if error else [], is_safe=True)
    monkeypatch.setattr(agent_control, "evaluate_controls", evaluate)
    with pytest.raises(rc.ControlsUnavailable):
        asyncio.run(controls.enforce(rc.SCOPE_STEP, "pre", {"in_scope": True}, rc.ControlRun(), logger()))


def test_hosted_deny_retains_real_execution_id_and_short_circuit(monkeypatch):
    controls = rc.RuntimeControls()
    monkeypatch.setattr(controls, "verify_controls", lambda: None)
    async def evaluate(*args, **kwargs):
        return SimpleNamespace(matches=[SimpleNamespace(control_name="intake-evidence-grounding-v1", control_id="control-1", control_execution_id="execution-1")], non_matches=[], errors=[], is_safe=False)
    monkeypatch.setattr(agent_control, "evaluate_controls", evaluate)
    run = rc.ControlRun()
    with pytest.raises(rc.ControlsBlocked):
        asyncio.run(controls.enforce(rc.ANSWER_STEP, "post", {"grounded": False, "no_execution_claim": True}, run, logger()))
    assert run.status == "blocked"
    assert run.checks == [{"name": "Evidence grounding", "status": "blocked", "control_id": "control-1", "execution_id": "execution-1"}]


@pytest.mark.parametrize("verdict", [{"in_scope": "true"}, {}, {"in_scope": True, "extra": False}])
def test_invalid_judge_schema_never_reaches_hosted_enforcement(monkeypatch, verdict):
    controls = rc.RuntimeControls()
    controls.ready = True
    class Model:
        model_name = "test-route"
        def with_structured_output(self, schema, **kwargs): return self
        async def ainvoke(self, *args, **kwargs): return verdict
    async def enforce(*args, **kwargs): pytest.fail("Invalid verdict reached enforcement")
    monkeypatch.setattr(controls, "enforce", enforce)
    run = rc.ControlRun()
    with pytest.raises(rc.ControlsUnavailable):
        asyncio.run(controls.check("pre", "question", run, model=Model(), callbacks=[], logger=logger()))
    assert run.status == "unavailable"


def test_inspection_denial_preserves_ai_defense_boundary(monkeypatch):
    controls = rc.RuntimeControls()
    controls.ready = True
    class Model:
        model_name = "protected-test-route"
        def with_structured_output(self, *args, **kwargs): return self
        async def ainvoke(self, *args, **kwargs): raise agent.Blocked("Inspection denied")
    with pytest.raises(agent.Blocked):
        asyncio.run(controls.check("pre", "question", rc.ControlRun(), model=Model(), callbacks=[], logger=logger()))
