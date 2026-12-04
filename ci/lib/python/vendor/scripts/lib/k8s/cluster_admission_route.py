"""Route an admitted request and authenticate its native child pipeline.

Author Mustafa Bayramov
mbayramo@cisco.com
"""

from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Final

import yaml

from scripts.lib.dns.dns_pipeline import (
    GITLAB_ENV_VARIABLE,
    PipelineTarget,
    _identifier,
    _identity_matches,
    _object,
)
from scripts.lib.gitlab_api import (
    GIT_COMMIT_ID,
    GitLabProjectApi,
    decode_json,
    verify_native_job,
)
from scripts.lib.k8s.cluster_state.contracts import (
    NOOP,
    OWNER,
    claim_path,
    stored_claim,
)
from scripts.lib.project_config import (
    STATE_REF_VARIABLE,
    ci_key,
    project_name,
    read_yaml,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.smoke_contract import (
    ADMISSION_PARENT_PIPELINE_ID as ADMISSION_PARENT,
)
from scripts.lib.smoke.smoke_contract import (
    CALLER_SMOKE_CREATE_PIPELINE,
    DEPLOYMENT_PIPELINE_SOURCES,
    LIFECYCLE_JOB,
    REQUEST_ENV_KEYS,
    REQUEST_ORIGIN,
    PipelineSource,
)
from scripts.lib.toolbox.toolbox_promotion import STATE_AUTH

if TYPE_CHECKING:
    from scripts.lib.k8s.cluster_dispatch import DispatchApi
    from scripts.lib.k8s.cluster_state.backend import StateRepository

ADMISSION_JOB: Final = "cluster.admission"
EXECUTION_JOB: Final = "cluster.execution"
DUPLICATE_JOB: Final = "cluster.duplicate"
ADMISSION_RECEIPT: Final = "reports/cluster-admission/receipt.json"
PRIVATE_REQUEST: Final = ".cluster-admission/request.b64"
CHILD_CONFIGURATION: Final = "child.yml"
CI_INCLUDES: Final = (
    ".gitlab/ci/toolbox.yml",
    ".gitlab/ci/static.yml",
    ".gitlab/ci/access.yml",
    ".gitlab/ci/ipam.yml",
    ".gitlab/ci/lifecycle.yml",
    ".gitlab/ci/result.yml",
)


def write_admission_child(
    root: Path,
    output: Path,
    environment: Mapping[str, str],
    *,
    admitted: bool,
) -> None:
    """Write the existing execution graph or verification of a recorded no-op.

    :param root: Verified checkout containing the ordinary CI includes.
    :param output: Admission artifact directory already owned by the receiver.
    :param environment: Native receiving-job inputs after admission completed.
    :param admitted: Whether this exact receiving pipeline owns the request.
    """
    parent = _identifier(int(required_env(environment, "CI_PIPELINE_ID")))
    child: dict[str, object] = {
        "workflow": {
            "rules": [
                {
                    "if": '$CI_PIPELINE_SOURCE == "parent_pipeline"',
                    "auto_cancel": {"on_new_commit": "none"},
                }
            ]
        },
    }
    if admitted:
        from .cluster_cleanup import (
            CLEANUP_DEADLINE_SUFFIX,
            PARENT_PIPELINE_SUFFIX,
            PARENT_SOURCE_SUFFIX,
            RESUME_PIPELINE_SUFFIX,
            SUPERVISOR_UID_SUFFIX,
        )

        configuration = read_yaml(root / ".gitlab-ci.yml")
        includes = [
            {key: value for key, value in entry.items() if key != "rules"}
            for entry in configuration["include"]
            if entry.get("local") in CI_INCLUDES
        ]
        if tuple(entry["local"] for entry in includes) != CI_INCLUDES:
            raise ValueError(
                "admission execution includes differ from the existing graph"
            )
        forwarding = (
            REQUEST_ORIGIN,
            CALLER_SMOKE_CREATE_PIPELINE,
            *(
                ci_key(project_name(root), suffix)
                for suffix in (
                    PARENT_PIPELINE_SUFFIX,
                    PARENT_SOURCE_SUFFIX,
                    SUPERVISOR_UID_SUFFIX,
                    CLEANUP_DEADLINE_SUFFIX,
                    RESUME_PIPELINE_SUFFIX,
                )
            ),
        )
        child.update(
            include=includes,
            stages=configuration["stages"],
            variables={
                REQUEST_ENV_KEYS[0]: "$CI_PROJECT_DIR/" + PRIVATE_REQUEST,
                **{key: environment[key] for key in forwarding if environment.get(key)},
            },
        )
    else:
        phase_seconds = required_positive_integer(
            environment, ci_key(project_name(root), "PHASE_JOB_TIMEOUT_SECONDS")
        )
        child[DUPLICATE_JOB] = {
            "image": {"name": "$PRISM_TOOLBOX_IMAGE", "entrypoint": [""]},
            "tags": ["$K8S_DEPLOYER_RUNNER_TAG"],
            "interruptible": False,
            "allow_failure": False,
            "timeout": f"{phase_seconds} seconds",
            "needs": [{"pipeline": str(parent), "job": ADMISSION_JOB}],
            "script": [
                (
                    "python3 scripts/ci/cluster_admission.py --verify-noop "
                    "--output reports/cluster-admission"
                )
            ],
            "artifacts": {
                "when": "always",
                "expire_in": "7 days",
                "paths": [
                    "reports/cluster-admission/result.json",
                    "reports/cluster-admission/smoke-observation.json",
                    "reports/smoke/cluster-duplicate.json",
                ],
            },
        }
    (output / CHILD_CONFIGURATION).write_text(
        yaml.safe_dump(child, sort_keys=False), encoding="utf-8"
    )


def admission_parent_id(
    api: DispatchApi,
    pipeline: Mapping[str, object],
    deadline: float,
    *,
    max_attempts: int = 1,
) -> int | None:
    """Return the admission parent pipeline a native child declares.

    :param api: Existing deployment-project API owner.
    :param pipeline: Independently selected native pipeline document.
    :param deadline: Caller deadline shared by every GET.
    :param max_attempts: GET attempts for the child variables read.
    :returns: The ADMISSION_PARENT_PIPELINE_ID value, or None for a pipeline
        that is no admission child.
    :raises ValueError: The child declares its parent ambiguously.
    """
    if pipeline.get("source") != PipelineSource.PARENT_PIPELINE:
        return None
    child_id = _identifier(pipeline.get("id"))
    variables = api.collection(
        f"/pipelines/{child_id}/variables",
        deadline=deadline,
        max_attempts=max_attempts,
    )
    markers = [item for item in variables if item.get("key") == ADMISSION_PARENT]
    if not markers:
        return None
    if (
        len(markers) != 1
        or markers[0].get("variable_type", GITLAB_ENV_VARIABLE) != GITLAB_ENV_VARIABLE
    ):
        raise ValueError("admission child has ambiguous parent identity")
    return _identifier(int(str(markers[0].get("value"))))


def native_admission_parent(
    api: DispatchApi,
    pipeline: Mapping[str, object],
    deadline: float,
    *,
    max_attempts: int = 1,
) -> tuple[Mapping[str, object], Mapping[str, object]] | None:
    """Authenticate a worker's durable parent, bridge, and receiving job.

    :param api: Existing deployment-project API owner.
    :param pipeline: Independently selected native pipeline document.
    :param deadline: Caller deadline shared by every GET.
    :param max_attempts: GET attempts for each pipeline read; the job read keeps one.
    :returns: Native parent and successful admission job, or legacy None.
    :raises ValueError: A declared admission parent or its receipt cannot be verified.
    """
    parent_id = admission_parent_id(api, pipeline, deadline, max_attempts=max_attempts)
    if parent_id is None:
        return None
    child_id = _identifier(pipeline.get("id"))
    parent = _object(
        api.request(
            "GET",
            f"/pipelines/{parent_id}",
            deadline=deadline,
            max_attempts=max_attempts,
        ).data
    )
    expected = PipelineTarget(
        api.project_id,
        str(parent.get("ref")),
        str(parent.get("sha")),
        PipelineSource.PARENT_PIPELINE,
    )
    if (
        parent.get("id") != parent_id
        or parent.get("project_id") != api.project_id
        or parent.get("source") not in DEPLOYMENT_PIPELINE_SOURCES
        or not _identity_matches(pipeline, expected)
    ):
        raise ValueError("admission child differs from its parent source")
    bridges = [
        item
        for item in api.collection(
            f"/pipelines/{parent_id}/bridges",
            deadline=deadline,
            max_attempts=max_attempts,
        )
        if item.get("name") == EXECUTION_JOB and item.get("retried") is not True
    ]
    if len(bridges) != 1:
        raise ValueError("admission parent lacks its unique execution bridge")
    downstream = _object(bridges[0].get("downstream_pipeline"))
    if downstream.get("id") != child_id or any(
        downstream.get(key) != pipeline.get(key) for key in ("sha", "ref")
    ):
        raise ValueError("admission bridge identifies another execution pipeline")
    jobs = [
        item
        for item in api.collection(
            f"/pipelines/{parent_id}/jobs?include_retried=false",
            deadline=deadline,
            max_attempts=max_attempts,
        )
        if item.get("name") == ADMISSION_JOB
    ]
    if (
        len(jobs) != 1
        or jobs[0].get("status") != "success"
        or jobs[0].get("allow_failure") is not False
    ):
        raise ValueError("admission child lacks a successful native admission")
    job = jobs[0]
    if _object(job.get("pipeline")).get("id") != parent_id:
        raise ValueError("admission receipt producer belongs to another pipeline")
    verify_native_job(
        api,
        _identifier(job.get("id")),
        ADMISSION_JOB,
        parent,
        status="success",
        deadline=deadline,
    )
    return parent, job


def verified_admission_source(
    api: DispatchApi,
    pipeline: Mapping[str, object],
    deadline: float,
) -> (
    tuple[Mapping[str, object], Mapping[str, object], tuple[Mapping[str, object], ...]]
    | None
):
    """Read the immutable ownership decision for a natively authenticated worker.

    :param api: Existing deployment-project API owner.
    :param pipeline: Actual worker pipeline document.
    :param deadline: Existing caller deadline.
    :returns: Admission receipt, native parent, and original typed variables.
    """
    selected = native_admission_parent(api, pipeline, deadline)
    if selected is None:
        return None
    parent, job = selected
    parent_id = _identifier(parent.get("id"))
    receipt = _object(
        decode_json(
            api.raw_get(
                f"/jobs/{_identifier(job.get('id'))}/artifacts/{ADMISSION_RECEIPT}",
                deadline=deadline,
            )
        )
    )
    if (
        receipt.get("pipeline_id") != parent_id
        or receipt.get("job_id") != job.get("id")
        or receipt.get("source_sha") != pipeline.get("sha")
        or receipt.get("disposition") not in (OWNER, NOOP)
    ):
        raise ValueError("admission receipt differs from its native source")
    originals = api.collection(f"/pipelines/{parent_id}/variables", deadline=deadline)
    return receipt, parent, originals


def materialize_admitted_request(
    root: Path, environment: Mapping[str, str], destination: Path
) -> None:
    """Restore only the canonical File-variable request for an admitted child job.

    :param root: Exact execution checkout owning the caller schema.
    :param environment: Child job environment with a native parent hint.
    :param destination: Explicit private File-variable destination selected by CI.
    :raises ValueError: Native admission, original request or current binding differs.
    """
    from .cluster_cleanup import _native_request

    deadline = time.monotonic() + required_positive_integer(
        environment, ci_key(project_name(root), "LIFECYCLE_API_TIMEOUT_SECONDS")
    )
    api = GitLabProjectApi(
        required_env(environment, "CI_API_V4_URL"),
        int(required_env(environment, "CI_PROJECT_ID")),
        Path(required_env(environment, STATE_AUTH)).read_text().strip(),
    )
    child = _object(
        api.request(
            "GET",
            f"/pipelines/{required_env(environment, 'CI_PIPELINE_ID')}",
            deadline=deadline,
        ).data
    )
    if child.get("sha") != required_env(environment, "CI_COMMIT_SHA") or child.get(
        "ref"
    ) != required_env(environment, "CI_COMMIT_REF_NAME"):
        raise ValueError("admission execution differs from the current checkout")
    selected = verified_admission_source(api, child, deadline)
    if selected is None or selected[0]["disposition"] != OWNER:
        raise ValueError("execution does not belong to an admitted owner")
    receipt, parent, _variables = selected
    request, values = _native_request(api, parent, project_name(root), deadline)
    if request is None or (
        request.submitted_sha256 != receipt.get("submitted_sha256")
        or request.action != receipt.get("action")
        or (
            receipt.get("owner_pipeline_id") != parent.get("id")
            and "cleanup_for_pipeline_id" not in receipt
        )
    ):
        raise ValueError("admission execution request differs from its owner")
    caller = decode_json(request.submitted_document)
    cluster = caller["cluster"]
    if cluster["name"] + "." + cluster["baseDomain"] != receipt.get("cluster"):
        raise ValueError("admission request identifies another cluster")
    for key in ("CLUSTER_ACTION", *REQUEST_ENV_KEYS[1:]):
        if values[key] != environment.get(key):
            raise ValueError("execution environment differs from original request")
    encoded = base64.b64encode(request.submitted_document)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(encoded)


def original_pipeline_variables(
    api: DispatchApi, pipeline_id: int, deadline: float
) -> tuple[Mapping[str, object], ...]:
    """Return canonical typed inputs through an authenticated admission bridge.

    :param api: Existing deployment-project API owner.
    :param pipeline_id: Real producing pipeline, including an admitted worker.
    :param deadline: Existing caller deadline.
    :returns: Original native pipeline variable records with File types intact.
    """
    variables = api.collection(f"/pipelines/{pipeline_id}/variables", deadline=deadline)
    if not any(item.get("key") == ADMISSION_PARENT for item in variables):
        return variables
    pipeline = _object(
        api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
    )
    selected = native_admission_parent(api, pipeline, deadline)
    if selected is None:
        raise ValueError("native caller lacks its admitted original request")
    return api.collection(
        f"/pipelines/{_identifier(selected[0].get('id'))}/variables", deadline=deadline
    )


def execution_pipeline(
    api: DispatchApi, pipeline: Mapping[str, object], deadline: float
) -> Mapping[str, object] | None:
    """Find the actual producer beneath an ingress pipeline without accepting no-ops.

    :param api: Existing authoritative project transport.
    :param pipeline: Native outer pipeline or already selected real worker.
    :param deadline: Existing lifecycle observation deadline.
    :returns: Real worker, legacy direct producer, or None before worker dispatch.
    """
    if pipeline.get("source") == PipelineSource.PARENT_PIPELINE:
        selected = native_admission_parent(api, pipeline, deadline)
        if selected is None:
            raise ValueError("cleanup invocation did not dispatch an owning worker")
        jobs = api.collection(
            f"/pipelines/{_identifier(pipeline.get('id'))}/jobs?include_retried=false",
            deadline=deadline,
        )
        names = {job.get("name") for job in jobs}
        if not jobs:
            return None
        if not {"cluster.request", LIFECYCLE_JOB} <= names:
            raise ValueError("cleanup invocation did not dispatch an owning worker")
        return pipeline
    pipeline_id = _identifier(pipeline.get("id"))
    jobs = api.collection(
        f"/pipelines/{pipeline_id}/jobs?include_retried=false", deadline=deadline
    )
    admissions = [job for job in jobs if job.get("name") == ADMISSION_JOB]
    if not admissions:
        return pipeline if jobs else None
    if len(admissions) != 1:
        raise ValueError("execution has multiple native admission jobs")
    if admissions[0].get("status") != "success":
        return None
    bridges = [
        item
        for item in api.collection(
            f"/pipelines/{pipeline_id}/bridges", deadline=deadline
        )
        if item.get("name") == EXECUTION_JOB and item.get("retried") is not True
    ]
    if len(bridges) != 1 or bridges[0].get("downstream_pipeline") is None:
        return None
    child_id = _identifier(_object(bridges[0]["downstream_pipeline"]).get("id"))
    child = _object(
        api.request("GET", f"/pipelines/{child_id}", deadline=deadline).data
    )
    if child.get("source") != PipelineSource.PARENT_PIPELINE:
        raise ValueError("admission bridge did not create a native child pipeline")
    return execution_pipeline(api, child, deadline)


def api_origin_pipeline(
    api: DispatchApi, pipeline: Mapping[str, object], deadline: float
) -> bool:
    """Preserve the original API-only controller contract through native child lineage."""
    if pipeline.get("source") == PipelineSource.API:
        return True
    selected = native_admission_parent(api, pipeline, deadline)
    return selected is not None and selected[0].get("source") == PipelineSource.API


def authenticated_admission_claim(
    root: Path, environment: Mapping[str, str], deadline: float
) -> tuple[Mapping[str, object], str, bytes, str] | None:
    """Bind the exact ingress marker to a natively authenticated owner worker.

    :param root: Current execution checkout.
    :param environment: Explicit worker environment.
    :param deadline: Existing state operation deadline.
    :returns: Immutable receipt and exact marker identity, or legacy None.
    """
    from scripts.lib.toolbox.toolbox_promotion import project_api

    if not environment.get(ADMISSION_PARENT):
        return None
    api = project_api(environment)
    pipeline = _object(
        api.request(
            "GET",
            f"/pipelines/{required_env(environment, 'CI_PIPELINE_ID')}",
            deadline=deadline,
        ).data
    )
    if pipeline.get("sha") != required_env(
        environment, "CI_COMMIT_SHA"
    ) or pipeline.get("ref") != required_env(environment, "CI_COMMIT_REF_NAME"):
        raise ValueError("admission claim differs from the native worker checkout")
    source = verified_admission_source(api, pipeline, deadline)
    if source is None or source[0]["disposition"] != OWNER:
        raise ValueError("state mutation lacks its admitted owner")
    receipt = source[0]
    content = json.dumps(receipt["owner_request"], sort_keys=True).encode()
    owner = stored_claim(content)
    commit = receipt.get("claim_commit")
    if (
        owner["cluster"] != receipt["cluster"]
        or owner["pipeline_id"] != receipt["owner_pipeline_id"]
        or not isinstance(commit, str)
        or GIT_COMMIT_ID.fullmatch(commit) is None
    ):
        raise ValueError("admission marker differs from its native owner")
    return receipt, claim_path(receipt["cluster"]), content, commit


def admission_repository(
    root: Path, environment: Mapping[str, str], deadline: float
) -> StateRepository:
    """Use the declared state project and credential for an admission operation."""
    from .cluster_state.lifecycle import project_state_repository

    return project_state_repository(
        root,
        required_env(environment, "CI_API_V4_URL"),
        required_positive_integer(
            environment, ci_key(project_name(root), "STATE_PROJECT_ID")
        ),
        Path(required_env(environment, STATE_AUTH)).read_text().strip(),
        required_env(environment, STATE_REF_VARIABLE),
        deadline,
    )
