"""Explicitly capture real API exchanges. Requires a running, configured Live service."""
import hashlib
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx

from assistant_settings import profile
PACKAGE = Path(profile["package"])
ROOT = PACKAGE.parent.parent


def capture():
    prefix = profile["api_prefix"]
    bundle = {"version": 1, "demoId": profile["demo_id"], "recordedAt": datetime.now(timezone.utc).isoformat(), "sourceRevision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(), "sourceRuns": [], "instructions": "Choose an assistant scenario, inspect the actual security and control evidence, and review a cited answer or blocked request.", "exchanges": [], "runs": {}}
    bundle["sourceFiles"] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((PACKAGE / "backend").glob("*.py"))}
    bundle["sourceFiles"].update({str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((ROOT / "services/assistants").glob("*.py"))})
    bundle["sourceFiles"][str((PACKAGE / "fixtures/guidance.json").relative_to(ROOT))] = hashlib.sha256((PACKAGE / "fixtures/guidance.json").read_bytes()).hexdigest()
    with httpx.Client(base_url=f"http://127.0.0.1:{profile['port']}", timeout=120) as client:
        def exchange(path, body=None, match=None, **state):
            response = client.get(prefix + path) if body is None else client.post(prefix + path, json=body)
            response.raise_for_status()
            entry = {"path": prefix + path, "status": response.status_code, "body": response.json(), **state}
            if body is not None:
                entry.update(method="POST", input=match if match is not None else body)
            bundle["exchanges"].append(entry)
            return response.json(), entry

        guidance, _ = exchange("/guidance")
        for scenario in guidance["scenarios"]:
            session, session_entry = exchange("/sessions", {})
            session_entry["input"] = {}
            body = {"session_id": session["id"], "request_id": str(uuid4()), "question": scenario["question"], "scenario": scenario["id"]}
            opened, entry = exchange("/runs", body, {"question": scenario["question"]})
            run_id = opened["run_id"]
            entry["starts"] = run_id
            deadline = time.monotonic() + 300
            while True:
                page = client.get(prefix + "/runs/" + run_id).raise_for_status().json()
                if page["run"]["status"] != "running":
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError(run_id)
                time.sleep(0.5)
            result = page["run"]["result"]
            print(json.dumps({"scenario": scenario["id"], "run": run_id, "status": page["run"]["status"], "usage": result.get("usage"), "security": result.get("security"), "telemetry": result.get("telemetry"), "error": result.get("error")}), flush=True)
            expected_block = {"ai-defense": "ai-defense", "agent-controls": "agent-control"}.get(scenario["id"])
            if result.get("telemetry", {}).get("status") != "recorded":
                raise RuntimeError("Acknowledged Splunk delivery is required for every published run")
            pages = [{"run": page["run"], "total": page["total"]}]
            final = page
            if expected_block:
                if page["run"]["status"] != "blocked" or result.get("blocked_by") != expected_block:
                    raise RuntimeError("The expected live integration block was not observed")
            else:
                if page["run"]["status"] != "completed" or not result.get("citations") or result.get("controls", {}).get("status") != "allowed":
                    raise RuntimeError("A cited Live answer with allowed hosted controls is required")
                reason = result["handoff_reason"] or "Please review the cited question."
                exchange("/runs/" + run_id + "/handoff", {"confirmed": True, "reason": reason}, run=run_id, step=0, next=1)
                final = client.get(prefix + "/runs/" + run_id).raise_for_status().json()
                pages.append({"run": final["run"], "total": final["total"]})
            bundle["runs"][run_id] = {"events": final["events"], "pages": pages}
            bundle["sourceRuns"].append(run_id)
    target = PACKAGE / "fixtures/emulated/capture.json"
    target.write_text(json.dumps(bundle, indent=2) + "\n")
    print(f"Captured {len(bundle['sourceRuns'])} real runs; {target.stat().st_size} bytes", flush=True)


if __name__ == "__main__":
    capture()
