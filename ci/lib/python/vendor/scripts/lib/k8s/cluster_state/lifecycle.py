"""Qualify original-state recovery with run-owned Pods and synthetic installer files.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import CompletedProcess
from types import TracebackType
from typing import Self
from urllib.parse import urlencode

from scripts.lib.dns.dns_pipeline import PipelineStatus
from scripts.lib.gitlab_api import GitLabProjectApi, decode_json
from scripts.lib.ocp.installer_observation import _time
from scripts.lib.project_config import (
    WORKSPACE_STORAGE_CLASS,
    OperationLimits,
    ci_key,
    project_name,
    read_yaml,
    required_env,
    required_positive_integer,
    resolve_dev_cluster_name,
)
from scripts.lib.smoke.smoke_contract import EVIDENCE_SCAN_TIMEOUT
from scripts.lib.smoke.toolbox_smoke import (
    CHECKS,
    _static_inventory,
    make_smoke_record,
    write_smoke,
)
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_install import ssh_keygen_readback
from scripts.lib.toolbox.toolbox_manifest import verify_commands
from scripts.lib.toolbox.toolbox_openshift import _scan, resolve_run_identity
from scripts.lib.toolbox.toolbox_openshift_provider import oc
from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command
from scripts.lib.toolbox.toolbox_promotion import project_api

from ..cluster_workspace import (
    WorkspaceDocuments,
    WorkspaceError,
    read_documents,
    render_probe,
    storage_matches,
)
from ..cluster_workspace.configuration import _require_mount_policy
from .backend import StateRepository, credential_fingerprints
from .contracts import (
    INSTALLER_KUBECONFIG_PATH,
    LIFECYCLE_STATE_SCHEMA_VERSION,
    STATE_FAILURES,
    STATE_JOB,
    ClusterCredentials,
    CredentialOutcome,
    CredentialReceipt,
    OperationAllocation,
    OperationBudget,
    StateConflict,
    StateError,
    StateManifest,
    StateSnapshot,
    StorageIdentity,
    validate_manifest,
)
from .credentials import NativeKeyTools, validate_credential_pair
from .workspace import capture_manifest, operation_lock, verify_workspace


@dataclass(frozen=True, slots=True)
class StateRun:
    """Carry one resolved CI identity and deadline into qualification."""

    root: Path
    workspace: Path
    namespace: str
    kubeconfig: Path
    output: Path
    run_id: str
    image: str
    registry_secret: str
    pod_name: str
    state_project_id: int
    state_ref: str
    api_origin: str
    token: str = field(repr=False)
    deadline: float
    deadline_epoch: float
    environment: Mapping[str, str] = field(repr=False)
    limits: OperationLimits = field(kw_only=True)


def project_state_repository(
    root: Path,
    api_origin: str,
    project_id: int,
    token: str,
    ref: str,
    deadline: float,
) -> StateRepository:
    """Construct the state backend for one project and ref with the checkout schemas.

    :param root: Source checkout holding the manifest and deployment schemas.
    :param api_origin: GitLab API v4 URL.
    :param project_id: State project ID.
    :param token: GitLab credential contents.
    :param ref: State project branch.
    :param deadline: Absolute monotonic deadline for every backend call.
    :returns: One explicit project/ref backend.
    """
    return StateRepository(
        GitLabProjectApi(api_origin, project_id, token),
        ref,
        schema=decode_json(
            (root / "schemas/installer-state-manifest.schema.json").read_bytes()
        ),
        spec_schema=decode_json((root / "spec.schema").read_bytes()),
        deadline=deadline,
    )


def state_repository(config: StateRun) -> StateRepository:
    """Construct the existing project-bound transport from already resolved inputs.

    :param config: Captured job configuration, including its existing File credential.
    :returns: One explicit project/ref backend with the same operation deadline.
    """
    from scripts.lib.k8s.cluster_admission_route import authenticated_admission_claim

    repository = project_state_repository(
        config.root,
        config.api_origin,
        config.state_project_id,
        config.token,
        config.state_ref,
        config.deadline,
    )
    admission = authenticated_admission_claim(
        config.root, config.environment, config.deadline
    )
    if admission is not None:
        receipt, path, content, commit = admission
        repository.bind_admission_claim(receipt["cluster"], path, content, commit)
    return repository


@dataclass
class PhaseAccounting:
    """Keep one phase's mutable elapsed-time accounting bound to its callbacks.

    :param budget: Shared original operation budget.
    :param started: Monotonic start of this phase.
    :param combined_at_start: Combined work consumed before this phase.
    """

    budget: OperationBudget
    started: float
    combined_at_start: float
    noncombined_used: float = field(default=0, init=False)

    def refresh(self) -> None:
        """Charge elapsed work except the measured create and no-op allocations."""
        self.budget.combined_used = (
            self.combined_at_start
            + self.budget.now()
            - self.started
            - self.noncombined_used
        )


def restore_operation_budget(
    snapshot: StateSnapshot,
    environment: Mapping[str, str],
    *,
    limits: OperationLimits,
    run_id: str,
    deadline_epoch: int,
    started: float,
    deadline: float | None = None,
    now: Callable[[], float] = time.monotonic,
    epoch: Callable[[], float] = time.time,
) -> OperationBudget:
    """Recover persisted consumption using the checkpoint writer's native completion.

    :param snapshot: Latest schema-validated durable state generation.
    :param environment: Current project, pipeline, source and existing File credential.
    :param limits: Explicit immutable limits selected for the original operation.
    :param run_id: Logical operation identity, unchanged across native jobs.
    :param deadline_epoch: Original operation deadline supplied to this consumer.
    :param started: Consumer start; state reads also consume its combined allocation.
    :param deadline: Existing tighter native execution cap, when supplied.
    :param now: Monotonic clock for bounded client calls and local accounting.
    :param epoch: UTC clock for the unchanged operation deadline.
    :returns: Restored budget; a completed failed job never proves acceptance.
    :raises StateError: Original identity, completion or accounting cannot be verified.
    """
    try:
        provisional = OperationBudget(deadline_epoch, now, epoch, limits=limits)
        provisional.start()
        document = snapshot.manifest.document
        operation, run, identity = (
            document["operation"],
            document["run"],
            document["identity"],
        )
        source = required_env(environment, "CI_COMMIT_SHA")
        pipeline_id = required_env(environment, "CI_PIPELINE_ID")
        if (
            operation["deadlineEpoch"] != deadline_epoch
            or operation["sourceCommit"] != source
            or run["runID"] != run_id
            or run["pipelineID"] != pipeline_id
        ):
            raise StateError("operation checkpoint source, run or deadline differs")
        # The validated counters bound even the native completion lookup. Its final
        # elapsed charge is known only after the authoritative producer read-back.
        provisional.combined_used = operation["combinedUsedSeconds"]
        provisional.noop_used = operation["noopUsedSeconds"]
        lookup_deadline = min(
            provisional.deadline
            if deadline is None
            else min(provisional.deadline, deadline),
            now() + provisional.remaining(OperationAllocation.COMBINED),
        )
        api = project_api(environment)
        project = api.request("GET", "", deadline=lookup_deadline).data
        if (
            not isinstance(project, Mapping)
            or project.get("id") != api.project_id
            or project.get("path_with_namespace")
            != required_env(environment, "CI_PROJECT_PATH")
        ):
            raise StateError("operation producer project identity differs")
        job = api.request("GET", "/jobs/" + run["jobID"], deadline=lookup_deadline).data
        if not isinstance(job, Mapping):
            raise StateError("operation producer job read-back is malformed")
        pipeline, commit = job.get("pipeline"), job.get("commit")
        if (
            str(job.get("id")) != run["jobID"]
            or not isinstance(pipeline, Mapping)
            or str(pipeline.get("id")) != pipeline_id
            or pipeline.get("project_id") != api.project_id
            or pipeline.get("sha") != source
            or not isinstance(commit, Mapping)
            or commit.get("id") != source
            or job.get("status")
            not in (
                PipelineStatus.SUCCESS,
                PipelineStatus.FAILED,
                PipelineStatus.CANCELED,
            )
        ):
            raise StateError("operation producer job identity or completion differs")
        budget = OperationBudget.from_checkpoint(
            snapshot.manifest,
            limits=limits,
            expected_binding={
                "sourceCommit": source,
                "runID": run_id,
                "pipelineID": pipeline_id,
                "jobID": run["jobID"],
                "clusterFQDN": identity["clusterFQDN"],
                "inputFingerprint": identity["inputFingerprint"],
                "infrastructureID": identity["infrastructureID"],
                "stateGeneration": snapshot.manifest.generation,
            },
            deadline_epoch=deadline_epoch,
            completed_at_epoch=_time(job.get("finished_at")),
            now=now,
            epoch=epoch,
        )
        budget.combined_used += now() - started
        budget.remaining(OperationAllocation.COMBINED)
        return budget
    except StateError:
        raise
    except STATE_FAILURES:
        raise StateError(
            "operation producer completion could not be verified"
        ) from None


def checkpoint_operation_budget(
    repository: StateRepository,
    previous: StateSnapshot,
    budget: OperationBudget,
    run: Mapping[str, str],
    *,
    source_commit: str,
) -> StateSnapshot:
    """Persist the current writer before work without changing retained inventory.

    :param repository: Existing generation-checked state backend.
    :param previous: Exact accepted predecessor, including original workspace files.
    :param budget: Restored consumption under the unchanged original deadline.
    :param run: Same logical run, with the actual current native writer job.
    :param source_commit: Current operation source, separate from original assets.
    :returns: Independently read-back accounting checkpoint; no success is implied.
    """
    repository.deadline = min(
        repository.deadline,
        budget.deadline,
        budget.now() + budget.remaining(OperationAllocation.COMBINED),
    )
    document = previous.manifest.document
    document.update(
        schemaVersion=LIFECYCLE_STATE_SCHEMA_VERSION,
        generation=previous.manifest.generation + 1,
        previousGeneration=previous.manifest.generation,
        previousCommit=previous.commit,
        run=dict(run),
        operation=budget.checkpoint(
            source_commit, active_allocation=OperationAllocation.COMBINED
        ),
    )
    desired = validate_manifest(
        document, schema=repository.schema, spec_schema=repository.spec_schema
    )
    return repository.checkpoint(desired, previous).snapshot


def synthetic_worker(
    role: str,
    mount: Path,
    payload: Mapping[str, object],
    *,
    checkpoint_exit: Callable[[StateManifest], None] | None = None,
) -> StateManifest:
    """Create or independently recover only one explicitly synthetic run identity.

    :param role: Writer or reader qualification role.
    :param mount: Original retained PVC mounted in this fresh Pod.
    :param payload: Private stdin inputs; token remains process-local.
    :param checkpoint_exit: Optional writer crash adapter, called while its lock is held.
    :returns: Verified manifest; the writer adapter crashes after printing it.
    :raises StateError: Identity, checkpoint, inventory or original storage differs.
    """
    root = Path(__file__).resolve().parents[4]
    remaining = float(payload["deadlineEpoch"]) - time.time()
    if role not in ("writer", "reader") or remaining <= 0:
        raise StateError("state worker role or deadline is invalid")
    repo = StateRepository(
        GitLabProjectApi(
            str(payload["origin"]), int(payload["projectID"]), str(payload["token"])
        ),
        str(payload["ref"]),
        schema=decode_json(
            (root / "schemas/installer-state-manifest.schema.json").read_bytes()
        ),
        spec_schema=decode_json((root / "spec.schema").read_bytes()),
        deadline=time.monotonic() + remaining,
    )
    fqdn = str(payload["fqdn"])
    relative = "clusters/" + fqdn
    if (
        not fqdn.startswith("state-probe-")
        or payload["run"]["runID"] != payload["runID"]
    ):
        raise StateError("state worker is not a run-owned synthetic identity")
    storage = StorageIdentity(str(payload["claimUID"]), str(payload["volumeUID"]))
    directory = mount / relative
    repo._path(fqdn)
    if mount.is_symlink() or not mount.is_dir() or directory.parent.is_symlink():
        raise StateError("synthetic worker original mount is invalid")
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with operation_lock(directory):
        snapshot = repo.read(fqdn)
        if role == "writer":
            if snapshot is not None or directory.exists():
                raise StateConflict("synthetic writer identity already exists")
            directory.mkdir(mode=0o700)
            (directory / ".state-probe-owner").write_text(str(payload["runID"]) + "\n")
            (directory / "tools").mkdir(mode=0o700)
            (directory / "auth").mkdir(mode=0o700)
            installer = b"synthetic installer; never execute\n"
            (directory / "tools/openshift-install").write_bytes(installer)
            (directory / "tools/openshift-install").chmod(0o700)
            identity = dict(payload["identity"])
            identity["installer"] = {
                "sha256": hashlib.sha256(installer).hexdigest(),
                "version": "synthetic-state-verification",
                "releaseImage": "synthetic-state-verification",
            }
            identity["infrastructureID"] = (
                "synthetic-" + hashlib.sha256(fqdn.encode()).hexdigest()[:16]
            )
            for name, data in (
                ("selected-infrastructure.json", identity),
                (
                    "metadata.json",
                    {
                        "clusterName": identity["clusterName"],
                        "infraID": identity["infrastructureID"],
                    },
                ),
            ):
                (directory / name).write_text(json.dumps(data, sort_keys=True) + "\n")
            (directory / INSTALLER_KUBECONFIG_PATH).write_text(
                "synthetic inert kubeconfig; no credentials\n"
            )
            (directory / ".openshift_install_state.json").write_text(
                '{"synthetic":true}\n'
            )
            manifest = capture_manifest(
                mount,
                relative,
                identity,
                storage,
                payload["run"],
                generation=1,
                previous_generation=0,
                previous_commit=None,
                dependencies=(),
                operation_result="created",
                schema=repo.schema,
                spec_schema=repo.spec_schema,
            )
            receipt = repo.checkpoint(manifest, None)
            if not receipt.changed or repo.checkpoint(manifest, None).changed:
                raise StateError("state checkpoint idempotency differs")
            if checkpoint_exit is not None:
                checkpoint_exit(receipt.snapshot.manifest)
            return receipt.snapshot.manifest
        if snapshot is None:
            raise StateError("original synthetic generation is missing")
        verify_workspace(mount, snapshot.manifest, storage)
        return snapshot.manifest


class StateQualification:
    """Reuse the native workspace probe template for bounded recovery evidence."""

    def __init__(self, config: StateRun, execute: Callable = run_command) -> None:
        """Keep execution injectable while retaining one immutable operation scope.

        :param config: Already resolved authoritative CI job inputs.
        :param execute: Existing bounded native process owner or isolated test double.
        """
        self.config = config
        self.execute = execute
        self._repository: StateRepository | None = None
        self._documents: WorkspaceDocuments | None = None
        self.jobs: list[tuple[str, str]] = []
        self.pending_jobs: set[str] = set()
        self.snapshot: StateSnapshot | None = None
        self.access_originals: ClusterCredentials | None = None
        self.access_receipt: CredentialReceipt | None = None
        self.access_pending = False
        self.default_repository: StateRepository | None = None
        self.initial_default_commit: str | None = None
        self.final_default_commit: str | None = None
        self.initial_ref_commit: str | None = None
        self.directory: Path | None = None
        self.source: Path | None = None
        self.mount: Path | None = None
        self.storage: StorageIdentity | None = None
        self.fqdn: str | None = None
        self.lock_existed = True
        self.cleanup_deadline: float | None = None
        self.cleanup_errors: tuple[str, ...] = ()
        self.cleaned = False
        self.initial_project: Mapping[str, object] | None = None
        self.initial_blobs: dict[str, str] | None = None
        self.directory_owned = False
        self.receipts: list[dict[str, object]] = []
        self.checks = dict.fromkeys(CHECKS, False)
        self.tool_receipt: dict[str, object] = {}
        self.retention_receipt: dict[str, object] = {}

    @property
    def repository(self) -> StateRepository:
        """Open the selected state backend only when active work first needs it."""
        if self._repository is None:
            self._repository = state_repository(self.config)
        return self._repository

    @property
    def documents(self) -> WorkspaceDocuments:
        """Read workspace inputs lazily, outside construction and import."""
        if self._documents is None:
            self._documents = read_documents(
                self.config.workspace,
                self.config.workspace.with_name("runner-values.yaml"),
                self.config.workspace.with_name("workspace-probe.yaml"),
                storage_class=required_env(
                    self.config.environment,
                    ci_key(project_name(self.config.root), WORKSPACE_STORAGE_CLASS),
                ),
            )
        return self._documents

    def __enter__(self) -> Self:
        """Own cleanup before active work can create any external resource."""
        return self

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        _error: BaseException | None,
        _traceback: TracebackType | None,
    ) -> bool:
        """Finish bounded cleanup and preserve interruption after one cleanup retry."""
        interruption: BaseException | None = None
        try:
            self.cleaned = self.cleanup()
        except (KeyboardInterrupt, SystemExit) as error:
            interruption = error
            self.cleaned = self.cleanup()
        if interruption is not None:
            raise interruption
        return False

    def _bounded_key_command(
        self, arguments: Sequence[str], *, timeout: int
    ) -> CompletedProcess[str]:
        """Keep shared key generation and probes inside the original operation budget.

        :param arguments: Shared helper's native argument vector.
        :param timeout: Helper's existing per-command duration cap in seconds.
        :returns: Native result within the smaller remaining operation budget.
        :raises StateError: The original operation deadline has expired.
        :raises RuntimeError: Native execution fails or times out.
        """
        remaining = min(timeout, math.floor(self.config.deadline - time.monotonic()))
        if remaining <= 0:
            raise StateError("state key operation deadline expired")
        return self.execute(arguments, timeout=remaining)

    def observe_tools(self) -> None:
        """Read the registered tools and execute their real bounded version commands."""
        required = _static_inventory(
            read_yaml(self.config.root / "inventory/ci/smoke-tests.yaml"), STATE_JOB
        )
        observed = {name: shutil.which(name) for name in required}
        verify_commands(
            required, tuple(name for name, path in observed.items() if path)
        )
        arguments = {
            "oc": ("version", "--client"),
            "gitleaks": ("version",),
            "openssl": ("version",),
        }
        versions = {}
        for name in required:
            remaining = min(30, math.floor(self.config.deadline - time.monotonic()))
            if remaining <= 0:
                raise StateError("state toolbox observation deadline expired")
            if name == "ssh-keygen":
                versions[name] = ssh_keygen_readback(execute=self._bounded_key_command)
                continue
            result = self.execute(
                (observed[name], *arguments.get(name, ("--version",))),
                timeout=remaining,
            )
            lines = result.stdout.strip().splitlines()
            if not lines:
                raise StateError("state toolbox version observation is empty")
            versions[name] = lines[0][:300]
        self.tool_receipt = {
            "required": required,
            "observed": observed,
            "versions": versions,
        }
        self.checks["tools"] = set(versions) == set(required)

    def repository_blobs(self) -> dict[str, str]:
        """Read immutable blob identities for retained unrelated repository content."""
        if self.repository._project().get("empty_repo") is True:
            return {}
        entries = self.repository.api.collection(
            "/repository/tree?"
            + urlencode({"ref": self.config.state_ref, "recursive": "true"}),
            deadline=self.repository.deadline,
            max_attempts=3,
        )
        return {
            entry["path"]: entry["id"] for entry in entries if entry["type"] == "blob"
        }

    def command(
        self, *arguments: str, private: str | None = None, cleaning: bool = False
    ) -> str:
        """Run one explicitly bound oc call without logging private inputs/output."""
        if cleaning and self.cleanup_deadline is None:
            self.cleanup_deadline = time.monotonic() + 60
        deadline = self.cleanup_deadline if cleaning else self.config.deadline
        remaining = min(60, math.floor(deadline - time.monotonic()))
        if remaining <= 0:
            raise StateError("state qualification deadline expired")
        return self.execute(
            oc(self.config.kubeconfig, *arguments),
            input_text=private,
            timeout=remaining,
        ).stdout

    def get(
        self,
        kind: str,
        name: str,
        *,
        namespaced: bool = True,
        cleaning: bool = False,
        optional: bool = False,
    ) -> dict[str, object] | None:
        """Read a strict native object while keeping raw job environment private."""
        args = ("-n", self.config.namespace) if namespaced else ()
        selection = ("--ignore-not-found",) if optional else ()
        raw = self.command(
            *args, "get", kind, name, *selection, "-o", "json", cleaning=cleaning
        )
        if optional and not raw.strip():
            return None
        value = decode_json(raw)
        if not isinstance(value, dict):
            raise StateError("state native read-back is not an object")
        return value

    def observe_storage(self, *, cleaning: bool = False) -> StorageIdentity:
        """Reuse accepted workspace ownership/binding checks before every worker."""
        desired = self.documents.workspace
        pvc = self.get("pvc", str(desired["metadata"]["name"]), cleaning=cleaning)
        pv = self.get(
            "pv", str(pvc["spec"]["volumeName"]), namespaced=False, cleaning=cleaning
        )
        storage_class = self.get(
            "storageclass",
            str(pvc["spec"]["storageClassName"]),
            namespaced=False,
            cleaning=cleaning,
        )
        storage_matches(pvc, pv, storage_class, desired, self.config.namespace)
        observed = StorageIdentity(pvc["metadata"]["uid"], pv["metadata"]["uid"])
        if self.storage is not None and observed != self.storage:
            raise StateError("original state storage identity changed")
        return observed

    def _source_snapshot(
        self, mount: Path, *, extra_files: tuple[str, ...] = ()
    ) -> Path:
        """Copy project source and selected public worker dependencies.

        :param mount: Verified existing workspace mount.
        :param extra_files: Additional unchanged project files required by a worker.
        :returns: Run-owned source projection, also retained in ``self.source``.
        """
        parent = mount / ".state-qualification" / self.config.run_id
        if parent.parent.is_symlink() or parent.is_symlink():
            raise StateError("state qualification source parent is unsafe")
        if parent.exists() or parent.is_symlink():
            raise StateError("state qualification source identity already exists")
        source = parent / "source"
        self.source = source
        try:
            parent.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            self.source = None
            raise
        source.mkdir(mode=0o700)
        shutil.copytree(
            self.config.root / "scripts",
            source / "scripts",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        for relative in (
            "spec.schema",
            "schemas/installer-state-manifest.schema.json",
            *extra_files,
        ):
            destination = source / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.config.root / relative, destination)
        return source

    def _pod(
        self, role: str, parent: Mapping[str, object], mount: Path, source: Path
    ) -> tuple[str, str]:
        """Render the existing template without remoding original retained files."""
        suffix = hashlib.sha256((self.config.run_id + role).encode()).hexdigest()[:12]
        name = "state-" + role + "-" + suffix
        spec = parent["spec"]
        build = next(item for item in spec["containers"] if item["name"] == "build")
        requests = build.get("resources", {}).get("requests", {})
        parameters = {
            "PROBE_JOB_NAME": name,
            "PROBE_NAMESPACE": self.config.namespace,
            "PROBE_RUN_ID": self.config.run_id,
            "PROBE_SERVICE_ACCOUNT": spec["serviceAccountName"],
            "PROBE_REGISTRY_SECRET": self.config.registry_secret,
            "PROBE_IMAGE": self.config.image,
            "PROBE_ROLE": role,
            "PROBE_DEADLINE_EPOCH": str(math.floor(self.config.deadline_epoch)),
            "PROBE_SOURCE_COMMIT": required_env(
                self.config.environment, "CI_COMMIT_SHA"
            ),
            "PROBE_CPU_REQUEST": str(requests.get("cpu", "0")),
            "PROBE_MEMORY_REQUEST": str(requests.get("memory", "0")),
            "WORKSPACE_MOUNT": str(mount),
            "WORKSPACE_CLAIM": self.documents.workspace["metadata"]["name"],
        }
        native = render_probe(self.documents.probe_template, parameters)
        for metadata in (native["metadata"], native["spec"]["template"]["metadata"]):
            metadata["labels"]["embedings.ai/managed-by"] = "cluster-state-verify"
        worker_spec = native["spec"]["template"]["spec"]
        container = worker_spec["containers"][0]
        container["command"], container["args"], container["workingDir"] = (
            ["sleep"],
            ["600"],
            str(source),
        )
        if self.get("job", name, optional=True) is not None:
            raise StateError("state probe Job name already exists")
        self.pending_jobs.add(name)
        created = decode_json(
            self.command(
                "-n",
                self.config.namespace,
                "create",
                "-f",
                "-",
                "-o",
                "json",
                private=json.dumps(native),
            )
        )
        uid = created["metadata"]["uid"]
        self.jobs.append((name, uid))
        self.pending_jobs.remove(name)
        try:
            _require_mount_policy(created["spec"]["template"]["spec"], "state Job")
        except WorkspaceError:
            raise StateError("state probe Job mount policy differs") from None
        until = min(self.config.deadline, time.monotonic() + 45)
        pods = []
        while time.monotonic() < until:
            pods = decode_json(
                self.command(
                    "-n",
                    self.config.namespace,
                    "get",
                    "pods",
                    "-l",
                    "job-name=" + name,
                    "-o",
                    "json",
                )
            )["items"]
            if pods:
                break
            time.sleep(min(1, max(0, until - time.monotonic())))
        if len(pods) != 1:
            raise StateError("state probe Pod identity is ambiguous")
        pod_name = pods[0]["metadata"]["name"]
        self.command(
            "-n",
            self.config.namespace,
            "wait",
            "--for=condition=Ready",
            "pod/" + pod_name,
            "--timeout=45s",
        )
        pod = self.get("pod", pod_name)
        try:
            _require_mount_policy(pod["spec"], "state Pod")
        except WorkspaceError:
            raise StateError("state probe Pod mount policy differs") from None
        if not any(
            owner.get("uid") == uid
            for owner in pod["metadata"].get("ownerReferences", [])
        ):
            raise StateError("state probe Pod ownership differs")
        image_ids = pod["status"]["containerStatuses"]
        if (
            len(image_ids) != 1
            or image_ids[0]["imageID"].rsplit("@", 1)[-1]
            != self.config.image.rsplit("@", 1)[-1]
        ):
            raise StateError("state probe image digest differs")
        self.receipts.append(
            {
                "role": role,
                "pod_uid": pod["metadata"]["uid"],
                "job_uid": uid,
                "node": pod["spec"]["nodeName"],
                "image_digest": image_ids[0]["imageID"].rsplit("@", 1)[-1],
            }
        )
        return name, pod["metadata"]["name"]

    def _delete_job(self, name: str, uid: str, *, cleaning: bool = False) -> None:
        """Delete only an observed run-owned native Job using its UID precondition."""
        current = self.get("job", name, cleaning=cleaning, optional=True)
        if current is not None and (
            current["metadata"]["uid"] != uid
            or current["metadata"]["labels"].get("embedings.ai/run-id")
            != self.config.run_id
            or current["metadata"]["labels"].get("embedings.ai/managed-by")
            != "cluster-state-verify"
        ):
            raise StateError("state probe cleanup ownership differs")
        endpoint = (
            "/apis/batch/v1/namespaces/" + self.config.namespace + "/jobs/" + name
        )
        if current is not None:
            self.command(
                "delete",
                "--raw",
                endpoint,
                "-f",
                "-",
                private=json.dumps(
                    {
                        "apiVersion": "v1",
                        "kind": "DeleteOptions",
                        "gracePeriodSeconds": 0,
                        "propagationPolicy": "Foreground",
                        "preconditions": {"uid": uid},
                    }
                ),
                cleaning=cleaning,
            )
            self.command(
                "-n",
                self.config.namespace,
                "wait",
                "--for=delete",
                "job/" + name,
                "--timeout=45s",
                cleaning=cleaning,
            )
        remaining = decode_json(
            self.command(
                "-n",
                self.config.namespace,
                "get",
                "pods",
                "-l",
                "job-name=" + name,
                "-o",
                "json",
                cleaning=cleaning,
            )
        )["items"]
        if remaining:
            raise StateError("state probe Pods remain after cleanup")
        self.jobs.remove((name, uid))

    def _default_fixture_absence(self) -> str:
        """Read one default-branch head and reject this run's synthetic state there.

        :returns: Independently verified default head, allowing unrelated commits.
        :raises StateError: Default identity or synthetic-state absence is unproven.
        """
        if self.default_repository is None or self.fqdn is None:
            raise StateError("default state fixture identity is incomplete")
        commit = self.default_repository._pin_access_ref()
        if (
            commit is None
            or self.default_repository.read_at(self.fqdn, commit) is not None
        ):
            raise StateError("synthetic manifest is present on the default branch")
        access = self.default_repository.read_credential_receipt(
            self.fqdn, commit=commit
        )
        if (
            access.state_commit is not None
            or access.credentials != ClusterCredentials()
        ):
            raise StateError("synthetic access is present on the default branch")
        return commit

    def _retire_access_fixture(self) -> bool:
        """Reconcile only this run's access files while its cluster lock is held.

        :returns: Whether exact-original retirement needed a commit.
        :raises StateError: Ownership, originals or independent absence is unproven.
        :raises StateConflict: The selected manifest or access originals changed.
        """
        if self.snapshot is None or self.fqdn is None or self.access_originals is None:
            raise StateError("synthetic access cleanup ownership is incomplete")
        document = self.snapshot.manifest.document
        if (
            self.snapshot.manifest.fqdn != self.fqdn
            or document["run"]["runID"] != self.config.run_id
            or document["identity"]["sourceCommit"]
            != required_env(self.config.environment, "CI_COMMIT_SHA")
            or self.repository.read(self.fqdn) != self.snapshot
        ):
            raise StateConflict("synthetic access cleanup generation differs")
        current = self.repository.read_credential_receipt(self.fqdn)
        if current.generation_commit != self.snapshot.commit:
            raise StateConflict("synthetic access cleanup manifest differs")
        changed = False
        if current.state_commit is not None:
            if current.credentials != self.access_originals:
                raise StateConflict("synthetic access cleanup originals differ")
            changed = self.repository.retire_credentials(
                self.fqdn,
                self.access_receipt or current,
                expected_state=self.snapshot,
            )
        after = self.repository.read_credential_receipt(self.fqdn)
        if (
            after.state_commit is not None
            or after.credentials != ClusterCredentials()
            or after.generation_commit != self.snapshot.commit
        ):
            raise StateError("synthetic access cleanup absence is unproven")
        self.access_pending = False
        return changed

    def _qualify_access(self) -> dict[str, object]:
        """Prove the production triplet round-trip under the existing cluster lock.

        :returns: Immutable publication, digest, history and no-write observations.
        :raises StateError: A production receipt, key identity or cleanup differs.
        :raises StateConflict: The selected original generation or files changed.
        """
        if self.snapshot is None or self.fqdn is None or self.directory is None:
            raise StateError("synthetic access qualification has no original owner")
        absent = self.repository.read_credential_receipt(self.fqdn)
        if (
            absent.state_commit is not None
            or absent.credentials != ClusterCredentials()
            or absent.generation_commit != self.snapshot.commit
        ):
            raise StateConflict("synthetic access qualification identity is owned")
        with tempfile.TemporaryDirectory(prefix="state-access-") as temporary:
            directory = Path(temporary)
            key_tools = NativeKeyTools(directory, self._bounded_key_command)
            private, public = key_tools.generate()
            originals = ClusterCredentials(
                private,
                public,
                (self.directory / INSTALLER_KUBECONFIG_PATH).read_bytes(),
            )
            validate_credential_pair(originals, key_tools=key_tools)
            # Register ownership before a possibly committed uncertain response.
            self.access_originals = originals
            self.access_pending = True
            published = self.repository.store_credentials(self.fqdn, originals)
            self.access_receipt = published
            if (
                published.status != CredentialOutcome.STORED
                or not published.changed
                or published.state_commit is None
                or published.generation_commit != self.snapshot.commit
            ):
                raise StateError("synthetic access publication was not atomic")
            immutable = self.repository.read_credential_receipt(
                self.fqdn, commit=published.state_commit
            )
            if (
                immutable.credentials != originals
                or immutable.files != published.files
                or immutable.state_commit != published.state_commit
                or immutable.generation_commit != self.snapshot.commit
                or len(immutable.files) != 3
            ):
                raise StateError("synthetic access immutable read-back differs")
            validate_credential_pair(immutable.credentials, key_tools=key_tools)
            before_repeat = self.repository._pin_access_ref()
            repeated = self.repository.store_credentials(self.fqdn, originals)
            if (
                repeated.status != CredentialOutcome.NO_OP
                or repeated.changed
                or repeated.state_commit != published.state_commit
                or self.repository._pin_access_ref() != before_repeat
            ):
                raise StateError("synthetic access repeat performed a write")
            if not self._retire_access_fixture():
                raise StateError("synthetic access retirement did not remove originals")
            removal_commit = self.repository._pin_access_ref()
            if (
                self.repository.retire_credentials(
                    self.fqdn, published, expected_state=self.snapshot
                )
                or self.repository._pin_access_ref() != removal_commit
            ):
                raise StateError("synthetic access absence repeat performed a write")
            historical = self.repository.read_credential_receipt(
                self.fqdn, commit=published.state_commit
            )
            if historical != immutable:
                raise StateError("synthetic access retirement changed Git history")
            fingerprints = credential_fingerprints(historical.credentials)
        if directory.exists():
            raise StateError("synthetic access key directory remains")
        return {
            "publication_commit": published.state_commit,
            "generation_commit": published.generation_commit,
            "removal_commit": removal_commit,
            "files": {
                item.name: {"path": item.path, "sha256": item.sha256}
                for item in immutable.files
            },
            "fingerprints": fingerprints,
            "immutable_originals_and_pair_verified": True,
            "publication_repeat_no_commit": True,
            "current_directory_absent": True,
            "retirement_repeat_no_commit": True,
            "historical_originals_preserved": True,
            "private_key_directory_removed": True,
        }

    def qualify(self, identity: RunIdentity) -> dict[str, object]:
        """Execute checkpoint, crash, fresh-Pod recovery, no-op and conflict proof.

        :param identity: Independently verified exact current CI execution identity.
        :returns: Sanitized original-generation, worker and storage observations.
        :raises StateError: Any production behavior, deadline or cleanup is incomplete.
        """
        self.initial_project = self.repository._project()
        if self.initial_project.get("visibility") != "private":
            raise StateError("state qualification requires a private state project")
        default_ref = self.initial_project.get("default_branch")
        if (
            self.initial_project.get("empty_repo") is True
            or not isinstance(default_ref, str)
            or not default_ref
            or default_ref == self.config.state_ref
        ):
            raise StateError("state qualification requires a nondefault disposable ref")
        self.default_repository = StateRepository(
            self.repository.api,
            default_ref,
            schema=self.repository.schema,
            spec_schema=self.repository.spec_schema,
            deadline=self.repository.deadline,
        )
        self.initial_ref_commit = self.repository._pin_access_ref()
        if self.initial_ref_commit is None:
            raise StateError("state qualification branch identities are unproven")
        self.initial_blobs = self.repository_blobs()
        parent = self.get("pod", self.config.pod_name)
        claim = self.documents.workspace["metadata"]["name"]
        volumes = {
            volume["name"]
            for volume in parent["spec"]["volumes"]
            if volume.get("persistentVolumeClaim", {}).get("claimName") == claim
        }
        build = next(
            item for item in parent["spec"]["containers"] if item["name"] == "build"
        )
        mounts = [
            item["mountPath"]
            for item in build.get("volumeMounts", [])
            if item["name"] in volumes
            and not item.get("readOnly", False)
            and "subPath" not in item
        ]
        if len(mounts) != 1:
            raise StateError(
                "state qualifier does not mount the original retained claim"
            )
        self.mount = Path(mounts[0])
        self.storage = self.observe_storage()
        self.checks["startup"] = (
            bool(parent["metadata"]["uid"]) and parent["status"]["phase"] == "Running"
        )
        if not self.checks["startup"]:
            raise StateError("state qualification parent Pod is not running")
        source = self._source_snapshot(self.mount)
        tag = hashlib.sha256(self.config.run_id.encode()).hexdigest()[:16]
        name = resolve_dev_cluster_name({"DEV_CLUSTER": "state-probe-" + tag})
        domain = required_env(self.config.environment, "DOMAIN")
        fqdn = name + "." + domain
        self.fqdn = fqdn
        self.directory = self.mount / "clusters" / fqdn
        self.lock_existed = Path(str(self.directory) + ".lock").exists()
        original_identity = {
            "schemaVersion": "1.0.0",
            "clusterName": name,
            "baseDomain": domain,
            "clusterFQDN": fqdn,
            "prismCentral": {
                "address": required_env(
                    self.config.environment, "PRISM_CENTRAL_ADDRESS"
                ),
                "port": int(
                    required_env(self.config.environment, "PRISM_CENTRAL_PORT")
                ),
            },
            "prismElement": {
                "address": required_env(
                    self.config.environment, "PRISM_ELEMENT_ADDRESS"
                ),
                "port": int(
                    required_env(self.config.environment, "PRISM_ELEMENT_PORT")
                ),
                "uuid": required_env(self.config.environment, "PRISM_ELEMENT_UUID"),
            },
            "subnetUUID": required_env(self.config.environment, "PRISM_SUBNET_UUID"),
            "storageContainerUUID": required_env(
                self.config.environment, "PRISM_STORAGE_CONTAINER_UUID"
            ),
            "sourceCommit": identity.commit,
            "inputFingerprint": hashlib.sha256(self.config.run_id.encode()).hexdigest(),
        }
        payload = {
            "origin": self.config.api_origin,
            "projectID": self.config.state_project_id,
            "ref": self.config.state_ref,
            "token": self.config.token,
            "deadlineEpoch": self.config.deadline_epoch,
            "fqdn": fqdn,
            "runID": self.config.run_id,
            "claimUID": self.storage.claim_uid,
            "volumeUID": self.storage.volume_uid,
            "identity": original_identity,
            "run": {
                "runID": self.config.run_id,
                "pipelineID": identity.pipeline_id,
                "jobID": required_env(self.config.environment, "CI_JOB_ID"),
                "standardsRevision": identity.standards_revision,
                "runnerDigest": identity.runner_digest,
            },
        }
        if self.repository.read(fqdn) is not None or self.directory.exists():
            raise StateError("synthetic qualification identity is already owned")
        self.initial_default_commit = self._default_fixture_absence()
        original: StateManifest | None = None
        for role in ("writer", "reader"):
            self.observe_storage()
            job, pod = self._pod(role, parent, self.mount, source)
            try:
                output = self.command(
                    "-n",
                    self.config.namespace,
                    "exec",
                    "-i",
                    pod,
                    "--",
                    "python3",
                    "-B",
                    "-m",
                    "scripts.lib.k8s.cluster_state",
                    "--operation",
                    "worker",
                    "--worker-role",
                    role,
                    "--workspace-root",
                    str(self.mount),
                    "--run-id",
                    self.config.run_id,
                    "--deadline-epoch",
                    str(self.config.deadline_epoch),
                    "--apply",
                    "--confirm-commit",
                    identity.commit,
                    private=json.dumps(payload),
                )
            except NativeCommandError as error:
                if role != "writer" or error.returncode != 137:
                    raise StateError("state worker execution failed") from None
                output = error.output
            else:
                if role == "writer":
                    raise StateError(
                        "state writer did not demonstrate abrupt interruption"
                    )
            raw = next(
                (line for line in output.splitlines() if line.startswith('{"')), ""
            )
            from .contracts import validate_manifest

            manifest = validate_manifest(
                decode_json(raw),
                schema=self.repository.schema,
                spec_schema=self.repository.spec_schema,
            )
            current = self.repository.read(fqdn)
            if current is None or current.manifest != manifest:
                raise StateError("state worker repository read-back differs")
            self.snapshot = current
            if original is not None and manifest != original:
                raise StateError("fresh Pod adopted a different original generation")
            original = manifest
            self._delete_job(job, next(uid for name, uid in self.jobs if name == job))
        if self.snapshot is None:
            raise StateError("state qualification did not retain a generation")
        self.checks["entrypoint"] = len(self.receipts) == 2
        # One immutable baseline, one isolated changed predecessor invariant.
        try:
            changed = self.snapshot.manifest.document
            changed["operationResult"] = "failed"
            self.repository.checkpoint(
                validate_manifest(
                    changed,
                    schema=self.repository.schema,
                    spec_schema=self.repository.spec_schema,
                ),
                None,
            )
        except StateConflict:
            pass
        else:
            raise StateError("conflicting state checkpoint was accepted")
        # The retained directory is synthetic and exclusively locked. Change one
        # file invariant, observe rejection, then restore its exact original bytes.
        with operation_lock(self.directory):
            selected = self.directory / INSTALLER_KUBECONFIG_PATH
            original_bytes = selected.read_bytes()
            try:
                selected.write_bytes(original_bytes + b"corrupt\n")
                try:
                    verify_workspace(self.mount, self.snapshot.manifest, self.storage)
                except StateError:
                    self.checks["negative_path"] = True
                else:
                    raise StateError("corrupt retained state was accepted")
            finally:
                selected.write_bytes(original_bytes)
            verify_workspace(self.mount, self.snapshot.manifest, self.storage)
            access = self._qualify_access()
            verify_workspace(self.mount, self.snapshot.manifest, self.storage)
        self.checks["readback"] = self.snapshot.manifest == original
        return {
            "access": access,
            "initial_state_ref_commit": self.initial_ref_commit,
            "state_project_id": self.config.state_project_id,
            "ref": self.config.state_ref,
            "commit": self.snapshot.commit,
            "generation": self.snapshot.manifest.generation,
            "manifest_sha256": self.snapshot.manifest.digest,
            "cluster": fqdn,
            "claim_uid": self.storage.claim_uid,
            "volume_uid": self.storage.volume_uid,
            "workers": self.receipts,
            "interruption_exit": 137,
            "source_snapshot_sha256": self._source_digest(source),
            "toolbox": self.tool_receipt,
            "parent_pod_uid": parent["metadata"]["uid"],
            "checkpoint_noop": True,
            "conflict_rejected": True,
            "corrupt_file_rejected_and_restored": self.checks["negative_path"],
        }

    @staticmethod
    def _source_digest(source: Path) -> str:
        """Identify the exact copied source without attributing edits to a Git SHA."""
        digest = hashlib.sha256()
        for path in sorted(source.rglob("*")):
            if path.is_file() and not path.is_symlink():
                digest.update(path.relative_to(source).as_posix().encode() + b"\0")
                digest.update(hashlib.sha256(path.read_bytes()).digest())
        return digest.hexdigest()

    def cleanup(self) -> bool:
        """Release every run-owned synthetic resource and independently retain storage.

        :returns: True only with no synthetic leftovers and the original PVC/PV intact.
        """
        errors: list[str] = []
        if self.cleanup_deadline is None:
            self.cleanup_deadline = time.monotonic() + 60
        try:
            self.repository.deadline = self.cleanup_deadline
        except STATE_FAILURES:
            errors.append("state-repository-cleanup-initialization")
        for name in tuple(self.pending_jobs):
            try:
                observed = self.get("job", name, cleaning=True, optional=True)
                if observed is not None:
                    labels = observed["metadata"].get("labels", {})
                    if (
                        labels.get("embedings.ai/run-id") != self.config.run_id
                        or labels.get("embedings.ai/managed-by")
                        != "cluster-state-verify"
                    ):
                        raise StateError("pending state probe ownership differs")
                    self.jobs.append((name, observed["metadata"]["uid"]))
                self.pending_jobs.remove(name)
            except STATE_FAILURES:
                errors.append("pending-probe-readback")
        for name, uid in tuple(reversed(self.jobs)):
            try:
                self._delete_job(name, uid, cleaning=True)
            except STATE_FAILURES:
                errors.append("probe-cleanup")
        if not errors and self.snapshot is None and self.fqdn is not None:
            try:
                observed = self.repository.read(self.fqdn)
                if observed is not None:
                    document = observed.manifest.document
                    if document["run"]["runID"] != self.config.run_id or document[
                        "identity"
                    ]["sourceCommit"] != required_env(
                        self.config.environment, "CI_COMMIT_SHA"
                    ):
                        raise StateError("synthetic checkpoint ownership differs")
                    self.snapshot = observed
            except STATE_FAILURES:
                errors.append("synthetic-manifest-readback")
        if self.access_pending:
            try:
                if self.directory is None:
                    raise StateError("synthetic access cleanup directory is unknown")
                with operation_lock(self.directory):
                    self._retire_access_fixture()
            except STATE_FAILURES:
                errors.append("synthetic-access-cleanup")
        if not errors and self.snapshot is not None:
            try:
                self.repository.remove(self.snapshot)
            except STATE_FAILURES:
                errors.append("synthetic-manifest-cleanup")
        if not errors and self.directory is not None and self.directory.exists():
            try:
                marker = self.directory / ".state-probe-owner"
                if (
                    self.directory.is_symlink()
                    or marker.is_symlink()
                    or (
                        not self.directory_owned
                        and marker.read_text() != self.config.run_id + "\n"
                    )
                ):
                    raise StateError("synthetic directory ownership is not proven")
                self.directory_owned = True
                lock = Path(str(self.directory) + ".lock")
                with operation_lock(self.directory):
                    shutil.rmtree(self.directory)
                    if not self.lock_existed:
                        if lock.is_symlink():
                            raise StateError("synthetic lock identity differs")
                        lock.unlink()
            except STATE_FAILURES:
                errors.append("synthetic-directory-cleanup")
        if (
            not errors
            and self.directory is not None
            and not self.directory.exists()
            and not self.lock_existed
        ):
            lock = Path(str(self.directory) + ".lock")
            if lock.exists() or lock.is_symlink():
                try:
                    with operation_lock(self.directory):
                        if lock.is_symlink():
                            raise StateError("synthetic lock identity differs")
                        lock.unlink()
                except STATE_FAILURES:
                    errors.append("synthetic-lock-cleanup")
        if not errors and self.source is not None:
            parent = self.source.parent
            try:
                if parent.is_symlink():
                    raise StateError("state qualification source parent is unsafe")
                if parent.exists():
                    shutil.rmtree(parent)
                if parent.exists() or parent.is_symlink():
                    raise StateError("state qualification source parent remains")
            except STATE_FAILURES:
                errors.append("source-cleanup")
        try:
            self.observe_storage(cleaning=True)
        except STATE_FAILURES:
            errors.append("original-storage-readback")
        if self.initial_project is not None:
            try:
                project = self.repository._project()
                if project.get("default_branch") != self.initial_project.get(
                    "default_branch"
                ):
                    raise StateError("state repository default branch changed")
                if (
                    self.default_repository is not None
                    and self.initial_default_commit is not None
                ):
                    self.default_repository.deadline = self.cleanup_deadline
                    self.final_default_commit = self._default_fixture_absence()
                if (
                    self.initial_project.get("empty_repo") is True
                    and self.snapshot is not None
                ):
                    marker = self.repository._request(
                        "GET", "/repository/files/.gitkeep?ref=" + self.config.state_ref
                    )
                    if (
                        marker.get("file_path") != ".gitkeep"
                        or marker.get("encoding") != "base64"
                        or base64.b64decode(marker["content"], validate=True) != b""
                    ):
                        raise StateError(
                            "state repository initialization marker changed"
                        )
                if self.initial_blobs is not None:
                    after_blobs = self.repository_blobs()
                    before_blobs = dict(self.initial_blobs)
                    if (
                        self.initial_project.get("empty_repo") is True
                        and self.snapshot is not None
                    ):
                        if ".gitkeep" not in after_blobs:
                            raise StateError(
                                "state repository initialization marker is missing"
                            )
                        before_blobs[".gitkeep"] = after_blobs[".gitkeep"]
                    if after_blobs != before_blobs:
                        raise StateError("unrelated state repository content changed")
                    self.retention_receipt = {
                        "default_branch": project.get("default_branch"),
                        "default_branch_before_commit": self.initial_default_commit,
                        "default_branch_after_commit": self.final_default_commit,
                        "default_fixture_absent": self.initial_default_commit
                        is not None
                        and self.final_default_commit is not None,
                        "unrelated_blob_count": len(self.initial_blobs),
                        "unrelated_blobs_unchanged": after_blobs == before_blobs,
                        "initialization_marker_retained": ".gitkeep" in after_blobs,
                    }
            except STATE_FAILURES:
                errors.append("state-project-retention-readback")
        try:
            selector = (
                "embedings.ai/run-id="
                + self.config.run_id
                + ",embedings.ai/managed-by=cluster-state-verify"
            )
            for kind in ("jobs", "pods"):
                remaining = decode_json(
                    self.command(
                        "-n",
                        self.config.namespace,
                        "get",
                        kind,
                        "-l",
                        selector,
                        "-o",
                        "json",
                        cleaning=True,
                    )
                )["items"]
                if remaining:
                    errors.append("remaining-" + kind)
        except STATE_FAILURES:
            errors.append("final-probe-absence")
        self.cleanup_errors = tuple(errors)
        self.checks["cleanup"] = not self.cleanup_errors
        return not self.cleanup_errors


def qualify_state(
    config: StateRun, execute: Callable = run_command
) -> dict[str, object]:
    """Run recovery qualification and always publish the existing strict smoke envelope.

    :param config: Captured CI configuration and approved cleanup scope.
    :param execute: Existing bounded native command runtime or test double.
    :returns: Sanitized observations after successful qualification and cleanup.
    :raises StateError: Qualification or any required cleanup/read-back fails.
    """
    project = project_name(config.root)
    identity, _uid = resolve_run_identity(
        config.root,
        config.environment,
        project,
        config.kubeconfig,
        config.namespace,
        config.image,
    )
    session = StateQualification(config, execute)
    passed = False
    observations: dict[str, object] = {}
    interruption: BaseException | None = None
    try:
        with session:
            session.observe_tools()
            observations = session.qualify(identity)
            passed = True
    except (KeyboardInterrupt, SystemExit) as error:
        interruption = error
    finally:
        cleaned = session.cleaned
        config.output.mkdir(parents=True, exist_ok=True)
        if passed:
            observations["repository_retention"] = session.retention_receipt
            (config.output / "observations.json").write_text(
                json.dumps(observations, sort_keys=True) + "\n"
            )
        (config.output / "cleanup.json").write_text(
            json.dumps(
                {
                    "status": "passed" if cleaned else "failed",
                    "errors": session.cleanup_errors,
                    "remaining_resources": []
                    if cleaned
                    else ["state-qualification-cleanup"],
                }
            )
            + "\n"
        )
        try:
            sanitized, warnings = _scan(
                config.output,
                timeout=required_positive_integer(
                    config.environment,
                    ci_key(project, EVIDENCE_SCAN_TIMEOUT),
                ),
            )
        except (OSError, RuntimeError, ValueError):
            sanitized, warnings = False, 0
        record = make_smoke_record(
            job=STATE_JOB,
            identity=identity,
            job_id=required_env(config.environment, "CI_JOB_ID"),
            candidate_digest=identity.runner_digest,
            smoke_class="recovery",
            run_id=config.run_id,
            checks=session.checks,
            warnings=warnings,
            skipped_required_tests=0,
            remaining_resources=() if cleaned else ("state-qualification-cleanup",),
            evidence_sanitized=sanitized,
        )
        for category in ("smoke", "ci"):
            write_smoke(
                config.output.parent / category / "cluster-state-verify.json", record
            )
        if record["status"] != "passed" and interruption is None:
            raise StateError(
                "state qualification cleanup or retained storage read-back failed"
            )
    if interruption is not None:
        raise interruption
    return observations
