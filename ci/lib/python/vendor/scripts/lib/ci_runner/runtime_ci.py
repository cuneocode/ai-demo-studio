"""Prove actual-job CI delivery and read-only access with project-owned credentials.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import re
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import TracebackType
from typing import Final, ParamSpec, Self, TypeVar
from urllib.parse import quote

from scripts.lib.ci_variables import (
    NETBOX_TOKEN,
    NETBOX_URL,
    CiVariableError,
    Outcome,
    failure_outcome,
    owned_project_api,
    remaining_seconds,
    verify_project_environment,
)
from scripts.lib.dhcp.dhcp_access import (
    ROOT_UID,
    SSH_AUTH_FAILURE_EXIT,
    SSH_AUTH_FAILURE_TEXT,
    Runner,
    access_from_environment,
    hostname_matches,
    private_copy,
    run_native,
    run_ssh,
)
from scripts.lib.dns.dns_pipeline import (
    PipelineStatus,
    PipelineTarget,
    _expected_variables_match,
    _identity_matches,
)
from scripts.lib.gitlab_api import (
    GIT_COMMIT_ID,
    GITLAB_READ_ATTEMPTS,
    GitLabApiError,
    GitLabProjectApi,
    protected_branch_commit,
    verify_native_job,
)
from scripts.lib.http_api import HttpApiError, HttpStream
from scripts.lib.ipam.client import (
    READ_ATTEMPTS,
    TRANSIENT_STATUS,
    NetBoxClient,
    NetBoxError,
    _open_without_redirects,
    _retry_delay,
)
from scripts.lib.ipam.inventory import prefix_identity, read_snapshot
from scripts.lib.ipam.netbox_auth import NetBoxAuth
from scripts.lib.ipam.ownership import PREFIXES
from scripts.lib.k8s.cluster_cli import Action
from scripts.lib.native_job import (
    PROBE_CHECKS,
    publish_registered_record,
    registered_job,
    registered_timeout,
)
from scripts.lib.project_config import (
    STATE_REF_VARIABLE,
    ci_key,
    project_name,
    read_yaml_documents,
    required_env,
    required_file,
    required_positive_integer,
)
from scripts.lib.registry_access import harbor_access, pull_secret_access
from scripts.lib.registry_account import (
    anonymous_token_subject,
    verify_registry_account,
    verify_registry_pull,
)
from scripts.lib.smoke.smoke_contract import (
    ALL_SECRETS_JOB,
    COMMIT_REF_PROTECTED,
    PIPELINE_SOURCE,
    REQUEST_ENV_KEYS,
    RUNTIME_CI_JOB,
    RUNTIME_JOBS,
    PipelineSource,
)
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

SYSTEM_NAMES: Final = ("netbox", "ssh", "harbor", "release", "state")
SYSTEM_CHECKS: Final = ("authenticated", "denial_control", "cleanup")
SSH_IDENTITY_COMMAND: Final = (
    "hostname; printf '%s\\n' \"$(hostname -f 2>/dev/null)\"; sudo -n id -u"
)
INVALID_TOKEN: Final = "invalid-runtime-denial-control"
FOREIGN_KEY: Final = re.compile(r"\bGALILEO_[A-Z][A-Z0-9_]*\b")
QUALIFICATION_STATE_PREFIX: Final = "qualification/recovery-schedule/"
PROBE_ERRORS: Final = (
    CiVariableError,
    GitLabApiError,
    HttpApiError,
    NativeCommandError,
    NetBoxError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    subprocess.SubprocessError,
)
P = ParamSpec("P")
T = TypeVar("T")
SystemProbe = Callable[[], Mapping[str, bool]]


@dataclass(frozen=True, slots=True)
class RuntimeTargets:
    """Keep targets resolved once from the existing lifecycle CI configuration."""

    state_project_id: int
    inventory: Path | None = None


class _DeadlineExpired(RuntimeError):
    """Stop provider retries without being translated into a retryable OSError."""

    outcome: Final = Outcome.TIMEOUT


def runtime_targets(root: Path, environment: Mapping[str, str]) -> RuntimeTargets:
    """Resolve the lifecycle state project and any explicit archived inventory.

    :param root: Checkout containing .cluster-lifecycle in its lifecycle CI file.
    :param environment: Actual injected state project selector.
    :returns: Explicit state target and optional historical inventory path.
    :raises ValueError: The existing owner does not define one unambiguous target.
    """
    documents = read_yaml_documents(root / ".gitlab/ci/lifecycle.yml")
    candidates = [
        document
        for document in documents
        if isinstance(document, Mapping) and ".cluster-lifecycle" in document
    ]
    if len(candidates) != 1:
        raise ValueError("lifecycle target configuration is ambiguous")
    document = candidates[0]
    owner = (
        document.get(".cluster-lifecycle") if isinstance(document, Mapping) else None
    )
    scripts = owner.get("script") if isinstance(owner, Mapping) else None
    if not isinstance(scripts, list) or any(
        not isinstance(row, str) for row in scripts
    ):
        raise ValueError("lifecycle target configuration is invalid")
    options: dict[str, list[str]] = {"--state-project-id": [], "--inventory": []}
    for script in scripts:
        tokens = shlex.split(script)
        for index, token in enumerate(tokens):
            if token in options:
                if index + 1 >= len(tokens):
                    raise ValueError("lifecycle target configuration is invalid")
                options[token].append(tokens[index + 1])
    if len(options["--state-project-id"]) != 1 or len(options["--inventory"]) > 1:
        raise ValueError("lifecycle target configuration is ambiguous")
    state_key = ci_key(project_name(root), "STATE_PROJECT_ID")
    if options["--state-project-id"][0] != "$" + state_key:
        raise ValueError(
            "lifecycle state selector does not reference its configured CI key"
        )
    state_id = required_positive_integer(environment, state_key)
    inventory = None
    if options["--inventory"]:
        inventory = root / options["--inventory"][0]
        if (
            not inventory.resolve().is_relative_to(root.resolve())
            or not inventory.is_file()
        ):
            raise ValueError("lifecycle inventory is unavailable")
    return RuntimeTargets(state_id, inventory)


def foreign_consumption(root: Path) -> tuple[str, ...]:
    """Find foreign credential references in executable project sources and CI.

    :param root: Checkout to inspect; inherited process variables are not examined.
    :returns: Referenced foreign key names only, without source paths or contents.
    :raises OSError: A selected source cannot be read.
    """
    files = [root / "Makefile", root / ".gitlab-ci.yml"]
    for directory in ("scripts", "automation", ".gitlab"):
        files.extend(
            path
            for path in (root / directory).rglob("*")
            if path.is_file()
            and path.suffix in (".py", ".sh", ".bash", ".yaml", ".yml")
        )
    return tuple(
        sorted(
            {
                key
                for path in files
                if path.is_file()
                for key in FOREIGN_KEY.findall(path.read_text(encoding="utf-8"))
            }
        )
    )


def _budget(deadline: float) -> float:
    """Translate the shared deadline into a terminal error inside provider I/O.

    :param deadline: Original absolute monotonic deadline.
    :returns: Remaining positive seconds.
    :raises RuntimeError: No time remains; providers must not retry this error.
    """
    try:
        return remaining_seconds(deadline)
    except CiVariableError:
        raise _DeadlineExpired("runtime deadline expired") from None


def _bounded(callback: Callable[P, T], deadline: float) -> Callable[P, T]:
    """Cap each existing timeout-aware callback by the original operation budget.

    :param callback: Existing registry or native command boundary.
    :param deadline: Original absolute monotonic deadline.
    :returns: Callback preserving inputs and results with a shrinking timeout.
    """

    def call(*arguments: P.args, **options: P.kwargs) -> T:
        """Spend the caller budget without giving a sub-operation a fresh one.

        :param arguments: Original callback positional inputs.
        :param options: Original keyword inputs, including its timeout.
        :returns: Original callback result after its deadline check.
        """
        remaining = _budget(deadline)
        requested = options.get("timeout", remaining)
        if not isinstance(requested, (int, float)) or isinstance(requested, bool):
            raise TypeError("runtime timeout is invalid")
        options["timeout"] = min(requested, remaining)
        result = callback(*arguments, **options)
        _budget(deadline)
        return result

    return call


class _NetBoxStream:
    """Keep native NetBox response reads and retry delays within one deadline."""

    def __init__(self, source: HttpStream, deadline: float) -> None:
        """Wrap one response; its caller retains context-manager ownership.

        :param source: Native response owned by the shared HTTP exchange.
        :param deadline: Original absolute monotonic deadline.
        """
        self.source = source
        self.deadline = deadline
        self.headers = source.headers

    def __enter__(self) -> Self:
        """Enter the owned response context.

        :returns: This bounded reader.
        """
        self.source.__enter__()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> bool | None:
        """Close the native response on every result, timeout or cancellation.

        :param kind: Exception type from the exchange.
        :param error: Exchange failure, if any.
        :param trace: Original exception traceback.
        :returns: Native context-manager suppression result.
        """
        return self.source.__exit__(kind, error, trace)

    def read(self, size: int) -> bytes:
        """Read bounded bytes without permitting a retry after the deadline.

        :param size: Existing shared response byte bound.
        :returns: Exact native response bytes.
        :raises RuntimeError: Read/retry would outlive the original deadline.
        """
        _budget(self.deadline)
        try:
            raw = self.source.read(size)
        except OSError:
            if _retry_delay(None, READ_ATTEMPTS - 1) >= _budget(self.deadline):
                raise _DeadlineExpired("runtime deadline expired") from None
            raise
        _budget(self.deadline)
        return raw


def _netbox_client(origin: str, auth: NetBoxAuth, deadline: float) -> NetBoxClient:
    """Use the existing authenticated client with deadline-aware native opening.

    :param origin: Active selected NetBox API origin, kept private.
    :param auth: Existing NetBox v2 credential object.
    :param deadline: Original absolute monotonic deadline.
    :returns: Existing client with its normal bounded retries and decoder.
    """

    def open_request(request: urllib.request.Request, *, timeout: float) -> HttpStream:
        """Open only the selected native request within the shared budget.

        :param request: Existing authenticated native request, kept private.
        :param timeout: Existing per-request timeout to cap by the deadline.
        :returns: Owned native stream with bounded response reading.
        """
        try:
            source = _open_without_redirects(
                request, timeout=min(timeout, _budget(deadline))
            )
        except (urllib.error.HTTPError, OSError) as error:
            status = error.code if isinstance(error, urllib.error.HTTPError) else None
            try:
                if status is None or status in TRANSIENT_STATUS:
                    retry_after = (
                        error.headers.get("Retry-After")
                        if isinstance(error, urllib.error.HTTPError)
                        else None
                    )
                    if _retry_delay(retry_after, READ_ATTEMPTS - 1) >= _budget(
                        deadline
                    ):
                        raise _DeadlineExpired("runtime deadline expired") from None
            except _DeadlineExpired:
                if isinstance(error, urllib.error.HTTPError):
                    error.close()
                raise
            raise
        return _NetBoxStream(source, deadline)

    return NetBoxClient(origin, auth, opener=open_request)


def netbox_access(
    environment: Mapping[str, str], inventory: Path | None = None, *, deadline: float
) -> dict[str, bool]:
    """Read the selected native pool and require a denied wrong-credential read.

    :param environment: Explicit own NetBox URL and File token inputs.
    :param inventory: Explicit archived inventory, or None for native discovery.
    :param deadline: Original absolute monotonic deadline.
    :returns: Authentication, denial-control and read-only cleanup outcomes.
    :raises RuntimeError: Inventory identity or credential denial cannot be proven.
    """
    from scripts.lib.ipam.runtime import selected_pool_config

    origin = required_env(environment, NETBOX_URL)
    client = _netbox_client(
        origin, NetBoxAuth.from_file(required_file(environment, NETBOX_TOKEN)), deadline
    )
    config = selected_pool_config(inventory, environment, client=client)
    if inventory is not None:
        snapshot = read_snapshot(config, client)
        for block in config.blocks:
            prefix_identity(block, snapshot)
    wrong = _netbox_client(origin, NetBoxAuth("nbt_runtime-denial.invalid"), deadline)
    try:
        wrong.request("GET", f"{PREFIXES}{config.blocks[0].prefix_id}/")
    except NetBoxError as error:
        if error.status not in (401, 403):
            raise
    else:
        raise ValueError("NetBox credential denial was not observed")
    return dict.fromkeys(SYSTEM_CHECKS, True)


def ssh_access(
    environment: Mapping[str, str],
    project: str,
    *,
    deadline: float,
    execute: Runner = run_native,
) -> dict[str, bool]:
    """Prove strict own-key SSH, expected hostname and sudo UID zero.

    :param environment: Explicit project DHCP SSH host, user and File inputs.
    :param project: Canonical project name for its existing SSH input resolver.
    :param deadline: Original absolute monotonic deadline.
    :param execute: Existing native runner; tests replace the actual SSH boundary.
    :returns: Positive read, wrong-key denial and private-copy cleanup outcomes.
    :raises ValueError: Host identity, sudo or actual authentication denial differs.
    """
    access = access_from_environment(environment, project)
    runner = _bounded(execute, deadline)
    with tempfile.TemporaryDirectory(prefix="runtime-ssh-") as directory:
        private = private_copy(access.private_key, Path(directory), "identity")
        result = run_ssh(runner, access, private, SSH_IDENTITY_COMMAND)
        observed = result.stdout.splitlines()
        if (
            result.returncode
            or result.stderr.strip()
            or len(observed) != 3
            or not hostname_matches(access.host, observed[0], observed[1])
            or observed[2] != ROOT_UID
        ):
            raise ValueError("SSH hostname or sudo identity differs")
        empty = Path(directory) / "denial-identity"
        empty.touch(mode=0o600)
        denied = run_ssh(runner, access, empty, SSH_IDENTITY_COMMAND)
        if (
            denied.returncode != SSH_AUTH_FAILURE_EXIT
            or SSH_AUTH_FAILURE_TEXT not in denied.stderr
        ):
            raise ValueError("SSH wrong-key authentication denial was not observed")
    return {
        "authenticated": True,
        "denial_control": True,
        "cleanup": not Path(directory).exists(),
    }


def verify_isolated_state_ref(
    root: Path,
    environment: Mapping[str, str],
    api: GitLabProjectApi,
    selected: str,
    default: str,
    deadline: float,
) -> None:
    """Prove a pipeline-selected state branch paired with its exact qualification SHA.

    An admitted worker (source parent_pipeline) is accepted only when its native
    admission parent is an API pipeline; its original variables are read there.

    :param root: Checkout supplying the canonical state project binding.
    :param environment: Current native runtime job and pipeline selections.
    :param api: Authenticated transport for this runtime job's project.
    :param selected: Active isolated branch selected by the native pipeline.
    :param default: Verified wildcard project reservation for the default branch.
    :param deadline: Original absolute monotonic deadline for every authority read.
    :raises CiVariableError: State selection or native proof fails, with a classified outcome.
    """
    from scripts.lib.k8s.cluster_admission_route import native_admission_parent

    try:
        source_ref = required_env(environment, "CI_COMMIT_REF_NAME")
        namespace, _, scope = source_ref.partition("/")
        sha = required_env(environment, "CI_COMMIT_SHA")
        action = required_env(environment, "CLUSTER_ACTION")
        source = environment.get(PIPELINE_SOURCE)
        if (
            source not in (PipelineSource.API, PipelineSource.PARENT_PIPELINE)
            or environment.get(COMMIT_REF_PROTECTED) != "true"
            or action not in (Action.CREATE, Action.DELETE)
            or not namespace
            or GIT_COMMIT_ID.fullmatch(sha) is None
            or selected != QUALIFICATION_STATE_PREFIX + sha[:12]
            or scope != selected
        ):
            raise CiVariableError((STATE_REF_VARIABLE,))
        pipeline_id = required_positive_integer(environment, "CI_PIPELINE_ID")
        pipeline_path = f"/pipelines/{pipeline_id}"
        pipeline = api.request(
            "GET", pipeline_path, deadline=deadline, max_attempts=GITLAB_READ_ATTEMPTS
        ).data
        target = PipelineTarget(api.project_id, source_ref, sha, PipelineSource(source))
        if (
            not isinstance(pipeline, Mapping)
            or pipeline.get("id") != pipeline_id
            or not _identity_matches(pipeline, target)
        ):
            raise CiVariableError((STATE_REF_VARIABLE,))
        variables_path = pipeline_path + "/variables"
        if source == PipelineSource.PARENT_PIPELINE:
            admitted = native_admission_parent(
                api, pipeline, deadline, max_attempts=GITLAB_READ_ATTEMPTS
            )
            if admitted is None or admitted[0].get("source") != PipelineSource.API:
                raise CiVariableError((STATE_REF_VARIABLE,))
            variables_path = f"/pipelines/{admitted[0]['id']}/variables"
        job_id = required_positive_integer(environment, "CI_JOB_ID")
        verify_native_job(
            api,
            job_id,
            RUNTIME_CI_JOB,
            pipeline,
            status=PipelineStatus.RUNNING,
            deadline=deadline,
        )
        protected_branch_commit(api, source_ref, deadline=deadline, expected_sha=sha)
        variables = api.collection(
            variables_path,
            deadline=deadline,
            max_attempts=GITLAB_READ_ATTEMPTS,
        )
        _, _, source_key = REQUEST_ENV_KEYS
        if not _expected_variables_match(
            variables,
            {STATE_REF_VARIABLE: selected, "CLUSTER_ACTION": action, source_key: sha},
            required_subset=True,
        ):
            raise CiVariableError((STATE_REF_VARIABLE,))
        state_id = runtime_targets(root, environment).state_project_id
        state_api = owned_project_api(
            environment, project_name(root), project_id=state_id
        )
        project = state_api.request(
            "GET", "", deadline=deadline, max_attempts=GITLAB_READ_ATTEMPTS
        ).data
        if (
            not isinstance(project, Mapping)
            or project.get("id") != state_id
            or project.get("default_branch") != default
            or selected == default
        ):
            raise CiVariableError((STATE_REF_VARIABLE,))
        protected_branch_commit(state_api, selected, deadline=deadline)
    except PROBE_ERRORS as error:
        raise CiVariableError((STATE_REF_VARIABLE,), failure_outcome(error)) from None


def state_access(
    environment: Mapping[str, str],
    project: str,
    state_project_id: int,
    *,
    deadline: float,
) -> dict[str, bool]:
    """Prove own GPAT access to the configured state project and selected ref.

    :param environment: Active own GPAT, GitLab API and STATE_REPOSITORY_REF inputs.
    :param project: Canonical project name selecting its own GPAT.
    :param state_project_id: Numeric target resolved from existing lifecycle CI.
    :param deadline: Original absolute monotonic deadline.
    :returns: Native project/ref read and wrong-token denial outcomes.
    :raises ValueError: State identity, ref or credential denial differs.
    """
    api = owned_project_api(environment, project, project_id=state_project_id)
    native = api.request("GET", "", deadline=deadline, max_attempts=3).data
    ref = required_env(environment, STATE_REF_VARIABLE)
    commit = api.request(
        "GET",
        "/repository/commits/" + quote(ref, safe=""),
        deadline=deadline,
        max_attempts=3,
    ).data
    if (
        not isinstance(native, Mapping)
        or native.get("id") != state_project_id
        or not isinstance(commit, Mapping)
        or not GIT_COMMIT_ID.fullmatch(str(commit.get("id", "")))
    ):
        raise ValueError("configured state project or ref identity differs")
    wrong = GitLabProjectApi(
        required_env(environment, "CI_API_V4_URL"), state_project_id, INVALID_TOKEN
    )
    try:
        wrong.request(
            "GET", "/repository/commits/" + quote(ref, safe=""), deadline=deadline
        )
    except GitLabApiError as error:
        if error.status_code not in (401, 403):
            raise
    else:
        raise ValueError("state credential denial was not observed")
    return dict.fromkeys(SYSTEM_CHECKS, True)


def _registry_access(
    environment: Mapping[str, str], project: str, name: str, deadline: float
) -> dict[str, bool]:
    """Reuse registry gates while keeping only system outcomes in this report.

    :param environment: Actual registry and own Kubernetes inputs.
    :param project: Canonical project name selecting its own Harbor account.
    :param name: Harbor or release system selected by the probe factory.
    :param deadline: Original absolute monotonic deadline.
    :returns: Existing authenticated, anonymous-control and cleanup checks.
    """
    anonymous = _bounded(anonymous_token_subject, deadline)
    if name == "harbor":
        _observation, checks, remaining = harbor_access(
            environment,
            project,
            execute=_bounded(run_command, deadline),
            verify=_bounded(verify_registry_account, deadline),
            anonymous=anonymous,
        )
    else:
        _observation, checks, remaining = pull_secret_access(
            environment,
            verify=_bounded(verify_registry_pull, deadline),
            anonymous=anonymous,
        )
    return {
        "authenticated": checks["entrypoint"] and checks["readback"],
        "denial_control": checks["negative_path"],
        "cleanup": checks["cleanup"] and not remaining,
    }


def system_access(
    probes: Mapping[str, SystemProbe], *, deadline: float
) -> tuple[dict[str, object], dict[str, bool], list[str]]:
    """Run every required independent system read concurrently under one budget.

    :param probes: Exactly the five configured production probes or test boundaries.
    :param deadline: Original absolute monotonic deadline shared by every operation.
    :returns: System outcomes, meaningful smoke checks and unclean system labels.
    :raises ValueError: A required system branch is missing or unexpected.
    """
    if set(probes) != set(SYSTEM_NAMES):
        raise ValueError("the runtime system proof set is incomplete")
    observations: dict[str, object] = {}
    results: dict[str, Mapping[str, bool]] = {}
    with ThreadPoolExecutor(max_workers=len(SYSTEM_NAMES)) as executor:
        futures = {executor.submit(probe): name for name, probe in probes.items()}
        try:
            for future in as_completed(futures, timeout=_budget(deadline)):
                name = futures[future]
                try:
                    proof = future.result()
                    _budget(deadline)
                    passed = all(proof.get(key) is True for key in SYSTEM_CHECKS)
                    results[name] = {
                        key: proof.get(key) is True for key in SYSTEM_CHECKS
                    }
                    observations[name] = {
                        "outcome": Outcome.VERIFIED if passed else Outcome.CONTRACT,
                        **results[name],
                    }
                except PROBE_ERRORS as error:
                    outcome = (
                        failure_outcome(error)
                        if time.monotonic() < deadline
                        else Outcome.TIMEOUT
                    )
                    observations[name] = {"outcome": outcome}
        except TimeoutError:
            for future, name in futures.items():
                if name not in observations:
                    future.cancel()
                    observations[name] = {"outcome": Outcome.TIMEOUT}
    complete = len(results) == len(SYSTEM_NAMES)
    checks = {
        "entrypoint": complete
        and all(row.get("authenticated") is True for row in results.values()),
        "negative_path": complete
        and all(row.get("denial_control") is True for row in results.values()),
        "readback": complete
        and all(
            all(row.get(key) is True for key in SYSTEM_CHECKS)
            for row in results.values()
        ),
        "cleanup": complete
        and all(row.get("cleanup") is True for row in results.values()),
    }
    remaining = [
        "runtime-credentials/" + name
        for name, row in results.items()
        if row.get("cleanup") is not True
    ]
    return {"systems": observations}, checks, remaining


def _system_probes(
    root: Path, environment: Mapping[str, str], deadline: float
) -> dict[str, SystemProbe]:
    """Validate required active inputs before constructing independent live reads.

    :param root: Checkout supplying the existing lifecycle targets and project name.
    :param environment: Actual own job inputs, never persisted.
    :param deadline: Original absolute monotonic deadline.
    :returns: Exactly one probe per required system.
    """
    from scripts.lib.ci_variables import variable_rules

    project = project_name(root)
    for key, rule in variable_rules(root, environment).items():
        if rule.required and not rule.allow_empty:
            required_file(
                environment, key
            ) if rule.storage_type == "file" else required_env(environment, key)
    targets = runtime_targets(root, environment)
    return {
        "netbox": lambda: netbox_access(
            environment, targets.inventory, deadline=deadline
        ),
        "ssh": lambda: ssh_access(environment, project, deadline=deadline),
        "harbor": lambda: _registry_access(environment, project, "harbor", deadline),
        "release": lambda: _registry_access(environment, project, "release", deadline),
        "state": lambda: state_access(
            environment, project, targets.state_project_id, deadline=deadline
        ),
    }


def publish_runtime_ci(
    root: Path,
    environment: Mapping[str, str],
    output: Path,
    name: str,
    *,
    resolve_identity: Callable[..., tuple[RunIdentity, str]] | None = None,
    scan: Callable[[Path], tuple[bool, int]] | None = None,
) -> dict[str, object]:
    """Publish the registered actual-job runtime proof with safe observations only.

    :param root: Native checked-out project source and approved smoke inventory.
    :param environment: Actual native job inputs; CI_JOB_NAME must match name.
    :param output: Owned sanitized observation directory.
    :param name: One of the two registered runtime gates.
    :param resolve_identity: Existing native identity boundary; tests may replace it.
    :param scan: Existing evidence scanner; tests may replace it.
    :returns: Exact-job smoke record; failed probes remain release blocking.
    :raises ValueError: The native job or inventory binding is invalid.
    """
    if name not in RUNTIME_JOBS:
        raise ValueError("unknown runtime gate")
    started = time.monotonic()
    job = registered_job(root, environment, name, resolve_identity=resolve_identity)
    seconds = registered_timeout(root, environment, name)
    if name == RUNTIME_CI_JOB:
        seconds = min(
            seconds,
            required_positive_integer(
                environment, ci_key(job.project, "CI_VARIABLE_TIMEOUT_SECONDS")
            ),
        )
    deadline = started + seconds
    remaining: list[str] = []
    try:
        with recoverable_signals():
            if name == RUNTIME_CI_JOB:
                observation = verify_project_environment(
                    root,
                    environment,
                    deadline=deadline,
                    state_ref_override=partial(
                        verify_isolated_state_ref, root, environment
                    ),
                )
                foreign = foreign_consumption(root)
                if foreign:
                    raise CiVariableError(foreign)
                rows = observation["keys"]
                verified = [
                    row for row in rows.values() if row["outcome"] == Outcome.VERIFIED
                ]
                accepted = bool(verified) and all(
                    row["outcome"] in (Outcome.VERIFIED, Outcome.OMITTED)
                    for row in rows.values()
                )
                checks = {
                    "entrypoint": accepted,
                    "negative_path": bool(verified)
                    and all(row.get("denial_control") is True for row in verified),
                    "readback": accepted,
                    "cleanup": not remaining,
                }
            elif name == ALL_SECRETS_JOB:
                observation, checks, remaining = system_access(
                    _system_probes(root, environment, deadline), deadline=deadline
                )
    except PROBE_ERRORS as error:
        names = error.keys if isinstance(error, CiVariableError) else ()
        observation = {
            "keys": {key: {"outcome": failure_outcome(error)} for key in names},
            "outcome": failure_outcome(error),
        }
        checks = dict.fromkeys(PROBE_CHECKS, False)
    return publish_registered_record(
        root,
        environment,
        job,
        output,
        observation,
        checks,
        remaining_resources=remaining,
        scan=scan,
    )
