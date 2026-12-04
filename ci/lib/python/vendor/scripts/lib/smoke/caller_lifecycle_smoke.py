"""Exercise the public create CLI twice using one verified private caller input.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict
from enum import StrEnum
from pathlib import Path
from typing import Final
from urllib.parse import quote, urlsplit

from scripts.lib.caller_saved_access import verify_saved_access
from scripts.lib.ci_variables import operational_keys, verify_project_environment
from scripts.lib.deployment_spec import load_schema
from scripts.lib.diagnostics import warning_count
from scripts.lib.gitlab_api import RESPONSE_LIMIT, GitLabApiError, decode_json
from scripts.lib.k8s.cluster_access import (
    ACCESS_SCHEMA_PATH,
    document_from_receipt,
    verify_access_result,
)
from scripts.lib.k8s.cluster_cli import ACCESS_SAVE_REPLY_MARKER, preview
from scripts.lib.k8s.cluster_dispatch import (
    DispatchError,
    DispatchTarget,
    RequestBinding,
    RequestDocument,
    _configured_remote,
    _matching_dispatch,
    _source_revision,
    admission_execution,
    caller_smoke_variables,
    cli_request_variables,
)
from scripts.lib.k8s.cluster_journey import (
    PAIR_ARTIFACT,
    RESULT_ARTIFACT,
    STATE_ARTIFACT,
    _object,
    native_job,
    pipeline_variables,
    read_artifact,
    validate_pair_document,
    verify_pair_result,
)
from scripts.lib.k8s.cluster_state import StateError
from scripts.lib.k8s.cluster_state.contracts import CREDENTIAL_FIELDS
from scripts.lib.k8s.cluster_state.credentials import NativeKeyTools
from scripts.lib.k8s.cluster_state.lifecycle import project_state_repository
from scripts.lib.native_job import registered_timeout, verify_runner_timeout
from scripts.lib.project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    OperationLimits,
    ci_key,
    project_name,
    read_yaml,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.smoke_contract import (
    ACCESS_FILE_GATE_IDS,
    CALLER_ACCESS_GATE_IDS,
    CALLER_LIFECYCLE_JOB,
    CALLER_SMOKE_CREATE_PIPELINE,
    CALLER_SMOKE_SPEC,
    EVIDENCE_SCAN_TIMEOUT,
    JOB_FINISH_MARGIN,
    REQUEST_ENV_KEYS,
    TARGET_GATE_IDS,
    caller_qualification_requested,
)
from scripts.lib.toolbox.toolbox_openshift import _scan, resolve_run_identity
from scripts.lib.toolbox.toolbox_output import NativeRunner, sanitize_output
from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

from .toolbox_smoke import make_smoke_record, write_smoke

LOGGER: Final = logging.getLogger(__name__)
GIT_ORIGIN_KEY: Final = "remote.origin.url"
GIT_URL_RULE_PREFIX: Final = "url."
GIT_URL_RULE_SUFFIX: Final = ".insteadOf"
GIT_ROUTE_DIRECTORY: Final = ".git"
GIT_INDEX_PATH: Final = "index"
GIT_OBJECTS_PATH: Final = "objects"
GIT_HEAD_REF: Final = "HEAD"
GIT_DIR_ENV: Final = "GIT_DIR"
GIT_WORK_TREE_ENV: Final = "GIT_WORK_TREE"
GIT_INDEX_ENV: Final = "GIT_INDEX_FILE"
GIT_ALTERNATES_FILE: Final = Path(GIT_OBJECTS_PATH) / "info" / "alternates"
GIT_PRIVATE_ORIGIN_SUFFIX: Final = ".git/"


class CallerPreparationFailure(StrEnum):
    """Classify only the private setup steps preceding the public CLI."""

    GIT_ORIGIN = "git_origin_failed"
    OPERATIONAL_INPUTS = "operational_inputs_failed"
    REPOSITORY_IDENTITY = "repository_identity_input_failed"


@contextmanager
def _process_environment(values: Mapping[str, str | None]) -> Iterator[None]:
    """Scope inherited subprocess inputs to the existing process owner.

    :param values: Explicit overrides; None removes one inherited key temporarily.
    :yields: Control while the single-threaded producer calls its public CLI.
    """
    previous = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _canonical_git_origin(origin: str) -> str:
    """Return a Git origin's canonical project without embedded credentials.

    :param origin: Private native Git output.
    :returns: Canonical HTTPS project URL validated by the public CLI parser.
    :raises DispatchError: The route is ambiguous or unsupported.
    :raises ValueError: The URL cannot be parsed.
    """
    parsed = urlsplit(origin)
    sanitized = parsed._replace(
        netloc=parsed.netloc.rsplit("@", 1)[-1], path=parsed.path.rstrip("/")
    ).geturl()
    return _configured_remote(sanitized)[2]


def _git_environment(
    root: Path,
    environment: Mapping[str, str],
    project_url: str,
    *,
    timeout: int,
    execute: NativeRunner,
    route_directory: Path | None = None,
) -> tuple[dict[str, str], str]:
    """Bind the runner's actual clone origin to the verified project for the CLI.

    :param root: Native GitLab checkout used by both public CLI calls.
    :param environment: Original GitLab job environment and Git configuration.
    :param project_url: Credential-free project URL verified through GitLab.
    :param timeout: Existing bound for each local Git read.
    :param execute: Shared native runner used for the read and its verification.
    :param route_directory: Optional producer-owned directory for private Git routing.
    :returns: Process-only configuration overrides and the private original URL.
    :raises StateError: The native checkout or effective routing differs.
    """
    count_text = environment.get("GIT_CONFIG_COUNT", "0")
    if not count_text.isdigit() or not 0 <= int(count_text) <= 32:
        raise StateError("inherited native Git configuration tuple is invalid")
    count = int(count_text)
    git = ("git", "-C", str(root))
    locations = execute(
        (*git, "config", "--local", "--get-all", GIT_ORIGIN_KEY),
        timeout=timeout,
    ).stdout.splitlines()
    if len(locations) != 1 or not locations[0]:
        raise StateError("caller qualification checkout must have one origin")
    origin = locations[0]
    try:
        checkout_url = _canonical_git_origin(origin)
    except (DispatchError, ValueError):
        raise StateError("caller qualification checkout origin is invalid") from None
    if checkout_url != project_url:
        raise StateError(
            "caller qualification checkout origin belongs to another project"
        )

    result = {}
    rewrite_key = f"{GIT_URL_RULE_PREFIX}{project_url}{GIT_URL_RULE_SUFFIX}"
    for number in range(count):
        for field in ("KEY", "VALUE"):
            key = f"GIT_CONFIG_{field}_{number}"
            if key not in environment:
                raise StateError(
                    "inherited native Git configuration tuple is incomplete"
                )
            result[key] = environment[key]
        original_key = result[f"GIT_CONFIG_KEY_{number}"]
        original_value = result[f"GIT_CONFIG_VALUE_{number}"]
        if (
            original_key.startswith(GIT_URL_RULE_PREFIX)
            and original_key.lower().endswith(GIT_URL_RULE_SUFFIX.lower())
            and original_value == origin
        ):
            try:
                target_url = _canonical_git_origin(
                    original_key[len(GIT_URL_RULE_PREFIX) : -len(GIT_URL_RULE_SUFFIX)]
                )
            except (DispatchError, ValueError):
                target_url = None
            if target_url != project_url:
                raise StateError(
                    "caller qualification inherited origin rewrite belongs to another project"
                )
            result[f"GIT_CONFIG_KEY_{number}"] = rewrite_key
    result.update(
        {
            "GIT_CONFIG_COUNT": str(count + 1),
            f"GIT_CONFIG_KEY_{count}": rewrite_key,
            f"GIT_CONFIG_VALUE_{count}": origin,
        }
    )
    with _process_environment(result):
        routed = execute((*git, "remote", "get-url", "origin"), timeout=timeout)
    try:
        effective_project = _configured_remote(routed.stdout)[2]
    except (DispatchError, ValueError):
        effective_project = None
    if effective_project != project_url:
        original = execute((*git, "remote", "get-url", "origin"), timeout=timeout)
        try:
            original_project = _canonical_git_origin(original.stdout.strip())
        except (DispatchError, ValueError):
            original_project = None
        if original_project != project_url or route_directory is None:
            raise StateError(
                "caller qualification effective origin differs from the project"
            )
        LOGGER.info(
            "CALLER: verified original Git route; preparing private canonical route"
        )
        head = execute(
            (*git, "rev-parse", "--verify", GIT_HEAD_REF), timeout=timeout
        ).stdout.strip()
        metadata = {}
        for name in (GIT_INDEX_PATH, GIT_OBJECTS_PATH):
            path = Path(
                execute(
                    (*git, "rev-parse", "--git-path", name), timeout=timeout
                ).stdout.strip()
            )
            metadata[name] = path if path.is_absolute() else root / path
        execute(("git", "init", "--quiet", str(route_directory)), timeout=timeout)
        private_git = route_directory / GIT_ROUTE_DIRECTORY
        (private_git / GIT_ALTERNATES_FILE).write_text(
            json.dumps(str(metadata[GIT_OBJECTS_PATH].resolve())) + "\n"
        )
        execute(
            ("git", "--git-dir", str(private_git), "update-ref", GIT_HEAD_REF, head),
            timeout=timeout,
        )
        private_origin = project_url + GIT_PRIVATE_ORIGIN_SUFFIX
        execute(
            (
                "git",
                "--git-dir",
                str(private_git),
                "config",
                GIT_ORIGIN_KEY,
                private_origin,
            ),
            timeout=timeout,
        )
        result.update(
            {
                "GIT_CONFIG_COUNT": str(count + 2),
                f"GIT_CONFIG_KEY_{count + 1}": rewrite_key,
                f"GIT_CONFIG_VALUE_{count + 1}": private_origin,
                GIT_DIR_ENV: str(private_git),
                GIT_WORK_TREE_ENV: str(root),
                GIT_INDEX_ENV: str(metadata[GIT_INDEX_PATH].resolve()),
            }
        )
        with _process_environment(result):
            routed = execute((*git, "remote", "get-url", "origin"), timeout=timeout)
            private_head = execute(
                (*git, "rev-parse", "--verify", GIT_HEAD_REF), timeout=timeout
            ).stdout.strip()
        if routed.stdout.strip() != project_url or private_head != head:
            raise StateError("caller qualification private Git route did not verify")
    return result, origin


def verify_parent_input(api, environment, spec, ref, deadline):
    """Read the protected native parent and exact File bytes before decoding.

    :param api: Existing project-scoped GitLab transport.
    :param environment: Explicit native job inputs.
    :param spec: Path of the existing pipeline-only base64 File input.
    :param ref: Explicit protected qualification ref, unchanged for both calls.
    :param deadline: Original monotonic parent deadline.
    :returns: Verified project metadata and unchanged decoded caller bytes.
    """
    if (
        not caller_qualification_requested(environment)
        or environment.get("CI_JOB_NAME") != CALLER_LIFECYCLE_JOB
    ):
        raise StateError("caller qualification requires its protected parent selection")
    pipeline_id, job_id = (
        int(required_env(environment, "CI_PIPELINE_ID")),
        int(required_env(environment, "CI_JOB_ID")),
    )
    commit = required_env(environment, "CI_COMMIT_SHA")
    pipeline = _object(
        api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
    )
    job = _object(api.request("GET", f"/jobs/{job_id}", deadline=deadline).data)
    project = _object(api.request("GET", "", deadline=deadline).data)
    branch = _object(
        api.request(
            "GET", "/repository/branches/" + quote(ref, safe=""), deadline=deadline
        ).data
    )
    if (
        pipeline.get("id") != pipeline_id
        or pipeline.get("project_id") != api.project_id
        or pipeline.get("sha") != commit
        or pipeline.get("ref") != ref
        or pipeline.get("source") != environment.get("CI_PIPELINE_SOURCE")
        or pipeline.get("status") != "running"
        or job.get("id") != job_id
        or job.get("name") != CALLER_LIFECYCLE_JOB
        or job.get("status") != "running"
        or job.get("allow_failure") is not False
        or _object(job.get("pipeline")).get("id") != pipeline_id
        or _object(job.get("commit")).get("id") != commit
        or project.get("id") != api.project_id
        or project.get("web_url") != required_env(environment, "CI_PROJECT_URL")
        or project.get("path_with_namespace")
        != required_env(environment, "CI_PROJECT_PATH")
        or branch.get("protected") is not True
        or branch.get("name") != ref
        or _object(branch.get("commit")).get("id") != commit
        or ref != required_env(environment, "CI_COMMIT_REF_NAME")
    ):
        raise StateError(
            "caller qualification native project, source, job or protected ref differs"
        )
    parsed = urlsplit(project["web_url"])
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise StateError(
            "caller qualification project URL is not a credential-free HTTPS origin"
        )
    if spec.is_symlink() or not spec.is_file() or spec.stat().st_size > RESPONSE_LIMIT:
        raise StateError(
            "caller qualification File input must be a bounded ordinary file"
        )
    encoded = spec.read_bytes()
    variables = pipeline_variables(api, pipeline_id, deadline)
    observed = variables.get(CALLER_SMOKE_SPEC)
    if (
        observed is None
        or observed[1] != "file"
        or observed[0].encode("utf-8") != encoded
        or any(
            key in variables
            for key in (
                "CLUSTER_ACTION",
                *REQUEST_ENV_KEYS,
                CALLER_SMOKE_CREATE_PIPELINE,
            )
        )
    ):
        raise StateError(
            "caller qualification File bytes or native request selection differ"
        )
    submitted = base64.b64decode(encoded, validate=True)
    if not submitted or len(submitted) > RESPONSE_LIMIT:
        raise StateError("caller qualification decoded input is empty or oversized")
    return project, submitted


def _retain_cli_diagnostics(output, stage, text, returncode, secrets):
    """Retain only the public CLI's controlled failure messages and exit status.

    :param output: Existing owned directory covered by the artifact secret scan.
    :param stage: Existing create or noop stage name.
    :param text: Captured command stream; never retained or replayed wholesale.
    :param returncode: Actual subprocess exit status.
    :param secrets: Already available credentials for the shared sanitizer.
    """
    messages = [f"CALLER: public CLI {stage} exit={returncode}"]
    for line in text.splitlines():
        message = line.removeprefix("ERROR ")
        if line.startswith("{"):
            try:
                document = decode_json(line)
            except GitLabApiError:
                continue
            if (
                not isinstance(document, Mapping)
                or set(document) != {"level", "message", "run_id"}
                or document["level"] != "error"
            ):
                continue
            message = document["message"]
        if isinstance(message, str) and message.startswith(
            ("BLOCKER: ", "SAFE_NEXT_STEP: ")
        ):
            messages.append(sanitize_output(message, secrets))
    if returncode and len(messages) == 1:
        messages.append("CALLER: no controlled CLI failure diagnostic was emitted.")
    (output / (stage + ".log")).write_text("\n".join(messages) + "\n", encoding="utf-8")
    emit = LOGGER.error if returncode else LOGGER.info
    for message in messages:
        emit("%s", message)


def _cli_document(output):
    """Select the public JSON response while rejecting all diagnostic warnings."""
    documents = []
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        document = decode_json(line)
        if isinstance(document, Mapping) and "dispatch" in document:
            documents.append(document)
    if len(documents) != 1 or warning_count(output):
        raise StateError("public CLI did not return exactly one warning-free response")
    if documents[0].get("deployment_status") != "passed":
        raise StateError("public CLI did not verify its native deployment")
    return documents[0]


def _verify_response(
    api,
    document,
    *,
    target,
    caller,
    binding,
    selector,
    root,
    environment,
    token,
    private,
    deadline,
):
    """Independently bind a CLI response to native request and original-file reads."""
    dispatch = _object(document.get("dispatch"))
    selected = dict(environment)
    selected.pop(CALLER_SMOKE_CREATE_PIPELINE, None)
    if selector is not None:
        selected[CALLER_SMOKE_CREATE_PIPELINE] = str(selector)
    variables = (
        *cli_request_variables(caller, source_sha=target.source_sha, binding=binding),
        *caller_smoke_variables(caller, selected),
    )
    pipeline_id = dispatch.get("pipeline_id")
    if type(pipeline_id) is not int or pipeline_id <= 0:
        raise StateError("public CLI native response ID is invalid")
    accepted = _matching_dispatch(
        api,
        target,
        RequestDocument(
            caller.action,
            target.source_sha,
            caller.submitted_document,
            caller.submitted_sha256,
        ),
        variables,
        pipeline_id,
        deadline,
    )
    if accepted is None or asdict(accepted) != dispatch:
        raise StateError(
            "public CLI response differs from native original request read-back"
        )
    native = _object(
        api.request("GET", f"/pipelines/{pipeline_id}", deadline=deadline).data
    )
    if native.get("status") != "success":
        raise StateError("public CLI receiving pipeline has not passed")
    execution = admission_execution(api, target, accepted, deadline)
    if execution is not None:
        _admission, producer = execution
        if producer is None:
            raise StateError("public CLI request acknowledged an active operation")
        pipeline_id = producer.pipeline_id
    job = native_job(api, pipeline_id, "cluster.lifecycle", target.source_sha, deadline)
    result = read_artifact(api, job["id"], RESULT_ARTIFACT, deadline)
    delivered = _object(document.get("deployment"))
    cluster = _object(decode_json(caller.resolved_json))["cluster"]
    fqdn = cluster["name"] + "." + cluster["baseDomain"]
    expected = {
        "status": "passed",
        "action": "create",
        "cluster": fqdn,
        "project_id": api.project_id,
        "pipeline_id": pipeline_id,
        "job_id": job["id"],
        "source_sha": target.source_sha,
        "submitted_sha256": caller.submitted_sha256,
    }
    if any(
        result.get(key) != value or delivered.get(key) != value
        for key, value in expected.items()
    ) or delivered.get("credentials") != result.get("credentials"):
        raise StateError("public CLI delivery differs from its native lifecycle result")
    locations = _object(result["credentials"])
    repository = project_state_repository(
        root,
        required_env(environment, "CI_API_V4_URL"),
        locations["state_project_id"],
        token,
        locations["state_ref"],
        deadline,
    )
    originals = verify_access_result(
        locations,
        repository=repository,
        fqdn=fqdn,
        schema=load_schema(root / ACCESS_SCHEMA_PATH),
        key_tools=NativeKeyTools(private),
    )
    exported = _object(delivered.get("files"))
    if set(exported) != set(CREDENTIAL_FIELDS):
        raise StateError("public CLI original-file export is incomplete")
    for name in CREDENTIAL_FIELDS:
        path = private / "access" / name
        if (
            exported[name] != str(path)
            or path.is_symlink()
            or not path.is_file()
            or path.read_bytes() != getattr(originals.credentials, name)
            or path.stat().st_mode & 0o077
        ):
            raise StateError("public CLI export differs from its original stored bytes")
    safe = {
        **expected,
        "credentials": document_from_receipt(originals),
        "aggregate": result["aggregate"],
    }
    if selector is not None:
        pointer = verify_pair_result(
            api,
            result=result,
            reference_pipeline_id=selector,
            pipeline_id=pipeline_id,
            job_id=job["id"],
            source_sha=target.source_sha,
            submitted_sha256=caller.submitted_sha256,
            fqdn=fqdn,
            deadline=deadline,
        )
        if delivered.get("pairValidation") != pointer:
            raise StateError("public CLI omitted or changed the verified pair result")
        safe["pairValidation"] = pointer
    elif result.get("pairValidation") is not None:
        raise StateError("first public CLI run unexpectedly claimed a caller pair")
    return {"dispatch": dict(dispatch), "deployment": safe}


def run_caller_smoke(
    root: Path,
    environment: Mapping[str, str],
    *,
    spec: Path,
    ref: str,
    output: Path,
    timeout: int | None = None,
    run_id: str | None = None,
    log_format: str = "text",
    log_level: str = "info",
    execute: NativeRunner = run_command,
):
    """Run two identical public CLI commands and publish accepted sanitized evidence.

    :param root: Exact native candidate checkout.
    :param environment: Protected qualification job inputs and existing credentials.
    :param spec: Existing native File variable containing saved caller base64 bytes.
    :param ref: Explicit qualification source ref used by both CLI calls.
    :param output: Fresh public evidence directory, excluding all original secrets.
    :param timeout: Optional positive parent cap; cannot extend its native job budget.
    :param run_id: Explicit correlation identity; absent uses native pipeline-job.
    :param log_format: Existing diagnostic formatter selected for both public calls.
    :param log_level: Existing diagnostic threshold selected for both public calls.
    :param execute: Shared bounded process-group owner, injectable for regressions.
    :returns: Final safe creation/repeat read-back after private cleanup.
    :raises StateError: Any required native proof, original, no-op or cleanup fails.
    """
    from scripts.lib.toolbox.toolbox_promotion import project_api

    project = project_name(root)
    limits = OperationLimits.from_environment(environment, project)
    caller_seconds = required_positive_integer(
        environment, ci_key(project, "CALLER_SMOKE_TIMEOUT_SECONDS")
    )
    scan_seconds = required_positive_integer(
        environment, ci_key(project, EVIDENCE_SCAN_TIMEOUT)
    )
    finish_margin = required_positive_integer(
        environment, ci_key(project, JOB_FINISH_MARGIN)
    )
    preview_seconds = required_positive_integer(
        environment, ci_key(project, "PREVIEW_TIMEOUT_SECONDS")
    )
    variable_seconds = required_positive_integer(
        environment, ci_key(project, "CI_VARIABLE_TIMEOUT_SECONDS")
    )
    job_timeout = required_positive_integer(environment, "CI_JOB_TIMEOUT")
    if job_timeout != caller_seconds:
        raise StateError(
            "native caller job timeout differs from configured caller budget"
        )
    if caller_seconds <= 2 * limits.total_seconds + scan_seconds:
        raise StateError(
            "caller qualification job cannot fit both original operation budgets"
        )
    if timeout is not None and (type(timeout) is not int or timeout <= 0):
        raise StateError("caller qualification timeout requires positive seconds")
    budget = caller_seconds - finish_margin
    if timeout is not None:
        budget = min(budget, timeout)
    if budget <= 2 * limits.total_seconds + scan_seconds:
        raise StateError(
            "caller qualification timeout cannot fit both original operation budgets"
        )
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        raise StateError("caller qualification run identity must be nonempty")
    if log_format not in ("text", "json") or log_level not in (
        "debug",
        "info",
        "warning",
        "error",
    ):
        raise StateError("caller qualification diagnostic controls are invalid")
    correlation = run_id or (
        required_env(environment, "CI_PIPELINE_ID")
        + "-"
        + required_env(environment, "CI_JOB_ID")
    )
    deadline = time.monotonic() + budget
    identity, pod_uid = resolve_run_identity(
        root,
        environment,
        project,
        Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG))),
        required_env(environment, ci_key(project, CI_NAMESPACE)),
        required_env(environment, "TOOLBOX_CANDIDATE_IMAGE"),
        deadline=deadline,
    )
    inventory = read_yaml(root / "inventory/ci/smoke-tests.yaml")
    selected = [
        item
        for item in inventory["spec"]["tests"]
        if item["name"] == CALLER_LIFECYCLE_JOB
    ]
    if len(selected) != 1:
        raise StateError("caller qualification smoke inventory entry is not unique")
    tools = all(shutil.which(tool) for tool in selected[0]["requiredTools"])
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    api = project_api(environment)
    error, private_path, accepted_pair = None, None, None
    preparation_failure = None
    receipts, remaining = [], []
    warnings, negative = 0, False
    try:
        with (
            recoverable_signals(),
            tempfile.TemporaryDirectory(prefix="caller-lifecycle-") as temporary,
        ):
            private_path = Path(temporary)
            if not tools:
                raise StateError("caller qualification required tools are unavailable")
            LOGGER.info("CALLER: verifying native parent and caller File input")
            metadata, submitted = verify_parent_input(
                api, environment, spec, ref, deadline
            )
            token = (
                Path(required_env(environment, "STATE_WRITE_AUTH_FILE"))
                .read_text()
                .strip()
            )
            caller = preview(
                "create",
                submitted,
                schema_path=root / "spec.schema",
                renderer_path=root / "scripts/render_input_spec.sh",
                timeout=preview_seconds,
            )
            saved = private_path / "caller.json"
            saved.write_bytes(submitted)
            saved.chmod(0o600)
            target = DispatchTarget(
                metadata["path_with_namespace"],
                metadata["web_url"],
                ref,
                identity.commit,
            )
            binding = RequestBinding("CLUSTER_ACTION", *REQUEST_ENV_KEYS)
            LOGGER.info("CALLER: verifying canonical Git origin")
            preparation_failure = CallerPreparationFailure.GIT_ORIGIN
            process_environment, checkout_origin = _git_environment(
                root,
                environment,
                metadata["web_url"],
                timeout=variable_seconds,
                execute=execute,
                route_directory=private_path / "git-route",
            )
            preparation_failure = CallerPreparationFailure.OPERATIONAL_INPUTS
            LOGGER.info("CALLER: verifying operational input registry")
            process_environment.update(
                {key: required_env(environment, key) for key in operational_keys(root)}
            )
            process_environment.update(GITLAB_TOKEN=token)
            preparation_failure = CallerPreparationFailure.REPOSITORY_IDENTITY
            LOGGER.info("CALLER: verifying checkout identity input")
            diagnostic_secrets = (
                token,
                environment.get("CI_JOB_TOKEN", ""),
                required_env(environment, "CI_REPOSITORY_URL"),
                checkout_origin,
            )
            preparation_failure = None
            selector = None
            for stage in ("create", "noop"):
                private = private_path / stage
                private.mkdir(mode=0o700)
                destination = private / "access"
                verification_deadline = min(
                    deadline, time.monotonic() + variable_seconds
                )
                LOGGER.info("CALLER: verifying project CI settings for %s", stage)
                configured = verify_project_environment(
                    root, environment, deadline=verification_deadline
                )
                registered_timeout(
                    root,
                    environment,
                    CALLER_LIFECYCLE_JOB,
                    deadline=verification_deadline,
                )
                runner = verify_runner_timeout(
                    root, environment, api, deadline=verification_deadline
                )
                (output / ("configuration-" + stage + ".json")).write_text(
                    json.dumps(
                        {"variables": configured, "runner": runner}, sort_keys=True
                    )
                    + "\n"
                )
                if time.monotonic() + limits.total_seconds + scan_seconds >= deadline:
                    raise StateError(
                        "caller qualification has insufficient original budget for the next public call"
                    )
                if (
                    saved.read_bytes() != submitted
                    or _source_revision(api, ref, deadline) != identity.commit
                ):
                    raise StateError(
                        "saved caller bytes or qualification source changed between public calls"
                    )
                process_environment[CALLER_SMOKE_CREATE_PIPELINE] = (
                    None if selector is None else str(selector)
                )
                arguments = (
                    str(root / "k8s-deployer"),
                    "create",
                    "--spec",
                    str(saved),
                    "--apply",
                    "--confirm-create",
                    "--ref",
                    ref,
                    *(
                        ("--credentials-dir", str(destination))
                        if selector is not None
                        else ()
                    ),
                    "--timeout",
                    str(limits.total_seconds),
                    "--run-id",
                    correlation,
                    "--log-format",
                    "text" if selector is None else log_format,
                    "--log-level",
                    log_level,
                )
                LOGGER.info(
                    "CALLER: public CLI %s started; source=%s", stage, identity.commit
                )
                try:
                    with _process_environment(process_environment):
                        process_options = {}
                        if selector is None:
                            process_options["terminal_reply"] = (
                                ACCESS_SAVE_REPLY_MARKER,
                                str(destination),
                            )
                        result = execute(
                            arguments, timeout=limits.total_seconds, **process_options
                        )
                except NativeCommandError as failure:
                    warnings += warning_count(failure.output)
                    _retain_cli_diagnostics(
                        output,
                        stage,
                        failure.output,
                        failure.returncode,
                        diagnostic_secrets,
                    )
                    raise
                _retain_cli_diagnostics(
                    output, stage, result.stdout, result.returncode, diagnostic_secrets
                )
                warnings += warning_count(result.stdout)
                document = _cli_document(result.stdout)
                receipt = _verify_response(
                    api,
                    document,
                    target=target,
                    caller=caller,
                    binding=binding,
                    selector=selector,
                    root=root,
                    environment=environment,
                    token=token,
                    private=private,
                    deadline=deadline,
                )
                if saved.read_bytes() != submitted:
                    raise StateError(
                        "public CLI changed the saved original caller bytes"
                    )
                deployment = receipt["deployment"]
                state_job = native_job(
                    api,
                    deployment["pipeline_id"],
                    "cluster.state.readback",
                    identity.commit,
                    deadline,
                )
                state = read_artifact(api, state_job["id"], STATE_ARTIFACT, deadline)
                expected_state = {
                    key: deployment[key]
                    for key in (
                        "cluster",
                        "source_sha",
                        "pipeline_id",
                        "submitted_sha256",
                        "credentials",
                    )
                }
                local_digests = {
                    name: reference["sha256"]
                    for name, reference in deployment["credentials"]["files"].items()
                }
                expected_state.update(
                    status="passed",
                    job_id=state_job["id"],
                    healthGates=list(TARGET_GATE_IDS),
                    accessFileGates=list(ACCESS_FILE_GATE_IDS),
                    storedKubeconfigSHA256=local_digests["kubeconfig"],
                )
                if any(
                    state.get(key) != value for key, value in expected_state.items()
                ):
                    raise StateError("native saved-access authority differs")
                access_deadline = deadline - scan_seconds
                if selector is None:
                    access_deadline -= limits.total_seconds
                access = verify_saved_access(
                    state,
                    destination,
                    private,
                    execute=execute,
                    deadline=access_deadline,
                    cleanup_seconds=finish_margin,
                    remaining=remaining,
                )
                access.update(
                    gates=dict.fromkeys(CALLER_ACCESS_GATE_IDS, "passed"),
                    sourceSHA=identity.commit,
                    receivingPipelineID=deployment["pipeline_id"],
                    receivingJobID=deployment["job_id"],
                    nativeStateJobID=state_job["id"],
                    accessSHA256=local_digests,
                )
                receipt["callerAccess"] = access
                receipts.append(receipt)
                (output / (stage + ".json")).write_text(
                    json.dumps(receipt, sort_keys=True) + "\n"
                )
                LOGGER.info(
                    "CALLER: %s passed; %s", stage, receipt["dispatch"]["pipeline_url"]
                )
                if selector is None:
                    selector = receipt["deployment"]["pipeline_id"]
                else:
                    job_id = receipt["deployment"]["job_id"]
                    pair_bytes = api.raw_get(
                        f"/jobs/{job_id}/artifacts/{PAIR_ARTIFACT}", deadline=deadline
                    )
                    if (
                        hashlib.sha256(pair_bytes).hexdigest()
                        != receipt["deployment"]["pairValidation"]["sha256"]
                    ):
                        raise StateError(
                            "caller pair artifact changed after native validation"
                        )
                    accepted_pair = validate_pair_document(decode_json(pair_bytes))
                    try:
                        validate_pair_document(
                            {**accepted_pair, "currentPipelineID": selector}
                        )
                    except StateError:
                        negative = True
                    if not negative:
                        raise StateError(
                            "caller pair verifier accepted a mismatched native run"
                        )
                    if (
                        receipts[0]["deployment"]["credentials"]
                        != receipt["deployment"]["credentials"]
                    ):
                        raise StateError(
                            "repeated caller replaced original access publication"
                        )
                    if receipts[0]["callerAccess"]["nodes"] != access["nodes"]:
                        raise StateError(
                            "repeat SSH proof did not cover the original nodes"
                        )
                    (output / "caller-pair.json").write_bytes(pair_bytes)
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        LookupError,
        SystemExit,
    ) as failure:
        error = failure
        if preparation_failure is not None:
            LOGGER.error(
                "CALLER: preparation failed code=%s", preparation_failure.value
            )
    finally:
        if private_path is not None and (
            private_path.exists() or private_path.is_symlink()
        ):
            remaining.append("private-caller-directory")
        result = {
            "status": "passed" if error is None and not remaining else "failed",
            "sourceSHA": identity.commit,
            "pipelineID": identity.pipeline_id,
            "jobID": required_env(environment, "CI_JOB_ID"),
            "creation": receipts[0] if receipts else None,
            "repeat": receipts[1] if len(receipts) == 2 else None,
            "cleanup": {
                "status": "passed" if not remaining else "failed",
                "remaining": remaining,
            },
            "errorType": type(error).__name__ if error is not None else None,
        }
        if error is not None and preparation_failure is not None:
            result["preparationFailure"] = preparation_failure.value
        (output / "result.json").write_text(json.dumps(result, sort_keys=True) + "\n")
        sanitized, scan_warnings = (False, 0)
        try:
            if time.monotonic() + scan_seconds < deadline:
                sanitized, scan_warnings = _scan(output, timeout=scan_seconds)
        except (OSError, RuntimeError, ValueError, TypeError) as failure:
            error = error or failure
        smoke = make_smoke_record(
            job=CALLER_LIFECYCLE_JOB,
            smoke_class=selected[0]["smokeClass"],
            identity=identity,
            job_id=required_env(environment, "CI_JOB_ID"),
            run_id=correlation,
            candidate_digest=identity.runner_digest,
            checks={
                "startup": bool(pod_uid),
                "tools": tools,
                "entrypoint": error is None,
                "negative_path": negative,
                "readback": accepted_pair is not None and error is None,
                "cleanup": not remaining,
            },
            warnings=warnings + scan_warnings,
            skipped_required_tests=0,
            remaining_resources=remaining,
            evidence_sanitized=sanitized,
        )
        result["status"] = smoke["status"]
        result["errorType"] = type(error).__name__ if error is not None else None
        (output / "result.json").write_text(json.dumps(result, sort_keys=True) + "\n")
        write_smoke(output.parent / "smoke/caller-lifecycle-smoke.json", smoke)
    if isinstance(error, SystemExit):
        raise error
    if error is not None or smoke["status"] != "passed":
        raise StateError(
            "caller lifecycle qualification failed; retain the cluster and inspect native evidence"
        ) from error
    return result
