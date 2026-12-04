"""Bind one native CI job to its registered inventory entry and runner identity."""

import hashlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

from scripts.lib.smoke.smoke_contract import EVIDENCE_SCAN_TIMEOUT, SMOKE_INVENTORY
from scripts.lib.smoke.toolbox_smoke import CHECKS, make_smoke_record, write_smoke
from scripts.lib.toolbox.toolbox_gates import RunIdentity

from .gitlab_api import GitLabProjectApi
from .project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    ci_key,
    project_name,
    read_yaml,
    required_env,
    required_positive_integer,
)

EXIT_CHECK_FAILED: Final = 1
EXIT_INVALID: Final = os.EX_CONFIG
ERROR_TEXT_MAX_CHARS: Final = 200
OBSERVATION_FILENAME: Final = "observation.json"
# A gate probe reports these; publish_registered_record adds startup and tools.
PROBE_CHECKS: Final = tuple(sorted(CHECKS - {"startup", "tools"}))


def confirmed_file_inputs(
    selector: str, raw: bytes, source_revision: str
) -> dict[str, tuple[str, str]]:
    """Bind the common explicit native selector and confirmed File inputs.

    :param selector: Existing operation selector, without suffixes.
    :param raw: Exact delivered UTF-8 File-variable bytes.
    :param source_revision: Exact confirmed candidate commit.
    :returns: Canonical issued API-variable types and values for both profiles.
    :raises UnicodeDecodeError: The delivered bytes are not UTF-8.
    """
    return {
        selector: ("env_var", "true"),
        selector + "_CONFIRM_COMMIT": ("env_var", source_revision),
        selector + "_CONFIRM_INPUT": ("env_var", hashlib.sha256(raw).hexdigest()),
        selector + "_TARGET_FILE": ("file", raw.decode("utf-8")),
    }


def error_reason(error: BaseException) -> str:
    """Return "<type>: <message>" cut to ERROR_TEXT_MAX_CHARS for evidence.

    :param error: Caught exception.
    :returns: Bounded one-line reason.
    """
    return (type(error).__name__ + ": " + str(error))[:ERROR_TEXT_MAX_CHARS]


@dataclass(frozen=True, slots=True)
class RegisteredJob:
    """Hold what a native job needs to write its registered smoke record."""

    name: str
    project: str
    evidence: str
    smoke_class: str
    tools: tuple[str, ...]
    identity: RunIdentity
    pod_uid: str


def inventory_entry(root: Path, name: str) -> Mapping[str, object]:
    """Resolve one canonical smoke entry without accepting duplicates or absence.

    :param root: Checkout containing the existing smoke inventory.
    :param name: Registered native job name.
    :returns: The unique unchanged inventory record.
    """
    inventory = read_yaml(root / SMOKE_INVENTORY)
    entries = [
        entry for entry in inventory["spec"]["tests"] if entry.get("name") == name
    ]
    if len(entries) != 1:
        raise ValueError("registered native job must have exactly one inventory entry")
    return entries[0]


def registered_timeout(root, environment, name, *, deadline=None) -> int:
    """Verify a configured native timeout, retaining existing static-only bounds.

    :param root: Checkout with the canonical smoke inventory and variable registry.
    :param environment: Actual native job variables.
    :param name: Exact registered native job name.
    :param deadline: Existing verification deadline, never renewed here.
    :returns: Verified configured seconds, or the unchanged static inventory bound.
    """
    from .ci_variables import verify_registered_timeout

    entry = inventory_entry(root, name)
    if "timeoutVariable" in entry:
        return verify_registered_timeout(
            root, environment, entry, deadline=deadline
        ).selected_seconds
    value = entry.get("timeoutSeconds")
    if type(value) is not int or value <= 0:
        raise ValueError("registered native job timeout is invalid")
    return value


def verify_runner_timeout(root, environment, api, *, deadline):
    """Read the actual assigned runner against the largest verified native budget.

    :param root: Checkout holding configured job bounds.
    :param environment: Current job, runner and API identities.
    :param api: Existing project-bound GitLab transport; no writes are performed.
    :param deadline: Original read-back deadline.
    :returns: Safe observed runner identity, ceiling and required budget.
    """
    from .ci_variables import configured_timeout, verify_project_environment

    entries = read_yaml(root / SMOKE_INVENTORY)["spec"]["tests"]
    selected = [
        configured_timeout(root, environment, entry)
        for entry in entries
        if "timeoutVariable" in entry
    ]
    if not selected:
        raise ValueError("no configured native job budgets are registered")
    keys = tuple(dict.fromkeys(item[0] for item in selected))
    verify_project_environment(
        root, environment, keys=keys, unmasked_keys=keys, deadline=deadline
    )
    required = max(item[1] for item in selected)
    runner_id = required_positive_integer(environment, "CI_RUNNER_ID")
    job_id = required_positive_integer(environment, "CI_JOB_ID")
    job = api.request("GET", f"/jobs/{job_id}", deadline=deadline).data
    assignments = api.collection("/runners", deadline=deadline)
    if (
        not isinstance(job, Mapping)
        or type(job.get("id")) is not int
        or job.get("id") != job_id
        or not isinstance(job.get("runner"), Mapping)
        or type(job["runner"].get("id")) is not int
        or job["runner"].get("id") != runner_id
        or len(
            [
                runner
                for runner in assignments
                if isinstance(runner, Mapping)
                and type(runner.get("id")) is int
                and runner.get("id") == runner_id
            ]
        )
        != 1
    ):
        raise ValueError("current native runner does not match its project assignment")
    origin = required_env(environment, "CI_API_V4_URL").rstrip("/")
    if api.project_url != origin + "/projects/" + str(api.project_id):
        raise ValueError("runner read-back API authority differs from the project")
    observed = api._json_request(
        "GET", origin + f"/runners/{runner_id}", None, deadline=deadline
    ).data
    if (
        not isinstance(observed, Mapping)
        or type(observed.get("id")) is not int
        or observed.get("id") != runner_id
        or type(observed.get("maximum_timeout")) is not int
        or observed["maximum_timeout"] < required
    ):
        raise ValueError(
            "current native runner maximum is below configured job requirements"
        )
    return {
        "runner_id": runner_id,
        "maximum_timeout": observed["maximum_timeout"],
        "required_timeout": required,
        "status": "passed",
    }


def registered_job(
    root: Path,
    environment: Mapping[str, str],
    name: str,
    *,
    resolve_identity: Callable[..., tuple[RunIdentity, str]] | None = None,
    deadline: float | None = None,
) -> RegisteredJob:
    """Read one job's inventory entry and resolve the runner that executes it.

    :param root: Project checkout holding standards-binding.yaml and the inventory.
    :param environment: CI job environment.
    :param name: Registered job name; CI_JOB_NAME must equal it.
    :param resolve_identity: Native identity resolver; tests replace it.
    :param deadline: Optional original operation deadline for native verification.
    :returns: Evidence path, smoke class, required tools and runner identity.
    :raises ValueError: The job name differs, the entry is invalid, or a
        required CI variable is missing.
    """
    from scripts.lib.smoke.smoke_aggregate import _inventory_expectations
    from scripts.lib.smoke.toolbox_smoke import _static_inventory
    from scripts.lib.toolbox.toolbox_openshift import (
        CANDIDATE_IMAGE_ENV_KEY,
        resolve_run_identity,
    )

    if environment.get("CI_JOB_NAME") != name:
        raise ValueError(name + " must run in its registered native job")
    inventory = read_yaml(root / SMOKE_INVENTORY)
    expectation = _inventory_expectations(inventory, (name,))[name]
    tools = _static_inventory(inventory, name)
    project = project_name(root)
    deadline_options = {} if deadline is None else {"deadline": deadline}
    if "timeoutVariable" in inventory_entry(root, name):
        registered_timeout(root, environment, name, **deadline_options)
    identity, pod_uid = (resolve_identity or resolve_run_identity)(
        root,
        environment,
        project,
        Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG))),
        required_env(environment, ci_key(project, CI_NAMESPACE)),
        required_env(environment, CANDIDATE_IMAGE_ENV_KEY),
        **deadline_options,
    )
    return RegisteredJob(
        name=name,
        project=project,
        evidence=expectation.evidence,
        smoke_class=expectation.smoke_class,
        tools=tools,
        identity=identity,
        pod_uid=pod_uid,
    )


def issued_pipeline_inputs(variables: object) -> dict[str, tuple[str, str]]:
    """Decode exact issued variables without losing duplicate names or File bytes.

    :param variables: Complete own-project pipeline-variable API response.
    :returns: Native variable kinds and unchanged values keyed by unique name.
    :raises ValueError: The response contains malformed or repeated entries.
    """
    if not isinstance(variables, list):
        raise TypeError("native pipeline variables are malformed")
    result: dict[str, tuple[str, str]] = {}
    for item in variables:
        if not isinstance(item, Mapping):
            raise TypeError("native pipeline variable is malformed")
        key, kind, value = item.get("key"), item.get("variable_type"), item.get("value")
        if (
            not isinstance(key, str)
            or not key
            or key in result
            or not isinstance(kind, str)
            or not isinstance(value, str)
        ):
            raise ValueError("native pipeline variable identity is malformed")
        result[key] = kind, value
    return result


def verify_pipeline_inputs(
    api: GitLabProjectApi,
    environment: Mapping[str, str],
    expected: Mapping[str, tuple[str, str]],
    *,
    operation_label: str,
    deadline: float,
) -> None:
    """Verify one native API pipeline and its exact explicit variable delivery.

    :param api: Existing own-project API client.
    :param environment: Actual native source, ref and pipeline bindings.
    :param expected: Complete key-to-type/value mapping issued for this profile.
    :param operation_label: Value-free caller label for classified failures.
    :param deadline: Original operation deadline shared by both reads.
    :raises ValueError: The pipeline or exact variable set differs.
    """
    pipeline_id = required_env(environment, "CI_PIPELINE_ID")
    pipeline = api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
    variables = api.request(
        "GET", f"/pipelines/{pipeline_id}/variables", deadline=deadline
    ).data
    if (
        not isinstance(pipeline, dict)
        or pipeline.get("source") != "api"
        or pipeline.get("sha") != environment.get("CI_COMMIT_SHA")
        or pipeline.get("ref") != environment.get("CI_COMMIT_REF_NAME")
        or not isinstance(variables, list)
        or len(variables) != len(expected)
    ):
        raise ValueError(operation_label + " native pipeline differs")
    observed = issued_pipeline_inputs(variables)
    if observed != expected:
        raise ValueError(operation_label + " issued input differs from actual delivery")


def scan_registered_output(
    environment: Mapping[str, str],
    job: RegisteredJob,
    output: Path,
    *,
    deadline: float | None = None,
) -> tuple[bool, int]:
    """Scan private staged evidence using the registered project's timeout.

    :param environment: Existing evidence-scan CI configuration.
    :param job: Registered native job and project identity.
    :param output: Private staging directory outside published artifact paths.
    :param deadline: Optional original deadline limiting the configured scan time.
    :returns: Sanitization result and warning count from the existing scanner.
    """
    from scripts.lib.toolbox.toolbox_openshift import _scan
    from scripts.lib.toolbox.toolbox_openshift_provider import _remaining_timeout

    timeout: float = required_positive_integer(
        environment, ci_key(job.project, EVIDENCE_SCAN_TIMEOUT)
    )
    if deadline is not None:
        timeout = _remaining_timeout(deadline, time.monotonic, maximum=timeout)
    return _scan(
        output,
        timeout=timeout,
    )


class PrivatePromoter(Protocol):
    """Describe the atomic promotion used by private evidence publishers."""

    def __call__(self, path: Path, source: Path, *, deadline: float) -> None:
        """Promote scanned source bytes to their final artifact path.

        :param path: Final artifact destination.
        :param source: Already scanned private source.
        :param deadline: Original publication deadline.
        :returns: None.
        """
        ...


def promote_private_path(path: Path, source: Path, *, deadline: float) -> None:
    """Atomically rename a same-filesystem private file or directory.

    :param path: Final artifact path owned by the current operation.
    :param source: Already scanned file or directory in private sibling staging.
    :param deadline: Original operation deadline, never renewed for publication.
    :raises TimeoutError: No publication budget remains.
    :raises OSError: Atomic replacement fails without modifying the prior file.
    """
    if time.monotonic() >= deadline:
        raise TimeoutError("private evidence publication deadline expired")
    source.replace(path)


@dataclass(frozen=True, slots=True)
class PrivatePublication:
    """Bind one private evidence tree to its registered scanner and deadline."""

    directory: Path
    environment: Mapping[str, str]
    job: RegisteredJob
    deadline: float

    def publish(
        self,
        source: Path,
        destination: Path,
        *,
        promote: PrivatePromoter = promote_private_path,
    ) -> tuple[bool, int]:
        """Scan and promote only clean bytes, preserving failed staging privately.

        :param source: The staging directory or a file directly inside it.
        :param destination: Final artifact path, outside the staging directory.
        :param promote: Atomic promoter; a caller may preserve its error contract.
        :returns: Sanitization result and warning count from the actual scanner.
        :raises ValueError: Directory publication would replace existing output.
        :raises OSError: Scanning or promotion cannot complete within its budget.
        """
        from scripts.lib.toolbox.toolbox_openshift import EVIDENCE_FINDINGS_FILENAME

        if source != self.directory and source.parent != self.directory:
            raise ValueError("private evidence source differs from its staging")
        if source == self.directory and destination.exists():
            raise ValueError("native evidence output must be fresh")
        sanitized, warnings = scan_registered_output(
            self.environment, self.job, self.directory, deadline=self.deadline
        )
        if sanitized and warnings == 0:
            (self.directory / EVIDENCE_FINDINGS_FILENAME).unlink(missing_ok=True)
            promote(destination, source, deadline=self.deadline)
        return sanitized, warnings


@contextmanager
def private_registered_output(
    environment: Mapping[str, str],
    job: RegisteredJob,
    parent: Path,
    *,
    deadline: float,
) -> Iterator[PrivatePublication]:
    """Own same-filesystem staging after verifying scanner prerequisites.

    Enter this context before provider mutation. Final artifact paths are never
    written until ``publish`` has scanned their exact private bytes successfully.

    :param environment: Existing registered evidence-scan timeout binding.
    :param job: Verified native job and required tool inventory.
    :param parent: Parent of the final artifact directory or file directory.
    :param deadline: Original operation deadline, including provider work.
    :yields: Private staging and its guarded publication interface.
    :raises ValueError: Scan configuration or a required command is absent.
    :raises OSError: Private staging cannot be created or its budget has expired.
    """
    from scripts.lib.toolbox.toolbox_openshift import EVIDENCE_SCANNER
    from scripts.lib.toolbox.toolbox_openshift_provider import _remaining_timeout

    timeout = required_positive_integer(
        environment, ci_key(job.project, EVIDENCE_SCAN_TIMEOUT)
    )
    _remaining_timeout(deadline, time.monotonic, maximum=timeout)
    tools = tuple(dict.fromkeys((*job.tools, EVIDENCE_SCANNER)))
    if any(shutil.which(tool) is None for tool in tools):
        raise ValueError("native evidence scanner prerequisites are unavailable")
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent, prefix=".native-evidence-") as name:
        yield PrivatePublication(Path(name), environment, job, deadline)


def write_registered_record(
    root: Path,
    environment: Mapping[str, str],
    job: RegisteredJob,
    checks: Mapping[str, bool],
    *,
    evidence_sanitized: bool,
    warnings: int,
    remaining_resources: Sequence[str] = (),
) -> dict[str, object]:
    """Publish the canonical smoke envelope after evidence and cleanup checks.

    :param root: Project checkout owning the registered smoke path.
    :param environment: Actual native job and pipeline identifiers.
    :param job: Verified native job and runner identity.
    :param checks: Completed probe outcomes; startup/tools derive from the job.
    :param evidence_sanitized: Result of scanning the exact retained evidence.
    :param warnings: Existing scanner's warning count.
    :param remaining_resources: Task-owned resources whose cleanup is unproved.
    :returns: Written versioned smoke record without provider diagnostics.
    """
    record = make_smoke_record(
        job=job.name,
        smoke_class=job.smoke_class,
        identity=job.identity,
        job_id=required_env(environment, "CI_JOB_ID"),
        run_id=required_env(environment, "CI_PIPELINE_ID")
        + "-"
        + required_env(environment, "CI_JOB_ID"),
        candidate_digest=job.identity.runner_digest,
        checks={
            "startup": bool(job.pod_uid),
            "tools": all(shutil.which(tool) for tool in job.tools),
            **checks,
        },
        warnings=warnings,
        skipped_required_tests=0,
        remaining_resources=list(remaining_resources),
        evidence_sanitized=evidence_sanitized,
    )
    write_smoke(root / job.evidence, record)
    return record


def publish_registered_record(
    root: Path,
    environment: Mapping[str, str],
    job: RegisteredJob,
    output: Path,
    observation: Mapping[str, object],
    checks: Mapping[str, bool],
    *,
    remaining_resources: Sequence[str] = (),
    scan: Callable[[Path], tuple[bool, int]] | None = None,
) -> dict[str, object]:
    """Write OUTPUT/observation.json, scan it, and write the job's smoke record.

    :param root: Project checkout.
    :param environment: CI job environment; reads CI_JOB_ID and CI_PIPELINE_ID.
    :param job: Registered job from registered_job.
    :param output: Directory for observation.json.
    :param observation: Sanitized gate observation.
    :param checks: PROBE_CHECKS results; startup and tools come from the job.
    :param remaining_resources: Resources the gate failed to remove.
    :param scan: Evidence secret scanner; tests replace it.
    :returns: The written smoke record.
    """
    output.mkdir(parents=True, exist_ok=True)
    (output / OBSERVATION_FILENAME).write_text(
        json.dumps(observation, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    sanitized, warnings = (
        scan(output)
        if scan is not None
        else scan_registered_output(environment, job, output)
    )
    return write_registered_record(
        root,
        environment,
        job,
        checks,
        warnings=warnings,
        remaining_resources=remaining_resources,
        evidence_sanitized=sanitized,
    )
