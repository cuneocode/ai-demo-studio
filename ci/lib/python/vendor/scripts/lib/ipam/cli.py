"""Adapt managed pool services to bounded inspection and protected CI commands.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Final

import yaml
from jsonschema import Draft202012Validator

from scripts.lib.k8s.cluster_dispatch import (
    DispatchError,
    RequestBinding,
    RequestReceiptIdentity,
    VariableType,
    decode_request,
    verify_request_receipt,
)
from scripts.lib.smoke.smoke import SmokeError, run_smoke, validate_smoke_receipt
from scripts.lib.smoke.smoke_contract import (
    ALLOCATION_JOB,
    COMMIT_REF_PROTECTED,
    DEPLOYMENT_PIPELINE_SOURCES,
    EVIDENCE_SCAN_TIMEOUT,
    IPAM_DEPLOYMENT_OPERATIONS,
    IPAM_MUTATION_OPERATIONS,
    IPAM_REQUIRED_VALIDATION_ACTIONS,
    IPAM_SMOKE_ACTIONS,
    OPERATOR_PIPELINE_SOURCES,
    REQUEST_ENV_KEYS,
    REQUEST_JOB,
    PipelineSource,
)
from scripts.lib.smoke.smoke_journal import SmokeJournal, write_document
from scripts.lib.smoke.toolbox_smoke import make_smoke_record, write_smoke
from scripts.lib.toolbox.toolbox_gates import GateBlocked, RunIdentity
from scripts.lib.toolbox.toolbox_inventory import compare_tool_sets
from scripts.lib.toolbox.toolbox_manifest import load_toolbox_spec
from scripts.lib.toolbox.toolbox_openshift import _scan, resolve_run_identity
from scripts.lib.toolbox.toolbox_openshift_provider import ProviderError
from scripts.lib.toolbox.toolbox_promotion import project_api
from scripts.lib.toolbox.toolbox_signals import defer_recoverable_signals

from ..deployment_spec import (
    InputMode,
    InputValidationError,
    load_schema,
    validate_input,
)
from ..gitlab_api import (
    GIT_COMMIT_ID,
    GitLabApiError,
    GitLabProjectApi,
)
from ..http_api import REQUEST_TIMEOUT, HttpApiError, decode_json
from ..project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    ci_key,
    project_name,
    required_env,
    required_positive_integer,
)
from ..provider_timing import provider_phase
from . import (
    AllocationError,
    IpamError,
    PipelineContext,
    accepted_allocation_receipt,
    complete_verified_request,
    ensure_pair,
    inventory,
    load_config,
    plan_pool,
    reconcile_pool,
    verify_pair,
)
from .allocation import CLUSTER_TAG_RETIREMENT_PHASE, retire_pair
from .client import ReadOnlyClient
from .configuration import client_from_environment as _client
from .inventory import NETBOX_RESERVED_STATUS
from .later_recovery import LaterRecoveryError, run_later_recovery
from .models import (
    AllocationOutcome,
    Client,
    Evidence,
    IpamUsageError,
    PairState,
    PoolConfig,
    PoolOutcome,
    PoolPreparationError,
    PoolReceipt,
    interruption,
)
from .ownership import ROLES
from .pod_recovery import (
    PodRecoveryError,
    PodRecoveryRuntime,
    failure_proof,
    run_pod_recovery,
)
from .pod_recovery_contract import (
    RECOVERY_RECORD_NAMES,
    RecoverySelection,
    validate_later_job_receipt,
    validate_pod_recovery_receipt,
)
from .runtime import PoolReadObservation, RuntimePool, selected_pool_config
from .selection import PairRequest, parse_request

DOCUMENT_LIMIT: Final = 1024 * 1024
SCHEDULED_RETIREMENT_JOB: Final = "cluster.cleanup.scheduled"
SCHEDULED_RESERVATION_JOB: Final = "cluster.reservations.scheduled"
SCHEDULED_NETBOX_SCHEMA: Final = "inventory/ci/scheduled-retirement-netbox.schema.json"
STALE_SOURCE_ISSUE: Final = (
    "protected_source_changed",
    "The protected branch head differs from the job's source commit.",
)


class StaleProtectedSource(IpamError):
    """Identify a rejected source advance without retaining provider messages."""


def mutation_sources(operation: str) -> tuple[str, ...]:
    """Return the pipeline sources allowed to run one IPAM mutation.

    allocate and retire run in deployment pipelines, so every deployment
    source may run them; pool, smoke and recovery stay operator jobs.

    :param operation: Registered IPAM mutation operation.
    :returns: GitLab pipeline sources accepted for that operation.
    """
    if operation in IPAM_DEPLOYMENT_OPERATIONS:
        return DEPLOYMENT_PIPELINE_SOURCES
    return OPERATOR_PIPELINE_SOURCES


FAILURES: Final = (
    IpamError,
    InputValidationError,
    HttpApiError,
    GitLabApiError,
    GateBlocked,
    ProviderError,
    subprocess.SubprocessError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
)


def _read_json(path: Path) -> object:
    """Read bounded strict JSON without exposing rejected file contents."""
    if path.is_symlink() or not path.is_file():
        raise IpamError("IPAM input requires an ordinary JSON file")
    with path.open("rb") as source:
        raw = source.read(DOCUMENT_LIMIT + 1)
    if len(raw) > DOCUMENT_LIMIT:
        raise IpamError("IPAM input exceeds its size limit")
    return decode_json(raw)


def read_seed_specs(
    paths: Sequence[Path], schema_path: Path
) -> tuple[Mapping[str, object], ...]:
    """Validate existing explicit caller inputs without persisting their secrets.

    :param paths: Explicit seed documents selected by the pool job.
    :param schema_path: Existing caller input contract in this checkout.
    :returns: Validated seed documents, retained only in process memory.
    """
    if not paths:
        return ()
    schema = _read_json(schema_path)
    if not isinstance(schema, Mapping):
        raise IpamError("The deployment schema must be a JSON object")
    seeds: list[Mapping[str, object]] = []
    for path in paths:
        value = _read_json(path)
        validate_input(value, schema, mode=InputMode.CALLER)
        if not isinstance(value, Mapping):
            raise IpamError("A seed must be a deployment caller object")
        seeds.append(value)
    return tuple(seeds)


def filter_inventory(
    report: Mapping[str, object], *, block: str | None, cluster: str | None
) -> dict[str, object]:
    """Select visible pairs while retaining block capacity and drift evidence."""
    selected = copy.deepcopy(dict(report))
    blocks = selected.get("blocks")
    if not isinstance(blocks, list):
        raise IpamError("Inventory report has no complete block array")
    selected["blocks"] = [
        item for item in blocks if block is None or item["name"] == block
    ]
    if block is not None and not selected["blocks"]:
        raise IpamError("The selected inventory block is not configured")
    if cluster is not None:
        for item in selected["blocks"]:
            item["pairs"] = [
                pair for pair in item["pairs"] if pair["clusterFqdn"] == cluster
            ]
    return selected


def render_table(report: Mapping[str, object]) -> str:
    """Display reserved capacity, visible names, object IDs, and ownership issues."""
    lines = [
        "BLOCK  RESERVED  ASSIGNED_PAIRS  AVAILABLE_PAIRS  INCONSISTENT_PAIRS  READY"
    ]
    for block in report["blocks"]:
        lines.append(
            f"{block['name']}  {block['totalReservedAddresses']}  "
            f"{block['assignedPairs']}  {block['unassignedPairs']}  "
            f"{block['inconsistentPairs']}  {str(block['ready']).lower()}"
        )
        prefix = block["prefix"]
        vlan = block["vlan"]
        vlan_text = (
            "unset" if vlan is None else f"{vlan['id']}/{vlan['vid']}/{vlan['name']}"
        )
        lines.append(
            f"  range={block['rangeId']} prefix={prefix['id']}/{prefix['prefix']} "
            f"vlan={vlan_text} boundaries={block['startAddress']}..{block['endAddress']}"
        )
        lines.append("  SLOT  NAME  CLUSTER  ROLE  ADDRESS  OBJECT_ID  STATE")
        for pair in block["pairs"]:
            for role in ("api", "ingress"):
                endpoint = pair[role]
                lines.append(
                    f"  {pair['slot']}  {endpoint['description']}  "
                    f"{pair['clusterFqdn'] or 'unassigned'}  {role}  "
                    f"{endpoint['address']}  {endpoint['objectId']}  {pair['state']}"
                )
    for issue in report.get("issues", []):
        lines.append(f"ISSUE {issue['code']}: {issue['message']}")
    return "\n".join(lines)


def _native(api: GitLabProjectApi, endpoint: str) -> Mapping[str, object]:
    """Require one native JSON object without exposing its other fields."""
    value = api.request("GET", endpoint).data
    if not isinstance(value, Mapping):
        raise IpamError("Native CI identity read-back is incomplete")
    return value


def _job_name(
    operation: str,
    *,
    scheduled_retirement: bool = False,
    scheduled_reservation: bool = False,
) -> str:
    """Resolve the producer name once for native checks and smoke evidence."""
    if scheduled_retirement or scheduled_reservation:
        if operation != "retire" or (scheduled_retirement and scheduled_reservation):
            raise IpamError("Scheduled IPAM authority permits retirement only")
        return (
            SCHEDULED_RESERVATION_JOB
            if scheduled_reservation
            else SCHEDULED_RETIREMENT_JOB
        )
    return {"allocate": ALLOCATION_JOB, "retire": "vip.retire"}.get(
        operation, "ipam." + operation
    )


def _receipt_name(operation: str) -> str:
    """Keep allocation evidence separate from temporary smoke qualification."""
    return {
        "allocate": "allocation",
        "retire": "retirement",
        "recover-smoke": "smoke",
    }.get(operation, operation)


def _compiled_mutation_configuration(
    api: GitLabProjectApi,
    source_commit: str,
    project_path: str,
    resource_group: str,
    operation: str,
    *,
    scheduled_retirement: bool = False,
    scheduled_reservation: bool = False,
) -> dict[str, object]:
    """Verify provider-compiled serialization at the exact protected source.

    GitLab 18.5 exposes no direct held-job read-back. This proof combines its
    native configuration compiler with the scheduler's resource-group guarantee;
    it does not claim that an independent lock-holder observation was made.

    :param api: Existing authenticated project boundary.
    :param source_commit: Exact protected source verified against the running job.
    :param project_path: Project identity that native project read-back must match.
    :param resource_group: Literal common allocation group required by the pool.
    :param operation: Closed mutation operation whose compiled job is selected.
    :param scheduled_retirement: Whether to verify the protected schedule's retirement job.
    :param scheduled_reservation: Whether to verify the protected schedule's
        absent-cluster reservation job instead.
    :returns: Allowlisted compiler fingerprint and local include provenance.
    :raises IpamError: Native configuration, provenance, or serialization differs.
    """
    if operation not in IPAM_MUTATION_OPERATIONS:
        raise IpamError("IPAM mutation operation is not registered")
    job_name = _job_name(
        operation,
        scheduled_retirement=scheduled_retirement,
        scheduled_reservation=scheduled_reservation,
    )
    project = _native(api, "")
    if (
        project.get("id") != api.project_id
        or project.get("path_with_namespace") != project_path
        or "ci_config_path" not in project
        or project["ci_config_path"] not in (None, "", ".gitlab-ci.yml")
    ):
        raise IpamError("IPAM mutation requires the verified default CI source")
    query = urllib.parse.urlencode(
        {
            "content_ref": source_commit,
            "include_jobs": "true",
            "include_merged_yaml": "true",
            "dry_run": "false",
        }
    )
    compiled = _native(api, "/ci/lint?" + query)
    merged = compiled.get("merged_yaml")
    includes = compiled.get("includes")
    if (
        compiled.get("valid") is not True
        or compiled.get("errors") != []
        or compiled.get("warnings") != []
        or not isinstance(merged, str)
        or not merged
        or len(merged.encode("utf-8")) > DOCUMENT_LIMIT
        or not isinstance(includes, list)
    ):
        raise IpamError("Native exact-source CI compilation did not pass")
    provenance: list[dict[str, object]] = []
    for include in includes:
        if (
            not isinstance(include, Mapping)
            or include.get("type") != "local"
            or not isinstance(include.get("location"), str)
            or not include["location"]
            or include.get("context_project") != project_path
            or include.get("context_sha") != source_commit
        ):
            raise IpamError("Compiled CI includes differ from the verified source")
        provenance.append(
            {
                key: include[key]
                for key in ("type", "location", "context_project", "context_sha")
            }
        )
    try:
        document = yaml.safe_load(merged)
    except yaml.YAMLError:
        raise IpamError("Native merged CI configuration is invalid") from None
    job = document.get(job_name) if isinstance(document, Mapping) else None
    if (
        not isinstance(job, Mapping)
        or job.get("resource_group") != resource_group
        or job.get("interruptible") is not False
        or job.get("allow_failure") is not False
    ):
        raise IpamError("Compiled IPAM job does not enforce serialized execution")
    return {
        "method": "provider-compiled-configuration-and-scheduler-guarantee",
        "directHolderObservation": False,
        "job": job_name,
        "sourceCommit": source_commit,
        "projectPath": project_path,
        "configurationPath": ".gitlab-ci.yml",
        "mergedConfigurationSha256": hashlib.sha256(merged.encode("utf-8")).hexdigest(),
        "includes": provenance,
    }


def _compiled_pool_configuration(
    api: GitLabProjectApi,
    source_commit: str,
    project_path: str,
    resource_group: str,
    operation: str,
) -> dict[str, object]:
    """Preserve the existing standalone pool boundary before any API access."""
    if operation not in IPAM_REQUIRED_VALIDATION_ACTIONS:
        raise IpamError("IPAM mutation operation is not registered")
    return _compiled_mutation_configuration(
        api, source_commit, project_path, resource_group, operation
    )


def _consumer_source_is_ancestor(
    api: GitLabProjectApi,
    environment: Mapping[str, str],
    identity: RunIdentity,
    operation: str,
    branch_sha: str,
) -> bool:
    """Bind an advanced protected head to the original native consumer request.

    :param api: Independently verified project API.
    :param environment: Original job transport and native execution inputs.
    :param identity: Authenticated running job and pipeline commit.
    :param operation: Consumer allocation or retirement operation.
    :param branch_sha: Current head of the independently verified protected ref.
    :returns: Whether native request values and source ancestry both agree.
    """
    from scripts.lib.k8s.cluster_journey import pipeline_variables
    from scripts.lib.k8s.cluster_state.contracts import StateError

    try:
        binding = RequestBinding("CLUSTER_ACTION", *REQUEST_ENV_KEYS)
        document = decode_request(environment, binding=binding)
        if document.source_sha != identity.commit or document.action != (
            "create" if operation == "allocate" else "delete"
        ):
            return False
        variables = pipeline_variables(
            api, int(identity.pipeline_id), time.monotonic() + REQUEST_TIMEOUT
        )
        expected = {
            binding.action_key: (document.action, VariableType.ENVIRONMENT),
            binding.file_key: (
                base64.b64encode(document.submitted_document).decode("ascii"),
                VariableType.FILE,
            ),
            binding.digest_key: (document.submitted_sha256, VariableType.ENVIRONMENT),
            binding.source_key: (identity.commit, VariableType.ENVIRONMENT),
        }
        if any(variables.get(key) != value for key, value in expected.items()):
            return False
        query = urllib.parse.urlencode(
            {"refs[]": (identity.commit, branch_sha)}, doseq=True
        )
        return (
            _native(api, "/repository/merge_base?" + query).get("id") == identity.commit
        )
    except (
        DispatchError,
        GitLabApiError,
        HttpApiError,
        IpamError,
        StateError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
    ):
        return False


def verify_ci_context(
    root: Path,
    environment: Mapping[str, str],
    manager: str,
    operation: str,
    *,
    apply: bool,
    scheduled_retirement: bool = False,
    scheduled_reservation: bool = False,
) -> tuple[RunIdentity, PipelineContext | None, dict[str, object]]:
    """Prove native job identity and exact-source scheduler serialization.

    :param root: Exact candidate checkout.
    :param environment: Existing GitLab and Kubernetes execution inputs.
    :param manager: Configured pool manager and allocation resource-group prefix.
    :param operation: Selected registered IPAM job operation.
    :param apply: Whether this invocation will mutate pool objects.
    :param scheduled_retirement: Use native schedule authority for retirement only.
    :param scheduled_reservation: Use native schedule authority for the
        absent-cluster reservation job, which also permits retirement only.
    :returns: Verified smoke identity, optional mutation context, allowlisted observations.
    """
    scheduled = scheduled_retirement or scheduled_reservation
    if scheduled and not apply:
        raise IpamError("Scheduled retirement requires explicit apply authority")
    job_name = _job_name(
        operation,
        scheduled_retirement=scheduled_retirement,
        scheduled_reservation=scheduled_reservation,
    )
    project = project_name(root)
    identity, pod_uid = resolve_run_identity(
        root,
        environment,
        project,
        Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG))),
        required_env(environment, ci_key(project, CI_NAMESPACE)),
        required_env(environment, "TOOLBOX_CANDIDATE_IMAGE"),
    )
    job_id = required_env(environment, "CI_JOB_ID")
    ref = required_env(environment, "CI_COMMIT_REF_NAME")
    if re.fullmatch(r"[1-9][0-9]*", job_id) is None:
        raise IpamError("Native CI job identifier is invalid")
    api = project_api(environment)
    job = _native(api, "/jobs/" + job_id)
    pipeline = job.get("pipeline")
    commit = job.get("commit")
    runner = job.get("runner")
    if (
        str(job.get("id")) != job_id
        or job.get("name") != job_name
        or job.get("status") != "running"
        or job.get("ref") != ref
        or job.get("tag") is not False
        or job.get("allow_failure") is not False
        or not isinstance(pipeline, Mapping)
        or str(pipeline.get("id")) != identity.pipeline_id
        or pipeline.get("project_id") != api.project_id
        or pipeline.get("sha") != identity.commit
        or not isinstance(commit, Mapping)
        or commit.get("id") != identity.commit
        or not isinstance(runner, Mapping)
        or str(runner.get("id")) != identity.runner_id
        or job.get("tag_list")
        != [required_env(environment, ci_key(project, "RUNNER_TAG"))]
    ):
        raise IpamError("Native running job differs from the IPAM execution identity")
    branch = _native(api, "/repository/branches/" + urllib.parse.quote(ref, safe=""))
    branch_commit = branch.get("commit")
    branch_sha = branch_commit.get("id") if isinstance(branch_commit, Mapping) else None
    protected = (
        environment.get(COMMIT_REF_PROTECTED) == "true"
        and branch.get("name") == ref
        and branch.get("protected") is True
    )
    if (
        not protected
        or not isinstance(branch_sha, str)
        or not GIT_COMMIT_ID.fullmatch(branch_sha)
    ):
        raise IpamError("IPAM CI requires an independently verified protected source")
    if branch_sha != identity.commit and not (
        apply
        and not scheduled
        and operation in IPAM_DEPLOYMENT_OPERATIONS
        and _consumer_source_is_ancestor(
            api, environment, identity, operation, branch_sha
        )
    ):
        raise StaleProtectedSource(STALE_SOURCE_ISSUE[1])
    context = None
    serialization_proof = None
    resource_group = manager + "-ipam"
    if apply:
        if operation not in IPAM_MUTATION_OPERATIONS:
            raise IpamError("IPAM mutation operation is not registered")
        pipeline_state = _native(api, "/pipelines/" + identity.pipeline_id)
        sources = (
            (PipelineSource.SCHEDULE,) if scheduled else mutation_sources(operation)
        )
        if (
            not scheduled
            and operation in IPAM_DEPLOYMENT_OPERATIONS
            and pipeline_state.get("source") == PipelineSource.PARENT_PIPELINE
        ):
            from scripts.lib.k8s.cluster_admission_route import (
                admission_repository,
                authenticated_admission_claim,
            )
            from scripts.lib.k8s.cluster_state.contracts import StateError

            deadline = time.monotonic() + REQUEST_TIMEOUT
            try:
                claim = authenticated_admission_claim(root, environment, deadline)
                if claim is None:
                    raise IpamError("IPAM execution lacks its admitted owner")
                receipt, path, content, claim_commit = claim
                admission_repository(root, environment, deadline).bind_admission_claim(
                    receipt["cluster"], path, content, claim_commit
                )
            except StateError:
                raise IpamError(
                    "IPAM execution no longer owns its admitted request"
                ) from None
            sources = (PipelineSource.PARENT_PIPELINE,)
        if (
            pipeline_state.get("source") not in sources
            or str(pipeline_state.get("id")) != identity.pipeline_id
            or pipeline_state.get("project_id") != api.project_id
            or pipeline_state.get("sha") != identity.commit
            or pipeline_state.get("ref") != ref
        ):
            raise IpamError("Native pipeline differs from verified IPAM mutation")
        serialization_proof = _compiled_mutation_configuration(
            api,
            identity.commit,
            required_env(environment, "CI_PROJECT_PATH"),
            resource_group,
            operation,
            scheduled_retirement=scheduled_retirement,
            scheduled_reservation=scheduled_reservation,
        )
        context = PipelineContext(
            identity.commit, identity.pipeline_id, job_id, True, resource_group
        )
        context.validate(manager)
    return (
        identity,
        context,
        {
            "sourceCommit": identity.commit,
            "pipelineId": identity.pipeline_id,
            "jobId": job_id,
            "runnerId": identity.runner_id,
            "runnerPodUid": pod_uid,
            "toolboxDigest": identity.runner_digest,
            "protected": protected,
            "resourceGroup": resource_group if apply else None,
            "serializationProof": serialization_proof,
        },
    )


def _allocation_request(
    args: argparse.Namespace,
    root: Path,
    environment: Mapping[str, str],
    context: PipelineContext,
    expected_action: str = "create",
) -> Mapping[str, object]:
    """Verify original caller bytes and their successful native receiving job.

    :param args: Explicit predecessor artifact and its existing schema.
    :param root: Exact candidate checkout supplying caller validation.
    :param environment: Native execution and existing caller transport bindings.
    :param context: Independently verified current protected allocation job.
    :returns: Validated caller held only in memory, with no defaults substituted.
    :raises IpamError: Delivery evidence or the original native job differs.
    """
    document = decode_request(
        environment, binding=RequestBinding("CLUSTER_ACTION", *REQUEST_ENV_KEYS)
    )
    if (
        document.action != expected_action
        or document.source_sha != context.source_commit
    ):
        raise IpamError("IPAM requires the original matching caller request")
    submitted = decode_json(document.submitted_document)
    schema = _read_json(root / "spec.schema")
    validate_input(submitted, schema, mode=InputMode.CALLER)
    if not isinstance(submitted, Mapping):
        raise IpamError("Allocation requires an original caller object")
    receipt = _read_json(args.request_receipt)
    job_id = receipt.get("job_id") if isinstance(receipt, Mapping) else None
    if type(job_id) is not int or job_id <= 0:
        raise IpamError("Request receipt requires a native receiving job")
    api = project_api(environment)
    job = _native(api, "/jobs/" + str(job_id))
    pipeline = job.get("pipeline")
    commit = job.get("commit")
    ref = required_env(environment, "CI_COMMIT_REF_NAME")
    if (
        job.get("id") != job_id
        or job.get("name") != REQUEST_JOB
        or job.get("status") != "success"
        or job.get("allow_failure") is not False
        or job.get("ref") != ref
        or not isinstance(pipeline, Mapping)
        or str(pipeline.get("id")) != context.pipeline_id
        or pipeline.get("project_id") != api.project_id
        or pipeline.get("sha") != context.source_commit
        or pipeline.get("ref") != ref
        or not isinstance(commit, Mapping)
        or commit.get("id") != context.source_commit
    ):
        raise IpamError("Original receiving job differs from this create request")
    verify_request_receipt(
        receipt,
        schema_path=args.request_schema,
        expected=RequestReceiptIdentity(
            api.project_id,
            int(context.pipeline_id),
            job_id,
            document.action,
            document.source_sha,
            document.submitted_sha256,
            len(document.submitted_document),
        ),
    )
    return submitted


def _retirement_deletion(
    args: argparse.Namespace,
    environment: Mapping[str, str],
    context: PipelineContext,
    submitted: Mapping[str, object],
) -> Mapping[str, object]:
    """Bind complete deletion evidence to the actual successful destroy job."""
    receipt = _read_json(args.deletion_receipt)
    transported = decode_request(
        environment, binding=RequestBinding("CLUSTER_ACTION", *REQUEST_ENV_KEYS)
    )
    cluster = submitted["cluster"]
    fqdn = cluster["name"] + "." + cluster["baseDomain"]
    api = project_api(environment)
    if (
        not isinstance(receipt, Mapping)
        or receipt.get("status") != "passed"
        or receipt.get("action") != "delete"
        or receipt.get("cluster") != fqdn
        or receipt.get("project_id") != api.project_id
        or str(receipt.get("pipeline_id")) != context.pipeline_id
        or receipt.get("source_sha") != context.source_commit
        or receipt.get("submitted_sha256") != transported.submitted_sha256
        or type(receipt.get("job_id")) is not int
        or not isinstance(receipt.get("deletionObservation"), Mapping)
    ):
        raise IpamError("Deletion evidence differs from the original caller")
    native = _native(api, "/jobs/" + str(receipt["job_id"]))
    pipeline = native.get("pipeline")
    commit = native.get("commit")
    if (
        native.get("id") != receipt["job_id"]
        or native.get("name") != "cluster.destroy"
        or native.get("status") != "success"
        or native.get("allow_failure") is not False
        or not isinstance(pipeline, Mapping)
        or str(pipeline.get("id")) != context.pipeline_id
        or pipeline.get("project_id") != api.project_id
        or pipeline.get("sha") != context.source_commit
        or not isinstance(commit, Mapping)
        or commit.get("id") != context.source_commit
    ):
        raise IpamError("Native successful destroy authority differs")
    return receipt["deletionObservation"]


def _scheduled_pair_observation(
    report: Mapping[str, object],
    expected: Mapping[str, int],
    request: PairRequest,
    *,
    state: PairState,
    owner: str,
) -> dict[str, object] | None:
    """Check both exact reserved objects in an independently verified pool view."""
    matching_pairs = [
        (block, pair)
        for block in report["blocks"]
        for pair in block["pairs"]
        if all(pair[role]["objectId"] == expected[role] for role in ROLES)
    ]
    if len(matching_pairs) != 1:
        return None
    block, pair = matching_pairs[0]
    if not (
        block["ready"] is True
        and block["prefix"]["prefix"] == str(request.network)
        and pair["state"] == state.value
        and pair["clusterFqdn"] == owner
        and pair["api"]["address"] == str(request.api) + "/32"
        and pair["ingress"]["address"] == str(request.ingress) + "/32"
    ):
        return None
    return {
        "block": block["name"],
        "rangeId": block["rangeId"],
        "network": block["prefix"]["prefix"],
        "slot": pair["slot"],
        "state": pair["state"],
        "clusterFqdn": pair["clusterFqdn"],
        "reservation": NETBOX_RESERVED_STATUS,
        **{
            role: {key: pair[role][key] for key in ("objectId", "address")}
            for role in ROLES
        },
    }


def retire_scheduled_pair(
    request: Mapping[str, object],
    config: PoolConfig,
    client: Client,
    context: PipelineContext,
    provider_absence: Mapping[str, object],
    expected_pair: Mapping[str, int],
    *,
    deadline: float,
    progress: Callable[[Evidence], None] | None = None,
    before_send: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Return or confirm the exact original pair using the normal retirement writer.

    A returned pair's cluster tag is deleted too once no native object carries it.

    :param context: Native scheduled retirement authority holding the shared lock.
    :param provider_absence: Independently verified post-start deletion evidence.
    :param expected_pair: Exact role-to-object mapping from the original allocation.
    :param deadline: Absolute monotonic deadline for each native PATCH or DELETE send.
    :param before_send: Fresh DHCP exclusion proof for each send or no-op.
    :param progress: Optional durable retirement checkpoint for this attempt.
    :returns: Existing retirement receipt with verified original object read-back.
    :raises IpamError: Original object identity, ownership or reservation differs.
    """
    if (
        set(expected_pair) != set(ROLES)
        or any(type(item) is not int or item <= 0 for item in expected_pair.values())
        or len(set(expected_pair.values())) != len(ROLES)
    ):
        raise IpamError("Scheduled retirement original pair is invalid")
    if provider_absence.get("proofType") == "installer-never-started":
        raise IpamError("Scheduled retirement requires post-start provider evidence")
    selected = parse_request(request, explicit=True)

    def checkpoint(evidence: Evidence) -> None:
        """Bind the original pair before any native write."""
        document = evidence.to_dict()
        before = document["before"]
        original = _scheduled_pair_observation(
            before,
            expected_pair,
            selected,
            state=PairState.ASSIGNED,
            owner=selected.cluster,
        )
        if original is None and document["phase"] == CLUSTER_TAG_RETIREMENT_PHASE:
            original = _scheduled_pair_observation(
                before, expected_pair, selected, state=PairState.UNASSIGNED, owner=""
            )
        if original is None:
            raise IpamError("Scheduled retirement original pair or owner differs")
        if progress is not None:
            progress(evidence)

    result = retire_pair(
        request,
        config,
        client,
        context,
        provider_absence,
        progress=checkpoint,
        deadline=deadline,
        before_send=before_send,
    )
    if before_send is not None and result["outcome"] == AllocationOutcome.NO_OP:
        before_send()
    if not _scheduled_pair_observation(
        result["after"], expected_pair, selected, state=PairState.UNASSIGNED, owner=""
    ):
        raise IpamError("Scheduled retirement original pair remains unverified")
    return result


def scheduled_netbox_observations(
    root: Path,
    result: Mapping[str, object],
    expected_pair: Mapping[str, int],
    request: PairRequest,
) -> dict[str, object]:
    """Project only validated original pair observations into the live artifact."""
    before = result.get("before")
    after = result.get("after")
    outcome = result.get("outcome")
    retired = outcome == AllocationOutcome.RETIRED
    writes = result.get("writes")
    if (
        result.get("status") != "passed"
        or outcome not in (AllocationOutcome.NO_OP, AllocationOutcome.RETIRED)
        or type(writes) is not int
        or (writes <= 0 if retired else writes != 0)
        or not isinstance(before, Mapping)
        or not isinstance(after, Mapping)
    ):
        raise IpamError("Scheduled retirement lacks NetBox before and after proof")
    original = _scheduled_pair_observation(
        before,
        expected_pair,
        request,
        state=PairState.ASSIGNED if retired else PairState.UNASSIGNED,
        owner=request.cluster if retired else "",
    )
    tag = result.get("clusterTag")
    if (
        original is None
        and retired
        and isinstance(tag, Mapping)
        and tag.get("deleted") is True
    ):
        original = _scheduled_pair_observation(
            before, expected_pair, request, state=PairState.UNASSIGNED, owner=""
        )
    current = _scheduled_pair_observation(
        after, expected_pair, request, state=PairState.UNASSIGNED, owner=""
    )
    if (
        original is None
        or current is None
        or any(
            original[key] != current[key]
            for key in ("block", "rangeId", "network", "slot")
        )
    ):
        raise IpamError("Scheduled retirement NetBox before and after proof differs")
    proof = {"version": 1, "before": original, "after": current}
    schema = load_schema(root / SCHEDULED_NETBOX_SCHEMA)
    if not Draft202012Validator(schema).is_valid(proof):
        raise IpamError("Scheduled retirement NetBox observation schema differs")
    return proof


def _negative_path(
    client: ReadOnlyClient, manager: str, probe: PipelineContext
) -> bool:
    """Prove the actual inspection boundary and mutation guard reject writes."""
    try:
        client.request("POST", "/api/ipam/ip-addresses/", {})
    except IpamError:
        try:
            probe.validate(manager)
        except IpamError:
            return True
    return False


def _write_json(path: Path, document: Mapping[str, object]) -> None:
    """Persist only caller-owned allowlisted evidence, never source documents."""
    write_document(path, document)


def _recovery_result(
    operation: str, previous: Mapping[str, object], failure: BaseException
) -> dict[str, object]:
    """Keep the core baseline and latest observation when execution fails.

    :param operation: Selected operation whose evidence is being finalized.
    :param previous: Last checkpoint or completed operation receipt.
    :param failure: Failure whose provider message must not reach evidence.
    :returns: Sanitized recovery evidence retaining all observed pool state.
    """
    result = (
        failure.receipt.to_dict()
        if isinstance(failure, (AllocationError, PoolPreparationError, SmokeError))
        else copy.deepcopy(dict(previous))
    )
    result.setdefault("version", 1)
    result.setdefault("operation", operation)
    result["outcome"] = PoolOutcome.RECOVERY_REQUIRED.value
    code = "operation_failed"
    message = "IPAM validation or provider read-back did not complete."
    if isinstance(failure, StaleProtectedSource):
        code, message = STALE_SOURCE_ISSUE
    result["issues"] = [
        *result.get("issues", []),
        {
            "code": code,
            "message": message,
        },
    ]
    return result


def run_ci(
    args: argparse.Namespace, root: Path, environment: Mapping[str, str]
) -> dict[str, object]:
    """Execute one operation and bind live observations to the existing smoke owner."""
    scan_timeout = None
    identity = None
    context = None
    observations: dict[str, object] = {}
    checks = dict.fromkeys(
        ("startup", "tools", "entrypoint", "negative_path", "readback", "cleanup"),
        False,
    )
    result: dict[str, object] = {}
    pod_proof: dict[str, object] = {}
    error: BaseException | None = None
    selection = RecoverySelection()
    recovery_api = None
    provider_scope = ExitStack()

    def checkpoint(receipt: Evidence) -> None:
        """Persist core progress before its next possible provider mutation.

        :param receipt: Allowlisted baseline, last observation, phase and write count.
        """
        nonlocal result
        result = receipt.to_dict()
        result["execution"] = copy.deepcopy(observations)
        receipt_name = _receipt_name(args.operation)
        _write_json(args.output / (receipt_name + ".json"), result)

    try:
        config = load_config(args.inventory) if args.inventory is not None else None
        manager = config.manager if config is not None else project_name(root)
        seeds = read_seed_specs(args.seed_spec, root / "spec.schema")
        if environment.get("CI") == "true" or args.apply:
            scan_timeout = required_positive_integer(
                environment,
                ci_key(project_name(root), EVIDENCE_SCAN_TIMEOUT),
            )
            identity, context, observations = verify_ci_context(
                root, environment, manager, args.operation, apply=args.apply
            )
            checks["startup"] = bool(observations["runnerPodUid"])
            expected = load_toolbox_spec(root).tools
            observed = tuple(name for name in expected if shutil.which(name))
            checks["tools"] = compare_tool_sets(expected, observed)
            if not checks["tools"]:
                raise IpamError(
                    "The running toolbox does not contain its declared commands"
                )
        submitted = None
        deletion = None
        repeat_retire = False
        if args.operation in IPAM_DEPLOYMENT_OPERATIONS:
            if context is None or not args.apply:
                raise IpamError("Allocation requires native protected CI verification")
            submitted = _allocation_request(
                args,
                root,
                environment,
                context,
                "delete" if args.operation == "retire" else "create",
            )
            if args.operation == "retire":
                from scripts.lib.k8s.cluster_delete_replay import REPLAY_REVISION

                deletion = _retirement_deletion(args, environment, context, submitted)
                repeat_retire = REPLAY_REVISION in deletion
        if args.operation == "recover-smoke":
            if context is None or identity is None or not args.apply:
                raise IpamError("Recovery requires native protected CI verification")
            selection = RecoverySelection.from_values(
                getattr(args, "origin_job_id", None),
                getattr(args, "parent_loss", None),
            )
            selection.require_environment(environment)
            recovery_api = project_api(environment)
            if selection != RecoverySelection.from_pipeline(
                recovery_api, context.pipeline_id
            ):
                raise IpamError("Recovery selectors differ from native pipeline inputs")
        if args.operation == "allocate" or repeat_retire:
            provider_scope.enter_context(provider_phase(_job_name(args.operation)))
        client = _client(environment)
        read_only = (
            PoolReadObservation(client) if repeat_retire else ReadOnlyClient(client)
        )
        runtime = None
        if config is None or args.apply and args.operation in ("pool", "allocate"):
            runtime = RuntimePool.read(root, environment, read_only)
            if config is not None and runtime.pool != config:
                raise IpamError("Supplied pool differs from live network configuration")
            config = runtime.pool
        # Standalone previews have no native job. Their probe is never submitted.
        probe = PipelineContext(
            identity.commit
            if identity is not None
            else hashlib.sha1(
                config.manager.encode(), usedforsecurity=False
            ).hexdigest(),
            identity.pipeline_id if identity is not None else "1",
            str(observations.get("jobId", "1")),
            False,
            config.manager + "-ipam",
        )
        checks["negative_path"] = _negative_path(read_only, config.manager, probe)
        if args.operation == "inventory":
            result = inventory(config, read_only).to_dict()
            repeated = inventory(config, read_only).to_dict()
            checks["readback"] = result == repeated
        elif args.operation == "allocate":
            if submitted is None or context is None:
                raise IpamError("Allocation requires verified original caller input")
            if runtime is None:
                raise IpamError("Allocation requires live network configuration")
            initial_snapshot = runtime.snapshot
            if runtime.needs_preparation:
                reconcile_pool(
                    config,
                    (),
                    client,
                    context,
                    admit_capacity=runtime.admit_capacity,
                    progress=lambda receipt: _write_json(
                        args.output / "pool.json", receipt.to_dict()
                    ),
                )
                initial_snapshot = None
            receipt = ensure_pair(
                submitted,
                config,
                client,
                context,
                progress=checkpoint,
                admit_create=lambda: runtime.admit_create(submitted),
                initial_snapshot=initial_snapshot,
            )
            result = receipt.to_dict()
            complete_verified_request(
                submitted,
                accepted_allocation_receipt(result, config),
                read_only,
            )
            checks["readback"] = True
        elif args.operation == "retire":
            if submitted is None or context is None or deletion is None:
                raise IpamError("Assignment return requires the verified delete caller")
            result = retire_pair(
                submitted,
                config,
                read_only if repeat_retire else client,
                context,
                deletion,
                progress=checkpoint,
            )
            checks["readback"] = result["status"] == "passed"
        elif args.operation == "smoke":
            if context is None or not args.apply:
                raise IpamError("Smoke requires native protected CI verification")
            result = run_smoke(
                config,
                seeds,
                client,
                context,
                journal=SmokeJournal(args.output / "smoke-journal.json"),
                client_factory=lambda: _client(environment),
                progress=checkpoint,
            ).to_dict()
            validate_smoke_receipt(
                result,
                commit=context.source_commit,
                pipeline_id=context.pipeline_id,
                job_id=context.job_id,
            )
            checks["readback"] = (
                result["final"] == inventory(config, read_only).to_dict()
            )
        elif args.operation == "recover-smoke":
            if context is None or identity is None or not args.apply:
                raise IpamError("Recovery requires native protected CI verification")
            pod_proof = failure_proof(context)
            runtime = PodRecoveryRuntime.from_inputs(
                root=root,
                workspace=args.workspace,
                output=args.output,
                environment=environment,
                identity=identity,
                observations=observations,
            )
            if selection.origin_job_id is not None:
                pod_proof = run_later_recovery(
                    config,
                    client,
                    context,
                    runtime=runtime,
                    api=recovery_api,
                    origin_job_id=selection.origin_job_id,
                    client_factory=lambda: _client(environment),
                )
                records = {
                    name: SmokeJournal(
                        args.output / "recovery" / (name + ".json")
                    ).load()[0]
                    for name in RECOVERY_RECORD_NAMES
                }
                validate_later_job_receipt(
                    pod_proof,
                    candidate_digest=identity.runner_digest,
                    commit=context.source_commit,
                    pipeline_id=context.pipeline_id,
                    job_id=context.job_id,
                    origin_job_id=selection.origin_job_id,
                    api=recovery_api,
                    records=records,
                )
                result = copy.deepcopy(pod_proof)
                checks["readback"] = (
                    pod_proof["restoration"]["after"]
                    == inventory(config, read_only).to_dict()
                )
            else:
                recovery_options = (
                    {"parent_loss": selection.parent_loss}
                    if selection.parent_loss is not None
                    else {}
                )
                recovery = run_pod_recovery(
                    config,
                    seeds,
                    client,
                    context,
                    runtime=runtime,
                    client_factory=lambda: _client(environment),
                    progress=checkpoint,
                    **recovery_options,
                )
                if selection.parent_loss is not None:
                    raise IpamError("Parent-loss qualification unexpectedly returned")
                result = recovery.smoke.to_dict()
                pod_proof = recovery.proof
                validate_smoke_receipt(
                    result,
                    commit=context.source_commit,
                    pipeline_id=context.pipeline_id,
                    job_id=context.job_id,
                )
                validate_pod_recovery_receipt(
                    pod_proof, result, candidate_digest=identity.runner_digest
                )
                checks["readback"] = (
                    result["final"] == inventory(config, read_only).to_dict()
                )
        elif args.apply:
            if context is None:
                raise IpamError("Pool application requires native CI verification")
            result = reconcile_pool(
                config,
                seeds,
                client,
                context,
                progress=checkpoint,
                admit_capacity=runtime.admit_capacity,
            ).to_dict()
            expected_inventory = result.get("inventory")
            result["phase"] = "adapter-readback"
            checkpoint(PoolReceipt(result))
            repeated = inventory(config, read_only).to_dict()
            result["inventory"] = repeated
            result["observationPhase"] = "adapter-readback"
            checkpoint(PoolReceipt(result))
            checks["readback"] = expected_inventory == repeated and all(
                block["ready"] for block in repeated["blocks"] if block["enabled"]
            )
            if checks["readback"]:
                result["phase"] = "complete"
        else:
            result = plan_pool(config, seeds, read_only).to_dict()
            repeated = inventory(config, read_only).to_dict()
            checks["readback"] = (
                result.get("inventory") == repeated and result.get("writes") == 0
            )
        checks["entrypoint"] = True
        if not checks["readback"]:
            raise IpamError("Independent IPAM read-back did not match the operation")
    except (*FAILURES, KeyboardInterrupt, SystemExit) as failure:
        provider_scope.__exit__(*sys.exc_info())
        error = failure
        if isinstance(failure, PodRecoveryError):
            result = failure.smoke.to_dict()
            pod_proof = failure.proof
        elif isinstance(failure, LaterRecoveryError):
            pod_proof = failure.proof
            result = copy.deepcopy(pod_proof)
        result = _recovery_result(args.operation, result, failure)
    finally:
        provider_scope.__exit__(*sys.exc_info())
        with defer_recoverable_signals():
            remaining_resources = []
            if args.operation in IPAM_SMOKE_ACTIONS:
                cleanup = result.get("cleanup")
                if isinstance(cleanup, Mapping):
                    remaining_resources = list(cleanup.get("remainingResources", []))
                    checks["cleanup"] = (
                        cleanup.get("complete") is True and not remaining_resources
                    )
                if args.operation == "recover-smoke":
                    pod_cleanup = pod_proof.get("cleanup", {})
                    remaining_resources.extend(
                        pod_cleanup.get("remainingResources", [])
                    )
                    checks["cleanup"] = (
                        checks["cleanup"]
                        and pod_cleanup.get("complete") is True
                        and not remaining_resources
                    )
            else:
                # Pool records are retained; inspection and preparation create no
                # temporary resources. HTTP streams use the shared transport context.
                checks["cleanup"] = True
            result["execution"] = observations
            if args.operation == "recover-smoke":
                if selection.origin_job_id is None:
                    _write_json(args.output / "smoke.json", result)
                _write_json(args.output / "recover-smoke.json", pod_proof)
            else:
                _write_json(
                    args.output / (_receipt_name(args.operation) + ".json"), result
                )
            if identity is not None:
                sanitized, warnings = _scan(args.output, timeout=scan_timeout)
                record = make_smoke_record(
                    job=_job_name(args.operation),
                    smoke_class="protected-live",
                    identity=identity,
                    job_id=str(observations["jobId"]),
                    run_id=identity.pipeline_id + "-" + str(observations["jobId"]),
                    candidate_digest=identity.runner_digest,
                    checks=checks,
                    warnings=warnings,
                    skipped_required_tests=0,
                    remaining_resources=remaining_resources,
                    evidence_sanitized=sanitized,
                )
                write_smoke(
                    root
                    / "reports"
                    / "smoke"
                    / (_job_name(args.operation).replace(".", "-") + ".json"),
                    record,
                )
                if record["status"] != "passed" and error is None:
                    error = IpamError("The IPAM operation evidence did not pass")
    if error is not None:
        if cancelled := interruption(error):
            raise cancelled from None
        raise IpamError(
            "IPAM operation failed; inspect sanitized operation evidence"
        ) from None
    return pod_proof if args.operation == "recover-smoke" else result


def run_verify(
    args: argparse.Namespace, environment: Mapping[str, str]
) -> dict[str, object]:
    """Read a stored successful pair without claiming native CI acceptance.

    :param args: Explicit receipt file and independently reviewed inventory path.
    :param environment: NetBox connection inputs for the existing authenticator.
    :returns: Existing allowlisted pair JSON from fresh GET-only verification.
    """
    client = ReadOnlyClient(_client(environment))
    config = selected_pool_config(args.inventory, environment, client=client)
    receipt = accepted_allocation_receipt(_read_json(args.receipt), config)
    return verify_pair(receipt, client).to_dict()


def execute(
    args: argparse.Namespace,
    *,
    ci: bool = False,
    environment: Mapping[str, str] | None = None,
) -> None:
    """Resolve command inputs and render service results."""
    inputs = dict(os.environ if environment is None else environment)
    if ci and (
        (args.apply and args.operation not in IPAM_MUTATION_OPERATIONS)
        or (args.operation in IPAM_SMOKE_ACTIONS and not args.apply)
        or (
            args.apply
            and (
                not args.confirm_commit
                or args.confirm_commit != inputs.get("CI_COMMIT_SHA")
            )
        )
        or (args.confirm_commit and not args.apply)
    ):
        raise IpamUsageError(
            "mutating operations require --apply and --confirm-commit matching CI_COMMIT_SHA"
        )
    if ci and (
        (args.operation in IPAM_DEPLOYMENT_OPERATIONS and args.apply)
        != (args.request_receipt is not None)
        or (args.operation in IPAM_DEPLOYMENT_OPERATIONS and args.apply)
        != (args.request_schema is not None)
    ):
        raise IpamUsageError(
            "--request-receipt and --request-schema are required for allocate/retire --apply"
        )
    if ci and (
        (args.operation == "retire" and args.apply)
        != (args.deletion_receipt is not None)
    ):
        raise IpamUsageError("--deletion-receipt is required only for retire --apply")
    if ci and args.operation == "allocate":
        if args.apply and args.seed_spec:
            raise IpamUsageError("allocate --apply consumes only the received caller")
        if not args.apply and len(args.seed_spec) != 1:
            raise IpamUsageError("allocation preview requires exactly one --seed-spec")
    if ci and ((args.operation == "recover-smoke") != (args.workspace is not None)):
        raise IpamUsageError("--workspace is required only for recover-smoke")
    if ci and ((args.operation == "verify") != (args.receipt is not None)):
        raise IpamUsageError("--receipt is required only for verify")
    if ci and args.operation == "verify" and (args.dry_run or args.seed_spec):
        raise IpamUsageError("verify does not accept --dry-run or --seed-spec")
    if ci:
        try:
            selection = RecoverySelection.from_values(
                args.origin_job_id, args.parent_loss
            )
            selection.require_environment(inputs)
        except IpamError:
            raise IpamUsageError(
                "recovery selectors must match their closed pipeline inputs"
            )
        if args.operation != "recover-smoke" and selection != RecoverySelection():
            raise IpamUsageError(
                "recovery selectors are accepted only for recover-smoke"
            )
    root = Path(__file__).resolve().parents[3]
    if ci and args.operation == "retire" and not args.apply:
        print(json.dumps({"status": "planned", "operation": "retire", "writes": 0}))
        return
    if ci and args.operation == "allocate" and not args.apply:
        from scripts.lib.k8s.cluster_cli import (
            Action,
            PreviewError,
            configure_preview_logging,
            configured_cli_timeout,
            emit_preview,
            preview_checkout,
        )

        configure_preview_logging()
        timeout = configured_cli_timeout(
            root, inputs, action=Action.CREATE, apply=False, timeout=None
        )
        try:
            submitted = args.seed_spec[0].read_bytes()
        except OSError:
            raise PreviewError("Caller input is unavailable.", os.EX_NOINPUT) from None
        emit_preview(
            preview_checkout(
                Action.CREATE,
                submitted,
                root=root,
                timeout=timeout,
            )
        )
        return
    if ci:
        result = (
            run_verify(args, inputs)
            if args.operation == "verify"
            else run_ci(args, root, inputs)
        )
        print(json.dumps(result, sort_keys=True, indent=2))
    else:
        client = ReadOnlyClient(_client(inputs))
        config = selected_pool_config(args.inventory, inputs, client=client)
        result = filter_inventory(
            inventory(config, client).to_dict(),
            block=args.block,
            cluster=args.cluster,
        )
        print(
            json.dumps(result, sort_keys=True, indent=2)
            if args.format == "json"
            else render_table(result)
        )
