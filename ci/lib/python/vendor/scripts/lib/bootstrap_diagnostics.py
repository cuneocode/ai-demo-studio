"""Collect cloud-controller and network-operator state after a failed create.

ocp_nutanix_collect_bootstrap_diagnostics in openshift_nutanix.sh runs this
module when openshift-install create cluster exits non-zero. It reads the
still-running cluster API with the installer's auth/kubeconfig and the retained
release-matched tools/oc, writes a summary plus bounded cloud-controller logs
into DIAGNOSTICS_DIRECTORY, and prints the observation record that the shell
merges into evidence/installer-operation-raw.json. cluster_smoke publishes the
files that record names into the cluster.install job artifacts.

The collector never reads Secrets, ConfigMaps (cloud-conf), kubeconfig contents
or full Pod/Node objects; it copies only the fields named in each summary.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Final, NoReturn, TypedDict

from scripts.lib.k8s.cluster_cli import Help
from scripts.lib.k8s.cluster_state.contracts import INSTALLER_KUBECONFIG_PATH
from scripts.lib.toolbox.toolbox_openshift_provider import ProviderError, oc, run
from scripts.lib.toolbox.toolbox_output import sanitize_json, sanitize_output

# Output directory, relative to the installation directory. The collector
# replaces it on each run; cluster_smoke reads only files inside it.
DIAGNOSTICS_DIRECTORY: Final = "evidence/bootstrap-diagnostics"
# Field of evidence/installer-operation-raw.json that holds CollectionResult.
OBSERVATION_FIELD: Final = "bootstrapDiagnostics"
# Release-matched client retained by ocp_nutanix_prepare_oc in openshift_nutanix.sh.
RETAINED_OC_PATH: Final = "tools/oc"
# Namespaces named by the bootstrap-timeout diagnosis (pipelines 14702, 14704,
# 15265): the Nutanix cloud controller and the network operator it blocks.
CLOUD_CONTROLLER_NAMESPACE: Final = "openshift-cloud-controller-manager"
NETWORK_OPERATOR_NAMESPACE: Final = "openshift-network-operator"
DIAGNOSTIC_NAMESPACES: Final = (
    CLOUD_CONTROLLER_NAMESPACE,
    NETWORK_OPERATOR_NAMESPACE,
)
# Pods of the nutanix-cloud-controller-manager Deployment whose logs are kept.
CLOUD_CONTROLLER_POD_PREFIX: Final = "nutanix-cloud-controller-manager-"
# Kubernetes DNS-1123 subdomain. Pod names must match it because each becomes a
# log file name; cluster_smoke checks published file names with the same rule.
NAME_PATTERN: Final = re.compile(r"[a-z0-9]([-a-z0-9.]*[a-z0-9])?")
# oc --request-timeout for each API read; the process gets a fixed extra margin.
# Reads run in two parallel phases, so one collection takes at most
# 2 * PROCESS_TIMEOUT_SECONDS.
REQUEST_TIMEOUT_SECONDS: Final = 20
REQUEST_TIMEOUT_ARGUMENT: Final = (
    "--request-timeout=" + str(REQUEST_TIMEOUT_SECONDS) + "s"
)
PROCESS_TIMEOUT_SECONDS: Final = REQUEST_TIMEOUT_SECONDS + 10
# oc logs --tail line count, then the retained tail is cut to MAX_LOG_BYTES.
# MAX_LOG_BYTES stays below installer_observation.MAX_EVIDENCE_BYTES, the bound
# cluster_smoke._read_log applies before publication.
LOG_TAIL_LINES: Final = 5000
MAX_LOG_BYTES: Final = 1024 * 1024
# Bound for one failed command's stderr tail kept in the summary.
MAX_ERROR_CHARACTERS: Final = 2000
SUMMARY_NAME: Final = "summary.json"
LOG_SUFFIX: Final = ".log"
SCHEMA_VERSION: Final = "1.0.0"


class CollectionStatus(StrEnum):
    """Overall outcome; its value is written to JSON for cluster_smoke and readers."""

    COMPLETE = "complete"  # every read succeeded
    PARTIAL = "partial"  # at least one read succeeded and one failed
    FAILED = "failed"  # summary written; no read succeeded
    SKIPPED = "skipped"  # kubeconfig or oc absent; nothing read or written
    UNWRITTEN = "unwritten"  # output directory or a file could not be written


class StepStatus(StrEnum):
    """Outcome of one oc read, written to the summary."""

    OK = "ok"
    FAILED = "failed"


class StepFailure(StrEnum):
    """Why one oc read failed, written to the summary."""

    EXIT = "exit"  # oc exited non-zero; exitCode holds its status
    TIMEOUT = "timeout"  # PROCESS_TIMEOUT_SECONDS elapsed
    UNAVAILABLE = "unavailable"  # oc could not be started
    OUTPUT_BOUND = "output-bound"  # toolbox_openshift_provider.run output bound
    UNREADABLE = "unreadable"  # output was not UTF-8 or not a Kubernetes List


class SkipReason(StrEnum):
    """Why no read was attempted, written to the observation record."""

    NO_KUBECONFIG = "installer admin kubeconfig is absent"
    NO_OC = "retained oc client is absent"


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Result of one oc invocation.

    :param returncode: oc exit code, or None when oc did not complete.
    :param stdout: JSON for get commands, log text for oc logs.
    :param stderr: Kept only as a bounded failure diagnostic.
    :param failure: Set when oc did not complete.
    """

    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    failure: StepFailure | None = None


OcRunner = Callable[[Sequence[str]], CommandResult]
OcBinder = Callable[[Path, Path], OcRunner]


@dataclass(frozen=True, slots=True)
class StepRecord:
    """Outcome of one read as written to the summary.

    :param status: OK or FAILED.
    :param failure: Failure kind when status is FAILED.
    :param exit_code: oc exit code for StepFailure.EXIT.
    :param error: Bounded stderr tail or parse diagnostic.
    """

    status: StepStatus
    failure: StepFailure | None = None
    exit_code: int | None = None
    error: str | None = None

    def document(self) -> dict[str, object]:
        """Return the JSON form written to the summary."""
        return {
            "status": self.status,
            "failure": self.failure,
            "exitCode": self.exit_code,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class LogRecord:
    """Outcome of one controller-pod log read.

    :param pod: Pod name in CLOUD_CONTROLLER_NAMESPACE.
    :param step: Read outcome.
    :param file: Written file name inside DIAGNOSTICS_DIRECTORY.
    :param size: Written byte count.
    :param truncated: Whether MAX_LOG_BYTES cut older lines.
    """

    pod: str
    step: StepRecord
    file: str | None = None
    size: int | None = None
    truncated: bool = False

    def document(self) -> dict[str, object]:
        """Return the JSON form written to the summary."""
        return {
            "pod": self.pod,
            **self.step.document(),
            "file": self.file,
            "bytes": self.size,
            "truncated": self.truncated,
        }


@dataclass(frozen=True, slots=True)
class CollectionResult:
    """Observation record printed by main and merged under OBSERVATION_FIELD.

    :param status: Overall outcome.
    :param collected_at: UTC time the collection finished.
    :param skipped: Reason for SKIPPED.
    :param error: Exception type name for UNWRITTEN.
    :param summary: Summary file name inside DIAGNOSTICS_DIRECTORY.
    :param logs: Written log file names inside DIAGNOSTICS_DIRECTORY.
    """

    status: CollectionStatus
    collected_at: str
    skipped: SkipReason | None = None
    error: str | None = None
    summary: str | None = None
    logs: tuple[str, ...] = ()

    def record(self) -> dict[str, object]:
        """Return the JSON record stored under OBSERVATION_FIELD."""
        return {
            "status": self.status,
            "collectedAt": self.collected_at,
            "skipped": self.skipped,
            "error": self.error,
            "summary": self.summary,
            "logs": list(self.logs),
        }

    def observation(self) -> dict[str, object]:
        """Return the update object for ocp_nutanix_update_observation."""
        return {OBSERVATION_FIELD: self.record()}

    @classmethod
    def from_record(cls, value: object) -> "CollectionResult":
        """Decode a record written by record().

        :param value: Decoded JSON stored under OBSERVATION_FIELD.
        :returns: The typed record.
        :raises TypeError: A field has the wrong type.
        :raises ValueError: status or skipped is not a known value.
        :raises KeyError: status or collectedAt is absent.
        """
        if not isinstance(value, Mapping):
            raise TypeError("observation record is not an object")
        collected, error, summary = (
            value["collectedAt"],
            value.get("error"),
            value.get("summary"),
        )
        logs, skipped = value.get("logs", []), value.get("skipped")
        if (
            not isinstance(collected, str)
            or not isinstance(error, str | None)
            or not isinstance(summary, str | None)
            or not isinstance(logs, list)
            or not all(isinstance(name, str) for name in logs)
        ):
            raise TypeError("observation record field has the wrong type")
        return cls(
            CollectionStatus(value["status"]),
            collected,
            None if skipped is None else SkipReason(skipped),
            error,
            summary,
            tuple(logs),
        )


class Taint(TypedDict):
    """Node taint fields copied to the summary."""

    key: object
    value: object
    effect: object


class Address(TypedDict):
    """Node address fields copied to the summary."""

    type: object
    address: object


class ReadyCondition(TypedDict):
    """Node Ready condition fields copied to the summary."""

    status: object
    reason: object
    message: object
    lastTransitionTime: object


class NodeSummary(TypedDict):
    """Node fields copied to the summary."""

    name: object
    taints: list[Taint]
    providerID: object
    ready: ReadyCondition | None
    addresses: list[Address]


class PodSummary(TypedDict):
    """Pod fields copied to the summary."""

    name: object
    phase: object
    node: object
    restarts: int


class InvolvedObject(TypedDict):
    """Event object reference fields copied to the summary."""

    kind: object
    name: object


class EventSummary(TypedDict):
    """Warning event fields copied to the summary."""

    object: InvolvedObject
    reason: object
    message: object
    count: object
    firstTimestamp: object
    lastTimestamp: object
    eventTime: object
    component: object


def _utc_now() -> datetime:
    """Return the current UTC time; injected in tests."""
    return datetime.now(UTC)


def bind_oc(oc_path: Path, kubeconfig: Path) -> OcRunner:
    """Return a runner for one oc binary and kubeconfig.

    Reuses toolbox_openshift_provider.run, which keeps stderr apart from JSON
    stdout and bounds the captured output.

    :param oc_path: Retained release-matched oc client.
    :param kubeconfig: Installer admin kubeconfig; passed as --kubeconfig, never read.
    :returns: Callable taking oc arguments and returning their CommandResult.
    """

    def read(arguments: Sequence[str]) -> CommandResult:
        """Run one bounded oc read with REQUEST_TIMEOUT_ARGUMENT.

        :param arguments: oc arguments after the global flags.
        :returns: Observed exit code and streams, or the failure kind.
        """
        command = oc(
            kubeconfig, REQUEST_TIMEOUT_ARGUMENT, *arguments, executable=str(oc_path)
        )
        try:
            completed = run(command, timeout=PROCESS_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return CommandResult(None, failure=StepFailure.TIMEOUT)
        except ProviderError:
            return CommandResult(None, failure=StepFailure.OUTPUT_BOUND)
        except UnicodeDecodeError:
            return CommandResult(None, failure=StepFailure.UNREADABLE)
        except OSError as error:
            return CommandResult(
                None, stderr=type(error).__name__, failure=StepFailure.UNAVAILABLE
            )
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)

    return read


def _items(document: object) -> list[Mapping[str, object]]:
    """Return the object items of a Kubernetes List.

    :param document: Decoded oc get -o json output.
    :returns: Mapping items only.
    :raises TypeError: The document is not a List with an items array.
    """
    if not isinstance(document, Mapping) or not isinstance(document.get("items"), list):
        raise TypeError("oc output is not a Kubernetes List")
    return [item for item in document["items"] if isinstance(item, Mapping)]


def _mapping(value: object) -> Mapping[str, object]:
    """Return value when it is a mapping, else an empty mapping."""
    return value if isinstance(value, Mapping) else {}


def _objects(value: object) -> list[Mapping[str, object]]:
    """Return the mapping members of a JSON array, or none."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def node_summaries(document: object) -> list[NodeSummary]:
    """Select name, taints, providerID, Ready condition and addresses per node.

    :param document: Decoded oc get nodes -o json output.
    :returns: One summary per node in API order.
    :raises TypeError: The document is not a NodeList.
    """
    summaries: list[NodeSummary] = []
    for node in _items(document):
        spec = _mapping(node.get("spec"))
        status = _mapping(node.get("status"))
        ready = next(
            (
                condition
                for condition in _objects(status.get("conditions"))
                if condition.get("type") == "Ready"
            ),
            None,
        )
        summaries.append(
            {
                "name": _mapping(node.get("metadata")).get("name"),
                "taints": [
                    {
                        "key": taint.get("key"),
                        "value": taint.get("value"),
                        "effect": taint.get("effect"),
                    }
                    for taint in _objects(spec.get("taints"))
                ],
                "providerID": spec.get("providerID"),
                "ready": None
                if ready is None
                else {
                    "status": ready.get("status"),
                    "reason": ready.get("reason"),
                    "message": ready.get("message"),
                    "lastTransitionTime": ready.get("lastTransitionTime"),
                },
                "addresses": [
                    {"type": address.get("type"), "address": address.get("address")}
                    for address in _objects(status.get("addresses"))
                ],
            }
        )
    return summaries


def pod_summaries(document: object) -> list[PodSummary]:
    """Select name, phase, node and total restart count per pod.

    :param document: Decoded oc get pods -o json output.
    :returns: One summary per pod in API order; spec env and volumes are not copied.
    :raises TypeError: The document is not a PodList.
    """
    summaries: list[PodSummary] = []
    for pod in _items(document):
        status = _mapping(pod.get("status"))
        containers = [
            *_objects(status.get("initContainerStatuses")),
            *_objects(status.get("containerStatuses")),
        ]
        restarts = [container.get("restartCount", 0) for container in containers]
        summaries.append(
            {
                "name": _mapping(pod.get("metadata")).get("name"),
                "phase": status.get("phase"),
                "node": _mapping(pod.get("spec")).get("nodeName"),
                "restarts": sum(count for count in restarts if type(count) is int),
            }
        )
    return summaries


def warning_events(document: object) -> list[EventSummary]:
    """Select Warning events with their object, reason, message and timing.

    :param document: Decoded oc get events -o json output.
    :returns: Warning events only, in API order.
    :raises TypeError: The document is not an EventList.
    """
    events: list[EventSummary] = []
    for event in _items(document):
        if event.get("type") != "Warning":
            continue
        involved = _mapping(event.get("involvedObject"))
        events.append(
            {
                "object": {"kind": involved.get("kind"), "name": involved.get("name")},
                "reason": event.get("reason"),
                "message": event.get("message"),
                "count": event.get("count"),
                "firstTimestamp": event.get("firstTimestamp"),
                "lastTimestamp": event.get("lastTimestamp"),
                "eventTime": event.get("eventTime"),
                "component": event.get("reportingComponent")
                or _mapping(event.get("source")).get("component"),
            }
        )
    return events


def bound_tail(text: str, max_bytes: int) -> tuple[str, bool]:
    """Keep the newest UTF-8 bytes of text, the part nearest the failure.

    :param text: Full log text.
    :param max_bytes: Largest encoded size to keep.
    :returns: Retained text and whether anything was cut. A cut inside a
        multibyte character drops that character's remaining bytes.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    return encoded[-max_bytes:].decode("utf-8", errors="ignore"), True


def _step(result: CommandResult) -> StepRecord | None:
    """Return the failed StepRecord for result, or None when oc exited 0.

    :param result: One oc invocation result.
    :returns: Failure record with the bounded stderr tail, or None.
    """
    error = result.stderr[-MAX_ERROR_CHARACTERS:] or None
    if result.failure is not None:
        return StepRecord(StepStatus.FAILED, result.failure, None, error)
    if result.returncode != 0:
        return StepRecord(StepStatus.FAILED, StepFailure.EXIT, result.returncode, error)
    return None


def _read_list(
    read: OcRunner,
    arguments: Sequence[str],
    summarize: Callable[[object], list],
) -> tuple[StepRecord, list | None]:
    """Run one oc get and summarize its List output.

    :param read: Bound oc runner.
    :param arguments: oc get arguments ending in -o json.
    :param summarize: Field selector for the List items.
    :returns: Step record and the summaries, or None when the read failed.
    """
    result = read(arguments)
    failed = _step(result)
    if failed is not None:
        return failed, None
    try:
        return StepRecord(StepStatus.OK), summarize(json.loads(result.stdout))
    except (TypeError, ValueError) as error:
        failed = StepRecord(StepStatus.FAILED, StepFailure.UNREADABLE, None, str(error))
        return failed, None


def _write_private(path: Path, text: str) -> None:
    """Write one owner-only evidence file that did not exist before.

    :param path: New file inside the fresh output directory.
    :param text: Already sanitized content.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(text)


def _retain_log(read: OcRunner, pod: str, output: Path) -> LogRecord:
    """Retain the bounded, sanitized log tail of one cloud-controller pod.

    :param read: Bound oc runner.
    :param pod: Pod name in CLOUD_CONTROLLER_NAMESPACE matching NAME_PATTERN.
    :param output: Fresh output directory.
    :returns: Log record naming the written file, or the failed read.
    """
    result = read(
        (
            "logs",
            "--namespace=" + CLOUD_CONTROLLER_NAMESPACE,
            "pod/" + pod,
            "--all-containers=true",
            "--prefix=true",
            "--tail=" + str(LOG_TAIL_LINES),
        )
    )
    failed = _step(result)
    if failed is not None:
        return LogRecord(pod, failed)
    retained, truncated = bound_tail(sanitize_output(result.stdout, ()), MAX_LOG_BYTES)
    name = pod + LOG_SUFFIX
    _write_private(output / name, retained)
    size = len(retained.encode("utf-8"))
    return LogRecord(pod, StepRecord(StepStatus.OK), name, size, truncated)


def _replace_directory(output: Path) -> None:
    """Remove the previous run's output and create an empty owner-only directory.

    :param output: DIAGNOSTICS_DIRECTORY under the installation directory.
    :raises OSError: output is a symbolic link or cannot be replaced.
    """
    if output.is_symlink():
        raise NotADirectoryError("diagnostics directory is a symbolic link")
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(mode=0o700)


def _gather(read: OcRunner, output: Path) -> tuple[CollectionStatus, tuple[str, ...]]:
    """Run all reads and write the summary and log files.

    Node, pod and event reads run in parallel; log reads for each
    nutanix-cloud-controller-manager pod then run in parallel. A failed read is
    recorded in the summary and does not stop the other reads.

    :param read: Bound oc runner.
    :param output: Fresh output directory.
    :returns: Overall status and the written log file names.
    :raises OSError: A file cannot be written.
    """
    reads: dict[str, tuple[tuple[str, ...], Callable[[object], list]]] = {
        "nodes": (("get", "nodes", "-o", "json"), node_summaries),
    }
    for namespace in DIAGNOSTIC_NAMESPACES:
        reads["pods/" + namespace] = (
            ("get", "pods", "--namespace=" + namespace, "-o", "json"),
            pod_summaries,
        )
        reads["events/" + namespace] = (
            (
                "get",
                "events",
                "--namespace=" + namespace,
                "--field-selector=type=Warning",
                "-o",
                "json",
            ),
            warning_events,
        )
    with ThreadPoolExecutor(max_workers=len(reads)) as pool:
        futures = {
            key: pool.submit(_read_list, read, arguments, summarize)
            for key, (arguments, summarize) in reads.items()
        }
        observed = {key: future.result() for key, future in futures.items()}
    names = [
        pod["name"]
        for pod in observed["pods/" + CLOUD_CONTROLLER_NAMESPACE][1] or []
        if isinstance(pod["name"], str)
        and pod["name"].startswith(CLOUD_CONTROLLER_POD_PREFIX)
        and NAME_PATTERN.fullmatch(pod["name"]) is not None
    ]
    logs: list[LogRecord] = []
    if names:
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            logs = list(pool.map(lambda pod: _retain_log(read, pod, output), names))
    outcomes = [step.status for step, _ in observed.values()] + [
        record.step.status for record in logs
    ]
    if all(outcome == StepStatus.OK for outcome in outcomes):
        status = CollectionStatus.COMPLETE
    elif StepStatus.OK in outcomes:
        status = CollectionStatus.PARTIAL
    else:
        status = CollectionStatus.FAILED
    summary = {
        "schemaVersion": SCHEMA_VERSION,
        "status": status,
        "steps": {key: step.document() for key, (step, _) in observed.items()},
        "nodes": observed["nodes"][1],
        "pods": {
            namespace: observed["pods/" + namespace][1]
            for namespace in DIAGNOSTIC_NAMESPACES
        },
        "warningEvents": {
            namespace: observed["events/" + namespace][1]
            for namespace in DIAGNOSTIC_NAMESPACES
        },
        "cloudControllerLogs": [record.document() for record in logs],
    }
    _write_private(
        output / SUMMARY_NAME,
        json.dumps(sanitize_json(summary, ()), indent=2, sort_keys=True) + "\n",
    )
    return status, tuple(record.file for record in logs if record.file is not None)


def collect(
    installation_dir: Path,
    bind: OcBinder = bind_oc,
    now: Callable[[], datetime] = _utc_now,
) -> CollectionResult:
    """Read cluster state after a failed create into DIAGNOSTICS_DIRECTORY.

    :param installation_dir: Original installer directory holding
        INSTALLER_KUBECONFIG_PATH and RETAINED_OC_PATH.
    :param bind: Runner factory taking (oc path, kubeconfig); see bind_oc.
    :param now: UTC clock for collectedAt.
    :returns: SKIPPED without reads when kubeconfig or oc is absent; UNWRITTEN
        when a file cannot be written; otherwise COMPLETE, PARTIAL or FAILED.
    """
    kubeconfig = installation_dir / INSTALLER_KUBECONFIG_PATH
    oc_path = installation_dir / RETAINED_OC_PATH
    skipped = None
    if not kubeconfig.is_file() or kubeconfig.stat().st_size == 0:
        skipped = SkipReason.NO_KUBECONFIG
    elif not oc_path.is_file() or not os.access(oc_path, os.X_OK):
        skipped = SkipReason.NO_OC
    if skipped is not None:
        return CollectionResult(
            CollectionStatus.SKIPPED, now().isoformat(), skipped=skipped
        )
    try:
        output = installation_dir / DIAGNOSTICS_DIRECTORY
        _replace_directory(output)
        status, logs = _gather(bind(oc_path, kubeconfig), output)
    except OSError as error:
        return CollectionResult(
            CollectionStatus.UNWRITTEN, now().isoformat(), error=type(error).__name__
        )
    return CollectionResult(status, now().isoformat(), summary=SUMMARY_NAME, logs=logs)


def help_document() -> Help:
    """Describe the command line in the shared documentation-contract shape.

    :returns: Machine-readable help.
    """
    return {
        "summary": "bootstrap_diagnostics: read cloud-controller state after a failed create",
        "description": "Called by ocp_nutanix_collect_bootstrap_diagnostics in "
        "openshift_nutanix.sh. Reads nodes, pods and Warning events in "
        + ", ".join(DIAGNOSTIC_NAMESPACES)
        + ", and "
        + CLOUD_CONTROLLER_POD_PREFIX
        + "* logs with the installer kubeconfig. Never reads Secrets or ConfigMaps.",
        "examples": [
            (
                "python3 -m scripts.lib.bootstrap_diagnostics --installation-dir "
                "/workspace/installer-state/clusters/<fqdn>"
            ),
            "python3 -m scripts.lib.bootstrap_diagnostics --help",
        ],
        "options": [
            "--installation-dir PATH: original installer directory with "
            + INSTALLER_KUBECONFIG_PATH
            + " and "
            + RETAINED_OC_PATH,
            "-h, --help: print this JSON",
        ],
        "output_modes": [
            "files: <installation-dir>/"
            + DIAGNOSTICS_DIRECTORY
            + "/"
            + SUMMARY_NAME
            + " and <pod>"
            + LOG_SUFFIX,
            "stdout: JSON {"
            + OBSERVATION_FIELD
            + ": {status, collectedAt, skipped, error, summary, logs}}; exit 0",
            "exit 64: invalid arguments; nothing read, stdout empty",
        ],
        "operations": [],
        "usage": "python3 -m scripts.lib.bootstrap_diagnostics --installation-dir PATH",
    }


class UsageError(ValueError):
    """Invalid command-line arguments."""


class _Parser(argparse.ArgumentParser):
    """Raise UsageError instead of printing argparse diagnostics and exiting 2."""

    def error(self, message: str) -> NoReturn:
        """Reject usage without echoing the rejected values.

        :param message: Native argparse diagnostic; withheld.
        :raises UsageError: Always.
        """
        raise UsageError("invalid arguments")


def main(arguments: Sequence[str] | None = None) -> int:
    """Parse --installation-dir, collect and print the observation record.

    :param arguments: Command-line arguments; sys.argv when None.
    :returns: os.EX_OK after printing a record; os.EX_USAGE for invalid arguments.
    """
    values = list(sys.argv[1:] if arguments is None else arguments)
    if "--help" in values or "-h" in values:
        print(json.dumps(help_document(), indent=2))
        return os.EX_OK
    parser = _Parser(add_help=False)
    parser.add_argument("--installation-dir", type=Path, required=True)
    try:
        parsed = parser.parse_args(values)
    except UsageError as error:
        print(str(error) + "; use --help", file=sys.stderr)
        return os.EX_USAGE
    print(json.dumps(collect(parsed.installation_dir).observation(), sort_keys=True))
    return os.EX_OK


if __name__ == "__main__":
    raise SystemExit(main())
