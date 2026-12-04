"""Provide bounded native OpenShift operations for the toolbox lifecycle."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import subprocess
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from scripts.lib.gitlab_api import GitLabProjectApi
from scripts.lib.http_api import exchange
from scripts.lib.project_config import required_env

from .toolbox_inventory import compare_tool_sets
from .toolbox_manifest import DistributionPin
from .toolbox_output import sanitized_tail
from .toolbox_process import RETAINED_TAIL_CHARACTERS

NativeRunner = Callable[..., subprocess.CompletedProcess[str]]
Clock = Callable[[], float]
Sleeper = Callable[[float], None]


class ProviderError(RuntimeError):
    """Report a controlled provider failure without copying diagnostics."""


@dataclass(frozen=True, slots=True)
class BuildCleanupResult:
    """Describe exact Build deletion and native Build/Pod absence read-back."""

    passed: bool
    build_name: str
    remaining_resources: tuple[str, ...]
    errors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OwnedResourceReadback:
    """Describe exact current Build and Pod absence observations."""

    passed: bool
    remaining_resources: tuple[str, ...]
    errors: tuple[str, ...]


BUILD_REF: Final = re.compile(
    r"(?:build|build\.build\.openshift\.io)/"
    r"([a-z0-9](?:[-a-z0-9]*[a-z0-9])?)"
)
CONDA_EXPORT_ROW: Final = re.compile(
    r"(?m)^([ \t]*-[ \t]+)([A-Za-z0-9_.-]+)==([^=\s]+)="
    r"([^\s\r\n]+)([ \t]*)$"
)
BUILD_CLEANUP_TIMEOUT_SECONDS: Final = 240.0
BUILD_CLEANUP_POLL_SECONDS: Final = 1.0
SOURCE_JOB_TOKEN: Final = "CI_JOB_TOKEN"
SOURCE_JOB_USERNAME: Final = "gitlab-ci-token"


def run(
    arguments: Sequence[str], *, timeout: float, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run one bounded command and retain bounded output for parsing."""
    result = subprocess.run(
        list(arguments),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if len(result.stdout) + len(result.stderr) > 4 * 1024 * 1024:
        raise ProviderError("provider output exceeded its evidence bound")
    return result


def _remaining_timeout(
    deadline: float,
    clock: Clock,
    *,
    maximum: float,
) -> float:
    """Return one command bound within an existing monotonic deadline."""
    remaining = min(maximum, deadline - clock())
    if remaining <= 0:
        raise TimeoutError("OpenShift operation deadline expired")
    return remaining


def result_json(
    result: subprocess.CompletedProcess[str], operation: str
) -> dict[str, object]:
    """Require successful provider JSON without exposing diagnostics."""
    if result.returncode:
        raise ProviderError(operation + " failed")
    try:
        value: object = json.loads(result.stdout)
    except ValueError as error:
        raise ProviderError(operation + " returned invalid JSON") from error
    if not isinstance(value, dict):
        raise ProviderError(operation + " returned an invalid object")
    return {str(key): item for key, item in value.items()}


def oc(kubeconfig: Path, *arguments: str, executable: str = "oc") -> tuple[str, ...]:
    """Bind every request to the explicit project File kubeconfig.

    :param kubeconfig: Kubeconfig file passed as --kubeconfig.
    :param arguments: oc arguments after the kubeconfig.
    :param executable: oc binary; PATH oc unless a caller names a retained client.
    :returns: Complete argument vector.
    """
    return (executable, "--kubeconfig", str(kubeconfig), *arguments)


def immutable_reference(image: str, digest: str) -> str:
    """Replace one mutable tag with an observed immutable digest."""
    slash = image.rfind("/")
    colon = image.rfind(":")
    if colon <= slash or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
        raise ValueError("candidate image or digest is invalid")
    return image[:colon] + "@" + digest


def _native_list(
    result: subprocess.CompletedProcess[str], operation: str
) -> dict[str, object]:
    """Require one successful native Kubernetes List response."""
    document = result_json(result, operation)
    items = document.get("items")
    if document.get("kind") != "List" or not isinstance(items, list):
        raise ProviderError(operation + " returned an invalid List")
    return document


def native_list_resource_names(
    document: Mapping[str, object],
    resource_kind: str,
    *,
    expected_name: str | None = None,
    owner_label: tuple[str, str] | None = None,
) -> tuple[str, ...]:
    """Return exact resource names from one already-selected native List."""
    items = document.get("items")
    if document.get("kind") != "List" or not isinstance(items, list):
        raise ProviderError("native resource List items are invalid")
    names: list[str] = []
    for item in items:
        metadata = item.get("metadata") if isinstance(item, Mapping) else None
        name = metadata.get("name") if isinstance(metadata, Mapping) else None
        labels = metadata.get("labels") if isinstance(metadata, Mapping) else None
        if not isinstance(name, str) or not name:
            raise ProviderError("native resource identity is invalid")
        if expected_name is not None and name != expected_name:
            raise ProviderError("native exact-name selector returned another resource")
        if owner_label is not None and (
            not isinstance(labels, Mapping)
            or labels.get(owner_label[0]) != owner_label[1]
        ):
            raise ProviderError("native resource owner identity is invalid")
        names.append(resource_kind + "/" + name)
    return tuple(names)


def retain_build_logs(
    kubeconfig: Path,
    namespace: str,
    build_ref: str,
    output: Path,
    secrets: Sequence[str],
    *,
    execute: NativeRunner = run,
) -> tuple[bool, str]:
    """Persist bounded sanitized diagnostics for one exact OpenShift Build."""
    if BUILD_REF.fullmatch(build_ref) is None:
        raise ValueError("run-owned OpenShift Build reference is invalid")
    result = execute(
        oc(kubeconfig, "-n", namespace, "logs", build_ref),
        timeout=120,
    )
    capture = result.stdout + result.stderr
    text = sanitized_tail(capture, secrets, limit=RETAINED_TAIL_CHARACTERS)
    text = CONDA_EXPORT_ROW.sub(r"\1\2 \3 \4\5", text)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8")
    return result.returncode == 0, text


def _read_build_absence(
    kubeconfig: Path,
    namespace: str,
    build_name: str,
    output: Path,
    *,
    execute: NativeRunner,
    deadline: float | None = None,
    clock: Clock = time.monotonic,
) -> OwnedResourceReadback:
    """Read one exact Build and its owner-labelled Pods independently."""
    output.mkdir(parents=True, exist_ok=True)
    remaining: list[str] = []
    errors: list[str] = []
    try:
        builds = _native_list(
            execute(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "get",
                    "builds",
                    "--field-selector=metadata.name=" + build_name,
                    "-o",
                    "json",
                ),
                timeout=(
                    30.0
                    if deadline is None
                    else _remaining_timeout(deadline, clock, maximum=30.0)
                ),
            ),
            "run-owned Build absence read-back",
        )
        output.joinpath("builds.json").write_text(
            json.dumps(builds, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        remaining.extend(
            native_list_resource_names(builds, "build", expected_name=build_name)
        )
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        errors.append("build/" + build_name + " read-back failed")
    try:
        pods = _native_list(
            execute(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "get",
                    "pods",
                    "-l",
                    "openshift.io/build.name=" + build_name,
                    "-o",
                    "json",
                ),
                timeout=(
                    30.0
                    if deadline is None
                    else _remaining_timeout(deadline, clock, maximum=30.0)
                ),
            ),
            "run-owned Build Pod absence read-back",
        )
        output.joinpath("pods.json").write_text(
            json.dumps(pods, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        remaining.extend(
            native_list_resource_names(
                pods,
                "pod",
                owner_label=("openshift.io/build.name", build_name),
            )
        )
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        errors.append("Build Pods for " + build_name + " read-back failed")
    return OwnedResourceReadback(
        passed=not remaining and not errors,
        remaining_resources=tuple(remaining),
        errors=tuple(errors),
    )


def _wait_for_build_absence(
    kubeconfig: Path,
    namespace: str,
    build_name: str,
    output: Path,
    *,
    deadline: float,
    poll_interval: float,
    execute: NativeRunner,
    clock: Clock,
    sleep: Sleeper,
) -> OwnedResourceReadback:
    """Pace exact Build and dependent-Pod reads until absence or deadline."""
    last_remaining: tuple[str, ...] = ()
    while True:
        if deadline - clock() <= 0:
            return OwnedResourceReadback(
                passed=False,
                remaining_resources=last_remaining,
                errors=("OpenShift Build cleanup convergence timed out",),
            )
        observed = _read_build_absence(
            kubeconfig,
            namespace,
            build_name,
            output,
            execute=execute,
            deadline=deadline,
            clock=clock,
        )
        if observed.passed or observed.errors:
            return observed
        last_remaining = observed.remaining_resources
        remaining = deadline - clock()
        if remaining <= 0:
            return OwnedResourceReadback(
                passed=False,
                remaining_resources=last_remaining,
                errors=("OpenShift Build cleanup convergence timed out",),
            )
        sleep(min(poll_interval, remaining))


def read_owned_resources_absent(
    kubeconfig: Path,
    namespace: str,
    build_names: Sequence[str],
    pod_names: Sequence[str],
    output: Path,
    *,
    execute: NativeRunner = run,
) -> OwnedResourceReadback:
    """Read only explicit run-owned Build and Pod identities from current state."""
    if len(set(build_names)) != len(build_names) or len(set(pod_names)) != len(
        pod_names
    ):
        raise ValueError("run-owned cleanup identities must be unique")
    if any(BUILD_REF.fullmatch("build/" + name) is None for name in build_names):
        raise ValueError("run-owned Build name is invalid")
    if any(BUILD_REF.fullmatch("build/" + name) is None for name in pod_names):
        raise ValueError("run-owned Pod name is invalid")
    output.mkdir(parents=True, exist_ok=True)
    remaining: list[str] = []
    errors: list[str] = []
    for build_name in build_names:
        observed = _read_build_absence(
            kubeconfig,
            namespace,
            build_name,
            output / ("build-" + build_name),
            execute=execute,
        )
        remaining.extend(observed.remaining_resources)
        errors.extend(observed.errors)
    for pod_name in pod_names:
        try:
            pods = _native_list(
                execute(
                    oc(
                        kubeconfig,
                        "-n",
                        namespace,
                        "get",
                        "pods",
                        "--field-selector=metadata.name=" + pod_name,
                        "-o",
                        "json",
                    ),
                    timeout=30,
                ),
                "run-owned Pod absence read-back",
            )
            (output / ("pod-" + pod_name + ".json")).write_text(
                json.dumps(pods, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            remaining.extend(
                native_list_resource_names(pods, "pod", expected_name=pod_name)
            )
        except (
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            subprocess.SubprocessError,
        ):
            errors.append("pod/" + pod_name + " read-back failed")
    return OwnedResourceReadback(
        passed=not remaining and not errors,
        remaining_resources=tuple(remaining),
        errors=tuple(errors),
    )


def delete_build_and_prove_absent(
    kubeconfig: Path,
    namespace: str,
    build_ref: str,
    expected_commit: str,
    build_config_name: str,
    output: Path,
    *,
    execute: NativeRunner = run,
    cleanup_timeout: float = BUILD_CLEANUP_TIMEOUT_SECONDS,
    poll_interval: float = BUILD_CLEANUP_POLL_SECONDS,
    clock: Clock = time.monotonic,
    sleep: Sleeper = time.sleep,
) -> BuildCleanupResult:
    """Verify, delete and prove absence of one exact run-owned Build."""
    match = BUILD_REF.fullmatch(build_ref)
    if (
        match is None
        or re.fullmatch(r"[0-9a-f]{40}", expected_commit) is None
        or BUILD_REF.fullmatch("build/" + build_config_name) is None
        or not math.isfinite(cleanup_timeout)
        or cleanup_timeout <= 0
        or not math.isfinite(poll_interval)
        or poll_interval <= 0
    ):
        raise ValueError("run-owned OpenShift Build reference is invalid")
    build_name = match.group(1)
    deadline = clock() + cleanup_timeout
    output.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    owned_build_present = False
    try:
        before = _native_list(
            execute(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "get",
                    "builds",
                    "--field-selector=metadata.name=" + build_name,
                    "-o",
                    "json",
                ),
                timeout=_remaining_timeout(deadline, clock, maximum=30.0),
            ),
            "run-owned Build identity read-back",
        )
        output.joinpath("before.json").write_text(
            json.dumps(before, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        before_items = before.get("items")
        if not isinstance(before_items, list) or len(before_items) > 1:
            raise ProviderError("run-owned Build identity is ambiguous")
        if before_items:
            build = before_items[0]
            metadata = build.get("metadata") if isinstance(build, Mapping) else None
            labels = metadata.get("labels") if isinstance(metadata, Mapping) else None
            annotations = (
                metadata.get("annotations") if isinstance(metadata, Mapping) else None
            )
            spec = build.get("spec") if isinstance(build, Mapping) else None
            revision = spec.get("revision") if isinstance(spec, Mapping) else None
            git = revision.get("git") if isinstance(revision, Mapping) else None
            if (
                not isinstance(metadata, Mapping)
                or metadata.get("name") != build_name
                or not metadata.get("uid")
                or not isinstance(labels, Mapping)
                or labels.get("buildconfig") != build_config_name
                or not isinstance(annotations, Mapping)
                or annotations.get("openshift.io/build-config.name")
                != build_config_name
                or not isinstance(git, Mapping)
                or git.get("commit") != expected_commit
            ):
                raise ProviderError("run-owned Build source or owner identity differs")
            owned_build_present = True
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        errors.append("OpenShift Build identity read-back failed")
    if owned_build_present:
        try:
            delete_timeout = _remaining_timeout(deadline, clock, maximum=120.0)
            native_delete_timeout = min(90.0, delete_timeout)
            deleted = execute(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "delete",
                    "build/" + build_name,
                    "--cascade=foreground",
                    "--wait=true",
                    "--timeout=" + format(native_delete_timeout, "g") + "s",
                    "--ignore-not-found",
                ),
                timeout=delete_timeout,
            )
            if deleted.returncode:
                errors.append("OpenShift Build deletion failed")
        except (
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            subprocess.SubprocessError,
        ):
            errors.append("OpenShift Build deletion failed")
    if errors:
        observed = _read_build_absence(
            kubeconfig,
            namespace,
            build_name,
            output,
            execute=execute,
            deadline=deadline,
            clock=clock,
        )
    else:
        observed = _wait_for_build_absence(
            kubeconfig,
            namespace,
            build_name,
            output,
            deadline=deadline,
            poll_interval=poll_interval,
            execute=execute,
            clock=clock,
            sleep=sleep,
        )
    errors.extend(observed.errors)
    return BuildCleanupResult(
        passed=not observed.remaining_resources and not errors,
        build_name=build_name,
        remaining_resources=observed.remaining_resources,
        errors=tuple(errors),
    )


def wait_for_build(
    kubeconfig: Path,
    namespace: str,
    build_ref: str,
    timeout: int,
    evidence: Path | None = None,
) -> dict[str, object]:
    """Poll one OpenShift Build until a successful or terminal phase."""
    deadline = time.monotonic() + timeout
    while True:
        build = result_json(
            run(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "get",
                    build_ref,
                    "-o",
                    "json",
                ),
                timeout=30,
            ),
            "OpenShift build read-back",
        )
        if evidence is not None:
            evidence.write_text(
                json.dumps(build, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
        status = build.get("status", {})
        phase = status.get("phase") if isinstance(status, dict) else None
        if phase == "Complete":
            return build
        if phase in ("Failed", "Error", "Cancelled"):
            raise ProviderError("OpenShift build reached a terminal failure")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderError("OpenShift build timed out")
        time.sleep(min(5, remaining))


def probe_image(
    kubeconfig: Path,
    namespace: str,
    pull_secret: str,
    image: str,
    expected: tuple[str, ...],
    timeout: int,
    *,
    runner_pod_name: str,
    runner_pod_uid: str,
) -> tuple[bool, dict[str, object], dict[str, object]]:
    """Run the installer check and checkout-derived command projection."""
    deadline = time.monotonic() + timeout
    cleanup_seconds = min(30, max(1, timeout // 4))
    probe_deadline = deadline - cleanup_seconds
    pod_name = "toolbox-readback-" + uuid.uuid4().hex[:12]
    owner = {
        "apiVersion": "v1",
        "kind": "Pod",
        "name": runner_pod_name,
        "uid": runner_pod_uid,
    }
    script = """set +e
python3 -m scripts.lib.toolbox.toolbox_install check \\
  --spec /opt/toolbox/toolbox.yaml >/tmp/installer 2>&1
printf '__INSTALLER_STATUS__%s\n' "$?"
cat /tmp/installer 2>/dev/null
printf '__OBSERVED__\n'
for tool do command -v "$tool" >/dev/null 2>&1 && printf '%s\n' "$tool"; done
"""
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "labels": {"app.kubernetes.io/name": "toolbox-readback"},
            "ownerReferences": [owner],
        },
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "activeDeadlineSeconds": max(1, min(timeout - cleanup_seconds, 300)),
            "imagePullSecrets": [{"name": pull_secret}],
            "containers": [
                {
                    "name": "toolbox",
                    "image": image,
                    "imagePullPolicy": "Always",
                    "command": [
                        "/bin/sh",
                        "-c",
                        script,
                        "toolbox-probe",
                        *expected,
                    ],
                }
            ],
        },
    }
    cleanup_errors: list[str] = []
    readback: dict[str, object] = {}
    passed = False
    try:
        created = result_json(
            run(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "create",
                    "-f",
                    "-",
                    "-o",
                    "json",
                ),
                timeout=_remaining_timeout(probe_deadline, time.monotonic, maximum=30),
                input_text=json.dumps(pod),
            ),
            "toolbox Pod creation",
        )
        metadata = created.get("metadata", {})
        uid = str(metadata.get("uid", "")) if isinstance(metadata, dict) else ""
        wait_seconds = max(
            1, int(_remaining_timeout(probe_deadline, time.monotonic, maximum=300))
        )
        wait = run(
            oc(
                kubeconfig,
                "-n",
                namespace,
                "wait",
                "pod/" + pod_name,
                "--for=jsonpath={.status.phase}=Succeeded",
                "--timeout=" + str(wait_seconds) + "s",
            ),
            timeout=_remaining_timeout(probe_deadline, time.monotonic, maximum=330),
        )
        logs = run(
            oc(kubeconfig, "-n", namespace, "logs", "pod/" + pod_name),
            timeout=_remaining_timeout(probe_deadline, time.monotonic, maximum=60),
        )
        observed_pod = result_json(
            run(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "get",
                    "pod/" + pod_name,
                    "-o",
                    "json",
                ),
                timeout=_remaining_timeout(probe_deadline, time.monotonic, maximum=30),
            ),
            "toolbox Pod read-back",
        )
        before, _, after = logs.stdout.partition("__OBSERVED__\n")
        match = re.search(r"__INSTALLER_STATUS__(\d+)\n", before)
        installer_text = before[match.end() :].strip() if match else ""
        installer = (
            json.loads(installer_text)
            if match is not None and match.group(1) == "0"
            else {}
        )
        observed = tuple(sorted(line for line in after.splitlines() if line))
        pod_metadata = observed_pod.get("metadata", {})
        status = observed_pod.get("status", {})
        statuses = (
            status.get("containerStatuses", []) if isinstance(status, dict) else []
        )
        image_id = str(statuses[0].get("imageID", "")) if statuses else ""
        digest = image.rsplit("@", 1)[-1]
        passed = bool(
            wait.returncode == 0
            and logs.returncode == 0
            and isinstance(pod_metadata, dict)
            and pod_metadata.get("uid") == uid
            and pod_metadata.get("ownerReferences") == [owner]
            and isinstance(status, dict)
            and status.get("phase") == "Succeeded"
            and image_id.endswith("@" + digest)
            and compare_tool_sets(expected, observed)
            and isinstance(installer, dict)
            and installer.get("status") == "passed"
        )
        readback = dict(installer) if isinstance(installer, dict) else {}
        readback.update(
            {
                "required": list(expected),
                "observed": list(observed),
                "image": image,
                "image_id": image_id,
                "pod_name": pod_name,
                "pod_uid": uid,
            }
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        passed = False
    finally:
        try:
            deleted = run(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "delete",
                    "pod",
                    pod_name,
                    "--ignore-not-found",
                    "--wait=true",
                ),
                timeout=max(1, min(15, deadline - time.monotonic())),
            )
            delete_failed = deleted.returncode != 0
        except (OSError, RuntimeError, subprocess.SubprocessError):
            delete_failed = True
        try:
            absent = run(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "get",
                    "pod",
                    pod_name,
                    "--ignore-not-found",
                    "-o",
                    "name",
                ),
                timeout=max(1, min(15, deadline - time.monotonic())),
            )
            absent_failed = absent.returncode != 0 or bool(absent.stdout.strip())
        except (OSError, RuntimeError, subprocess.SubprocessError):
            absent_failed = True
        if delete_failed or absent_failed:
            cleanup_errors.append("toolbox-readback-pod")
    cleanup = {
        "container_absent": not cleanup_errors,
        "auth_directory_absent": True,
        "errors": cleanup_errors,
    }
    return passed and not cleanup_errors, readback, cleanup


def _wheel_artifact(
    pin: DistributionPin, environment: Mapping[str, str], timeout: float
) -> bytes:
    """Fetch the private job artifact, keeping the File credential on GitLab."""
    token = Path(required_env(environment, "STATE_WRITE_AUTH_FILE")).read_text().strip()
    api = GitLabProjectApi(
        required_env(environment, "CI_API_V4_URL"), pin.project_id, token
    )
    path = urllib.parse.quote(pin.artifact_path, safe="/")

    def open_artifact(request: urllib.request.Request, *, timeout: float):
        # GitLab can redirect artifact downloads to object storage.
        request.add_unredirected_header("PRIVATE-TOKEN", token)
        return urllib.request.urlopen(request, timeout=timeout)

    data, _ = exchange(
        "GET",
        f"{api.project_url}/jobs/{pin.job_id}/artifacts/{path}",
        None,
        {},
        timeout=timeout,
        opener=open_artifact,
    )
    return data


def prepare_wheel_configmap(
    kubeconfig: Path,
    namespace: str,
    environment: Mapping[str, str],
    pin: DistributionPin,
    *,
    timeout: float,
) -> str:
    """Provide the exact wheel as an immutable, digest-addressed build input."""
    name = "wheel-" + pin.sha256[:32] + "." + pin.sha256[32:]
    deadline = time.monotonic() + timeout

    def remaining() -> float:
        return _remaining_timeout(deadline, time.monotonic, maximum=timeout)

    resource = oc(kubeconfig, "-n", namespace)
    read = (*resource, "get", "configmap", name, "--ignore-not-found", "-o", "json")
    observed = run(read, timeout=remaining())
    if observed.returncode:
        raise ProviderError("wheel ConfigMap lookup failed")
    if not observed.stdout.strip():
        wheel = _wheel_artifact(pin, environment, remaining())
        if hashlib.sha256(wheel).hexdigest() != pin.sha256:
            raise ProviderError("GitLab wheel digest differs from its pin")
        manifest = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": name, "namespace": namespace},
            "immutable": True,
            "binaryData": {pin.filename: base64.b64encode(wheel).decode("ascii")},
        }
        # A concurrent creator or an ambiguous create response is resolved by read-back.
        run(
            (*resource, "create", "-f", "-"),
            input_text=json.dumps(manifest),
            timeout=remaining(),
        )
        observed = run(read, timeout=remaining())
    configmap = result_json(observed, "wheel ConfigMap read-back")
    contents = configmap.get("binaryData")
    if (
        configmap.get("immutable") is not True
        or not isinstance(contents, dict)
        or set(contents) != {pin.filename}
    ):
        raise ProviderError("wheel ConfigMap content differs from its pin")
    wheel = base64.b64decode(contents[pin.filename], validate=True)
    if hashlib.sha256(wheel).hexdigest() != pin.sha256:
        raise ProviderError("wheel ConfigMap digest differs from its pin")
    return name


def create_source_secret(
    kubeconfig: Path,
    namespace: str,
    base: str,
    environment: Mapping[str, str],
) -> str:
    """Create one job-owned Git source Secret through standard input."""
    token = required_env(environment, SOURCE_JOB_TOKEN)
    if "\r" in token or "\n" in token:
        raise ValueError("Git source credential is invalid")
    suffix = environment.get("CI_JOB_ID", "")
    name = (base[: max(1, 62 - len(suffix))].rstrip("-") + "-" + suffix).lower()
    if re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", name) is None:
        raise ValueError("owned source Secret name is invalid")
    found = run(
        oc(
            kubeconfig,
            "-n",
            namespace,
            "get",
            "secret",
            name,
            "--ignore-not-found",
            "-o",
            "name",
        ),
        timeout=30,
    )
    if found.returncode or found.stdout.strip():
        raise ProviderError("owned source Secret already exists")
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace},
        "type": "kubernetes.io/basic-auth",
        "stringData": {"username": SOURCE_JOB_USERNAME, "password": token},
    }
    result_json(
        run(
            oc(kubeconfig, "-n", namespace, "create", "-f", "-", "-o", "json"),
            timeout=30,
            input_text=json.dumps(secret),
        ),
        "source Secret creation",
    )
    return name


def delete_source_secret(kubeconfig: Path, namespace: str, name: str) -> bool:
    """Delete only the job-owned source Secret and prove absence."""
    deleted = run(
        oc(
            kubeconfig,
            "-n",
            namespace,
            "delete",
            "secret",
            name,
            "--ignore-not-found",
            "--wait=true",
        ),
        timeout=90,
    )
    absent = run(
        oc(
            kubeconfig,
            "-n",
            namespace,
            "get",
            "secret",
            name,
            "--ignore-not-found",
            "-o",
            "name",
        ),
        timeout=30,
    )
    return (
        deleted.returncode == 0 and absent.returncode == 0 and not absent.stdout.strip()
    )
