"""Restore a recorded temporary smoke claim from a later protected native job.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import copy
import hashlib
import shutil
import subprocess
from collections.abc import Callable, Mapping
from enum import StrEnum
from functools import partial
from pathlib import Path
from types import TracebackType
from typing import Final, Self

from jsonschema import SchemaError, ValidationError

from scripts.lib.k8s.cluster_workspace.contracts import WorkspaceError
from scripts.lib.k8s.kubernetes_jobs import OWNER_LABEL, RUN_LABEL, OwnedJob
from scripts.lib.smoke.smoke import (
    FAILURES,
    SmokeOutcome,
    _restore,
    _validate_stage,
    cleanup_status,
)
from scripts.lib.smoke.smoke_journal import SmokeJournal, encode_document
from scripts.lib.toolbox.toolbox_process import run_command

from ..gitlab_api import GitLabApiError
from ..http_api import HttpApiError
from .inventory import inspect_snapshot, read_snapshot
from .later_recovery_contract import recovery_baseline
from .models import (
    AllocationOutcome,
    Client,
    IpamError,
    PipelineContext,
    PoolConfig,
    interruption,
)
from .pod_recovery import (
    COMPLETION_FILE,
    PodRecoveryRuntime,
    PodRecoverySession,
    pool_document,
    source_digest,
)
from .pod_recovery_contract import (
    CONTROL_FILE,
    DIRECTORY,
    RECOVERY_RECORD_DEFINITIONS,
    RECOVERY_RECORD_NAMES,
    WRITER_SIGKILL_EXIT,
    RecoveryApi,
    RecoverySelection,
    _native_job,
    _native_pipeline,
    _recovery_schema,
    _validate_branch,
    _validate_definition,
    _validate_journal,
    _validate_restoration,
    validate_later_job_receipt,
)
from .source_snapshot import source_snapshot_digest

SOURCE_DIRECTORY: Final = "source"
SOURCE_CLEANUP_DIRECTORY: Final = "source-cleanup"
FAILURE_DIAGNOSTIC: Final = "later-recovery-error.log"
TRANSIENT_FILES: Final = frozenset(
    (
        "blocks.json",
        CONTROL_FILE,
        "admission-writer.json",
        "admission-reader.json",
        "interruption.json",
        "recovery.json",
    )
)
TERMINAL_FAILURES: Final = ("failed", "canceled")


class OriginInvariant(StrEnum):
    """Name failed ownership checks without publishing external exception text."""

    OWNER = "owner"
    NAMESPACE = "namespace"
    CONFIG = "config"
    SOURCE = "source"
    CREDENTIAL = "credential"


class OriginInvariantError(IpamError):
    """Retain one bounded non-secret origin failure reason."""

    def __init__(self, invariant: OriginInvariant) -> None:
        self.code = "later_recovery_origin_" + invariant.value
        self.safe_message = "Original recovery " + invariant.value + " differs."
        super().__init__(self.safe_message)


def _digest(document: Mapping[str, object]) -> str:
    """Fingerprint canonical recovery bytes without retaining credentials."""
    return hashlib.sha256(encode_document(document)).hexdigest()


def _identity(
    context: PipelineContext, runtime: PodRecoveryRuntime
) -> dict[str, object]:
    """Describe the current native executor, never a surviving earlier lease."""
    return {
        "sourceCommit": context.source_commit,
        "pipelineId": context.pipeline_id,
        "jobId": context.job_id,
        "parentPod": {"name": runtime.parent_name, "uid": runtime.parent_uid},
    }


def failure_proof(context: PipelineContext) -> dict[str, object]:
    """Retain nullable failure observations for the closed later-job receipt."""
    return {
        "version": 2,
        "operation": "recover-smoke",
        "mode": "later-job",
        "outcome": SmokeOutcome.RECOVERY_REQUIRED.value,
        "sourceCommit": context.source_commit,
        "pipelineId": context.pipeline_id,
        "jobId": context.job_id,
        **dict.fromkeys(
            (
                "parentPod",
                "origin",
                "previousRecovery",
                "workspace",
                "pair",
                "ownerSha256",
                "resourcesSha256",
                "journalSha256",
                "recoveryOutcome",
                "restoration",
                "completionSha256",
            )
        ),
        "quiescence": dict.fromkeys(
            ("parentAbsent", "jobsAbsent", "podsAbsent"), False
        ),
        "cleanup": {
            **dict.fromkeys(
                (
                    "complete",
                    "jobsAbsent",
                    "podsAbsent",
                    "secretAbsent",
                    "transientFilesAbsent",
                    "completionRetained",
                    "workspaceUnchanged",
                ),
                False,
            ),
            "remainingResources": [],
        },
        "issues": [],
    }


class LaterRecoveryError(IpamError):
    """Preserve only sanitized evidence when later-job recovery is unproven."""

    def __init__(self, proof: Mapping[str, object]) -> None:
        super().__init__(
            "RECOVERY_REQUIRED: inspect the recorded origin and cleanup proof"
        )
        self.proof = copy.deepcopy(dict(proof))


class LaterRecoverySession:
    """Bind an original temporary run to independently verified current authority."""

    def __init__(
        self,
        runtime: PodRecoveryRuntime,
        context: PipelineContext,
        api: RecoveryApi,
        origin_job_id: str,
        *,
        execute: Callable = run_command,
    ) -> None:
        """Keep construction free of provider access and resource acquisition."""
        self.runtime, self.context = runtime, context
        self.api, self.origin_job_id = api, origin_job_id
        self.native = PodRecoverySession(runtime, context, execute=execute)
        self.proof = failure_proof(context)
        self.records: dict[str, dict[str, object]] = {}
        self.origin_context: PipelineContext | None = None
        self.phase = "preflight"
        self.ref: str | None = None
        self.project_id: int | None = None
        self.verified_records = False

    def __enter__(self) -> Self:
        """Return an explicit recovery lifetime; preflight remains a separate read."""
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        """Publish verified bookkeeping without rolling back a retained mapping."""
        if self.verified_records:
            self.export_records()
        return False

    @property
    def directory(self) -> Path:
        """Expose only the directory derived from verified native origin IDs."""
        if self.native.directory is None:
            raise IpamError("Later recovery origin directory is not verified")
        return self.native.directory

    def _read_record(self, name: str) -> tuple[dict[str, object], str]:
        """Require a closed canonical record before retaining or publishing it."""
        document, digest = SmokeJournal(self.directory / (name + ".json")).load()
        _validate_definition(
            _recovery_schema(), RECOVERY_RECORD_DEFINITIONS[name], document
        )
        if _digest(document) != digest:
            raise IpamError("Later recovery record bytes are not canonical")
        return document, digest

    def _require_parent_absent(self, parent: Mapping[str, str]) -> None:
        """Require the exact named earlier executor absent before any restoration."""
        if (
            parent["uid"] == self.runtime.parent_uid
            or self.native.get("pod", parent["name"], optional=True) is not None
        ):
            raise IpamError("Earlier recovery parent remains present or changed")

    def preflight(self, config: PoolConfig) -> None:
        """Validate current authority, immutable origin records and previous executors."""
        self.context.validate(config.manager)
        selection = RecoverySelection.from_pipeline(self.api, self.context.pipeline_id)
        if selection != RecoverySelection.from_values(self.origin_job_id, None):
            raise IpamError("Later recovery differs from the native pipeline selector")
        current = _native_pipeline(
            self.api, self.context.pipeline_id, commit=self.context.source_commit
        )
        if current.get("status") != "running":
            raise IpamError("Current recovery pipeline is not running")
        self.ref, self.project_id = current["ref"], current["project_id"]
        _validate_branch(self.api, self.ref, self.context.source_commit)
        _native_job(
            self.api,
            self.context.job_id,
            pipeline_id=self.context.pipeline_id,
            commit=self.context.source_commit,
            ref=self.ref,
            statuses=("running",),
        )
        original = self.api.request("GET", "/jobs/" + self.origin_job_id).data
        if not isinstance(original, Mapping) or not isinstance(
            original.get("pipeline"), Mapping
        ):
            raise IpamError("Original recovery native identity is incomplete")
        original_pipeline_id = str(original["pipeline"].get("id"))
        original_commit = str(original["pipeline"].get("sha"))
        RecoverySelection.from_values(original_pipeline_id, None)
        pipeline = _native_pipeline(
            self.api,
            original_pipeline_id,
            commit=original_commit,
            ref=self.ref,
            terminal=True,
        )
        original = _native_job(
            self.api,
            self.origin_job_id,
            pipeline_id=original_pipeline_id,
            commit=original_commit,
            ref=self.ref,
            statuses=TERMINAL_FAILURES,
        )
        origin_selection = RecoverySelection.from_pipeline(
            self.api, original_pipeline_id
        )
        if (
            pipeline["project_id"] != self.project_id
            or pipeline.get("status") not in TERMINAL_FAILURES
            or original_pipeline_id == self.context.pipeline_id
            or self.origin_job_id == self.context.job_id
            or origin_selection.origin_job_id is not None
        ):
            raise IpamError("Original recovery is not a distinct failed qualification")
        self.native.preflight()
        self.proof["parentPod"] = copy.deepcopy(self.native.proof["parentPod"])
        self.native.run_id = original_pipeline_id + "-" + self.origin_job_id
        self.native.directory = self.native.mount / DIRECTORY / self.native.run_id
        if (
            self.directory.parent.is_symlink()
            or self.directory.is_symlink()
            or not self.directory.is_dir()
        ):
            raise IpamError("Original recovery directory is missing or unsafe")
        self.phase = "load-origin"
        for name in ("owner", "resources", "smoke-journal"):
            self.records[name], digest = self._read_record(name)
            key = "journal" if name == "smoke-journal" else name
            self.proof[key + "Sha256"] = digest
        owner, resources, stage = (
            self.records[name] for name in ("owner", "resources", "smoke-journal")
        )
        origin = {
            "projectId": self.project_id,
            "sourceCommit": original_commit,
            "pipelineId": original_pipeline_id,
            "jobId": self.origin_job_id,
            "status": original["status"],
            "parentPod": owner["parentPod"],
        }
        self.origin_context = PipelineContext(
            original_commit,
            original_pipeline_id,
            self.origin_job_id,
            True,
            self.context.resource_group,
        )
        if (
            owner
            != {
                "sourceCommit": origin["sourceCommit"],
                "pipelineId": origin["pipelineId"],
                "jobId": origin["jobId"],
                "parentPod": origin["parentPod"],
                "workspace": self.native.storage,
            }
            or resources["ownerSha256"] != self.proof["ownerSha256"]
        ):
            raise OriginInvariantError(OriginInvariant.OWNER)
        if resources["namespace"] != self.runtime.namespace:
            raise OriginInvariantError(OriginInvariant.NAMESPACE)
        if resources["configSha256"] != _digest(pool_document(config)):
            raise OriginInvariantError(OriginInvariant.CONFIG)
        if resources["sourceSha256"] != source_snapshot_digest(
            self.api, original_commit
        ):
            raise OriginInvariantError(OriginInvariant.SOURCE)
        if resources["credentialSecret"] is None:
            raise OriginInvariantError(OriginInvariant.CREDENTIAL)
        self.proof["origin"] = origin
        self.proof["workspace"] = {
            "namespace": self.runtime.namespace,
            **self.native.storage,
            "directory": DIRECTORY + "/" + self.native.run_id,
        }
        self.proof["pair"] = {
            "block": stage["block"],
            "slot": stage["slot"],
            "apiObjectId": stage["api"]["objectId"],
            "ingressObjectId": stage["ingress"]["objectId"],
        }
        _validate_stage(stage, config, self.origin_context)
        _validate_journal(stage, origin, self.proof["pair"])
        self._validate_writer_checkpoint(origin_selection, resources)
        self._require_parent_absent(owner["parentPod"])
        self.proof["quiescence"]["parentAbsent"] = True
        completion_path = self.directory / COMPLETION_FILE
        if completion_path.exists() or completion_path.is_symlink():
            self.records["completion"], self.proof["completionSha256"] = (
                self._read_record("completion")
            )
            self._validate_completion()
        self._verify_previous()
        self._verify_transient_source()
        self._bind_original_resources()
        self.verified_records = True

    def _validate_writer_checkpoint(
        self, selection: RecoverySelection, resources: Mapping[str, object]
    ) -> None:
        """Bind controlled parent loss to the original observed writer death."""
        jobs, pods = resources["jobs"], resources["pods"]
        for records in (jobs, pods):
            if len({item["uid"] for item in records}) != len(records) or len(
                {item["name"] for item in records}
            ) != len(records):
                raise IpamError("Original recovery resource identities are ambiguous")
        job_uids = {item["uid"] for item in jobs}
        pod_uids = {item["uid"] for item in pods}
        if (
            any(item["jobUid"] not in job_uids for item in pods)
            or self.runtime.parent_uid in pod_uids
            or self.records["owner"]["parentPod"]["uid"] in pod_uids
        ):
            raise IpamError("Original recovery Pod owner is unrecorded")
        checkpoint = resources["writerCheckpoint"]
        if checkpoint is None:
            if selection.parent_loss is not None:
                raise IpamError("Original controlled parent loss lacks its checkpoint")
            return
        if (
            checkpoint["exitCode"] != WRITER_SIGKILL_EXIT
            or checkpoint["journalSha256"] != self.proof["journalSha256"]
            or not any(item == {**checkpoint["job"], "role": "writer"} for item in jobs)
            or not any(
                item == {**checkpoint["pod"], "jobUid": checkpoint["job"]["uid"]}
                for item in pods
            )
        ):
            raise IpamError("Original writer checkpoint identity differs")

    def _validate_completion(self) -> None:
        """Reject corrupt completion instead of treating it as an absent checkpoint."""
        completion, resources = self.records["completion"], self.records["resources"]
        latest = resources["latestRecovery"]
        if (
            latest is None
            or completion["originJobId"] != self.origin_job_id
            or any(
                completion[key] != latest[key]
                for key in ("sourceCommit", "pipelineId", "jobId")
            )
            or completion["ownerSha256"] != self.proof["ownerSha256"]
            or completion["resourcesSha256"] != self.proof["resourcesSha256"]
            or completion["journalSha256"] != self.proof["journalSha256"]
        ):
            raise IpamError("Retained recovery completion identity differs")
        _validate_restoration(completion["restoration"], self.records["smoke-journal"])

    def _verify_previous(self) -> None:
        """Prove the latest executor terminal and absent before replacing its identity."""
        previous = self.records["resources"]["latestRecovery"]
        if previous is None:
            return
        origin = self.proof["origin"]
        if (
            previous["jobId"] in (self.origin_job_id, self.context.job_id)
            or previous["pipelineId"]
            in (origin["pipelineId"], self.context.pipeline_id)
            or previous["parentPod"]["uid"] == origin["parentPod"]["uid"]
            or previous["parentPod"]["uid"]
            in {item["uid"] for item in self.records["resources"]["pods"]}
        ):
            raise IpamError("Previous recovery identity is not distinct")
        pipeline = _native_pipeline(
            self.api,
            previous["pipelineId"],
            commit=previous["sourceCommit"],
            ref=self.ref,
            terminal=True,
        )
        statuses = (
            (*TERMINAL_FAILURES, "success")
            if "completion" in self.records
            else TERMINAL_FAILURES
        )
        job = _native_job(
            self.api,
            previous["jobId"],
            pipeline_id=previous["pipelineId"],
            commit=previous["sourceCommit"],
            ref=self.ref,
            statuses=statuses,
        )
        if pipeline["project_id"] != self.project_id or RecoverySelection.from_pipeline(
            self.api, previous["pipelineId"]
        ) != RecoverySelection.from_values(self.origin_job_id, None):
            raise IpamError("Previous recovery native authority differs")
        self._require_parent_absent(previous["parentPod"])
        self.proof["previousRecovery"] = {
            **copy.deepcopy(previous),
            "status": job["status"],
            "parentAbsent": True,
        }

    def _verify_transient_source(self) -> None:
        """Validate remaining copied inputs; interrupted cleanup may have removed them."""
        resources = self.records["resources"]
        source = self.directory / SOURCE_DIRECTORY
        pending = self.directory / SOURCE_CLEANUP_DIRECTORY
        configuration = self.directory / "blocks.json"
        resumed = resources["latestRecovery"] is not None
        if pending.is_symlink() or (pending.exists() and not pending.is_dir()):
            raise IpamError("Original recovery source cleanup path is unsafe")
        if pending.exists():
            if not resumed or source.exists() or source.is_symlink():
                raise IpamError("Original recovery source cleanup is unproven")
            for path in pending.rglob("*"):
                if path.is_symlink() or not (path.is_file() or path.is_dir()):
                    raise IpamError("Original recovery source cleanup is unsafe")
        if source.is_symlink() or (source.exists() and not source.is_dir()):
            raise IpamError("Original copied recovery source is unsafe")
        if source.exists():
            if source_digest(source) != resources["sourceSha256"]:
                raise IpamError("Original copied recovery source differs")
        elif not resumed:
            raise IpamError("Original copied recovery source is missing")
        if configuration.exists() or configuration.is_symlink():
            document, digest = SmokeJournal(configuration).load()
            if digest != resources["configSha256"] or _digest(document) != digest:
                raise IpamError("Original copied recovery configuration differs")
        elif not resumed:
            raise IpamError("Original copied recovery configuration is missing")

    def _bind_original_resources(self) -> None:
        """Reuse the shared Job owner with exact original names, UIDs and labels."""
        resources = self.records["resources"]
        self.native.labels = {
            RUN_LABEL: self.native.run_id,
            OWNER_LABEL: self.context.resource_group + "-recovery",
        }
        self.native.jobs.labels = self.native.labels
        self.native.jobs.validate_pod = partial(
            self.native.validate_pod, image_digest=resources["imageDigest"]
        )
        self.native.jobs.jobs = [OwnedJob(**item) for item in resources["jobs"]]
        self.native.jobs.pending_jobs = set(resources["pendingJobs"])
        self.native.jobs.deleted_jobs.clear()
        self.native.worker_pods = {
            item["uid"]: dict(item) for item in resources["pods"]
        }
        self.native.resources = resources
        self.native.owner = self.records["owner"]
        self.native.source_hash = resources["sourceSha256"]
        secret = resources["credentialSecret"]
        self.native.secret_name, self.native.secret_uid = secret["name"], secret["uid"]

    def _collect_existing(self, job: OwnedJob[str]) -> None:
        """Collect surviving workers while accepting independently observed absence."""
        if self.native.get("job", job.name, optional=True, cleaning=True) is not None:
            self.native.jobs.collect_job(job, container="probe")

    def verify_runtime_absent(self) -> None:
        """Independently inspect every recorded runtime object and the full label set."""
        resources = self.records["resources"]
        for kind, records in (("job", resources["jobs"]), ("pod", resources["pods"])):
            for item in records:
                if (
                    self.native.get(kind, item["name"], optional=True, cleaning=True)
                    is not None
                ):
                    raise IpamError(
                        "Original recovery runtime resource remains or changed"
                    )
        for name in resources["pendingJobs"]:
            if self.native.get("job", name, optional=True, cleaning=True) is not None:
                raise IpamError("Original pending recovery Job remains")
        self.native.jobs.wait_absent()
        self.proof["quiescence"].update(jobsAbsent=True, podsAbsent=True)
        self.proof["cleanup"].update(jobsAbsent=True, podsAbsent=True)

    def quiesce(self) -> None:
        """Stop original workers before the newly authorized job touches NetBox."""
        self.phase = "quiesce"
        resources = self.records["resources"]
        recorded = (
            ("job", resources["jobs"]),
            ("pod", resources["pods"]),
            ("secret", (resources["credentialSecret"],)),
        )
        for kind, identities in recorded:
            for item in identities:
                native = self.native.get(
                    kind, item["name"], optional=True, cleaning=True
                )
                if native is not None:
                    self.native.jobs.require_owner(native, item["uid"])
        for job in self.native.jobs.jobs:
            self.native.jobs.job_pods(job, cleaning=True)
        errors = self.native.jobs.quiesce(
            collect=self._collect_existing,
            orphan_pods={item["name"]: item["uid"] for item in resources["pods"]},
        )
        if errors:
            raise IpamError("Original recovery workers could not be quiesced")
        self.verify_runtime_absent()

    def begin_restoration(self) -> None:
        """Durably identify this executor only after current NetBox validation."""
        self.records["resources"]["latestRecovery"] = _identity(
            self.context, self.runtime
        )
        self.native.checkpoint_resources()
        observed, digest = self._read_record("resources")
        if observed != self.records["resources"]:
            raise IpamError("Latest recovery identity did not persist")
        self.proof["resourcesSha256"] = digest

    def _verified_restoration(
        self,
        config: PoolConfig,
        client: Client,
        client_factory: Callable[[], Client],
        *,
        repeat: bool,
    ) -> dict[str, object]:
        """Reuse restoration and require fresh pair/tag read-back without ownership adoption."""
        stage = self.records["smoke-journal"]
        current = inspect_snapshot(config, read_snapshot(config, client)).to_dict()
        expected = recovery_baseline(stage, current)
        rebased = copy.deepcopy(stage)
        rebased["baseline"] = expected
        if repeat:
            if current != expected:
                raise IpamError("Completed smoke capacity is no longer unassigned")
            restoration = {
                key: copy.deepcopy(stage[key])
                for key in ("runFqdn", "block", "slot", "api", "ingress")
            }
            restoration.update(before=current, after=current, writes=0, tag=None)
        else:
            restoration = _restore(
                rebased,
                config,
                client,
                None,
                before_write=self.begin_restoration,
            )
        fresh = client_factory()
        if fresh is client:
            raise IpamError("Later recovery requires independent provider read-back")
        observed = inspect_snapshot(config, read_snapshot(config, fresh)).to_dict()
        cleanup = cleanup_status(config, fresh, rebased)
        if observed != expected or cleanup["complete"] is not True:
            raise IpamError(
                "Later recovery pair or recorded run tag remains inconsistent"
            )
        restoration["after"] = observed
        restoration["tag"] = {
            **stage["runTag"],
            "created": True,
            "referenceCount": 0,
            "absent": True,
        }
        schema = _recovery_schema()
        restoration = {
            key: copy.deepcopy(restoration[key])
            for key in schema["$defs"]["crossRestoration"]["properties"]
            if key in restoration
        }
        _validate_definition(schema, "crossRestoration", restoration)
        _validate_restoration(restoration, stage)
        return restoration

    def _remove_transient_files(self) -> None:
        """Remove verified source through an atomic, resumable cleanup boundary.

        The cleanup-only directory can contain a partial deletion after executor
        loss. It is never accepted as executable source. Original source must
        still match its recorded digest before the rename.

        :raises IpamError: Original ownership or transient paths cannot be proven.
        """
        self._verify_transient_source()
        source = self.directory / SOURCE_DIRECTORY
        pending = self.directory / SOURCE_CLEANUP_DIRECTORY
        if source.exists():
            source.rename(pending)
        keep = {name + ".json" for name in RECOVERY_RECORD_NAMES}
        for path in self.directory.iterdir():
            if path.name in keep:
                if path.is_symlink() or not path.is_file():
                    raise IpamError("Retained recovery bookkeeping is unsafe")
                continue
            if path.is_symlink():
                raise IpamError("Recovery transient path is unsafe")
            if path.name == SOURCE_CLEANUP_DIRECTORY and path.is_dir():
                shutil.rmtree(path)
            elif path.is_file() and (
                path.name in TRANSIENT_FILES or path.name.startswith(".ipam-evidence-")
            ):
                path.unlink()
            else:
                raise IpamError(
                    "Original recovery directory contains an unknown object"
                )
        observed = {path.name for path in self.directory.iterdir()}
        if observed - keep:
            raise IpamError("Original recovery transient files remain")
        self.proof["cleanup"]["transientFilesAbsent"] = True

    def _verify_retained_directory(self) -> None:
        """Require exactly the four immutable completed recovery records."""
        if {path.name for path in self.directory.iterdir()} != {
            name + ".json" for name in RECOVERY_RECORD_NAMES
        }:
            raise IpamError("Completed recovery directory has unexpected contents")
        for name in RECOVERY_RECORD_NAMES:
            document, _ = self._read_record(name)
            if document != self.records[name]:
                raise IpamError("Completed recovery records changed during read-back")
        self.proof["cleanup"].update(transientFilesAbsent=True, completionRetained=True)

    def _finish_cleanup(self, *, repeat: bool) -> None:
        """Verify runtime/storage cleanup without deleting retained audit records."""
        self.phase = "cleanup"
        self.verify_runtime_absent()
        if not repeat:
            self.native.cleanup_secret()
            self._remove_transient_files()
            self.native.checkpoint_resources()
        if (
            self.native.get(
                "secret", self.native.secret_name, optional=True, cleaning=True
            )
            is not None
        ):
            raise IpamError("Original recovery credential Secret remains")
        self.proof["cleanup"]["secretAbsent"] = True
        if (
            self.native.observe_storage(cleaning=True)
            != self.records["owner"]["workspace"]
        ):
            raise IpamError("Original recovery workspace binding changed")
        self.proof["cleanup"]["workspaceUnchanged"] = True

    def execute(
        self,
        config: PoolConfig,
        client: Client,
        client_factory: Callable[[], Client],
    ) -> dict[str, object]:
        """Restore once or verify retained completion without claiming released capacity."""
        repeat = "completion" in self.records
        if repeat:
            self.verify_runtime_absent()
        else:
            self.quiesce()
        self.phase = "verify-completion" if repeat else "restore"
        self.proof["restoration"] = self._verified_restoration(
            config, client, client_factory, repeat=repeat
        )
        self._finish_cleanup(repeat=repeat)
        if not repeat:
            self.records["completion"] = {
                "version": 1,
                "operation": "recover-smoke",
                "originJobId": self.origin_job_id,
                "sourceCommit": self.context.source_commit,
                "pipelineId": self.context.pipeline_id,
                "jobId": self.context.job_id,
                "ownerSha256": _digest(self.records["owner"]),
                "resourcesSha256": _digest(self.records["resources"]),
                "journalSha256": _digest(self.records["smoke-journal"]),
                "restoration": copy.deepcopy(self.proof["restoration"]),
            }
            SmokeJournal(self.directory / COMPLETION_FILE).save(
                self.records["completion"]
            )
        self._verify_retained_directory()
        self.proof["recoveryOutcome"] = (
            AllocationOutcome.NO_OP.value
            if self.proof["restoration"]["writes"] == 0
            else SmokeOutcome.RESTORED.value
        )
        self.proof["cleanup"]["complete"] = True
        self.proof["outcome"] = SmokeOutcome.PASSED.value
        self.export_records()
        validate_later_job_receipt(
            self.proof,
            candidate_digest=self.runtime.image_digest,
            commit=self.context.source_commit,
            pipeline_id=self.context.pipeline_id,
            job_id=self.context.job_id,
            origin_job_id=self.origin_job_id,
            api=self.api,
            records=self.records,
        )
        return copy.deepcopy(self.proof)

    def export_records(self) -> None:
        """Publish only validated sanitized copies; never alter retained originals."""
        for name in RECOVERY_RECORD_NAMES:
            if name not in self.records:
                continue
            document, digest = self._read_record(name)
            if document != self.records[name]:
                raise IpamError("Retained recovery record differs before publication")
            SmokeJournal(self.runtime.output / "recovery" / (name + ".json")).save(
                document
            )
            key = "journal" if name == "smoke-journal" else name
            self.proof[key + "Sha256"] = digest

    def record_failure(self, error: BaseException) -> None:
        """Retain a bounded reason and redact detailed diagnostics at their owner.

        :param error: Handled recovery failure, never serialized into public proof.
        """
        code = "later_recovery_" + self.phase
        message = (
            "Recovery failed during "
            + self.phase
            + "; inspect "
            + FAILURE_DIAGNOSTIC
            + "."
        )
        if isinstance(error, OriginInvariantError):
            code, message = error.code, error.safe_message
        self.proof["outcome"] = SmokeOutcome.RECOVERY_REQUIRED.value
        self.proof["issues"] = [{"code": code, "message": message}]
        try:
            self.native.note(
                FAILURE_DIAGNOSTIC,
                "phase="
                + self.phase
                + " code="
                + code
                + " exception="
                + type(error).__name__
                + "\n"
                + str(error),
            )
        except FAILURES:
            self.proof["issues"].append(
                {
                    "code": "later_recovery_diagnostic_unavailable",
                    "message": "Sanitized failure diagnostics could not be retained.",
                }
            )


def run_later_recovery(
    config: PoolConfig,
    client: Client,
    context: PipelineContext,
    *,
    runtime: PodRecoveryRuntime,
    api: RecoveryApi,
    origin_job_id: str,
    client_factory: Callable[[], Client],
    execute: Callable = run_command,
    session_factory: type[LaterRecoverySession] = LaterRecoverySession,
) -> dict[str, object]:
    """Recover only a proven temporary smoke claim under a new protected execution."""
    session = session_factory(runtime, context, api, origin_job_id, execute=execute)
    try:
        with session:
            session.preflight(config)
            return session.execute(config, client, client_factory)
    except (
        *FAILURES,
        HttpApiError,
        GitLabApiError,
        SchemaError,
        ValidationError,
        WorkspaceError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
        SystemExit,
    ) as error:
        session.record_failure(error)
        raise LaterRecoveryError(session.proof) from interruption(error)
