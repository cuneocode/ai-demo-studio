"""Publish admission smoke from local evidence and existing state observations.

Author Mustafa Bayramov
mbayramo@cisco.com
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.lib.gitlab_api import decode_json
from scripts.lib.k8s.cluster_state.contracts import NOOP
from scripts.lib.native_job import inventory_entry
from scripts.lib.project_config import (
    ci_key,
    project_name,
    read_yaml,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.smoke_contract import EVIDENCE_SCAN_TIMEOUT
from scripts.lib.smoke.toolbox_smoke import (
    _standards_revision,
    _static_inventory,
    make_smoke_record,
    smoke_record_accepted,
    validate_smoke_record,
    write_smoke,
)
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_openshift import IMMUTABLE, _scan

from .cluster_admission_route import ADMISSION_JOB

if TYPE_CHECKING:
    from .cluster_admission import AdmissionRepository


def file_handle(path: Path) -> dict[str, object]:
    """Describe local receipt bytes without exposing their content.

    :param path: Retained receipt, never a provider or state API location.
    :returns: Presence and SHA-256 of the actual local file when present.
    """
    return {
        "present": path.is_file(),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest()
        if path.is_file()
        else None,
    }


class AdmissionStateEvidence:
    """Record returns of required state operations without issuing additional calls."""

    def __init__(self, repository: AdmissionRepository) -> None:
        """Bind the existing repository and an empty observation list.

        :param repository: Configured backend already selected by the receiver.
        """
        self.backend = repository
        self.observations: list[dict[str, object]] = []

    def read_file(self, path: str) -> tuple[bytes, str] | None:
        """Capture the immutable handle returned by an already required read.

        :param path: Existing caller-selected claim path.
        :returns: Unchanged backend read result, including verified absence.
        """
        observed = self.backend.read_file(path)
        self.observations.append(
            {"operation": "read", "path": path, **self._handle(observed)}
        )
        return observed

    def commit_file(
        self, path: str, content: bytes, expected_commit: str | None, message: str
    ) -> tuple[bytes, str]:
        """Capture the backend's existing independently verified commit return.

        :param path: Claim file selected by the admission library.
        :param content: Original claim bytes, never retained in smoke evidence.
        :param expected_commit: Original compare-and-swap predecessor.
        :param message: Original commit message.
        :returns: Unchanged independently verified content and commit.
        """
        observed = self.backend.commit_file(path, content, expected_commit, message)
        self.observations.append(
            {"operation": "commit", "path": path, **self._handle(observed)}
        )
        return observed

    def release_admission_claim(
        self, path: str, expected_commit: str, *, require_directory_absent: bool
    ) -> None:
        """Record successful backend absence verification without rereading state.

        :param path: Original owner's exact claim path.
        :param expected_commit: Original compare-and-swap generation.
        :param require_directory_absent: Existing lifecycle retirement condition.
        :returns: None only after the backend's existing verification succeeds.
        """
        self.backend.release_admission_claim(
            path, expected_commit, require_directory_absent=require_directory_absent
        )
        self.observations.append(
            {
                "operation": "release",
                "path": path,
                "expected_commit": expected_commit,
                "present": False,
                "directory_absence_verified": require_directory_absent,
            }
        )

    def _pin_access_ref(self) -> str | None:
        """Delegate the existing release verification without adding a lookup."""
        return self.backend._pin_access_ref()

    def _tree(
        self,
        directory: str,
        commit: str,
        *,
        missing_ok: bool = True,
        selected_paths: set[str] | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        """Delegate the release library's existing immutable directory lookup."""
        return self.backend._tree(
            directory, commit, missing_ok=missing_ok, selected_paths=selected_paths
        )

    @staticmethod
    def _handle(observed: tuple[bytes, str] | None) -> dict[str, object]:
        """Keep only absence or the exact returned content digest and revision."""
        return {
            "present": observed is not None,
            "commit": None if observed is None else observed[1],
            "sha256": None
            if observed is None
            else hashlib.sha256(observed[0]).hexdigest(),
        }


def _identity(root: Path, environment: Mapping[str, str]) -> RunIdentity:
    """Bind evidence to the native job's declared immutable image and metadata."""
    image = required_env(environment, "CI_JOB_IMAGE")
    if IMMUTABLE.fullmatch(image) is None or image != required_env(
        environment, "PRISM_TOOLBOX_IMAGE"
    ):
        raise ValueError(
            "admission runner image differs from its immutable declaration"
        )
    for name in ("CI_PIPELINE_ID", "CI_JOB_ID", "CI_RUNNER_ID"):
        required_positive_integer(environment, name)
    return RunIdentity(
        commit=required_env(environment, "CI_COMMIT_SHA"),
        standards_revision=_standards_revision(
            read_yaml(root / "standards-binding.yaml")
        ),
        pipeline_id=environment["CI_PIPELINE_ID"],
        runner_id=environment["CI_RUNNER_ID"],
        runner_digest=image.rsplit("@", 1)[1],
    )


def publish_admission_smoke(
    root: Path,
    environment: Mapping[str, str],
    output: Path,
    result: Path,
    expected: Mapping[str, object],
    *,
    before: Mapping[str, object],
    state: AdmissionStateEvidence | None = None,
) -> None:
    """Persist canonical evidence after the actual admission operation completes.

    No provider or state client is constructed here. State handles are returns
    captured by the receiver's existing calls; duplicate verification compares
    only its immutable local receipt before and after execution.

    :param root: Exact checkout containing the binding and smoke inventory.
    :param environment: Native job metadata, including its immutable image.
    :param output: Existing domain receipt directory scanned before publication.
    :param result: Actual receipt written by the completed entrypoint.
    :param expected: In-memory operation result compared with its retained bytes.
    :param before: Local inherited receipt handle captured before execution.
    :param state: Optional observations of state operations already performed.
    :raises ValueError: Identity, evidence read-back, or smoke acceptance fails.
    """
    name = required_env(environment, "CI_JOB_NAME")
    entry = inventory_entry(root, name)
    identity = _identity(root, environment)
    tools = _static_inventory(read_yaml(root / "inventory/ci/smoke-tests.yaml"), name)
    rejected = dict(environment)
    rejected["CI_JOB_IMAGE"] = ""
    negative = False
    try:
        _identity(root, rejected)
    except ValueError:
        negative = True
    original = output / "receipt.json"
    after = file_handle(original)
    unchanged = before == after
    duplicate = name != ADMISSION_JOB and expected.get("disposition") == NOOP
    observations = {
        "job": name,
        "pipeline_id": identity.pipeline_id,
        "job_id": required_env(environment, "CI_JOB_ID"),
        "before": dict(before),
        "after": after,
        "state_operations": [] if state is None else state.observations,
        "result": file_handle(result),
    }
    (output / "smoke-observation.json").write_text(
        json.dumps(observations, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    sanitized, warnings = _scan(
        output,
        timeout=required_positive_integer(
            environment, ci_key(project_name(root), EVIDENCE_SCAN_TIMEOUT)
        ),
    )
    record = validate_smoke_record(
        make_smoke_record(
            job=name,
            smoke_class=str(entry["smokeClass"]),
            identity=identity,
            job_id=environment["CI_JOB_ID"],
            run_id=identity.pipeline_id + "-" + environment["CI_JOB_ID"],
            candidate_digest=identity.runner_digest,
            checks={
                "startup": bool(sys.executable),
                "tools": all(shutil.which(tool) for tool in tools),
                "entrypoint": result.is_file()
                and expected.get("status", "passed") == "passed",
                "negative_path": negative,
                "readback": decode_json(result.read_bytes()) == expected,
                # These operations allocate no temporary resources. A duplicate
                # must also leave its inherited receipt byte-for-byte unchanged.
                "cleanup": not duplicate or unchanged,
            },
            warnings=warnings,
            skipped_required_tests=0,
            remaining_resources=[]
            if not duplicate or unchanged
            else ["modified inherited admission receipt"],
            evidence_sanitized=sanitized,
        )
    )
    write_smoke(root / str(entry["evidence"]), record)
    if not smoke_record_accepted(record):
        raise ValueError("admission smoke evidence was not accepted")
