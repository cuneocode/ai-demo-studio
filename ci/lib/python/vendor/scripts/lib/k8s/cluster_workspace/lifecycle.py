"""Own bounded workspace reconciliation, probe lifecycle and cleanup evidence.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from scripts.lib.diagnostics import OTHER_PROGRAM_WARNINGS_NOTE, WarningTally
from scripts.lib.k8s.kubernetes_jobs import (
    CLEANUP_RESERVE_SECONDS,
    OwnedJobs,
    bounded_seconds,
    native_collection_items,
    read_native_object,
)
from scripts.lib.smoke.smoke_contract import WORKSPACE_JOB, WORKSPACE_RECONCILE_JOB
from scripts.lib.smoke.toolbox_smoke import CHECKS, make_smoke_record, write_smoke
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_openshift_provider import oc
from scripts.lib.toolbox.toolbox_output import sanitized_tail
from scripts.lib.toolbox.toolbox_process import (
    RETAINED_NOTE_CHARACTERS,
    NativeCommandError,
    run_command,
)
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

from .configuration import (
    HOSTNAME_LABEL,
    PROBE_HOSTNAME_PARAMETER,
    _fragment,
    _json,
    _object,
    _require_mount_policy,
    _text,
    merge_runner_config,
    render_probe,
    storage_matches,
    verify_probe_placement,
)
from .contracts import (
    CLUSTER_SCOPED_KINDS,
    OWNER_LABEL,
    PROBE_DIRECTORY,
    PROBE_OWNER,
    RUN_LABEL,
    Executor,
    Operation,
    OwnedJob,
    ProjectApi,
    WorkerOutcome,
    WorkerRole,
    WorkspaceConfig,
    WorkspaceDocuments,
    WorkspaceError,
)
from .worker import worker

LOGGER: Final = logging.getLogger(__package__)
# Evidence file with the number of warning lines other programs wrote.


@dataclass
class WorkspaceSession:
    """Own one bounded operation and its exact temporary Kubernetes resources.

    :param config: Resolved immutable invocation inputs.
    :param documents: Three approved native documents.
    :param identity: Independently resolved source and running-image identity.
    :param api: Existing project-bound GitLab transport.
    :param execute: Injected bounded native executor.
    :param clock: Injectable Unix clock shared with worker deadlines.
    :param sleep: Injectable polling wait.
    """

    config: WorkspaceConfig
    documents: WorkspaceDocuments
    identity: RunIdentity
    api: ProjectApi
    execute: Executor = run_command
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    jobs: list[OwnedJob] = field(default_factory=list, init=False)
    pending_jobs: set[str] = field(default_factory=set, init=False)
    retired_jobs: set[str] = field(default_factory=set, init=False)
    orphan_pods: dict[str, str] = field(default_factory=dict, init=False)
    remaining: list[str] = field(default_factory=list, init=False)
    checks: dict[str, bool] = field(
        default_factory=lambda: dict.fromkeys(CHECKS, False), init=False
    )
    warnings: int = field(default=0, init=False)
    # oc/helm output: only our own warning lines reach warnings;
    # other programs' lines are counted here and written to
    # OTHER_PROGRAM_WARNINGS_NOTE.
    native_warnings: WarningTally = field(default_factory=WarningTally, init=False)
    writes: list[str] = field(default_factory=list, init=False)
    marker_created: bool = field(default=False, init=False)
    reused: bool = field(default=False, init=False)
    before_storage: tuple[str, str, str] | None = field(default=None, init=False)

    job_lifecycle: OwnedJobs[WorkerRole] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Bind shared Job operations to this session's existing I/O and ownership."""
        self.job_lifecycle = OwnedJobs(
            namespace=self.config.namespace,
            labels={RUN_LABEL: self.config.run_id, OWNER_LABEL: PROBE_OWNER},
            backend=self,
            error_type=WorkspaceError,
            validate_pod=self._validate_probe_pod,
            jobs=self.jobs,
            pending_jobs=self.pending_jobs,
        )

    @staticmethod
    def _validate_probe_pod(pod: Mapping[str, object]) -> None:
        """Preserve the workspace mount policy on an independently admitted Pod.

        :param pod: Native Pod selected through its captured Job ownership.
        """
        _require_mount_policy(
            _object(pod.get("spec"), "admitted probe Pod spec"),
            "admitted probe Pod",
        )

    def remaining_seconds(self, maximum: int = 30, *, cleaning: bool = False) -> int:
        """Charge every command against the invocation deadline and cleanup reserve.

        :param maximum: Per-command upper bound in seconds.
        :param cleaning: Spend the reserved cleanup time only during teardown.
        :returns: Positive remaining command timeout.
        :raises WorkspaceError: The applicable deadline has expired.
        """
        return bounded_seconds(
            self.config.deadline_epoch,
            self.clock(),
            maximum,
            cleaning=cleaning,
            error_type=WorkspaceError,
            message="workspace operation deadline exhausted",
        )

    def command(
        self,
        arguments: Sequence[str],
        *,
        input_text: str | None = None,
        maximum: int = 30,
        cleaning: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run one bounded command without publishing its private native output.

        :param arguments: Explicit argument vector, with no shell interpolation.
        :param input_text: Optional private native document on standard input.
        :param maximum: Upper duration bound.
        :param cleaning: Select the existing cleanup reserve.
        :returns: Successful captured native output.
        :raises WorkspaceError: Execution fails or its bound is exhausted.
        """
        try:
            result = self.execute(
                tuple(arguments),
                input_text=input_text,
                timeout=self.remaining_seconds(maximum, cleaning=cleaning),
            )
        except NativeCommandError as error:
            self.warnings += self.native_warnings(error.output)
            raise WorkspaceError(
                "native workspace command failed with exit " + str(error.returncode)
            ) from None
        except (OSError, subprocess.SubprocessError) as error:
            raise WorkspaceError(
                "native workspace command could not finish: " + type(error).__name__
            ) from None
        self.warnings += self.native_warnings(result.stdout + (result.stderr or ""))
        if result.returncode:
            raise WorkspaceError(
                "native workspace command failed with exit " + str(result.returncode)
            )
        return result

    def kubernetes(
        self,
        *arguments: str,
        input_text: str | None = None,
        cleaning: bool = False,
        maximum: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        """Use only the explicit project kubeconfig for a bounded Kubernetes request.

        :param arguments: Native OpenShift arguments.
        :param input_text: Optional native document.
        :param cleaning: Select cleanup time.
        :param maximum: Command upper bound.
        :returns: Successful captured response.
        """
        return self.command(
            oc(self.config.kubeconfig, "--request-timeout=25s", *arguments),
            input_text=input_text,
            cleaning=cleaning,
            maximum=maximum,
        )

    def get(
        self,
        kind: str,
        name: str = "",
        *,
        optional: bool = False,
        cleaning: bool = False,
        selector: str = "",
    ) -> dict[str, object] | None:
        """Read one named native object or one bounded namespace collection.

        :param kind: Kubernetes resource kind.
        :param name: Exact name; empty selects a collection.
        :param optional: Permit a genuinely absent named object.
        :param cleaning: Select cleanup time.
        :param selector: Explicit collection label selector.
        :returns: Native object, or None for an absent optional object.
        """
        return read_native_object(
            self,
            kind,
            name,
            namespace=self.config.namespace,
            cluster_scoped=CLUSTER_SCOPED_KINDS,
            decode=_json,
            optional=optional,
            cleaning=cleaning,
            selector=selector,
        )

    def items(
        self, kind: str, *, selector: str = "", cleaning: bool = False
    ) -> tuple[dict[str, object], ...]:
        """Require a complete native collection returned by the API server.

        :param kind: Selected native resource kind.
        :param selector: Narrow ownership selector where applicable.
        :param cleaning: Select cleanup time.
        :returns: Independently decoded resource mappings.
        :raises WorkspaceError: Collection items are malformed.
        """
        return native_collection_items(
            self.get(kind, selector=selector, cleaning=cleaning),
            object_reader=self.job_lifecycle.object,
            error_type=WorkspaceError,
            message="native collection is incomplete",
        )

    def note(self, name: str, text: str) -> None:
        """Retain bounded sanitized diagnostics without copying Helm configuration.

        :param name: Controlled evidence basename.
        :param text: Explicit safe projection or worker diagnostics.
        """
        safe = sanitized_tail(text, self.config.secrets, limit=RETAINED_NOTE_CHARACTERS)
        self.config.output.mkdir(parents=True, exist_ok=True)
        (self.config.output / name).write_text(safe, encoding="utf-8")

    def authorize(self) -> None:
        """Read back project and current branch identity before any durable write.

        :raises WorkspaceError: The live project or ref differs from this source.
        """
        project = _object(
            getattr(self.api.request("GET", ""), "data", None), "GitLab project"
        )
        branch = _object(
            getattr(
                self.api.request(
                    "GET",
                    "/repository/branches/"
                    + urllib.parse.quote(self.config.ref, safe=""),
                ),
                "data",
                None,
            ),
            "GitLab source branch",
        )
        commit = _object(branch.get("commit"), "GitLab source commit")
        if (
            project.get("path_with_namespace") != self.config.project_path
            or commit.get("id") != self.identity.commit
        ):
            raise WorkspaceError("live GitLab project or source head differs")
        self.note(
            "source.tsv",
            "project\tref\tcommit\n"
            + self.config.project_path
            + "\t"
            + self.config.ref
            + "\t"
            + self.identity.commit
            + "\n",
        )

    def storage(
        self, *, optional: bool = False, cleaning: bool = False
    ) -> tuple[
        dict[str, object],
        dict[str, object],
        dict[str, object] | None,
        dict[str, object] | None,
    ]:
        """Observe namespace, selected class and exact claim-to-volume binding.

        :param optional: Permit absence of the project claim before reconciliation.
        :param cleaning: Use the reserved final storage read-back budget.
        :returns: Namespace, class, claim and bound volume.
        :raises WorkspaceError: The selected namespace or class is incompatible.
        """
        desired = self.documents.workspace
        metadata = _object(desired.get("metadata"), "desired claim metadata")
        spec = _object(desired.get("spec"), "desired claim spec")
        namespace = _object(
            self.get("namespace", self.config.namespace, cleaning=cleaning), "namespace"
        )
        _text(
            _object(namespace.get("metadata"), "namespace metadata").get("uid"),
            "namespace UID",
        )
        storage_class = _object(
            self.get(
                "storageclass",
                _text(spec.get("storageClassName"), "desired storage class"),
                cleaning=cleaning,
            ),
            "storage class",
        )
        if storage_class.get("allowVolumeExpansion") is not True:
            raise WorkspaceError("selected workspace class must allow volume expansion")
        pvc = self.get(
            "pvc",
            _text(metadata.get("name"), "desired claim name"),
            optional=optional,
            cleaning=cleaning,
        )
        pv = None
        if pvc is not None:
            volume = _object(pvc.get("spec"), "claim spec").get("volumeName")
            if isinstance(volume, str) and volume:
                pv = self.get("pv", volume, cleaning=cleaning)
        return namespace, storage_class, pvc, pv

    def storage_receipt(
        self,
        phase: str,
        namespace: Mapping[str, object],
        pvc: Mapping[str, object],
        pv: Mapping[str, object],
        storage_class: Mapping[str, object],
    ) -> tuple[str, str, str]:
        """Record only native storage identities and capacity, without credentials.

        :param phase: Controlled before/after evidence prefix.
        :param namespace: Observed namespace.
        :param pvc: Observed claim.
        :param pv: Observed volume.
        :param storage_class: Observed class.
        :returns: Namespace, claim and volume UID tuple.
        """
        identities = tuple(
            _text(
                _object(item.get("metadata"), "storage metadata").get("uid"),
                "storage UID",
            )
            for item in (namespace, pvc, pv)
        )
        spec = _object(pv.get("spec"), "volume spec")
        rows = [
            "namespace_uid\tclaim_uid\tvolume_uid\tclass\taccess\tmode\tcapacity\treclaim\texpansion\ttime",
            "\t".join(
                (
                    *identities,
                    str(
                        _object(storage_class.get("metadata"), "class metadata").get(
                            "name"
                        )
                    ),
                    ",".join(str(mode) for mode in spec.get("accessModes", [])),
                    str(spec.get("volumeMode")),
                    str(
                        _object(spec.get("capacity"), "volume capacity").get("storage")
                    ),
                    str(spec.get("persistentVolumeReclaimPolicy")),
                    str(storage_class.get("allowVolumeExpansion")),
                    str(self.clock()),
                )
            ),
        ]
        self.note(phase + "-storage.tsv", "\n".join(rows) + "\n")
        return identities

    def helm(
        self, *arguments: str, maximum: int = 30, cleaning: bool = False
    ) -> subprocess.CompletedProcess[str]:
        """Bind Helm to the same namespace and kubeconfig as storage operations.

        :param arguments: Explicit Helm operation arguments.
        :param maximum: Duration upper bound.
        :param cleaning: Select cleanup time.
        :returns: Private captured Helm output.
        """
        return self.command(
            (
                "helm",
                *arguments,
                "--kubeconfig",
                str(self.config.kubeconfig),
                "--namespace",
                self.config.namespace,
            ),
            maximum=maximum,
            cleaning=cleaning,
        )

    def runner(
        self, *, cleaning: bool = False
    ) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
        """Read the actual Helm release, all values and owned manager Deployment.

        :param cleaning: Permit independent read-back during rollback cleanup.
        :returns: Release metadata, private values and native Deployment.
        :raises WorkspaceError: Owner, release or readiness cannot be proven.
        """
        raw = self.helm(
            "list",
            "--filter",
            "^" + re.escape(self.config.release) + "$",
            "--output",
            "json",
            cleaning=cleaning,
        ).stdout
        releases = _json('{"items":' + raw + "}").get("items")
        if not isinstance(releases, list) or len(releases) != 1:
            raise WorkspaceError("exactly one existing Helm runner release is required")
        release = _object(releases[0], "Helm release")
        if (
            release.get("name") != self.config.release
            or release.get("namespace") != self.config.namespace
            or release.get("status") != "deployed"
        ):
            raise WorkspaceError("existing Helm runner release is not deployed")
        values = _json(
            self.helm(
                "get",
                "values",
                self.config.release,
                "--all",
                "--output",
                "json",
                cleaning=cleaning,
            ).stdout
        )
        deployments = tuple(
            item
            for item in self.items("deployment", cleaning=cleaning)
            if _object(
                _object(item.get("metadata"), "Deployment metadata").get(
                    "annotations", {}
                ),
                "Deployment annotations",
            ).get("meta.helm.sh/release-name")
            == self.config.release
        )
        if len(deployments) != 1:
            raise WorkspaceError("existing Helm runner must own one manager Deployment")
        deployment = deployments[0]
        metadata = _object(deployment.get("metadata"), "Deployment metadata")
        annotations = _object(metadata.get("annotations"), "Deployment Helm ownership")
        if annotations.get("meta.helm.sh/release-namespace") != self.config.namespace:
            raise WorkspaceError("runner Helm namespace ownership differs")
        if (
            _object(deployment.get("status"), "Deployment status").get(
                "availableReplicas", 0
            )
            < 1
        ):
            raise WorkspaceError("existing runner manager is not available")
        return release, values, deployment

    def configmap_mount(self, deployment: Mapping[str, object], fragment: str) -> bool:
        """Independently inspect Helm-owned templates for the closed runner policy.

        :param deployment: Observed existing runner manager.
        :param fragment: Approved runner policy fragment.
        :returns: Whether exactly the intended policy is currently generated.
        :raises WorkspaceError: A conflicting generated policy or owner is observed.
        """
        import tomllib

        template = _object(
            _object(deployment.get("spec"), "Deployment spec").get("template"),
            "manager template",
        )
        pod = _object(template.get("spec"), "manager Pod spec")
        volumes = pod.get("volumes")
        if not isinstance(volumes, list):
            raise WorkspaceError("manager configuration volume is missing")
        found = False
        for volume in volumes:
            reference = _object(volume, "manager volume").get("configMap")
            if not isinstance(reference, Mapping):
                continue
            name = _text(reference.get("name"), "runner ConfigMap reference")
            document = _object(self.get("configmap", name), "runner ConfigMap")
            metadata = _object(document.get("metadata"), "runner ConfigMap metadata")
            owner = _object(
                metadata.get("annotations", {}), "runner ConfigMap annotations"
            )
            if owner.get("meta.helm.sh/release-name") != self.config.release:
                continue
            data = _object(document.get("data"), "runner ConfigMap data")
            for key, contents in data.items():
                if not key.endswith(".toml") or not isinstance(contents, str):
                    continue
                try:
                    entries = tomllib.loads(contents).get("runners")
                except tomllib.TOMLDecodeError as error:
                    raise WorkspaceError(
                        "generated runner template is invalid TOML"
                    ) from error
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    original = {"runners": {"config": contents}}
                    if isinstance(entry, Mapping) and isinstance(
                        entry.get("kubernetes"), Mapping
                    ):
                        found = (
                            merge_runner_config(original, fragment) == original or found
                        )
        return found

    def registration(self) -> None:
        """Read the current job's existing runner registration back from GitLab.

        :raises WorkspaceError: The approved runner is absent, paused or offline.
        """
        records = tuple(
            record
            for record in self.api.collection("/runners")
            if str(record.get("id")) == self.config.runner_id
        )
        if (
            len(records) != 1
            or records[0].get("status") != "online"
            or records[0].get("paused") is True
        ):
            raise WorkspaceError("existing project runner registration is not online")
        self.note(
            "runner-registration.tsv",
            "runner_id\tstatus\n" + self.config.runner_id + "\tonline\n",
        )

    def negative_storage_check(
        self,
        pvc: Mapping[str, object],
        pv: Mapping[str, object],
        storage_class: Mapping[str, object],
    ) -> None:
        """Observe rejection of one wrong binding without external mutation.

        :param pvc: Accepted current claim.
        :param pv: Accepted current volume.
        :param storage_class: Selected current class.
        :raises WorkspaceError: A mismatched binding is incorrectly accepted.
        """
        wrong = copy.deepcopy(dict(pvc))
        metadata = _object(wrong.get("metadata"), "negative claim metadata")
        metadata["uid"] = str(metadata.get("uid")) + "-wrong"
        wrong["metadata"] = metadata
        try:
            storage_matches(
                wrong,
                pv,
                storage_class,
                self.documents.workspace,
                self.config.namespace,
            )
        except WorkspaceError:
            self.checks["negative_path"] = True
            self.note(
                "binding-rejection.tsv", "case\tresult\nwrong-claim-uid\trejected\n"
            )
            return
        raise WorkspaceError("negative binding observation was not rejected")

    def retain_bound_storage(
        self,
        namespace: dict[str, object],
        storage_class: dict[str, object],
        pvc: dict[str, object],
        pv: dict[str, object],
    ) -> tuple[dict[str, object], ...]:
        """Complete only the approved project-owned volume's Retain transition.

        :param namespace: Current namespace identity.
        :param storage_class: Current selected storage class.
        :param pvc: Bound claim with the approved ownership and storage settings.
        :param pv: Volume bound to that exact claim UID.
        :returns: Independently read-back retained storage, with unchanged UIDs.
        :raises WorkspaceError: Ownership, policy, patch or read-back differs.
        """
        spec = _object(pv.get("spec"), "owned volume spec")
        policy = spec.get("persistentVolumeReclaimPolicy")
        if policy not in ("Delete", "Retain"):
            raise WorkspaceError("owned volume reclaim policy is unsupported")
        candidate = copy.deepcopy(pv)
        candidate_spec = _object(candidate.get("spec"), "owned volume spec")
        candidate_spec["persistentVolumeReclaimPolicy"] = "Retain"
        candidate["spec"] = candidate_spec
        storage_matches(
            pvc,
            candidate,
            storage_class,
            self.documents.workspace,
            self.config.namespace,
        )
        if policy == "Retain":
            return namespace, storage_class, pvc, pv
        identities = tuple(
            _text(
                _object(item.get("metadata"), "storage metadata").get("uid"),
                "storage UID",
            )
            for item in (namespace, pvc, pv)
        )
        metadata = _object(pv.get("metadata"), "owned volume metadata")
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": identities[2]},
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": _text(
                    metadata.get("resourceVersion"), "volume resourceVersion"
                ),
            },
            {"op": "test", "path": "/spec/claimRef/uid", "value": identities[1]},
            {
                "op": "test",
                "path": "/spec/persistentVolumeReclaimPolicy",
                "value": "Delete",
            },
            {
                "op": "replace",
                "path": "/spec/persistentVolumeReclaimPolicy",
                "value": "Retain",
            },
        ]
        self.authorize()
        self.writes.append("retain-new-owned-pv")
        self.kubernetes(
            "patch",
            "pv",
            _text(metadata.get("name"), "owned volume name"),
            "--type=json",
            "-p",
            json.dumps(patch),
        )
        observed_namespace, observed_class, observed_pvc, observed_pv = self.storage()
        if observed_pvc is None or observed_pv is None:
            raise WorkspaceError("owned retained storage read-back failed")
        observed_identities = tuple(
            _text(
                _object(item.get("metadata"), "storage metadata").get("uid"),
                "storage UID",
            )
            for item in (observed_namespace, observed_pvc, observed_pv)
        )
        if observed_identities != identities:
            raise WorkspaceError("storage UIDs changed during Retain transition")
        storage_matches(
            observed_pvc,
            observed_pv,
            observed_class,
            self.documents.workspace,
            self.config.namespace,
        )
        return observed_namespace, observed_class, observed_pvc, observed_pv

    def reconcile(self) -> None:
        """Create only missing project storage and append the approved Helm mount.

        :raises WorkspaceError: Any observed drift, failed write or read-back occurs.
        """
        self.authorize()
        namespace, storage_class, pvc, pv = self.storage(optional=True)
        namespace_uid = _text(
            _object(namespace.get("metadata"), "namespace metadata").get("uid"),
            "namespace UID",
        )
        release, values, deployment = self.runner()
        fragment = _text(
            _object(self.documents.runner_values.get("runners"), "runner values").get(
                "config"
            ),
            "runner fragment",
        )
        merged = merge_runner_config(values, fragment)
        generated = self.configmap_mount(deployment, fragment)
        expected_chart = self.config.chart + "-" + self.config.chart_version
        if (
            not self.config.chart
            or not self.config.chart_repository
            or not self.config.chart_version
            or release.get("chart") != expected_chart
        ):
            raise WorkspaceError(
                "reconciliation requires the existing exact Helm chart version"
            )
        if pvc is not None:
            if pv is None:
                raise WorkspaceError(
                    "existing claim is not bound; no recreation is permitted"
                )
            namespace, storage_class, pvc, pv = self.retain_bound_storage(
                namespace, storage_class, pvc, pv
            )
            self.before_storage = self.storage_receipt(
                "before", namespace, pvc, pv, storage_class
            )
        else:
            self.note(
                "before-storage.tsv",
                "namespace_uid\tclaim\n" + namespace_uid + "\tabsent\n",
            )
        if pvc is None:
            self.authorize()
            self.writes.append("create-project-pvc")
            created = _json(
                self.kubernetes(
                    "-n",
                    self.config.namespace,
                    "create",
                    "-f",
                    "-",
                    "-o",
                    "json",
                    input_text=json.dumps(dict(self.documents.workspace)),
                ).stdout
            )
            created_uid = _text(
                _object(created.get("metadata"), "new claim metadata").get("uid"),
                "new claim UID",
            )
            while True:
                self.remaining_seconds()
                after_namespace, storage_class, pvc, pv = self.storage()
                if (
                    _object(after_namespace.get("metadata"), "namespace metadata").get(
                        "uid"
                    )
                    != namespace_uid
                ):
                    raise WorkspaceError(
                        "namespace identity changed during claim binding"
                    )
                if (
                    pvc is None
                    or _object(pvc.get("metadata"), "bound claim metadata").get("uid")
                    != created_uid
                ):
                    raise WorkspaceError("new claim UID changed during binding")
                if (
                    pv is not None
                    and _object(pvc.get("status", {}), "claim status").get("phase")
                    == "Bound"
                ):
                    break
                self.sleep(1)
            namespace, storage_class, pvc, pv = self.retain_bound_storage(
                after_namespace, storage_class, pvc, pv
            )
            self.before_storage = self.storage_receipt(
                "bound", namespace, pvc, pv, storage_class
            )
        if merged != values or not generated:
            if merged == values:
                raise WorkspaceError("Helm values and generated runner mount disagree")
            self.authorize()
            old_revision = str(release.get("revision"))
            private_path: Path | None = None
            attempted = False
            try:
                with tempfile.TemporaryDirectory(prefix="workspace-helm-") as directory:
                    private_path = Path(directory)
                    values_file = private_path / "values.json"
                    with values_file.open("x", encoding="utf-8") as stream:
                        os.chmod(values_file, 0o600)
                        json.dump(merged, stream)
                    rendered = self.helm(
                        "template",
                        self.config.release,
                        self.config.chart,
                        "--repo",
                        self.config.chart_repository,
                        "--version",
                        self.config.chart_version,
                        "--is-upgrade",
                        "--values",
                        str(values_file),
                        maximum=120,
                    )
                    if not rendered.stdout.strip():
                        raise WorkspaceError("Helm render returned no manifests")
                    import yaml

                    resources = tuple(yaml.safe_load_all(rendered.stdout))
                    if not any(
                        isinstance(item, Mapping) and item.get("kind") == "Deployment"
                        for item in resources
                    ):
                        raise WorkspaceError(
                            "Helm render omitted the existing runner Deployment"
                        )
                    attempted = True
                    self.writes.append("upgrade-existing-runner")
                    self.helm(
                        "upgrade",
                        self.config.release,
                        self.config.chart,
                        "--repo",
                        self.config.chart_repository,
                        "--version",
                        self.config.chart_version,
                        "--reuse-values",
                        "--values",
                        str(values_file),
                        "--wait=legacy",
                        "--timeout",
                        str(self.remaining_seconds(300)) + "s",
                        maximum=300,
                    )
                    new_release, new_values, new_deployment = self.runner()
                    old_metadata = _object(
                        deployment.get("metadata"), "old manager metadata"
                    )
                    new_metadata = _object(
                        new_deployment.get("metadata"), "new manager metadata"
                    )
                    before_template = _object(
                        _object(deployment.get("spec"), "old manager spec").get(
                            "template"
                        ),
                        "old template",
                    ).get("spec")
                    after_template = _object(
                        _object(new_deployment.get("spec"), "new manager spec").get(
                            "template"
                        ),
                        "new template",
                    ).get("spec")
                    if (
                        new_values != merged
                        or new_metadata.get("uid") != old_metadata.get("uid")
                        or before_template != after_template
                        or new_release.get("chart") != release.get("chart")
                        or not self.configmap_mount(new_deployment, fragment)
                    ):
                        raise WorkspaceError(
                            "Helm mount read-back changed unrelated runner state"
                        )
            except BaseException:
                if attempted:
                    try:
                        self.writes.append("rollback-existing-runner")
                        self.helm(
                            "rollback",
                            self.config.release,
                            old_revision,
                            "--wait=legacy",
                            "--timeout",
                            str(self.remaining_seconds(120, cleaning=True)) + "s",
                            maximum=120,
                            cleaning=True,
                        )
                        _restored_release, restored_values, restored_deployment = (
                            self.runner(cleaning=True)
                        )
                        if restored_values != values or _object(
                            restored_deployment.get("metadata"), "restored manager"
                        ).get("uid") != _object(
                            deployment.get("metadata"), "old manager"
                        ).get("uid"):
                            raise WorkspaceError("Helm rollback read-back differs")
                        self.note(
                            "rollback.tsv", "result\tworkspace\nverified\tretained\n"
                        )
                    except (OSError, RuntimeError, ValueError):
                        self.remaining.append("runner-release-rollback-unverified")
                raise
            finally:
                if private_path is not None and private_path.exists():
                    self.remaining.append("private-helm-values")
        self.reused = not self.writes
        namespace, storage_class, pvc, pv = self.storage()
        if pvc is None or pv is None:
            raise WorkspaceError("retained workspace is absent after reconciliation")
        storage_matches(
            pvc, pv, storage_class, self.documents.workspace, self.config.namespace
        )
        after = self.storage_receipt("after", namespace, pvc, pv, storage_class)
        if self.before_storage is not None and after != self.before_storage:
            raise WorkspaceError("storage UIDs changed during reconciliation")
        self.registration()
        self.negative_storage_check(pvc, pv, storage_class)
        self.checks["readback"] = True
        self.note(
            "reconciliation.tsv",
            "result\tmutating_commands\ttime\n"
            + ("no-op" if self.reused else "reconciled")
            + "\t"
            + str(len(self.writes))
            + "\t"
            + str(self.clock())
            + "\n",
        )

    def verify_job_mount(self) -> tuple[dict[str, object], str]:
        """Verify the fresh runner Pod and the actual local filesystem mount.

        :returns: Current Pod and exact retained mount path.
        :raises WorkspaceError: Claim, UID, build mount or filesystem mount differs.
        """
        pod = _object(self.get("pod", self.config.pod_name), "current runner Pod")
        metadata = _object(pod.get("metadata"), "runner Pod metadata")
        if (
            metadata.get("uid") != self.config.pod_uid
            or metadata.get("namespace") != self.config.namespace
        ):
            raise WorkspaceError("runner Pod identity changed")
        mount = _fragment(
            _text(
                _object(
                    self.documents.runner_values.get("runners"), "runner fragment"
                ).get("config"),
                "mount fragment",
            )
        )
        claim = _text(
            _object(self.documents.workspace.get("metadata"), "desired metadata").get(
                "name"
            ),
            "workspace claim",
        )
        spec = _object(pod.get("spec"), "runner Pod spec")
        _require_mount_policy(spec, "fresh runner Pod")
        volumes = spec.get("volumes")
        containers = spec.get("containers")
        if not isinstance(volumes, list) or not isinstance(containers, list):
            raise WorkspaceError("runner Pod lacks declared volumes or containers")
        bound = [
            item
            for item in volumes
            if isinstance(item, Mapping)
            and isinstance(item.get("persistentVolumeClaim"), Mapping)
            and item["persistentVolumeClaim"].get("claimName") == claim
        ]
        builds = [
            item
            for item in containers
            if isinstance(item, Mapping) and item.get("name") == "build"
        ]
        if len(bound) != 1 or len(builds) != 1:
            raise WorkspaceError(
                "fresh runner Pod does not mount the exact workspace claim"
            )
        volume_name = bound[0].get("name")
        mounts = builds[0].get("volumeMounts", [])
        if (
            not isinstance(mounts, list)
            or sum(
                isinstance(item, Mapping)
                and item.get("name") == volume_name
                and item.get("mountPath") == mount["mount_path"]
                and item.get("readOnly", False) is False
                for item in mounts
            )
            != 1
        ):
            raise WorkspaceError(
                "fresh build container has no writable workspace mount"
            )
        path = Path(str(mount["mount_path"]))
        if not path.is_dir() or path.is_symlink():
            raise WorkspaceError("local retained workspace filesystem is unavailable")
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
        rows = [line.split() for line in mountinfo.splitlines()]
        if not any(
            len(row) > 5 and row[4] == str(path) and "rw" in row[5].split(",")
            for row in rows
        ):
            raise WorkspaceError(
                "the current container cannot prove the actual RWX mount"
            )
        self.note(
            "job-mount.tsv",
            "pod_uid\tclaim\tmount\n"
            + self.config.pod_uid
            + "\t"
            + claim
            + "\t"
            + str(path)
            + "\n",
        )
        return pod, str(path)

    def eligible_nodes(self, pod: Mapping[str, object]) -> tuple[str, str]:
        """Select two Ready schedulable nodes compatible with the native probe.

        :param pod: Current job Pod supplying the architecture and runner selector.
        :returns: Two distinct hostname labels.
        :raises WorkspaceError: Two compatible untainted nodes are unavailable.
        """
        nodes = self.items("nodes")
        pod_spec = _object(pod.get("spec"), "job Pod spec")
        current = _text(pod_spec.get("nodeName"), "current node")
        selector = _object(pod_spec.get("nodeSelector", {}), "runner node selector")
        architecture = None
        for node in nodes:
            metadata = _object(node.get("metadata"), "node metadata")
            if metadata.get("name") == current:
                architecture = _object(metadata.get("labels"), "node labels").get(
                    "kubernetes.io/arch"
                )
        if not isinstance(architecture, str) or not architecture:
            raise WorkspaceError(
                "running image architecture cannot be derived from its node"
            )
        selected: list[str] = []
        for node in nodes:
            metadata = _object(node.get("metadata"), "node metadata")
            labels = _object(metadata.get("labels"), "node labels")
            spec = _object(node.get("spec", {}), "node spec")
            status = _object(node.get("status"), "node status")
            conditions = status.get("conditions", [])
            taints = spec.get("taints", [])
            if (
                spec.get("unschedulable") is True
                or not isinstance(conditions, list)
                or not isinstance(taints, list)
            ):
                continue
            ready = any(
                isinstance(item, Mapping)
                and item.get("type") == "Ready"
                and item.get("status") == "True"
                for item in conditions
            )
            hard_taint = any(
                isinstance(item, Mapping)
                and item.get("effect") in ("NoSchedule", "NoExecute")
                for item in taints
            )
            if (
                ready
                and not hard_taint
                and labels.get("kubernetes.io/os") == "linux"
                and labels.get("kubernetes.io/arch") == architecture
                and all(labels.get(key) == value for key, value in selector.items())
            ):
                selected.append(
                    _text(labels.get(HOSTNAME_LABEL), "node hostname label")
                )
        if len(set(selected)) < 2:
            raise WorkspaceError(
                "workspace qualification requires two distinct eligible runner nodes"
            )
        first, second = sorted(set(selected))[:2]
        self.note(
            "probe-nodes.tsv",
            "writer_node\treader_node\n" + first + "\t" + second + "\n",
        )
        return first, second

    def create_job(
        self, role: WorkerRole, node: str, pod: Mapping[str, object], mount: str
    ) -> OwnedJob:
        """Render and create one uniquely named probe from the approved native Job.

        :param role: Selected bounded worker behavior.
        :param node: Eligible hostname label.
        :param pod: Current approved runner job Pod.
        :param mount: Verified retained filesystem mount.
        :returns: Exact newly created Job identity.
        :raises WorkspaceError: Creation, native read-back or ownership fails.
        """
        spec = _object(pod.get("spec"), "job Pod spec")
        containers = spec.get("containers")
        if not isinstance(containers, list):
            raise WorkspaceError("job build resource requests are unavailable")
        builds = [
            item
            for item in containers
            if isinstance(item, Mapping) and item.get("name") == "build"
        ]
        if len(builds) != 1:
            raise WorkspaceError(
                "one build container must provide probe resource requests"
            )
        requests = _object(
            _object(builds[0].get("resources", {}), "build resources").get(
                "requests", {}
            ),
            "build resource requests",
        )
        suffix = hashlib.sha256(
            (self.config.run_id + "-" + role.value).encode()
        ).hexdigest()[:10]
        name = (
            ("workspace-" + self.config.run_id)[:37].rstrip("-.")
            + "-"
            + role.value
            + "-"
            + suffix
        )
        claim = _text(
            _object(self.documents.workspace.get("metadata"), "workspace metadata").get(
                "name"
            ),
            "workspace claim",
        )
        parameters = {
            "PROBE_JOB_NAME": name,
            "PROBE_NAMESPACE": self.config.namespace,
            "PROBE_RUN_ID": self.config.run_id,
            "PROBE_SERVICE_ACCOUNT": _text(
                spec.get("serviceAccountName"), "current service account"
            ),
            "PROBE_REGISTRY_SECRET": self.config.registry_secret,
            PROBE_HOSTNAME_PARAMETER: node,
            "PROBE_IMAGE": self.config.image,
            "PROBE_ROLE": role.value,
            "PROBE_DEADLINE_EPOCH": str(
                math.floor(self.config.deadline_epoch - CLEANUP_RESERVE_SECONDS)
            ),
            "PROBE_SOURCE_COMMIT": self.identity.commit,
            "PROBE_CPU_REQUEST": _text(requests.get("cpu", "0"), "current CPU request"),
            "PROBE_MEMORY_REQUEST": _text(
                requests.get("memory", "0"), "current memory request"
            ),
            "WORKSPACE_MOUNT": mount,
            "WORKSPACE_CLAIM": claim,
        }
        desired = render_probe(self.documents.probe_template, parameters)
        owned = self.job_lifecycle.create(
            desired, role, verify=self._verify_created_job
        )
        self.note(
            role.value + "-created.tsv",
            "job\tjob_uid\tnode\ttime\n"
            + name
            + "\t"
            + owned.uid
            + "\t"
            + node
            + "\t"
            + str(self.clock())
            + "\n",
        )
        return owned

    @staticmethod
    def _verify_created_job(
        actual: Mapping[str, object], desired: Mapping[str, object]
    ) -> None:
        """Retain the workspace-specific worker and mount-policy read-back.

        :param actual: Independently observed created Job.
        :param desired: Rendered approved probe Job.
        """
        actual_pod = _object(
            _object(
                _object(actual.get("spec"), "probe spec").get("template"),
                "probe template",
            ).get("spec"),
            "probe Pod spec",
        )
        desired_pod = _object(
            _object(
                _object(desired.get("spec"), "rendered spec").get("template"),
                "rendered template",
            ).get("spec"),
            "rendered Pod",
        )
        desired_context = _require_mount_policy(desired_pod, "rendered probe Pod")
        actual_context = _require_mount_policy(actual_pod, "created probe Job Pod")
        if actual_context.get("fsGroupChangePolicy") != desired_context.get(
            "fsGroupChangePolicy"
        ):
            raise WorkspaceError("created probe Job mount policy differs")
        actual_containers = actual_pod.get("containers")
        desired_containers = desired_pod.get("containers")
        if (
            not isinstance(actual_containers, list)
            or not isinstance(desired_containers, list)
            or len(actual_containers) != 1
        ):
            raise WorkspaceError("probe worker container read-back differs")
        for key in ("image", "command", "args"):
            if _object(actual_containers[0], "probe container").get(key) != _object(
                desired_containers[0], "rendered container"
            ).get(key):
                raise WorkspaceError("probe worker source or command read-back differs")

    def require_owner(
        self, document: Mapping[str, object], uid: str | None = None
    ) -> None:
        """Require this invocation's namespace, labels and optional captured UID.

        :param document: Observed run-owned native resource.
        :param uid: Previously captured immutable UID, when available.
        """
        self.job_lifecycle.require_owner(document, uid)

    def job_pods(
        self, job: OwnedJob, *, cleaning: bool = False
    ) -> tuple[dict[str, object], ...]:
        """Read only Pods owned by the captured Job and preserve mount checks.

        :param job: Exact created Job identity.
        :param cleaning: Select cleanup time.
        :returns: Independently checked current Pods.
        """
        return self.job_lifecycle.job_pods(job, cleaning=cleaning)

    def job_result(
        self, job: OwnedJob, *, holder: bool = False
    ) -> tuple[dict[str, object], dict[str, object]]:
        """Await actual worker evidence and bind it to the observed Pod image and UID.

        :param job: Exact run-owned Job.
        :param holder: Return when the holder reports acquisition, before completion.
        :returns: Observed Pod and validated worker evidence.
        :raises WorkspaceError: Worker, image, deadline or evidence fails.
        """
        while True:
            native, pod = self.job_lifecycle.observe(job)
            if pod is not None:
                status = _object(pod.get("status", {}), "probe Pod status")
                ready = (
                    status.get("phase") == "Running"
                    if holder
                    else status.get("phase") == "Succeeded"
                )
                if ready:
                    metadata = _object(pod.get("metadata"), "probe Pod metadata")
                    self.job_lifecycle.container_status(
                        pod, image_digest=self.identity.runner_digest
                    )
                    logs = self.kubernetes(
                        "-n",
                        self.config.namespace,
                        "logs",
                        _text(metadata.get("name"), "probe Pod name"),
                        "--container",
                        "probe",
                        "--tail=30",
                    ).stdout
                    self.note(job.role.value + ".log", logs)
                    records = [
                        _json(line)
                        for line in logs.splitlines()
                        if line.strip().startswith("{")
                    ]
                    expected_outcome = (
                        WorkerOutcome.EXCLUDED
                        if job.role == WorkerRole.EXCLUDED
                        else WorkerOutcome.ACQUIRED
                    )
                    matching = [
                        record
                        for record in records
                        if record.get("role") == job.role.value
                        and record.get("run_id") == self.config.run_id
                        and record.get("outcome") == expected_outcome.value
                    ]
                    if len(matching) == 1:
                        record = matching[0]
                        if (
                            record.get("pod_uid") != metadata.get("uid")
                            or record.get("node")
                            != _object(pod.get("spec"), "probe Pod spec").get(
                                "nodeName"
                            )
                            or type(record.get("inode")) is not int
                        ):
                            raise WorkspaceError(
                                "probe evidence Pod, node or inode differs"
                            )
                        return pod, record
                    if not holder:
                        raise WorkspaceError(
                            "successful worker omitted its required behavior receipt"
                        )
                if status.get("phase") == "Failed":
                    raise WorkspaceError("probe worker failed before qualification")
            if self.job_lifecycle.failed(native):
                raise WorkspaceError("probe Job failed before qualification")
            self.sleep(1)

    def delete_uid(
        self,
        kind: str,
        name: str,
        uid: str,
        *,
        cleaning: bool = True,
        orphan: bool = False,
    ) -> None:
        """Delegate the exact captured UID and unchanged deletion policy.

        :param kind: Namespaced plural API resource, jobs or pods.
        :param name: Run-owned resource name.
        :param uid: Required live UID precondition.
        :param cleaning: Select cleanup time.
        :param orphan: Preserve the holder Pod while retiring its controller.
        """
        self.job_lifecycle.delete_uid(kind, name, uid, cleaning=cleaning, orphan=orphan)

    def collect_job(self, job: OwnedJob) -> None:
        """Collect shared native diagnostics using the existing probe container.

        :param job: Exact created Job identity.
        """
        self.job_lifecycle.collect_job(job, container="probe")

    def cleanup(self) -> bool:
        """Release every owned probe and marker, continuing after individual failures.

        :returns: Whether diagnostic collection and independent absence both pass.
        """
        errors = list(
            self.job_lifecycle.quiesce(
                collect=self.collect_job,
                retired_uids=self.retired_jobs,
                orphan_pods=self.orphan_pods,
            )
        )
        if self.marker_created and not any(
            error.endswith((":delete", ":uncertain-create"))
            or error == "probe-resource-absence"
            for error in errors
        ):
            try:
                mount = _fragment(
                    _text(
                        _object(
                            self.documents.runner_values.get("runners"), "runner values"
                        ).get("config"),
                        "runner mount",
                    )
                )["mount_path"]
                worker(
                    WorkerRole.CLEANUP.value,
                    Path(str(mount)),
                    self.config.run_id,
                    self.config.deadline_epoch,
                    clock=self.clock,
                    sleep=self.sleep,
                    pod_uid=self.config.pod_uid,
                    emit=lambda text: self.note("marker-cleanup.log", text + "\n"),
                )
                if (Path(str(mount)) / PROBE_DIRECTORY / self.config.run_id).exists():
                    raise WorkspaceError("probe marker directory remains")
            except (OSError, RuntimeError, ValueError):
                errors.append("probe-marker-absence")
        if self.before_storage is not None:
            try:
                namespace, storage_class, pvc, pv = self.storage(cleaning=True)
                if pvc is None or pv is None:
                    raise WorkspaceError("retained workspace missing after cleanup")
                storage_matches(
                    pvc,
                    pv,
                    storage_class,
                    self.documents.workspace,
                    self.config.namespace,
                )
                if (
                    self.storage_receipt("retained", namespace, pvc, pv, storage_class)
                    != self.before_storage
                ):
                    raise WorkspaceError(
                        "retained storage identity changed during cleanup"
                    )
            except (OSError, RuntimeError, ValueError):
                errors.append("retained-workspace-readback")
        self.remaining.extend(errors)
        self.note(
            "cleanup.tsv",
            "result\tremaining\ttime\n"
            + ("passed" if not errors else "failed")
            + "\t"
            + ",".join(errors)
            + "\t"
            + str(self.clock())
            + "\n",
        )
        return not self.remaining

    def probe(self) -> None:
        """Qualify cross-node persistence, exclusion and holder-loss recovery.

        :raises WorkspaceError: Any required live observation or inode invariant fails.
        """
        self.authorize()
        namespace, storage_class, pvc, pv = self.storage()
        if pvc is None or pv is None:
            raise WorkspaceError("workspace must be bound before probe execution")
        storage_matches(
            pvc, pv, storage_class, self.documents.workspace, self.config.namespace
        )
        self.before_storage = self.storage_receipt(
            "before", namespace, pvc, pv, storage_class
        )
        _release, values, deployment = self.runner()
        self.kubernetes(
            "-n",
            self.config.namespace,
            "rollout",
            "status",
            "deployment/"
            + _text(
                _object(deployment.get("metadata"), "manager metadata").get("name"),
                "manager Deployment name",
            ),
            "--timeout=" + str(self.remaining_seconds(180)) + "s",
            maximum=180,
        )
        fragment = _text(
            _object(self.documents.runner_values.get("runners"), "runner fragment").get(
                "config"
            ),
            "mount fragment",
        )
        if merge_runner_config(values, fragment) != values or not self.configmap_mount(
            deployment, fragment
        ):
            raise WorkspaceError(
                "runner workspace mount is not independently reconciled"
            )
        pod, mount = self.verify_job_mount()
        first, second = self.eligible_nodes(pod)
        self.registration()
        started = self.clock()
        self.marker_created = True
        writer_job = self.create_job(WorkerRole.WRITER, first, pod, mount)
        writer_pod, written = self.job_result(writer_job)
        reader_job = self.create_job(WorkerRole.READER, second, pod, mount)
        reader_pod, read = self.job_result(reader_job)
        holder_job = self.create_job(WorkerRole.HOLDER, first, pod, mount)
        holder_pod, held = self.job_result(holder_job, holder=True)
        excluded_job = self.create_job(WorkerRole.EXCLUDED, second, pod, mount)
        excluded_pod, excluded = self.job_result(excluded_job)
        if (
            len(
                {
                    written.get("inode"),
                    read.get("inode"),
                    held.get("inode"),
                    excluded.get("inode"),
                }
            )
            != 1
        ):
            raise WorkspaceError("cross-node lock inode identity differs")
        self.checks["negative_path"] = True
        self.collect_job(holder_job)
        metadata = _object(holder_pod.get("metadata"), "holder Pod metadata")
        holder_name = _text(metadata.get("name"), "holder Pod name")
        holder_uid = _text(metadata.get("uid"), "holder Pod UID")
        self.require_owner(
            _object(self.get("pod", holder_name), "holder Pod"), holder_uid
        )
        # Orphan-delete the exact controller first so Pod loss cannot create a
        # replacement holder. The already collected Job/Pod evidence is retained.
        holder_native = _object(self.get("job", holder_job.name), "holder Job")
        self.require_owner(holder_native, holder_job.uid)
        self.orphan_pods[holder_name] = holder_uid
        self.delete_uid(
            "jobs", holder_job.name, holder_job.uid, cleaning=False, orphan=True
        )
        while self.get("job", holder_job.name, optional=True) is not None:
            self.remaining_seconds()
            self.sleep(0.5)
        self.retired_jobs.add(holder_job.uid)
        self.note(
            "holder-controller-retired.tsv",
            "job_uid\tpod_uid\tcontroller_absent\ttime\n"
            + holder_job.uid
            + "\t"
            + holder_uid
            + "\ttrue\t"
            + str(self.clock())
            + "\n",
        )
        self.require_owner(
            _object(self.get("pod", holder_name), "orphaned holder Pod"), holder_uid
        )
        killed = self.clock()
        self.delete_uid("pods", holder_name, holder_uid, cleaning=False)
        while self.get("pod", holder_name, optional=True) is not None:
            self.remaining_seconds()
            self.sleep(0.5)
        self.note(
            "holder-pod-deleted.tsv",
            "pod_uid\tabsent\ttime\n"
            + holder_uid
            + "\ttrue\t"
            + str(self.clock())
            + "\n",
        )
        contender_job = self.create_job(WorkerRole.CONTENDER, second, pod, mount)
        contender_pod, recovered = self.job_result(contender_job)
        verify_probe_placement(
            {
                WorkerRole.WRITER.value: writer_pod,
                WorkerRole.READER.value: reader_pod,
                WorkerRole.HOLDER.value: holder_pod,
                WorkerRole.EXCLUDED.value: excluded_pod,
                WorkerRole.CONTENDER.value: contender_pod,
            }
        )
        contender_uid = _text(
            _object(contender_pod.get("metadata"), "contender metadata").get("uid"),
            "contender Pod UID",
        )
        if recovered.get("inode") != held.get("inode") or contender_uid == holder_uid:
            raise WorkspaceError(
                "fresh contender did not recover the original lock inode"
            )
        self.note(
            "lock-recovery.tsv",
            "holder_uid\tcontender_uid\tinode\tholder_acquired\tholder_deleted\tcontender_acquired\telapsed_seconds\n"
            + "\t".join(
                (
                    holder_uid,
                    contender_uid,
                    str(held.get("inode")),
                    str(held.get("time")),
                    str(killed),
                    str(recovered.get("time")),
                    str(self.clock() - started),
                )
            )
            + "\n",
        )
        namespace, storage_class, pvc, pv = self.storage()
        if pvc is None or pv is None:
            raise WorkspaceError("retained workspace disappeared during qualification")
        storage_matches(
            pvc, pv, storage_class, self.documents.workspace, self.config.namespace
        )
        if (
            self.storage_receipt("after", namespace, pvc, pv, storage_class)
            != self.before_storage
        ):
            raise WorkspaceError("storage identity changed during probe execution")
        self.checks["readback"] = True


def execute_workspace(
    session: WorkspaceSession,
    operation: str,
    *,
    scanner: Callable[[Path], tuple[bool, int]],
) -> dict[str, object]:
    """Run one operation with signal-safe cleanup and observed strict evidence.

    :param session: Explicit injectable operation owner.
    :param operation: Reconcile or probe; worker execution has no GitLab envelope.
    :param scanner: Existing evidence scanner, replaceable for offline tests.
    :returns: Strict shared smoke record; failed work is never reported as passed.
    :raises WorkspaceError: The operation identity is unsupported.
    """
    selected = Operation(operation)
    if selected == Operation.WORKER:
        raise WorkspaceError("worker does not own a GitLab smoke envelope")
    session.config.output.mkdir(parents=True, exist_ok=True)
    session.checks["startup"] = True
    session.checks["tools"] = all(
        shutil.which(name) is not None for name in ("python3", "helm", "oc", "gitleaks")
    )
    interruption: BaseException | None = None
    started = session.clock()
    with recoverable_signals():
        try:
            if not session.checks["tools"]:
                missing = [
                    name
                    for name in ("python3", "helm", "oc", "gitleaks")
                    if shutil.which(name) is None
                ]
                raise WorkspaceError(
                    "required toolbox tools are missing: " + ",".join(missing)
                )
            if selected == Operation.RECONCILE:
                session.reconcile()
            else:
                session.probe()
            session.checks["entrypoint"] = True
        except (KeyboardInterrupt, SystemExit) as error:
            interruption = error
            session.note("failure.tsv", "class\ninterrupted\n")
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
            # Only our error class carries reviewed messages; native/private errors
            # retain their class without copying response bodies into artifacts.
            detail = (
                str(error)
                if isinstance(error, WorkspaceError)
                else type(error).__name__
            )
            session.note(
                "failure.tsv",
                "class\tdetail\n"
                + type(error).__name__
                + "\t"
                + detail.replace("\n", " ")
                + "\n",
            )
            LOGGER.error("Workspace operation failed: %s", type(error).__name__)
        finally:
            try:
                session.checks["cleanup"] = session.cleanup()
            except (OSError, RuntimeError, ValueError, TypeError):
                session.remaining.append("cleanup-result-unavailable")
                session.checks["cleanup"] = False
    session.note(
        "duration.tsv",
        "operation\telapsed_seconds\n"
        + selected.value
        + "\t"
        + str(session.clock() - started)
        + "\n",
    )
    session.note(
        OTHER_PROGRAM_WARNINGS_NOTE,
        session.native_warnings.note_text(),
    )
    try:
        sanitized, scan_warnings = scanner(session.config.output)
    except (OSError, RuntimeError, ValueError):
        sanitized, scan_warnings = False, 0
    session.warnings += scan_warnings
    job = WORKSPACE_RECONCILE_JOB if selected == Operation.RECONCILE else WORKSPACE_JOB
    record = make_smoke_record(
        job=job,
        smoke_class="protected-live"
        if selected == Operation.RECONCILE
        else "ephemeral-integration",
        identity=session.identity,
        job_id=session.config.run_id.split("-")[-1],
        run_id=session.config.run_id,
        candidate_digest=session.identity.runner_digest,
        checks=session.checks,
        warnings=session.warnings,
        skipped_required_tests=0,
        remaining_resources=tuple(sorted(set(session.remaining))),
        evidence_sanitized=sanitized,
    )
    # Both paths use the existing strict writer; no second envelope/schema exists.
    basename = (
        "workspace-reconcile.json"
        if selected == Operation.RECONCILE
        else "workspace-smoke.json"
    )
    write_smoke(session.config.root / "reports" / "smoke" / basename, record)
    write_smoke(session.config.root / "reports" / "ci" / basename, record)
    if interruption is not None:
        raise interruption
    return record
