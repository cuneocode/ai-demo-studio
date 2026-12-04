"""Qualify persisted VIP recovery in bounded, independently observed worker Pods.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import base64
import copy
import hashlib
import math
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Final, Self

from scripts.lib.k8s.cluster_workspace.configuration import (
    _require_mount_policy,
    read_documents,
    render_probe,
    storage_matches,
)
from scripts.lib.k8s.cluster_workspace.contracts import WorkspaceError
from scripts.lib.k8s.kubernetes_jobs import (
    OWNER_LABEL,
    RUN_LABEL,
    OwnedJobs,
    bounded_seconds,
    native_collection_items,
    read_native_object,
)
from scripts.lib.smoke.smoke import (
    FAILURES,
    SmokeError,
    SmokeOutcome,
    SmokeReceipt,
    interrupt_smoke_claim,
    recover_smoke,
    run_smoke,
)
from scripts.lib.smoke.smoke_journal import (
    SmokeJournal,
    encode_document,
    write_document,
)
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_openshift_provider import oc
from scripts.lib.toolbox.toolbox_output import sanitized_tail
from scripts.lib.toolbox.toolbox_process import (
    RETAINED_NOTE_CHARACTERS,
    NativeCommandError,
    run_command,
)

from ..diagnostics import warning_count
from ..http_api import HttpApiError, decode_json
from ..project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    REGISTRY_SECRET,
    WORKSPACE_STORAGE_CLASS,
    ci_key,
    project_name,
    read_yaml,
    required_env,
)
from .client import NetBoxClient
from .configuration import load_config
from .inventory import inspect_snapshot, read_snapshot
from .models import Client, IpamError, PipelineContext, PoolConfig, interruption
from .netbox_auth import NetBoxAuth
from .pod_recovery_contract import (
    CLUSTER_SCOPED_KINDS,
    CONTROL_FILE,
    CREDENTIAL_KEY,
    CREDENTIAL_MOUNT,
    CREDENTIAL_VOLUME,
    DIRECTORY,
    JOURNAL_FILE,
    OWNER_FILE,
    PARENT_LOSS_CHECKPOINT,
    WRITER_SIGKILL_EXIT,
    validate_pod_recovery_receipt,
)
from .source_snapshot import source_digest

RESOURCES_FILE: Final = "resources.json"
COMPLETION_FILE: Final = "completion.json"


def pool_document(config: PoolConfig) -> dict[str, object]:
    """Serialize the already validated block configuration for worker reuse."""
    return {
        "version": 1,
        "manager": config.manager,
        "blocks": [
            {
                "name": block.name,
                "prefixId": block.prefix_id,
                "startAddress": str(block.start_address),
                "addressCount": block.address_count,
                "firstSlot": block.first_slot,
                "enabled": block.enabled,
            }
            for block in config.blocks
        ],
    }


def _native(document: Mapping[str, object]) -> dict[str, str]:
    """Project only independently observed native identity into public evidence."""
    metadata = document["metadata"]
    if not isinstance(metadata, Mapping) or any(
        not isinstance(metadata.get(key), str) or not metadata[key]
        for key in ("name", "uid")
    ):
        raise IpamError("Recovery native identity is incomplete")
    return {key: metadata[key] for key in ("name", "uid")}


@dataclass(frozen=True, slots=True)
class PodRecoveryRuntime:
    """Carry resolved parent inputs; never discover credentials inside a worker."""

    root: Path
    workspace: Path
    output: Path
    namespace: str
    kubeconfig: Path
    image: str
    image_digest: str
    registry_secret: str
    parent_name: str
    parent_uid: str
    netbox_url: str
    credential_file: Path = field(repr=False)
    deadline_epoch: float
    storage_class: str

    @classmethod
    def from_inputs(
        cls,
        *,
        root: Path,
        workspace: Path,
        output: Path,
        environment: Mapping[str, str],
        identity: RunIdentity,
        observations: Mapping[str, object],
    ) -> Self:
        """Resolve only accepted project inputs and the registered smoke deadline."""
        project = project_name(root)
        inventory = read_yaml(root / "inventory/ci/smoke-tests.yaml")
        entries = inventory["spec"]["tests"]
        matches = [item for item in entries if item["name"] == "ipam.recover-smoke"]
        if len(matches) != 1 or type(matches[0]["timeoutSeconds"]) is not int:
            raise IpamError("Recovery smoke deadline is not registered")
        image = required_env(environment, "TOOLBOX_CANDIDATE_IMAGE")
        parent_name = environment.get("POD_NAME") or environment.get("HOSTNAME")
        parent_uid = observations.get("runnerPodUid")
        if (
            not parent_name
            or not isinstance(parent_uid, str)
            or not parent_uid
            or image.rsplit("@", 1)[-1] != identity.runner_digest
            or observations.get("toolboxDigest") != identity.runner_digest
            or observations.get("sourceCommit") != identity.commit
            or observations.get("pipelineId") != identity.pipeline_id
        ):
            raise IpamError("Recovery runtime differs from verified parent identity")
        return cls(
            root,
            workspace,
            output,
            required_env(environment, ci_key(project, CI_NAMESPACE)),
            Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG))),
            image,
            identity.runner_digest,
            required_env(environment, ci_key(project, REGISTRY_SECRET)),
            parent_name,
            parent_uid,
            required_env(environment, "NETBOX_API_URL"),
            Path(required_env(environment, "NETBOX_API_TOKEN_FILE")),
            time.time() + matches[0]["timeoutSeconds"],
            required_env(environment, ci_key(project, WORKSPACE_STORAGE_CLASS)),
        )


@dataclass(frozen=True, slots=True)
class PodRecoveryResult:
    """Return the established smoke receipt and its additional native Pod proof."""

    smoke: SmokeReceipt
    proof: dict[str, object]


class PodRecoveryError(IpamError):
    """Keep sanitized failed receipts when qualification or cleanup is incomplete."""

    def __init__(self, smoke: SmokeReceipt, proof: dict[str, object]) -> None:
        super().__init__(
            SmokeOutcome.RECOVERY_REQUIRED.value
            + ": inspect Pod recovery and cleanup evidence"
        )
        self.smoke, self.proof = smoke, proof


def failure_proof(context: PipelineContext) -> dict[str, object]:
    """Initialize nullable failed evidence from an already verified parent context."""
    proof = {
        "version": 1,
        "operation": "recover-smoke",
        "outcome": SmokeOutcome.RECOVERY_REQUIRED.value,
        "sourceCommit": context.source_commit,
        "pipelineId": context.pipeline_id,
        "jobId": context.job_id,
        **dict.fromkeys(
            (
                "parentPod",
                "workspace",
                "pair",
                "baselineSha256",
                "finalSha256",
                "journalSha256",
                "writer",
                "reader",
                "credentialSecret",
            )
        ),
        "cleanup": dict.fromkeys(
            (
                "complete",
                "jobsAbsent",
                "podsAbsent",
                "secretAbsent",
                "directoryAbsent",
                "seedUnchanged",
                "poolUnchanged",
                "workspaceUnchanged",
            ),
            False,
        ),
        "issues": [
            {
                "code": "pod_recovery_incomplete",
                "message": "Inspect original run ownership, worker observations and cleanup before retrying.",
            }
        ],
    }
    proof["cleanup"]["remainingResources"] = []
    return proof


class PodRecoverySession:
    """Own temporary resources while the verified parent retains its allocation lock."""

    def __init__(
        self,
        runtime: PodRecoveryRuntime,
        context: PipelineContext,
        *,
        execute: Callable = run_command,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        parent_loss: str | None = None,
        terminate: Callable[[], None] | None = None,
    ) -> None:
        """Bind injectable native I/O without acquiring resources in construction."""
        self.runtime, self.context = runtime, context
        self.execute, self.clock, self.sleep = execute, clock, sleep
        self.parent_loss, self.terminate = parent_loss, terminate
        self.run_id = context.pipeline_id + "-" + context.job_id
        self.labels = {
            RUN_LABEL: self.run_id,
            OWNER_LABEL: context.resource_group + "-recovery",
        }
        self.jobs = OwnedJobs(
            namespace=runtime.namespace,
            labels=self.labels,
            backend=self,
            error_type=IpamError,
            validate_pod=self.validate_pod,
            checkpoint=self.checkpoint_resources,
        )
        self.documents = None
        self.parent = None
        self.mount: Path | None = None
        self.directory: Path | None = None
        self._cleaned_directory: Path | None = None
        self.secret_name: str | None = None
        self.secret_uid: str | None = None
        self.storage = None
        self.owner = None
        self.source_hash = None
        self.resources: dict[str, object] | None = None
        self.worker_pods: dict[str, dict[str, str]] = {}
        self.proof = failure_proof(context)
        self.proof["issues"] = []

    def checkpoint_resources(self) -> None:
        """Persist exact original resource identities before admitting any writer."""
        if (
            self.resources is None
            or self.directory is None
            or self.directory == self._cleaned_directory
        ):
            return
        self.resources.update(
            pendingJobs=sorted(self.jobs.pending_jobs),
            jobs=[
                {"name": job.name, "uid": job.uid, "role": job.role}
                for job in self.jobs.jobs
            ],
            pods=list(self.worker_pods.values()),
            retiredJobUids=sorted(self.jobs.deleted_jobs),
            credentialSecret=(
                {"name": self.secret_name, "uid": self.secret_uid}
                if self.secret_name is not None and self.secret_uid is not None
                else None
            ),
        )
        SmokeJournal(self.directory / RESOURCES_FILE).save(self.resources)

    def __enter__(self) -> Self:
        """Establish cleanup ownership before the first temporary resource."""
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        """Attempt bounded owned-resource cleanup on successful and failed paths."""
        self.cleanup()
        return False

    def remaining_seconds(self, maximum: int = 30, *, cleaning: bool = False) -> int:
        """Reserve the final minute for bounded cleanup rather than new work."""
        return bounded_seconds(
            self.runtime.deadline_epoch,
            self.clock(),
            maximum,
            cleaning=cleaning,
            error_type=IpamError,
            message="Recovery operation deadline exhausted",
        )

    def kubernetes(
        self,
        *args: str,
        input_text: str | None = None,
        cleaning: bool = False,
        maximum: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        """Keep raw Kubernetes documents and credential stdin out of diagnostics."""
        try:
            result = self.execute(
                oc(self.runtime.kubeconfig, "--request-timeout=25s", *args),
                input_text=input_text,
                timeout=self.remaining_seconds(maximum, cleaning=cleaning),
            )
        except (NativeCommandError, OSError, subprocess.SubprocessError):
            raise IpamError(
                "Recovery native request failed; inspect owned-resource evidence"
            ) from None
        if result.returncode or warning_count(result.stdout + (result.stderr or "")):
            raise IpamError("Recovery native request failed or emitted a warning")
        return result

    def get(
        self,
        kind: str,
        name: str = "",
        *,
        optional: bool = False,
        cleaning: bool = False,
        selector: str = "",
    ) -> dict[str, object] | None:
        """Read a named object or collection through the explicit project kubeconfig."""
        return read_native_object(
            self,
            kind,
            name,
            namespace=self.runtime.namespace,
            cluster_scoped=CLUSTER_SCOPED_KINDS,
            decode=self._decode_native,
            optional=optional,
            cleaning=cleaning,
            selector=selector,
        )

    @staticmethod
    def _decode_native(text: str) -> dict[str, object]:
        """Keep recovery's existing strict JSON and object error boundary."""
        document = decode_json(text.encode())
        if not isinstance(document, dict):
            raise IpamError("Recovery native response is not an object")
        return document

    def items(
        self, kind: str, *, selector: str = "", cleaning: bool = False
    ) -> tuple[dict[str, object], ...]:
        """Reject truncated or malformed native collections."""
        return native_collection_items(
            self.get(kind, selector=selector, cleaning=cleaning),
            object_reader=self.jobs.object,
            error_type=IpamError,
            message="Recovery native collection is incomplete",
        )

    def note(self, name: str, text: str) -> None:
        """Retain bounded diagnostics with both raw and encoded credential removed."""
        if Path(name).name != name:
            raise IpamError("Recovery diagnostic basename is unsafe")
        auth = NetBoxAuth.from_file(self.runtime.credential_file)
        private = (auth.credential, base64.b64encode(auth.credential.encode()).decode())
        safe = sanitized_tail(text, private, limit=RETAINED_NOTE_CHARACTERS)
        self.runtime.output.mkdir(parents=True, exist_ok=True)
        (self.runtime.output / name).write_text(safe, encoding="utf-8")

    def observe_storage(self, *, cleaning: bool = False) -> dict[str, object]:
        """Reuse the retained-workspace binding contract without provisioning storage."""
        desired = self.documents.workspace
        pvc = self.get("pvc", desired["metadata"]["name"], cleaning=cleaning)
        pv = self.get("pv", pvc["spec"]["volumeName"], cleaning=cleaning)
        storage_class = self.get(
            "storageclass", pvc["spec"]["storageClassName"], cleaning=cleaning
        )
        storage_matches(pvc, pv, storage_class, desired, self.runtime.namespace)
        observed = {"claim": _native(pvc), "volume": _native(pv)}
        if self.storage is not None and observed != self.storage:
            raise IpamError("Recovery original PVC or PV identity changed")
        return observed

    def validate_pod(
        self, pod: Mapping[str, object], *, image_digest: str | None = None
    ) -> None:
        """Verify original mount policy and the only permitted worker volumes."""
        spec = pod["spec"]
        _require_mount_policy(spec, "IPAM recovery Pod")
        volumes = {item["name"]: item for item in spec["volumes"]}
        if (
            volumes.get("installer-state", {})
            .get("persistentVolumeClaim", {})
            .get("claimName")
            != self.storage["claim"]["name"]
        ):
            raise IpamError("Recovery worker changed its retained claim")
        secret = volumes.get(CREDENTIAL_VOLUME, {}).get("secret", {})
        if secret.get("secretName") != self.secret_name:
            raise IpamError("Recovery worker changed its credential source")
        containers = spec.get("containers", [])
        image = containers[0].get("image") if len(containers) == 1 else None
        if (
            not isinstance(image, str)
            or "@" not in image
            or image.rsplit("@", 1)[-1] != (image_digest or self.runtime.image_digest)
            or (image_digest is None and image != self.runtime.image)
        ):
            raise IpamError("Recovery worker image differs from its recorded identity")
        mounts = {item["name"]: item for item in containers[0]["volumeMounts"]}
        if (
            mounts.get("installer-state", {}).get("mountPath") != str(self.mount)
            or mounts["installer-state"].get("readOnly", False)
            or "subPath" in mounts["installer-state"]
            or mounts.get(CREDENTIAL_VOLUME, {}).get("mountPath") != CREDENTIAL_MOUNT
            or mounts[CREDENTIAL_VOLUME].get("readOnly") is not True
        ):
            raise IpamError("Recovery worker mount policy differs")

    def preflight(self) -> None:
        """Verify parent, storage, image and required permissions before NetBox writes."""
        self.documents = read_documents(
            self.runtime.workspace,
            self.runtime.workspace.with_name("runner-values.yaml"),
            self.runtime.workspace.with_name("workspace-probe.yaml"),
            storage_class=self.runtime.storage_class,
        )
        self.parent = self.get("pod", self.runtime.parent_name)
        if (
            _native(self.parent)
            != {"name": self.runtime.parent_name, "uid": self.runtime.parent_uid}
            or self.parent.get("status", {}).get("phase") != "Running"
        ):
            raise IpamError("Recovery parent Pod differs from native CI proof")
        builds = [
            item
            for item in self.parent["spec"].get("containers", [])
            if item.get("name") == "build"
        ]
        if len(builds) != 1:
            raise IpamError("Recovery parent build container identity is ambiguous")
        build = builds[0]
        statuses = [
            item
            for item in self.parent["status"]["containerStatuses"]
            if item["name"] == "build"
        ]
        if (
            len(statuses) != 1
            or statuses[0]["imageID"].rsplit("@", 1)[-1] != self.runtime.image_digest
        ):
            raise IpamError("Recovery parent image differs from verified toolbox")
        self.storage = self.observe_storage()
        volumes = {
            item["name"]
            for item in self.parent["spec"]["volumes"]
            if item.get("persistentVolumeClaim", {}).get("claimName")
            == self.storage["claim"]["name"]
        }
        mounts = [
            item["mountPath"]
            for item in build.get("volumeMounts", [])
            if item["name"] in volumes
            and not item.get("readOnly", False)
            and "subPath" not in item
        ]
        if len(mounts) != 1:
            raise IpamError("Recovery parent does not mount exactly the original claim")
        self.mount = Path(mounts[0])
        if (
            not self.mount.is_absolute()
            or self.mount.is_symlink()
            or not self.mount.is_dir()
            or not os.access(self.mount, os.W_OK | os.X_OK)
        ):
            raise IpamError("Recovery retained mount is unavailable or unsafe")
        for kind, verbs in (
            ("jobs", ("get", "list", "create", "delete")),
            ("pods", ("get", "list")),
            ("pods/log", ("get",)),
            ("events", ("list",)),
            ("secrets", ("get", "create", "delete")),
        ):
            for verb in verbs:
                response = self.kubernetes(
                    "-n", self.runtime.namespace, "auth", "can-i", verb, kind
                )
                if response.stdout.strip() != "yes":
                    raise IpamError("Recovery required Kubernetes access is missing")
        NetBoxAuth.from_file(self.runtime.credential_file)
        self.proof["parentPod"] = _native(self.parent)
        self.proof["workspace"] = {
            "namespace": self.runtime.namespace,
            **self.storage,
            "directory": DIRECTORY + "/" + self.run_id,
        }

    def prepare(self, config: PoolConfig) -> SmokeJournal:
        """Create one private directory, source snapshot and temporary credential Secret."""
        directory = self.mount / DIRECTORY / self.run_id
        if (
            directory.parent.is_symlink()
            or directory.exists()
            or directory.is_symlink()
        ):
            raise IpamError("Recovery directory already exists or is unsafe")
        directory.parent.mkdir(mode=0o700, exist_ok=True)
        directory.mkdir(mode=0o700)
        self.directory = directory
        self.owner = {
            "sourceCommit": self.context.source_commit,
            "pipelineId": self.context.pipeline_id,
            "jobId": self.context.job_id,
            "parentPod": self.proof["parentPod"],
            "workspace": self.storage,
        }
        write_document(directory / OWNER_FILE, self.owner)
        source = directory / "source"
        source.mkdir(mode=0o700)
        shutil.copytree(
            self.runtime.root / "scripts",
            source / "scripts",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        self.source_hash = source_digest(source)
        configuration = pool_document(config)
        write_document(directory / "blocks.json", configuration)
        self.resources = {
            "version": 1,
            "ownerSha256": hashlib.sha256(encode_document(self.owner)).hexdigest(),
            "namespace": self.runtime.namespace,
            "sourceSha256": self.source_hash,
            "configSha256": hashlib.sha256(encode_document(configuration)).hexdigest(),
            "imageDigest": self.runtime.image_digest,
            "latestRecovery": None,
            "writerCheckpoint": None,
        }
        self.checkpoint_resources()
        name = (
            config.manager[:30].rstrip("-")
            + "-recovery-"
            + hashlib.sha256(self.run_id.encode()).hexdigest()[:16]
        )
        if self.get("secret", name, optional=True) is not None:
            raise IpamError("Recovery credential Secret already exists")
        self.secret_name = name
        self.checkpoint_resources()
        auth = NetBoxAuth.from_file(self.runtime.credential_file)
        desired = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": name,
                "namespace": self.runtime.namespace,
                "labels": self.labels,
            },
            "type": "Opaque",
            "immutable": True,
            "data": {
                CREDENTIAL_KEY: base64.b64encode(auth.credential.encode()).decode()
            },
        }
        observed = decode_json(
            self.kubernetes(
                "-n",
                self.runtime.namespace,
                "create",
                "-f",
                "-",
                "-o",
                "json",
                input_text=encode_document(desired).decode(),
            ).stdout.encode()
        )
        if _native(observed)["name"] != name:
            raise IpamError("Recovery credential Secret identity differs")
        self.secret_uid = _native(observed)["uid"]
        self.checkpoint_resources()
        fresh = self.get("secret", name)
        if (
            _native(fresh) != _native(observed)
            or fresh.get("data") != desired["data"]
            or fresh.get("immutable") is not True
        ):
            raise IpamError("Recovery credential Secret read-back differs")
        self.jobs.require_owner(fresh, self.secret_uid)
        self.proof["credentialSecret"] = _native(fresh)
        return SmokeJournal(directory / JOURNAL_FILE)

    def _job(self, role: str) -> object:
        """Render the accepted probe template with the explicit IPAM worker adapter."""
        self.observe_storage()
        spec = self.parent["spec"]
        build = next(item for item in spec["containers"] if item["name"] == "build")
        requests = build.get("resources", {}).get("requests", {})
        name = (
            self.labels[OWNER_LABEL][:30].rstrip("-")
            + "-"
            + role
            + "-"
            + hashlib.sha256(self.run_id.encode()).hexdigest()[:12]
        )
        desired = render_probe(
            self.documents.probe_template,
            {
                "PROBE_JOB_NAME": name,
                "PROBE_NAMESPACE": self.runtime.namespace,
                "PROBE_RUN_ID": self.run_id,
                "PROBE_SERVICE_ACCOUNT": spec["serviceAccountName"],
                "PROBE_REGISTRY_SECRET": self.runtime.registry_secret,
                "PROBE_IMAGE": self.runtime.image,
                "PROBE_ROLE": role,
                "PROBE_DEADLINE_EPOCH": str(math.floor(self.runtime.deadline_epoch)),
                "PROBE_SOURCE_COMMIT": self.context.source_commit,
                "PROBE_CPU_REQUEST": str(requests.get("cpu", "0")),
                "PROBE_MEMORY_REQUEST": str(requests.get("memory", "0")),
                "WORKSPACE_MOUNT": str(self.mount),
                "WORKSPACE_CLAIM": self.storage["claim"]["name"],
            },
        )
        for metadata in (desired["metadata"], desired["spec"]["template"]["metadata"]):
            metadata["labels"].update(self.labels)
        worker = desired["spec"]["template"]["spec"]
        container = worker["containers"][0]
        container.update(
            command=["python3", "-m", "scripts.lib.ipam.pod_worker"],
            args=[
                "--role",
                role,
                "--control",
                str(self.directory / CONTROL_FILE),
                "--credential-file",
                CREDENTIAL_MOUNT + "/" + CREDENTIAL_KEY,
            ],
            workingDir=str(self.directory / "source"),
        )
        container["env"].append({"name": "PYTHONDONTWRITEBYTECODE", "value": "1"})
        container["volumeMounts"].append(
            {"name": CREDENTIAL_VOLUME, "mountPath": CREDENTIAL_MOUNT, "readOnly": True}
        )
        worker["volumes"].append(
            {
                "name": CREDENTIAL_VOLUME,
                "secret": {"secretName": self.secret_name, "defaultMode": 0o444},
            }
        )
        self.validate_pod({"spec": worker})
        return self.jobs.create(desired, role)

    def _admit(self, job: object, role: str) -> None:
        """Release a waiting worker only after its actual Pod and image are verified."""
        while True:
            _, pod = self.jobs.observe(job)
            if pod is not None:
                statuses = pod.get("status", {}).get("containerStatuses", [])
                if pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
                    raise IpamError("Recovery worker exited before native admission")
                if pod.get("status", {}).get("phase") == "Running" and statuses:
                    if (
                        len(statuses) != 1
                        or statuses[0].get("name") != "probe"
                        or statuses[0].get("imageID", "").rsplit("@", 1)[-1]
                        != self.runtime.image_digest
                        or not statuses[0].get("state", {}).get("running")
                        or _native(pod)["uid"] == self.runtime.parent_uid
                    ):
                        raise IpamError("Recovery worker admission identity differs")
                    self.observe_storage()
                    observed_pod = _native(pod)
                    self.worker_pods[observed_pod["uid"]] = {
                        **observed_pod,
                        "jobUid": job.uid,
                    }
                    self.checkpoint_resources()
                    write_document(
                        self.directory / ("admission-" + role + ".json"),
                        {
                            "owner": self.owner,
                            "worker": _native(pod),
                            "imageDigest": self.runtime.image_digest,
                        },
                    )
                    return
            self.remaining_seconds()
            self.sleep(0.2)

    def interruption(
        self,
        request: Mapping[str, object],
        stage: dict[str, object],
        journal: SmokeJournal,
    ) -> tuple[dict[str, object], dict[str, object]]:
        """Translate native failures before the existing smoke recovery boundary."""
        try:
            return self._interruption(request, stage, journal)
        except (HttpApiError, WorkspaceError, subprocess.SubprocessError):
            raise IpamError("Recovery worker observation failed") from None

    def _interruption(
        self,
        request: Mapping[str, object],
        stage: dict[str, object],
        journal: SmokeJournal,
    ) -> tuple[dict[str, object], dict[str, object]]:
        """Observe writer death, remove it, then recover in a distinct reader Pod."""
        self.proof["pair"] = {
            "block": stage["block"],
            "slot": stage["slot"],
            "apiObjectId": stage["api"]["objectId"],
            "ingressObjectId": stage["ingress"]["objectId"],
        }
        self.proof["baselineSha256"] = hashlib.sha256(
            encode_document(stage["baseline"])
        ).hexdigest()
        control = {
            "owner": self.owner,
            "context": {
                "source_commit": self.context.source_commit,
                "pipeline_id": self.context.pipeline_id,
                "job_id": self.context.job_id,
                "protected": self.context.protected,
                "resource_group": self.context.resource_group,
            },
            "request": request,
            "sourceSha256": self.source_hash,
            "netboxUrl": self.runtime.netbox_url,
            "imageDigest": self.runtime.image_digest,
            "deadlineEpoch": self.runtime.deadline_epoch,
            "journalSha256": journal.load()[1],
        }
        write_document(self.directory / CONTROL_FILE, control)
        writer = self._job("writer")
        self._admit(writer, "writer")
        pod, code = self.jobs.wait_for_exit(
            writer, image_digest=self.runtime.image_digest, container="probe"
        )
        self.proof["writer"] = {
            "job": {"name": writer.name, "uid": writer.uid},
            "pod": _native(pod),
            "imageDigest": self.runtime.image_digest,
            "exitCode": code,
            "journalPersisted": False,
            "jobAbsentBeforeReader": False,
            "podAbsentBeforeReader": False,
        }
        if code != WRITER_SIGKILL_EXIT:
            raise IpamError("Recovery writer did not exit through SIGKILL")
        interrupted, _ = SmokeJournal(self.directory / "interruption.json").load()
        persisted, digest = journal.load()
        if (
            interrupted.get("journal") != persisted
            or interrupted.get("journalSha256") != digest
            or interrupted.get("persisted") is not True
        ):
            raise IpamError("Recovery writer journal read-back differs")
        stage.update(persisted)
        self.proof["writer"]["journalPersisted"] = True
        self.proof["journalSha256"] = digest
        self.resources["writerCheckpoint"] = {
            "job": {"name": writer.name, "uid": writer.uid},
            "pod": _native(pod),
            "exitCode": code,
            "journalSha256": digest,
        }
        self.checkpoint_resources()
        if self.parent_loss is not None:
            if self.parent_loss != PARENT_LOSS_CHECKPOINT:
                raise IpamError("Recovery parent-loss checkpoint is unsupported")
            owner, _ = SmokeJournal(self.directory / OWNER_FILE).load()
            resources, _ = SmokeJournal(self.directory / RESOURCES_FILE).load()
            if owner != self.owner or resources != self.resources:
                raise IpamError("Recovery parent-loss checkpoint read-back differs")
            if self.terminate is not None:
                self.terminate()
            else:
                os.kill(os.getpid(), signal.SIGKILL)
            raise IpamError("Recovery parent termination returned unexpectedly")
        self.jobs.collect_job(writer, container="probe")
        self.jobs.delete_job(writer, cleaning=False)
        self.proof["writer"].update(
            jobAbsentBeforeReader=True, podAbsentBeforeReader=True
        )
        control["journalSha256"] = digest
        write_document(self.directory / CONTROL_FILE, control)
        reader = self._job("reader")
        self._admit(reader, "reader")
        pod, code = self.jobs.wait_for_exit(
            reader, image_digest=self.runtime.image_digest, container="probe"
        )
        self.proof["reader"] = {
            "job": {"name": reader.name, "uid": reader.uid},
            "pod": _native(pod),
            "imageDigest": self.runtime.image_digest,
            "exitCode": code,
            "journalSha256": digest,
        }
        if code != 0:
            raise IpamError("Recovery reader did not complete restoration")
        recovery, _ = SmokeJournal(self.directory / "recovery.json").load()
        if recovery.get("journalSha256") != digest:
            raise IpamError("Recovery reader used a different persisted journal")
        self.jobs.collect_job(reader, container="probe")
        self.jobs.delete_job(reader, cleaning=False)
        return interrupted, recovery

    def quiesce(self) -> None:
        """Stop all owned workers before the parent may attempt pair restoration."""
        errors = self.jobs.quiesce(
            collect=lambda job: self.jobs.collect_job(job, container="probe")
        )
        if errors:
            raise IpamError("Recovery workers could not be independently quiesced")

    def cleanup_secret(self) -> None:
        """Remove only the original credential object using its captured UID."""
        if self.secret_name is None:
            return
        current = self.get("secret", self.secret_name, optional=True, cleaning=True)
        if current is not None:
            if self.secret_uid is None:
                self.jobs.require_owner(current, _native(current)["uid"])
                self.secret_uid = _native(current)["uid"]
            self.jobs.require_owner(current, self.secret_uid)
            self.jobs.delete_uid(
                "secrets", self.secret_name, self.secret_uid, cleaning=True
            )
        if (
            self.get("secret", self.secret_name, optional=True, cleaning=True)
            is not None
        ):
            raise IpamError("Recovery credential Secret remains")

    def cleanup(self) -> bool:
        """Remove only observed run-owned resources and prove absence independently."""
        clean = self.proof["cleanup"]
        remaining = []
        try:
            self.quiesce()
            clean["jobsAbsent"] = clean["podsAbsent"] = True
        except (*FAILURES, HttpApiError, WorkspaceError, subprocess.SubprocessError):
            remaining.append("kubernetes:owned-workers")
        if clean["podsAbsent"]:
            try:
                self.cleanup_secret()
                clean["secretAbsent"] = True
            except (
                *FAILURES,
                HttpApiError,
                WorkspaceError,
                subprocess.SubprocessError,
            ):
                remaining.append("kubernetes:credential-secret")
            try:
                if self.directory is not None:
                    if self.directory == self._cleaned_directory:
                        if (
                            self.directory.exists()
                            or self.directory.is_symlink()
                            or self.directory.parent.is_symlink()
                        ):
                            raise IpamError("Recovery directory remains")
                    else:
                        owner, _ = SmokeJournal(self.directory / OWNER_FILE).load()
                        if (
                            owner != self.owner
                            or self.directory.is_symlink()
                            or self.directory.parent.is_symlink()
                        ):
                            raise IpamError("Recovery directory ownership differs")
                        journal_path = self.directory / JOURNAL_FILE
                        if journal_path.exists():
                            stage, _ = SmokeJournal(journal_path).load()
                            write_document(self.runtime.output / JOURNAL_FILE, stage)
                        shutil.rmtree(self.directory)
                        if self.directory.exists() or self.directory.is_symlink():
                            raise IpamError("Recovery directory remains")
                        self._cleaned_directory = self.directory
                clean["directoryAbsent"] = True
            except (
                *FAILURES,
                HttpApiError,
                WorkspaceError,
                subprocess.SubprocessError,
            ):
                remaining.append("workspace:qualification-directory")
        try:
            if self.storage is not None:
                clean["workspaceUnchanged"] = (
                    self.observe_storage(cleaning=True) == self.storage
                )
        except (*FAILURES, HttpApiError, WorkspaceError, subprocess.SubprocessError):
            remaining.append("workspace:original-binding-unverified")
        clean["remainingResources"] = remaining
        clean["complete"] = not remaining and all(
            value is True
            for key, value in clean.items()
            if key not in ("complete", "remainingResources")
        )
        return clean["complete"]


def run_worker(
    role: str,
    control_path: Path,
    credential_file: Path,
    *,
    pod_uid: str,
    client_factory: Callable[[], Client] | None = None,
    terminate: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Perform one internal role using the same durable parent execution context."""
    control, _ = SmokeJournal(control_path).load()
    directory = control_path.parent
    owner, _ = SmokeJournal(directory / OWNER_FILE).load()
    if (
        role not in ("writer", "reader")
        or control_path.name != CONTROL_FILE
        or directory.is_symlink()
        or directory.parent.is_symlink()
        or owner != control.get("owner")
        or time.time() >= control["deadlineEpoch"]
    ):
        raise IpamError("Recovery worker control identity or deadline differs")
    context = PipelineContext(**control["context"])
    config = load_config(directory / "blocks.json")
    context.validate(config.manager)
    if (
        directory.name != context.pipeline_id + "-" + context.job_id
        or directory.parent.name != DIRECTORY
        or owner.get("sourceCommit") != context.source_commit
        or owner.get("pipelineId") != context.pipeline_id
        or owner.get("jobId") != context.job_id
    ):
        raise IpamError("Recovery worker changed the original pipeline context")
    if source_digest(directory / "source") != control["sourceSha256"]:
        raise IpamError("Recovery worker source snapshot differs")
    journal = SmokeJournal(directory / JOURNAL_FILE)
    stage, digest = journal.load()
    if digest != control["journalSha256"]:
        raise IpamError("Recovery worker journal digest differs")
    admission_path = directory / ("admission-" + role + ".json")
    if not isinstance(pod_uid, str) or not pod_uid:
        raise IpamError("Recovery worker native Pod UID is missing")
    while not admission_path.exists():
        if admission_path.is_symlink() or time.time() >= control["deadlineEpoch"]:
            raise IpamError("Recovery worker admission deadline exhausted")
        time.sleep(0.2)
    admission, _ = SmokeJournal(admission_path).load()
    if (
        admission.get("owner") != owner
        or admission.get("worker", {}).get("uid") != pod_uid
        or admission.get("imageDigest") != control["imageDigest"]
    ):
        raise IpamError("Recovery worker native admission differs")
    client = (
        client_factory()
        if client_factory is not None
        else NetBoxClient(control["netboxUrl"], NetBoxAuth.from_file(credential_file))
    )
    if role == "writer":
        result = interrupt_smoke_claim(
            control["request"], config, client, context, stage=stage, journal=journal
        )
        write_document(directory / "interruption.json", result)
        if terminate is not None:
            terminate()
        else:
            os.kill(os.getpid(), signal.SIGKILL)
        raise IpamError("Recovery writer termination returned unexpectedly")
    result = recover_smoke(config, client, context, journal=journal).to_dict()
    result["freshClient"] = True
    write_document(directory / "recovery.json", result)
    return result


def run_pod_recovery(
    config: PoolConfig,
    seeds: Sequence[Mapping[str, object]],
    client: Client,
    context: PipelineContext,
    *,
    runtime: PodRecoveryRuntime,
    client_factory: Callable[[], Client],
    progress: Callable[[SmokeReceipt], None] | None = None,
    execute: Callable = run_command,
    parent_loss: str | None = None,
    terminate: Callable[[], None] | None = None,
) -> PodRecoveryResult:
    """Run established smoke phases with a real killed writer and fresh-Pod backend."""
    smoke = SmokeReceipt({})
    if parent_loss not in (None, PARENT_LOSS_CHECKPOINT):
        raise IpamError("Recovery parent-loss checkpoint is unsupported")
    options = {}
    if parent_loss is not None:
        options["parent_loss"] = parent_loss
    if terminate is not None:
        options["terminate"] = terminate
    session = PodRecoverySession(runtime, context, execute=execute, **options)
    failed = False
    cancelled = None
    try:
        with session:
            context.validate(config.manager)
            session.preflight()
            journal = session.prepare(config)
            smoke = run_smoke(
                config,
                seeds,
                client,
                context,
                journal=journal,
                client_factory=client_factory,
                progress=progress,
                interruption_backend=session.interruption,
                before_failure_recovery=session.quiesce,
            )
            document = smoke.to_dict()
            session.proof["finalSha256"] = hashlib.sha256(
                encode_document(document["final"])
            ).hexdigest()
            session.proof["cleanup"]["poolUnchanged"] = (
                document["final"] == document["baseline"]
            )
            session.proof["cleanup"]["seedUnchanged"] = session.proof["cleanup"][
                "poolUnchanged"
            ]
    except (
        *FAILURES,
        HttpApiError,
        WorkspaceError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
        SystemExit,
    ) as error:
        failed = True
        cancelled = interruption(error)
        if isinstance(error, SmokeError):
            smoke = error.receipt
            try:
                observed = inspect_snapshot(
                    config, read_snapshot(config, client_factory())
                ).to_dict()
                restored = observed == smoke.to_dict().get("baseline")
                session.proof["cleanup"]["poolUnchanged"] = restored
                session.proof["cleanup"]["seedUnchanged"] = restored
                session.proof["finalSha256"] = hashlib.sha256(
                    encode_document(observed)
                ).hexdigest()
                cleanup = session.proof["cleanup"]
                cleanup["complete"] = cleanup["remainingResources"] == [] and all(
                    value is True
                    for key, value in cleanup.items()
                    if key not in ("complete", "remainingResources")
                )
            except (*FAILURES, HttpApiError):
                session.proof["cleanup"]["remainingResources"].append(
                    "netbox:baseline-unverified"
                )
    if not failed and session.proof["cleanup"]["complete"]:
        session.proof["outcome"] = SmokeOutcome.PASSED.value
        try:
            validate_pod_recovery_receipt(
                session.proof, smoke.to_dict(), candidate_digest=runtime.image_digest
            )
        except IpamError:
            failed = True
    else:
        failed = True
    if failed:
        session.proof["outcome"] = SmokeOutcome.RECOVERY_REQUIRED.value
        session.proof["issues"] = [
            {
                "code": "pod_recovery_incomplete",
                "message": "Inspect original run ownership, worker observations and cleanup before retrying.",
            }
        ]
        raise PodRecoveryError(smoke, copy.deepcopy(session.proof)) from cancelled
    return PodRecoveryResult(smoke, copy.deepcopy(session.proof))
