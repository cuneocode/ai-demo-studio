"""Collect separate live create and read-only repeat evidence for rendered DNS.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import contextlib
import io
import json
import re
import shutil
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Final

from scripts.lib.dns.dns_pipeline import (
    DnsDecision,
    DnsInputField,
    DnsResult,
    PipelineObservationError,
    call_certificate_schedule,
    reconcile_cluster_dns,
    validate_dns_result,
)
from scripts.lib.gitlab_api import GitLabProjectApi, GitLabResponse
from scripts.lib.project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    ci_key,
    project_name,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.smoke_contract import (
    DNS_JOB,
    DNS_PHASES,
    EVIDENCE_SCAN_TIMEOUT,
    DnsPhase,
)
from scripts.lib.smoke.toolbox_smoke import make_smoke_record, write_smoke
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_openshift import _scan, resolve_run_identity

_IDENTITY_FIELDS: Final = (
    "commit",
    "standards_revision",
    "pipeline_id",
    "job",
    "job_id",
    "run_id",
    "runner_digest",
    "candidate_digest",
)
_INPUT_FIELDS: Final = (
    DnsInputField.CLUSTER,
    DnsInputField.DOMAIN,
    DnsInputField.API_VIP,
    DnsInputField.INGRESS_VIP,
    DnsInputField.RESOLVER_ONE,
    DnsInputField.RESOLVER_TWO,
    "DNS_PIPELINE_REF",
)
_OBSERVATION_FIELDS: Final = frozenset(
    (
        "phase",
        "inputs",
        "runner_pod_uid",
        "provider_mutations",
        "read_only",
        "completed",
        "error_type",
        "cleanup",
        "identity",
        "dns",
        "certificate_mutations",
        "job_noop",
    )
)
_DNS_MUTATIONS: Final = "mutations"
_DNS_RESULT_FIELDS: Final = frozenset(field.name for field in fields(DnsResult))
_DNS_FIELDS: Final = _DNS_RESULT_FIELDS | {_DNS_MUTATIONS}
_MUTATION_FIELDS: Final = frozenset(("method", "endpoint", "returned_id"))
_DNS_WRITE: Final = re.compile(r"/(?:graphql|pipeline|jobs/[1-9][0-9]*/play)")
_CERTIFICATE_WRITE: Final = re.compile(
    r"/pipeline_schedules(?:/[1-9][0-9]*(?:/play|/variables(?:/[A-Za-z_][A-Za-z0-9_]*)?)?)?"
)
_WRITE_METHODS: Final = frozenset(("POST", "PUT", "PATCH", "DELETE"))
_CLEANUP_FIELDS: Final = frozenset(
    ("trace_closed", "temporary_resources", "remaining_resources")
)
_PHASE_FAILURES: Final = (OSError, RuntimeError, ValueError, TypeError, KeyError)
_TRACE_FILE: Final = "trace.txt"


def _mutation_journal(
    document: object, endpoint_pattern: re.Pattern[str]
) -> list[Mapping[str, object]]:
    """Validate sanitized writes belonging to one existing provider operation.

    :param document: Decoded operation journal.
    :param endpoint_pattern: Native paths owned by the selected operation.
    :returns: Validated journal entries in execution order.
    :raises ValueError: A write identity or operation ownership is invalid.
    :raises TypeError: The journal is not an array.
    """
    if not isinstance(document, list):
        raise TypeError("DNS phase mutation journal must be an array")
    entries: list[Mapping[str, object]] = []
    for entry in document:
        if (
            not isinstance(entry, Mapping)
            or set(entry) - _MUTATION_FIELDS
            or not {"method", "endpoint"}.issubset(entry)
            or entry.get("method") not in _WRITE_METHODS
            or not isinstance(entry.get("endpoint"), str)
            or endpoint_pattern.fullmatch(entry["endpoint"]) is None
        ):
            raise ValueError("DNS phase mutation operation differs")
        returned_id = entry.get("returned_id")
        if returned_id is not None and (
            type(returned_id) is not int or returned_id <= 0
        ):
            raise ValueError("DNS phase mutation identifier is invalid")
        entries.append(entry)
    return entries


def validate_dns_phase_observations(
    document: object, smoke: Mapping[str, object], phase: DnsPhase
) -> None:
    """Bind complete DNS branch evidence to its exact native phase envelope.

    The supporting read_only flag describes DNS scope; job_noop accounts for
    independently selected certificate writes as well.

    :param document: Decoded supporting observation artifact.
    :param smoke: Validated envelope or its resolved eight identity fields.
    :param phase: Registered phase and artifact paths.
    :raises ValueError: Identity, DNS proof, journals or cleanup are invalid.
    :raises TypeError: The DNS observer rejects a malformed result.
    """
    if phase not in DNS_PHASES or smoke.get("job") != DNS_JOB:
        raise ValueError("DNS phase native job or artifact paths differ")
    if (
        not isinstance(document, Mapping)
        or set(document) != _OBSERVATION_FIELDS
        or document.get("phase") != phase.name
        or smoke.get("run_id") != str(smoke.get("job_id")) + "-" + phase.name
        or document.get("identity")
        != {field: smoke.get(field) for field in _IDENTITY_FIELDS}
        or not isinstance(document.get("runner_pod_uid"), str)
        or not document["runner_pod_uid"]
    ):
        raise ValueError("DNS phase supporting identity differs")
    if (
        document.get("completed") is not True
        or document.get("error_type") is not None
        or document.get("read_only") is not (phase.name == DnsDecision.NOOP)
    ):
        raise ValueError("DNS phase did not complete its required execution mode")
    inputs = document.get("inputs")
    dns = document.get("dns")
    if (
        not isinstance(inputs, Mapping)
        or set(inputs) != set(_INPUT_FIELDS)
        or not isinstance(dns, Mapping)
        or set(dns) != _DNS_FIELDS
    ):
        raise ValueError("DNS phase inputs or result fields differ")
    result = validate_dns_result(
        {key: value for key, value in dns.items() if key in _DNS_RESULT_FIELDS},
        inputs,
    )
    dns_mutations = _mutation_journal(dns.get(_DNS_MUTATIONS), _DNS_WRITE)
    certificate_mutations = _mutation_journal(
        document.get("certificate_mutations"), _CERTIFICATE_WRITE
    )
    if document.get("provider_mutations") != dns_mutations + certificate_mutations:
        raise ValueError("DNS phase provider mutation journal differs")
    dns_noop = result.decision is DnsDecision.NOOP
    if dns_noop and dns_mutations:
        raise ValueError("DNS no-op performed a provider write")
    if phase.name == DnsDecision.NOOP and not dns_noop:
        raise ValueError("DNS repeat did not prove no-op")
    if document.get("job_noop") is not (dns_noop and not certificate_mutations):
        raise ValueError("DNS phase job-wide no-op claim differs")
    cleanup = document.get("cleanup")
    if (
        not isinstance(cleanup, Mapping)
        or set(cleanup) != _CLEANUP_FIELDS
        or cleanup.get("trace_closed") is not True
        or cleanup.get("temporary_resources") != []
        or cleanup.get("remaining_resources") != []
    ):
        raise ValueError("DNS phase cleanup is incomplete")


class ReadOnlyRepeatError(PipelineObservationError):
    """Reject a repeat that would mutate the provider before sending its request."""


class ObservedGitLabApi(GitLabProjectApi):
    """Retain nonsecret mutation identities and prohibit writes during the repeat."""

    read_only = False

    def __init__(self, origin: str, project_id: int, token: str) -> None:
        """Bind the existing transport and an initially empty write journal.

        :param origin: Existing GitLab API origin.
        :param project_id: Selected provider project identifier.
        :param token: Existing credential contents; never persisted in evidence.
        """
        super().__init__(origin, project_id, token)
        self.mutations: list[dict[str, object]] = []

    def request(
        self,
        method: str,
        endpoint: str,
        payload: Mapping[str, object] | None = None,
    ) -> GitLabResponse:
        """Journal an allowed request before sending it through shared transport.

        :param method: Existing HTTP operation.
        :param endpoint: Project-relative API path.
        :param payload: Existing request body, excluded from the journal.
        :returns: Shared transport response.
        :raises ReadOnlyRepeatError: The DNS repeat attempts a write.
        """
        if method != "GET":
            self._record_write(method, endpoint)
        result = super().request(method, endpoint, payload)
        if method != "GET" and isinstance(result.data, Mapping):
            self.mutations[-1]["returned_id"] = result.data.get("id")
        return result

    def graphql(self, payload: Mapping[str, object]) -> GitLabResponse:
        """Journal the existing DNS pipeline dispatch without retaining its body.

        :param payload: Existing native GraphQL operation.
        :returns: Shared transport response.
        :raises ReadOnlyRepeatError: The DNS repeat attempts dispatch.
        """
        self._record_write("POST", "/graphql")
        return super().graphql(payload)

    def _record_write(self, method: str, endpoint: str) -> None:
        """Refuse prohibited writes before transport or retain their safe identity.

        :param method: HTTP write method.
        :param endpoint: Native path without request values.
        :raises ReadOnlyRepeatError: The selected DNS scope prohibits writes.
        """
        if self.read_only:
            raise ReadOnlyRepeatError("no-op repeat requested a provider write")
        self.mutations.append({"method": method, "endpoint": endpoint})


class _Trace(io.TextIOBase):
    """Keep the existing live console output and its exact nonsecret evidence."""

    def __init__(self, file: io.TextIOBase) -> None:
        """Bind the context-managed artifact and existing console.

        :param file: Open trace artifact owned by the surrounding context.
        """
        self.file = file
        self.console = sys.stdout

    def write(self, text: str) -> int:
        """Copy nonsecret diagnostics to the console and retained trace.

        :param text: Existing sanitized diagnostic text.
        :returns: Number of characters written to the artifact.
        """
        self.console.write(text)
        return self.file.write(text)

    def flush(self) -> None:
        """Flush both diagnostic destinations while their owner holds them open."""
        self.console.flush()
        self.file.flush()


@dataclass(frozen=True, slots=True)
class _PhaseExecution:
    """Retain one DNS attempt, independent certificate writes and file closure."""

    result: DnsResult | None
    dns_mutations: tuple[Mapping[str, object], ...]
    certificate_mutations: tuple[Mapping[str, object], ...]
    error: OSError | RuntimeError | ValueError | TypeError | KeyError | None
    trace_closed: bool


def _execute_phase(
    resolved: Mapping[str, object],
    schema: Mapping[str, object],
    api: ObservedGitLabApi,
    provider_project: str,
    phase: DnsPhase,
    *,
    ttl: int,
    cadence: tuple[str, str] | None,
    output: Path,
    ready: bool,
) -> _PhaseExecution:
    """Run scoped DNS and certificate actions, retaining failures for evidence.

    :param resolved: Validated deployment inputs.
    :param schema: Existing deployment schema.
    :param api: Journaled existing provider transport.
    :param provider_project: Expected provider path.
    :param phase: Registered create or repeat phase.
    :param ttl: Existing requested DNS TTL.
    :param cadence: Independently selected certificate cadence, if any.
    :param output: Retained phase artifact directory.
    :param ready: Observed required tools and prohibited-write guard result.
    :returns: DNS result, scoped journals, failure and actual trace closure.
    """
    api.read_only = phase.name == DnsDecision.NOOP
    api.mutations.clear()
    result = None
    error = None
    dns_mutations: tuple[Mapping[str, object], ...] = ()
    certificate_started = False
    with (
        (output / _TRACE_FILE).open("w", encoding="utf-8") as trace,
        contextlib.redirect_stdout(_Trace(trace)),
    ):
        print(
            f"DNS smoke started: phase={phase.name} read_only={api.read_only}",
            flush=True,
        )
        try:
            if not ready:
                raise PipelineObservationError("DNS smoke prerequisites failed")
            result = reconcile_cluster_dns(
                resolved, schema, api, provider_project, ttl=ttl
            )
            dns_mutations = tuple(dict(entry) for entry in api.mutations)
            if result.decision is DnsDecision.NOOP and dns_mutations:
                raise PipelineObservationError("DNS no-op requested a provider write")
            if (
                phase.name == DnsDecision.NOOP
                and result.decision is not DnsDecision.NOOP
            ):
                raise PipelineObservationError("DNS repeat did not remain no-op")
            api.read_only = False
            certificate_started = True
            if cadence is not None:
                call_certificate_schedule(
                    resolved, schema, api, provider_project, cadence
                )
        except _PHASE_FAILURES as failure:
            error = failure
        finally:
            if not certificate_started:
                dns_mutations = tuple(dict(entry) for entry in api.mutations)
            api.read_only = False
        print(
            f"DNS smoke observed: phase={phase.name} completed={error is None} "
            f"provider_writes={len(api.mutations)}",
            flush=True,
        )
    return _PhaseExecution(
        result,
        dns_mutations,
        tuple(dict(entry) for entry in api.mutations[len(dns_mutations) :]),
        error,
        trace.closed,
    )


def _phase_identity(
    identity: RunIdentity, job: str, job_id: str, phase: DnsPhase
) -> dict[str, str]:
    """Bind supporting observations to the same existing smoke identity.

    :param identity: Observed source, Standards, pipeline and runner identity.
    :param job: Current native job name.
    :param job_id: Current native job identifier.
    :param phase: Registered DNS phase.
    :returns: The eight identity fields shared with the smoke envelope.
    """
    return {
        "commit": identity.commit,
        "standards_revision": identity.standards_revision,
        "pipeline_id": identity.pipeline_id,
        "job": job,
        "job_id": job_id,
        "run_id": job_id + "-" + phase.name,
        "runner_digest": identity.runner_digest,
        "candidate_digest": identity.runner_digest,
    }


def run_dns_smokes(
    root: Path,
    resolved: Mapping[str, object],
    schema: Mapping[str, object],
    api: ObservedGitLabApi,
    provider_project: str,
    *,
    ttl: int,
    cadence: tuple[str, str] | None,
    output: Path,
    environment: Mapping[str, str],
) -> None:
    """Collect fresh DNS branch proof and independently selected certificate work.

    :param root: Exact candidate checkout.
    :param resolved: Validated deployment inputs.
    :param schema: Existing deployment schema.
    :param api: Existing provider transport with scoped mutation observation.
    :param provider_project: Expected provider project path.
    :param ttl: Existing DNS TTL input.
    :param cadence: Optional independently selected certificate cadence.
    :param output: Retained DNS evidence directory.
    :param environment: Existing CI identity and runtime inputs.
    :raises PipelineObservationError: DNS, identity or evidence does not pass.
    :raises OSError: A retained artifact cannot be written.
    :raises RuntimeError: The existing provider operation fails.
    :raises ValueError: Runtime inputs or result fields are invalid.
    :raises TypeError: Runtime inputs or result fields have the wrong shape.
    :raises KeyError: A required resolved input is absent.
    """
    project = project_name(root)
    scan_timeout = required_positive_integer(
        environment, ci_key(project, EVIDENCE_SCAN_TIMEOUT)
    )
    identity, pod_uid = resolve_run_identity(
        root,
        environment,
        project,
        Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG))),
        required_env(environment, ci_key(project, CI_NAMESPACE)),
        required_env(environment, "TOOLBOX_CANDIDATE_IMAGE"),
    )
    job_id = required_env(environment, "CI_JOB_ID")
    job_name = required_env(environment, "CI_JOB_NAME")
    tools = all(shutil.which(name) for name in ("python3", "dig", "oc", "gitleaks"))
    api.read_only = True
    negative_path = False
    try:
        api.request("POST", "/pipeline", {})
    except ReadOnlyRepeatError:
        negative_path = True
    finally:
        api.read_only = False
    selected = {key: resolved[key] for key in _INPUT_FIELDS}
    for phase in DNS_PHASES:
        observation_path = Path(phase.observations)
        evidence_path = Path(phase.evidence)
        phase_output = output / observation_path.parent.name
        phase_output.mkdir(parents=True, exist_ok=True)
        execution = _execute_phase(
            resolved,
            schema,
            api,
            provider_project,
            phase,
            ttl=ttl,
            cadence=cadence,
            output=phase_output,
            ready=tools and negative_path,
        )
        completed = execution.error is None and execution.result is not None
        phase_error = execution.error
        dns_noop = (
            execution.result is not None
            and execution.result.decision is DnsDecision.NOOP
            and not execution.dns_mutations
        )
        dns = (
            asdict(execution.result)
            if execution.result is not None
            else dict.fromkeys(_DNS_RESULT_FIELDS)
        )
        dns[_DNS_MUTATIONS] = list(execution.dns_mutations)
        cleanup = {
            "trace_closed": execution.trace_closed,
            "temporary_resources": [],
            "remaining_resources": [],
        }
        phase_identity = _phase_identity(identity, job_name, job_id, phase)
        details = {
            "phase": phase.name,
            "inputs": selected,
            "identity": phase_identity,
            "dns": dns,
            "runner_pod_uid": pod_uid,
            "provider_mutations": list(execution.dns_mutations)
            + list(execution.certificate_mutations),
            "certificate_mutations": list(execution.certificate_mutations),
            "job_noop": completed and dns_noop and not execution.certificate_mutations,
            "read_only": phase.name == DnsDecision.NOOP,
            "completed": completed,
            "error_type": type(execution.error).__name__ if execution.error else None,
            "cleanup": cleanup,
        }
        if completed:
            try:
                validate_dns_phase_observations(details, phase_identity, phase)
            except _PHASE_FAILURES as failure:
                phase_error = failure
                completed = False
                details["completed"] = completed
                details["error_type"] = type(failure).__name__
                details["job_noop"] = False
        (phase_output / observation_path.name).write_text(
            json.dumps(details, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        sanitized, warnings = _scan(phase_output, timeout=scan_timeout)
        record = make_smoke_record(
            job=job_name,
            smoke_class="protected-live",
            identity=identity,
            job_id=job_id,
            run_id=job_id + "-" + phase.name,
            candidate_digest=identity.runner_digest,
            checks={
                "startup": bool(pod_uid),
                "tools": tools,
                "entrypoint": completed,
                "negative_path": negative_path,
                "readback": completed and (phase.name != DnsDecision.NOOP or dns_noop),
                "cleanup": execution.trace_closed
                and not cleanup["temporary_resources"]
                and not cleanup["remaining_resources"],
            },
            warnings=warnings,
            skipped_required_tests=0,
            remaining_resources=[],
            evidence_sanitized=sanitized,
        )
        destination = output.parent / evidence_path.parent.name / evidence_path.name
        write_smoke(destination, record)
        print(
            f"DNS smoke evidence: phase={phase.name} status={record['status']} "
            f"path={destination}",
            flush=True,
        )
        if phase_error is not None:
            raise phase_error
        if record["status"] != "passed":
            raise PipelineObservationError("DNS smoke evidence did not pass")
