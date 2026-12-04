"""Share bounded, run-owned Kubernetes Job lifecycle operations.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import math
import subprocess
import urllib.parse
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Final, Generic, Protocol, TypeVar

from scripts.lib.http_api import HttpApiError, decode_json

RUN_LABEL: Final = "embedings.ai/run-id"
OWNER_LABEL: Final = "embedings.ai/managed-by"
CLEANUP_RESERVE_SECONDS: Final = 60

Role = TypeVar("Role", bound=str)


@dataclass(frozen=True, slots=True)
class OwnedJob(Generic[Role]):
    """Bind a caller-defined role to the Job name and UID returned at creation."""

    name: str
    uid: str
    role: Role


class JobBackend(Protocol):
    """Supply bounded native I/O, deadlines and sanitized diagnostic storage."""

    def kubernetes(
        self,
        *arguments: str,
        input_text: str | None = None,
        cleaning: bool = False,
        maximum: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        """Execute one native request under the caller's deadline and credential."""
        ...

    def get(
        self,
        kind: str,
        name: str = "",
        *,
        optional: bool = False,
        cleaning: bool = False,
        selector: str = "",
    ) -> dict[str, object] | None:
        """Read a named object, accepting absence only when explicitly optional."""
        ...

    def items(
        self, kind: str, *, selector: str = "", cleaning: bool = False
    ) -> tuple[dict[str, object], ...]:
        """Read a complete bounded native collection or raise on incompleteness."""
        ...

    def remaining_seconds(self, maximum: int = 30, *, cleaning: bool = False) -> int:
        """Return a positive bounded timeout or raise when its budget is exhausted."""
        ...

    def note(self, name: str, text: str) -> None:
        """Retain bounded diagnostics using the caller's secret-sanitization policy."""
        ...

    def sleep(self, seconds: float) -> None:
        """Wait between reads without changing the caller's operation deadline."""
        ...


def bounded_seconds(
    deadline_epoch: float,
    now: float,
    maximum: int,
    *,
    cleaning: bool,
    error_type: type[RuntimeError],
    message: str,
) -> int:
    """Preserve one absolute deadline and its reserved cleanup minute.

    :param deadline_epoch: Original operation deadline, never renewed here.
    :param now: Current observation from the consumer's clock.
    :param maximum: Per-command upper bound.
    :param cleaning: Permit use of the existing cleanup reserve.
    :param error_type: Consumer's established failure class.
    :param message: Consumer's sanitized deadline diagnostic.
    :returns: Positive bounded command timeout.
    """
    reserve = 0 if cleaning else CLEANUP_RESERVE_SECONDS
    remaining = min(maximum, math.floor(deadline_epoch - now - reserve))
    if remaining <= 0:
        raise error_type(message)
    return remaining


def read_native_object(
    backend: JobBackend,
    kind: str,
    name: str = "",
    *,
    namespace: str,
    cluster_scoped: Collection[str],
    decode: Callable[[str], dict[str, object]],
    optional: bool = False,
    cleaning: bool = False,
    selector: str = "",
) -> dict[str, object] | None:
    """Read through the consumer's native execution and decoding boundaries.

    :param backend: Existing bounded request owner, including warning policy.
    :param kind: Native resource kind.
    :param name: Exact name, or empty for a collection.
    :param namespace: Consumer-selected namespace.
    :param cluster_scoped: Consumer's existing cluster-scoped kind set.
    :param decode: Existing strict decoder and domain-error boundary.
    :param optional: Accept genuinely absent optional objects.
    :param cleaning: Select the consumer's cleanup budget.
    :param selector: Explicit collection ownership selector.
    :returns: Decoded object, or None for accepted absence.
    """
    arguments = [] if kind in cluster_scoped else ["-n", namespace]
    arguments.extend(("get", kind))
    if name:
        arguments.append(name)
    if optional:
        arguments.append("--ignore-not-found")
    if selector:
        arguments.extend(("-l", selector))
    arguments.extend(("-o", "json"))
    response = backend.kubernetes(*arguments, cleaning=cleaning)
    if optional and not response.stdout.strip():
        return None
    return decode(response.stdout)


def native_collection_items(
    document: object,
    *,
    object_reader: Callable[[object, str], dict[str, object]],
    error_type: type[RuntimeError],
    message: str,
) -> tuple[dict[str, object], ...]:
    """Reject malformed or incomplete collections through existing object checks.

    :param document: Independently read native collection.
    :param object_reader: Existing object validator with the consumer's error class.
    :param error_type: Consumer's established incomplete-collection error class.
    :param message: Consumer's sanitized incomplete-collection diagnostic.
    :returns: Complete native objects without following a continuation.
    """
    collection = object_reader(document, "native collection")
    items = collection.get("items")
    if not isinstance(items, list) or object_reader(
        collection.get("metadata", {}), "collection metadata"
    ).get("continue"):
        raise error_type(message)
    return tuple(object_reader(item, "native collection item") for item in items)


@dataclass
class OwnedJobs(Generic[Role]):
    """Own native Jobs while leaving worker behavior and storage to the caller.

    :param namespace: Independently verified target namespace.
    :param labels: Required run ownership labels on Jobs and their Pods.
    :param backend: Bounded native I/O and secret-safe diagnostics owner.
    :param error_type: Consumer's existing sanitized runtime error type.
    :param validate_pod: Optional consumer-specific admitted Pod validation.
    """

    namespace: str
    labels: Mapping[str, str]
    backend: JobBackend
    error_type: type[RuntimeError] = RuntimeError
    validate_pod: Callable[[Mapping[str, object]], object] | None = None
    jobs: list[OwnedJob[Role]] = field(default_factory=list)
    pending_jobs: set[str] = field(default_factory=set)
    deleted_jobs: set[str] = field(default_factory=set, init=False)
    checkpoint: Callable[[], None] | None = None

    def record_checkpoint(self) -> None:
        """Publish caller-owned durable state before the next external mutation."""
        if self.checkpoint is not None:
            self.checkpoint()

    def object(self, value: object, label: str) -> dict[str, object]:
        """Require a string-keyed native mapping and retain the caller's error type.

        :param value: Native boundary value.
        :param label: Sanitized field description.
        :returns: A shallow native object copy.
        """
        if not isinstance(value, Mapping) or any(
            not isinstance(key, str) for key in value
        ):
            raise self.error_type(label + " must be an object")
        return dict(value)

    def text(self, value: object, label: str) -> str:
        """Require a nonempty observed identity without changing its contents.

        :param value: Native identity value.
        :param label: Sanitized field description.
        :returns: The original nonempty string.
        """
        if not isinstance(value, str) or not value.strip():
            raise self.error_type(label + " is missing")
        return value

    def require_owner(
        self, document: Mapping[str, object], uid: str | None = None
    ) -> None:
        """Require configured namespace, run labels and an optional captured UID.

        :param document: Independently observed native resource.
        :param uid: Previously captured UID, when known.
        """
        metadata = self.object(document.get("metadata"), "probe metadata")
        labels = self.object(metadata.get("labels"), "probe labels")
        if (
            metadata.get("namespace") != self.namespace
            or any(labels.get(key) != value for key, value in self.labels.items())
            or (uid is not None and metadata.get("uid") != uid)
        ):
            raise self.error_type("probe resource identity or ownership differs")

    def create(
        self,
        desired: Mapping[str, object],
        role: Role,
        *,
        verify: Callable[[Mapping[str, object], Mapping[str, object]], None]
        | None = None,
    ) -> OwnedJob[Role]:
        """Create once, record uncertain ownership and independently verify the Job.

        :param desired: Caller-rendered native Job, including its run labels.
        :param role: Caller-defined worker role retained without conversion.
        :param verify: Optional exact worker/storage read-back validation.
        :returns: Newly captured Job identity; uncertain creates remain pending.
        """
        name = self.text(
            self.object(desired.get("metadata"), "rendered Job metadata").get("name"),
            "rendered Job name",
        )
        if self.backend.get("job", name, optional=True) is not None:
            raise self.error_type(
                "probe name already exists; no existing Job may be replaced"
            )
        self.pending_jobs.add(name)
        self.record_checkpoint()
        response = self.backend.kubernetes(
            "-n",
            self.namespace,
            "create",
            "-f",
            "-",
            "-o",
            "json",
            input_text=json.dumps(dict(desired)),
        ).stdout
        try:
            if len(response) > 8 * 1024 * 1024:
                raise ValueError("oversized")
            created = self.object(decode_json(response.encode()), "native response")
        except (HttpApiError, ValueError, TypeError) as error:
            raise self.error_type("native response is not strict JSON") from error
        metadata = self.object(created.get("metadata"), "created probe metadata")
        self.require_owner(created)
        if metadata.get("name") != name:
            raise self.error_type("created probe name differs")
        owned = OwnedJob(name, self.text(metadata.get("uid"), "probe Job UID"), role)
        self.jobs.append(owned)
        self.pending_jobs.remove(name)
        self.record_checkpoint()
        actual = self.object(self.backend.get("job", name), "created probe Job")
        self.require_owner(actual, owned.uid)
        if verify is not None:
            verify(actual, desired)
        return owned

    def job_pods(
        self, job: OwnedJob[Role], *, cleaning: bool = False
    ) -> tuple[dict[str, object], ...]:
        """Read Pods and reject any ownership conflict with the captured Job UID.

        :param job: Exact created Job identity.
        :param cleaning: Permit the caller's reserved cleanup time.
        :returns: Current owned Pods after any consumer-specific admission check.
        """
        pods = self.backend.items(
            "pods", selector="job-name=" + job.name, cleaning=cleaning
        )
        for pod in pods:
            self.require_owner(pod)
            if self.validate_pod is not None:
                self.validate_pod(pod)
            references = self.object(pod.get("metadata"), "probe Pod metadata").get(
                "ownerReferences"
            )
            if not isinstance(references, list) or not any(
                isinstance(item, Mapping)
                and item.get("kind") == "Job"
                and item.get("uid") == job.uid
                and item.get("name") == job.name
                for item in references
            ):
                raise self.error_type("probe Pod is not owned by its captured Job UID")
        return pods

    def observe(
        self, job: OwnedJob[Role], *, cleaning: bool = False
    ) -> tuple[dict[str, object], dict[str, object] | None]:
        """Observe an exact Job and its sole worker Pod without inferring success.

        :param job: Previously captured Job identity.
        :param cleaning: Permit the caller's cleanup reserve.
        :returns: Native Job and its Pod, or None before Pod scheduling.
        """
        self.backend.remaining_seconds(cleaning=cleaning)
        native = self.object(
            self.backend.get("job", job.name, cleaning=cleaning), "probe Job"
        )
        self.require_owner(native, job.uid)
        pods = self.job_pods(job, cleaning=cleaning)
        if len(pods) > 1:
            raise self.error_type("probe Job unexpectedly created multiple Pods")
        return native, pods[0] if pods else None

    def container_status(
        self,
        pod: Mapping[str, object],
        *,
        image_digest: str,
        container: str | None = None,
    ) -> dict[str, object]:
        """Bind one worker container observation to its expected immutable image.

        :param pod: Independently observed and ownership-checked Pod.
        :param image_digest: Required running image digest.
        :param container: Exact container name, when required by the consumer.
        :returns: Its single native container status.
        """
        statuses = self.object(pod.get("status", {}), "probe Pod status").get(
            "containerStatuses"
        )
        if not isinstance(statuses, list) or len(statuses) != 1:
            raise self.error_type("probe Pod did not run the exact candidate digest")
        observed = self.object(statuses[0], "probe container status")
        image = observed.get("imageID")
        if (
            (container is not None and observed.get("name") != container)
            or not isinstance(image, str)
            or image.rsplit("@", 1)[-1] != image_digest
        ):
            raise self.error_type("probe Pod did not run the exact candidate digest")
        return observed

    def failed(self, job: Mapping[str, object]) -> bool:
        """Read the Kubernetes controller's terminal failure condition.

        :param job: Independently observed Job document.
        :returns: Whether Kubernetes has reported a true Failed condition.
        """
        conditions = self.object(job.get("status", {}), "probe Job status").get(
            "conditions", []
        )
        return isinstance(conditions, list) and any(
            isinstance(item, Mapping)
            and item.get("type") == "Failed"
            and item.get("status") == "True"
            for item in conditions
        )

    def wait_for_exit(
        self, job: OwnedJob[Role], *, image_digest: str, container: str
    ) -> tuple[dict[str, object], int]:
        """Wait for a native terminal container exit from the exact candidate image.

        :param job: Captured Job identity.
        :param image_digest: Required immutable runtime image digest.
        :param container: Caller-defined single worker container name.
        :returns: Observed Pod and integer exit code, including deliberate failure.
        """
        while True:
            native, pod = self.observe(job)
            if pod is not None:
                status = self.object(pod.get("status", {}), "probe Pod status")
                if status.get("phase") in ("Succeeded", "Failed"):
                    observed = self.container_status(
                        pod, image_digest=image_digest, container=container
                    )
                    terminated = self.object(
                        self.object(
                            observed.get("state"), "worker container state"
                        ).get("terminated"),
                        "worker container termination",
                    )
                    code = terminated.get("exitCode")
                    if type(code) is not int:
                        raise self.error_type("worker container exit code is missing")
                    return pod, code
            if self.failed(native):
                raise self.error_type(
                    "probe Job failed without a terminal worker observation"
                )
            self.backend.sleep(1)

    def delete_uid(
        self,
        kind: str,
        name: str,
        uid: str,
        *,
        cleaning: bool = True,
        orphan: bool = False,
    ) -> None:
        """Delete only the caller's captured UID through native DeleteOptions.

        :param kind: Namespaced plural resource kind.
        :param name: Previously verified resource name.
        :param uid: Required immutable UID precondition.
        :param cleaning: Permit the reserved cleanup time.
        :param orphan: Preserve a deliberately orphaned Pod for separate deletion.
        """
        prefix = "/apis/batch/v1" if kind == "jobs" else "/api/v1"
        endpoint = (
            prefix
            + "/namespaces/"
            + urllib.parse.quote(self.namespace, safe="")
            + "/"
            + kind
            + "/"
            + urllib.parse.quote(name, safe="")
        )
        options = {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "gracePeriodSeconds": 0,
            "propagationPolicy": "Orphan" if orphan else "Foreground",
            "preconditions": {"uid": uid},
        }
        self.backend.kubernetes(
            "delete",
            "--raw",
            endpoint,
            "-f",
            "-",
            input_text=json.dumps(options),
            cleaning=cleaning,
        )

    def delete_job(self, job: OwnedJob[Role], *, cleaning: bool = True) -> None:
        """Delete an exact Job and prove its controller and every owned Pod absent.

        :param job: Captured Job identity.
        :param cleaning: Permit the caller's cleanup reserve.
        """
        captured_pods = {
            self.text(metadata.get("name"), "owned Pod name"): self.text(
                metadata.get("uid"), "owned Pod UID"
            )
            for pod in self.job_pods(job, cleaning=cleaning)
            for metadata in (self.object(pod.get("metadata"), "owned Pod metadata"),)
        }
        native = self.backend.get("job", job.name, optional=True, cleaning=cleaning)
        if native is not None:
            self.require_owner(native, job.uid)
            self.delete_uid("jobs", job.name, job.uid, cleaning=cleaning)
        while True:
            native = self.backend.get("job", job.name, optional=True, cleaning=cleaning)
            if native is not None:
                self.require_owner(native, job.uid)
            pods = self.job_pods(job, cleaning=cleaning)
            named_pods = []
            for name, uid in captured_pods.items():
                pod = self.backend.get("pod", name, optional=True, cleaning=cleaning)
                if pod is not None:
                    self.require_owner(pod, uid)
                    named_pods.append(pod)
            if native is None and not pods and not named_pods:
                self.deleted_jobs.add(job.uid)
                self.record_checkpoint()
                return
            self.backend.remaining_seconds(cleaning=cleaning)
            self.backend.sleep(0.5)

    def quiesce(
        self,
        *,
        collect: Callable[[OwnedJob[Role]], None],
        retired_uids: Collection[str] = (),
        orphan_pods: Mapping[str, str] | None = None,
    ) -> tuple[str, ...]:
        """Collect, release and independently reconcile all temporary owned resources.

        :param collect: Consumer's existing required diagnostic collection.
        :param retired_uids: Controllers already removed and independently observed.
        :param orphan_pods: Separately captured Pods orphaned by the consumer.
        :returns: Sanitized cleanup failures; every release is attempted once.
        """
        errors: list[str] = []
        for job in reversed(self.jobs):
            if job.uid in retired_uids or job.uid in self.deleted_jobs:
                continue
            try:
                collect(job)
            except (OSError, RuntimeError, ValueError):
                errors.append(job.name + ":diagnostics")
            try:
                native = self.backend.get("job", job.name, optional=True, cleaning=True)
                if native is not None:
                    self.require_owner(native, job.uid)
                    self.delete_uid("jobs", job.name, job.uid)
            except (OSError, RuntimeError, ValueError):
                errors.append(job.name + ":delete")
        for name in sorted(self.pending_jobs):
            try:
                native = self.backend.get("job", name, optional=True, cleaning=True)
                if native is not None:
                    self.require_owner(native)
                    self.delete_uid(
                        "jobs",
                        name,
                        self.text(
                            self.object(native.get("metadata"), "pending Job").get(
                                "uid"
                            ),
                            "pending Job UID",
                        ),
                    )
            except (OSError, RuntimeError, ValueError):
                errors.append(name + ":uncertain-create")
        for name, uid in (orphan_pods or {}).items():
            try:
                pod = self.backend.get("pod", name, optional=True, cleaning=True)
                if pod is not None:
                    self.require_owner(pod, uid)
                    self.delete_uid("pods", name, uid)
            except (OSError, RuntimeError, ValueError):
                errors.append(name + ":delete")
        try:
            self.wait_absent()
        except (OSError, RuntimeError, ValueError):
            errors.append("probe-resource-absence")
        else:
            self.deleted_jobs.update(job.uid for job in self.jobs)
            self.pending_jobs.clear()
            self.record_checkpoint()
        return tuple(errors)

    def wait_absent(self, *, cleaning: bool = True) -> None:
        """Prove no Jobs or Pods carrying this invocation's ownership labels remain.

        :param cleaning: Permit the caller's cleanup reserve.
        """
        selector = ",".join(key + "=" + value for key, value in self.labels.items())
        while True:
            jobs = self.backend.items("jobs", selector=selector, cleaning=cleaning)
            pods = self.backend.items("pods", selector=selector, cleaning=cleaning)
            if not jobs and not pods:
                return
            self.backend.remaining_seconds(cleaning=cleaning)
            self.backend.sleep(0.5)

    def collect_job(self, job: OwnedJob[Role], *, container: str) -> None:
        """Collect bounded status, events and sanitized logs before owned deletion.

        :param job: Exact Job whose diagnostics are required.
        :param container: Caller-defined worker container name.
        """
        native = self.backend.get("job", job.name, optional=True, cleaning=True)
        if native is None:
            raise self.error_type("probe Job disappeared before diagnostic collection")
        self.require_owner(native, job.uid)
        role = str(job.role)
        self._status_note(role + "-job-status.json", native, pod=False)
        for pod in self.job_pods(job, cleaning=True):
            metadata = self.object(pod.get("metadata"), "probe Pod metadata")
            name = self.text(metadata.get("name"), "probe Pod name")
            uid = self.text(metadata.get("uid"), "probe Pod UID")
            self._status_note(role + "-pod-status.json", pod, pod=True)
            events = self.backend.kubernetes(
                "-n",
                self.namespace,
                "get",
                "events",
                "--field-selector",
                "involvedObject.uid=" + uid,
                "-o",
                "json",
                cleaning=True,
            ).stdout
            self.backend.note(role + "-events.json", events)
            status = self.object(pod.get("status", {}), "probe Pod status")
            if status.get("phase") in ("Running", "Succeeded", "Failed"):
                logs = self.backend.kubernetes(
                    "-n",
                    self.namespace,
                    "logs",
                    name,
                    "--container",
                    container,
                    "--tail=100",
                    cleaning=True,
                ).stdout
                self.backend.note(role + "-collected.log", logs)

    def _status_note(
        self, name: str, document: Mapping[str, object], *, pod: bool
    ) -> None:
        """Project safe native status without serializing a worker's private inputs.

        :param name: Caller-controlled diagnostic basename.
        :param document: Independently observed Job or Pod.
        :param pod: Include owner references for a Pod observation.
        """
        metadata = self.object(document.get("metadata"), "resource metadata")
        keys = ("name", "namespace", "uid", "creationTimestamp", "labels")
        if pod:
            keys += ("ownerReferences",)
        self.backend.note(
            name,
            json.dumps(
                {
                    "apiVersion": document.get("apiVersion"),
                    "kind": document.get("kind"),
                    "metadata": {key: metadata.get(key) for key in keys},
                    "status": document.get("status"),
                },
                sort_keys=True,
                indent=2,
            )
            + "\n",
        )
