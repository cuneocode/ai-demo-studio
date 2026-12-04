"""Observe DNS pipeline requests through their authoritative GitLab API.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import json
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from enum import StrEnum
from ipaddress import IPv4Address, IPv4Network
from typing import Final, Protocol, TypeVar, cast
from urllib.parse import quote, urlencode

from scripts.lib.deployment_spec import InputMode, validate_input
from scripts.lib.gitlab_api import GitLabApiError, GitLabProjectApi, decode_json
from scripts.lib.smoke.smoke_contract import PipelineSource
from scripts.lib.toolbox.toolbox_gates import SHA256

DNS_RECORD_TYPE: Final = "A"
DNS_RECORD_CLASS: Final = "IN"
DNS_ANSWER_FIELD_COUNT: Final = 5
DNS_TOOL: Final = "dig"
DNS_QUERY_OPTIONS: Final = ("+time=3", "+tries=1", "+noall", "+comments", "+answer")
DNS_QUERY_TIMEOUT_SECONDS: Final = 10
DNS_POLL_SECONDS: Final = 5
DNS_DEFAULT_TIMEOUT_SECONDS: Final = 300
DNS_PROVIDER_JOB: Final = "dns-upsert"
# DNS_ACTION values of the native DNS receiver; native_request_variables
# selects each action's inputs.
DNS_PRODUCER_SHA: Final = "PRODUCER_SHA"
DNS_UPSERT_ACTION: Final = "upsert-a"
DNS_DELETE_ACTION: Final = "delete-a"
_RFC1918_NETWORKS: Final = (
    IPv4Network("10.0.0.0/8"),
    IPv4Network("172.16.0.0/12"),
    IPv4Network("192.168.0.0/16"),
)
# GitLab variable_type of a plain environment variable (not a file variable).
GITLAB_ENV_VARIABLE: Final = "env_var"
# Job-list suffix after /pipelines/<id> that returns only the latest attempt of
# each job.
NON_RETRIED_JOBS_QUERY: Final = "/jobs?include_retried=false"
# Field of a GitLab job record that holds its start time; null until a runner
# starts the job.
JOB_STARTED_AT_FIELD: Final = "started_at"
DNS_PROBE_PREFIX: Final = "smoke-"
DNS_API_PREFIX: Final = "api."
DNS_APPS_PREFIX: Final = "apps."
DNS_WILDCARD_PREFIX: Final = "*."
DNS_PROBE_NAME: Final = re.compile(r"smoke-[0-9a-f]{32}")
DNS_RESPONSE_STATUS: Final = re.compile(
    r"^;; ->>HEADER<<- .*status: ([A-Z]+),", re.MULTILINE
)
# Job-log line for one DNS read-back observation, printed when read-back fails.
DNS_READBACK_LINE: Final = (
    "DNS-READBACK resolver={resolver} record={record} lookup={lookup} "
    "query={query} status={status} observed={observed} expected={expected} "
    "match={match}"
)
# Value printed for an empty observed or expected address list.
DNS_READBACK_NONE: Final = "-"
# Message of DnsReadBackMismatchError.
DNS_READBACK_MISMATCH: Final = "DNS read-back did not match the rendered spec"
# Message of DnsReadBackMismatchError when every read round failed.
DNS_READBACK_UNREAD: Final = "DNS read-back never completed a read before the deadline"
# Job-log line for transient read failures (DnsReadTransientError) that
# read-back retried before its deadline; last is the final failure message.
DNS_READBACK_FAILURES_LINE: Final = "DNS-READBACK-FAILURES count={count} last={last}"
# Job-log line printed for each read round that _verify_queries retries.
DNS_READBACK_RETRY_LINE: Final = (
    "DNS-READBACK-RETRY round={round} seconds={seconds} cause={cause}"
)
# Record type read from the provider zone (DnsInputField.DOMAIN) to find its
# authoritative name servers (PH-001 plan: "dig NS", then query every server).
DNS_NS_RECORD_TYPE: Final = "NS"
# Job-log line for each step of the authoritative read in verify_bootstrap_dns
# and authoritative_name_servers; servers lists each name server as host/address.
DNS_AUTHORITATIVE_LINE: Final = (
    "DNS-AUTHORITATIVE zone={zone} servers={servers} step={step} seconds={seconds}"
)
# Job-log line for one failed NS or name server address lookup through one
# configured resolver.
DNS_AUTHORITATIVE_LOOKUP_LINE: Final = (
    "DNS-AUTHORITATIVE-LOOKUP name={name} type={record_type} resolver={resolver} "
    "cause={cause}"
)


class DnsDecision(StrEnum):
    """Distinguish initially satisfied DNS from an authorized reconciliation."""

    NOOP = "noop"
    RECONCILE = "reconcile"


class DnsLookup(StrEnum):
    """Identify a configured owner lookup or its independent wildcard probe."""

    RECORD = "record"
    WILDCARD_PROBE = "wildcard-probe"


class DnsAuthoritativeStep(StrEnum):
    """Name the steps printed in DNS_AUTHORITATIVE_LINE."""

    POLLING = "polling"
    MATCHED = "matched"
    # The NS answer for the zone held no server; only the configured resolvers
    # are read.
    SKIPPED = "skipped"
    # No configured resolver answered the NS or name server address lookup;
    # each attempt is printed as DNS_AUTHORITATIVE_LOOKUP_LINE and only the
    # configured resolvers are read.
    LOOKUP_FAILED = "lookup-failed"


class DnsStatus(StrEnum):
    """Represent successful DNS answers and explicit authoritative absence."""

    NOERROR = "NOERROR"
    NXDOMAIN = "NXDOMAIN"


class DnsInputField(StrEnum):
    """Name the existing resolved input fields needed for DNS observation."""

    CLUSTER = "cluster"
    NAME = "name"
    BASE_DOMAIN = "baseDomain"
    DOMAIN = "DOMAIN"
    API_VIP = "API_VIP"
    INGRESS_VIP = "INGRESS_VIP"
    RESOLVER_ONE = "DNS_RESOLVER_1"
    RESOLVER_TWO = "DNS_RESOLVER_2"


class DnsEvidenceField(StrEnum):
    """Name fields at the DNS observation JSON boundary."""

    DECISION = "decision"
    BEFORE = "before"
    AFTER = "after"
    BEFORE_AT = "before_at"
    AFTER_AT = "after_at"
    RESOLVER = "resolver"
    RECORD = "record"
    LOOKUP = "lookup"
    QUERY = "query"
    TYPE = "type"
    STATUS = "status"
    EXPECTED = "expected"
    OBSERVED = "observed"


@dataclass(frozen=True, slots=True)
class DnsRequest:
    """Describe one record operation derived from the resolved deployment input."""

    domain: str
    host: str
    target_ip: str
    ttl: int


@dataclass(frozen=True, slots=True)
class _DnsTarget:
    """Keep desired record values independent of TTL and provider execution."""

    domain: str
    host: str
    target_ip: str


@dataclass(frozen=True, slots=True)
class _DnsTargets:
    """Preserve the declared record set and the existing production selection."""

    api: _DnsTarget
    cluster: _DnsTarget
    apps: _DnsTarget
    cluster_wildcard: _DnsTarget
    apps_wildcard: _DnsTarget

    @property
    def declared(self) -> tuple[_DnsTarget, ...]:
        """Preserve the original declaration interface.

        :returns: All five original records in their established order.
        """
        return (
            self.api,
            self.cluster,
            self.apps,
            self.cluster_wildcard,
            self.apps_wildcard,
        )

    @property
    def selected(self) -> tuple[_DnsTarget, ...]:
        """Preserve the existing production selection.

        :returns: Cluster, API, apps and apps-wildcard desired records.
        """
        return (self.cluster, self.api, self.apps, self.apps_wildcard)

    def require_rfc1918_publication(self) -> None:
        """Validate every selected target before authorizing any DNS write."""
        _require_rfc1918_publication(*(record.target_ip for record in self.selected))


@dataclass(frozen=True, slots=True)
class DnsObservation:
    """Retain one fresh lookup with normalized desired and observed A values."""

    resolver: str
    record: str
    lookup: DnsLookup
    query: str
    type: str
    status: DnsStatus
    expected: tuple[str, ...]
    observed: tuple[str, ...]

    @property
    def matches(self) -> bool:
        """Compare a successful answer with its desired values.

        :returns: Whether precisely the desired A values were observed.
        """
        return self.status == DnsStatus.NOERROR and self.observed == self.expected

    @property
    def stable(self) -> tuple[object, ...]:
        """Normalize record comparison independently of cache and probe metadata.

        :returns: Stable resolver, record, lookup kind, type, status and A values.
        """
        return (
            self.resolver,
            self.record,
            self.lookup,
            self.type,
            self.status,
            self.expected,
            self.observed,
        )


@dataclass(frozen=True, slots=True)
class DnsResult:
    """Return the current DNS decision and two independently collected snapshots."""

    decision: DnsDecision
    before: tuple[DnsObservation, ...]
    after: tuple[DnsObservation, ...]
    before_at: str
    after_at: str


@dataclass(frozen=True, slots=True)
class _DnsQuery:
    """Bind an explicit resolver lookup to the configured desired record."""

    resolver: str
    record: str
    lookup: DnsLookup
    query: str
    expected: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PipelineTarget:
    """Identify the provider project and selected immutable source revision."""

    project_id: int
    ref: str
    sha: str
    source: PipelineSource = PipelineSource.API


class PipelineAction(StrEnum):
    """Distinguish waiting from inspection of an observed terminal result."""

    WAIT = "wait"
    READ_RESULT = "read_result"


class PipelineStatus(StrEnum):
    """Use the native status vocabulary of GitLab's pipelines API."""

    CREATED = "created"
    WAITING_FOR_RESOURCE = "waiting_for_resource"
    PREPARING = "preparing"
    WAITING_FOR_CALLBACK = "waiting_for_callback"
    PENDING = "pending"
    RUNNING = "running"
    MANUAL = "manual"
    SCHEDULED = "scheduled"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELING = "canceling"
    CANCELED = "canceled"
    SKIPPED = "skipped"

    @property
    def terminal(self) -> bool:
        """Distinguish completed execution from a pending dependency."""
        return self in (
            self.SUCCESS,
            self.FAILED,
            self.CANCELED,
            self.SKIPPED,
        )


@dataclass(frozen=True, slots=True)
class PipelineObservation:
    """Retain the identity and current status returned by GitLab."""

    pipeline_id: int
    status: PipelineStatus


@dataclass(frozen=True, slots=True)
class PipelineProgress:
    """Return the next action without claiming DNS acceptance or persisting state."""

    action: PipelineAction
    pipelines: tuple[PipelineObservation, ...]


class PipelineObservationError(RuntimeError):
    """Report an incomplete or inconsistent provider observation."""


class DnsReadTransientError(PipelineObservationError):
    """Report a DNS read a later read can succeed: a dig timeout or non-zero
    exit, an incomplete response, or a status other than NOERROR or NXDOMAIN.

    _verify_queries retries only this class; every other read failure (dig
    missing, an ambiguous or invalid answer) stops read-back at once.
    """


class DnsReadBackMismatchError(PipelineObservationError):
    """Report that DNS read-back still differed from the spec at the deadline."""

    def __init__(
        self,
        observations: tuple[DnsObservation, ...],
        *,
        read_failures: int = 0,
        last_failure: str = "",
    ) -> None:
        """Keep the last fresh read set and the retried read failures.

        :param observations: Last complete read set; empty when the deadline
            passed before the first complete read.
        :param read_failures: Number of read rounds that failed and were retried.
        :param last_failure: Message of the last failed read round.
        """
        super().__init__(
            DNS_READBACK_UNREAD
            if read_failures and not observations
            else DNS_READBACK_MISMATCH
        )
        self.observations = observations
        self.read_failures = read_failures
        self.last_failure = last_failure


def dns_failure_lines(error: PipelineObservationError) -> tuple[str, ...]:
    """Render a DNS observation failure as job-log lines.

    :param error: Failure raised by DNS read-back or provider observation.
    :returns: The error message, then for a read-back mismatch one
        DNS_READBACK_FAILURES_LINE when reads were retried and one
        DNS_READBACK_LINE per observation.
    """
    mismatch = error if isinstance(error, DnsReadBackMismatchError) else None
    observations = mismatch.observations if mismatch is not None else ()
    failures = (
        (
            DNS_READBACK_FAILURES_LINE.format(
                count=mismatch.read_failures, last=mismatch.last_failure
            ),
        )
        if mismatch is not None and mismatch.read_failures
        else ()
    )
    return (
        str(error),
        *failures,
        *(
            DNS_READBACK_LINE.format(
                resolver=observation.resolver,
                record=observation.record,
                lookup=str(observation.lookup),
                query=observation.query,
                status=str(observation.status),
                observed=",".join(observation.observed) or DNS_READBACK_NONE,
                expected=",".join(observation.expected) or DNS_READBACK_NONE,
                match=str(observation.matches).lower(),
            )
            for observation in observations
        ),
    )


class PipelineClient(Protocol):
    """Inject existing transport; discovery returns every page or raises."""

    def list_pipelines(self, target: PipelineTarget) -> Sequence[Mapping[str, object]]:
        """Read the complete provider candidate set for the selected target."""
        ...

    def get_pipeline(
        self, target: PipelineTarget, pipeline_id: int
    ) -> Mapping[str, object]:
        """Read the current identity and status of one provider pipeline."""
        ...

    def get_variables(
        self, target: PipelineTarget, pipeline_id: int
    ) -> Sequence[Mapping[str, object]]:
        """Read all submitted variables for the selected pipeline."""
        ...

    def create_pipeline(
        self, target: PipelineTarget, request: DnsRequest
    ) -> Mapping[str, object]:
        """Submit one request; an uncertain outcome raises without retrying."""
        ...


@dataclass(frozen=True, slots=True)
class GitLabPipelineClient:
    """Adapt the shared project transport to the four DNS pipeline operations."""

    api: GitLabProjectApi
    project_path: str = ""

    def _send(
        self,
        target: PipelineTarget,
        endpoint: str,
        *,
        method: str = "GET",
        payload: Mapping[str, object] | None = None,
        collection: bool = False,
    ) -> object:
        """Check project ownership and translate shared failures without retrying."""
        if _identifier(target.project_id) != self.api.project_id:
            raise PipelineObservationError("pipeline transport project differs")
        try:
            if collection:
                return self.api.collection(endpoint)
            return self.api.request(method, endpoint, payload).data
        except GitLabApiError:
            raise PipelineObservationError("pipeline API request failed") from None

    def list_pipelines(self, target: PipelineTarget) -> Sequence[Mapping[str, object]]:
        """Discover every pipeline page for the selected source, ref and revision."""
        query = urlencode(
            {"ref": target.ref, "sha": target.sha, "source": target.source}
        )
        return _objects(self._send(target, "/pipelines?" + query, collection=True))

    def get_pipeline(
        self, target: PipelineTarget, pipeline_id: int
    ) -> Mapping[str, object]:
        """Read current pipeline details independently of discovery or creation."""
        endpoint = f"/pipelines/{_identifier(pipeline_id)}"
        return _object(self._send(target, endpoint))

    def get_variables(
        self, target: PipelineTarget, pipeline_id: int
    ) -> Sequence[Mapping[str, object]]:
        """Read the complete submitted-variable collection for one pipeline."""
        endpoint = f"/pipelines/{_identifier(pipeline_id)}/variables"
        return _objects(self._send(target, endpoint, collection=True))

    def create_pipeline(
        self, target: PipelineTarget, request: DnsRequest
    ) -> Mapping[str, object]:
        """Submit exactly one request; uncertain outcomes require rediscovery."""
        if target.source == PipelineSource.WEB:
            return self._create_web_pipeline(target, request)
        variables = [
            {"key": key, "value": value, "variable_type": GITLAB_ENV_VARIABLE}
            for key, value in _request_variables(request).items()
        ]
        payload: Mapping[str, object] = {"ref": target.ref, "variables": variables}
        return _object(self._send(target, "/pipeline", method="POST", payload=payload))

    def _create_web_pipeline(
        self, target: PipelineTarget, request: DnsRequest
    ) -> Mapping[str, object]:
        """Use GitLab's native web operation so existing manual jobs are included."""
        if (
            _identifier(target.project_id) != self.api.project_id
            or not self.project_path
        ):
            raise PipelineObservationError("web pipeline project binding differs")
        payload = {
            "operationName": "internalPipelineCreate",
            "query": (
                "mutation internalPipelineCreate($input: PipelineCreateInput!) { "
                "pipelineCreate(input: $input) { pipeline { id path } errors } }"
            ),
            "variables": {
                "input": {
                    "projectPath": self.project_path,
                    "ref": target.ref,
                    "variables": [
                        {"key": key, "value": value}
                        for key, value in _request_variables(request).items()
                    ],
                }
            },
        }
        try:
            response = _object(self.api.graphql(payload).data)
        except GitLabApiError:
            raise PipelineObservationError("web pipeline request failed") from None
        if response.get("errors"):
            raise PipelineObservationError("web pipeline creation was rejected")
        created = _object(_object(response.get("data")).get("pipelineCreate"))
        if created.get("errors") != []:
            raise PipelineObservationError("web pipeline creation was rejected")
        identifier = _object(created.get("pipeline")).get("id")
        match = re.fullmatch(
            r"gid://gitlab/Ci::Pipeline/([1-9][0-9]*)", str(identifier)
        )
        if match is None:
            raise PipelineObservationError("web pipeline identifier is invalid")
        return self.get_pipeline(target, int(match[1]))


def dns_requests(
    resolved_spec: Mapping[str, object], schema: Mapping[str, object], *, ttl: int
) -> tuple[DnsRequest, ...]:
    """Derive the original ordered declarations from the final deployment input.

    :param resolved_spec: Final deployment values; the input is never modified.
    :param schema: Existing deployment schema used for input validation.
    :param ttl: Requested TTL retained in each existing request.
    :returns: The same five record declarations in their established order.
    :raises InputValidationError: Deployment input does not satisfy its schema.
    :raises PipelineObservationError: A required DNS input is malformed.
    :raises ValueError: A supplied address is not IPv4.
    """
    validate_input(
        resolved_spec, schema, mode=InputMode.RESOLVED, expected_action="create"
    )
    return tuple(
        DnsRequest(record.domain, record.host, record.target_ip, ttl)
        for record in _dns_targets(resolved_spec).declared
    )


def _dns_text(document: Mapping[str, object], key: str) -> str:
    """Read one required nonempty text field without coercing malformed input.

    :param document: Input or observation object at the ingestion boundary.
    :param key: Existing field name required by this DNS operation.
    :returns: The supplied nonempty text value.
    :raises PipelineObservationError: The field is absent or is not text.
    """
    value = document.get(key)
    if not isinstance(value, str) or not value:
        raise PipelineObservationError("DNS field is missing or invalid: " + key)
    return value


def _dns_targets(resolved: Mapping[str, object]) -> _DnsTargets:
    """Derive DNS owners once for production requests and evidence verification.

    :param resolved: Resolved deployment values or the DNS evidence input subset.
    :returns: The original declarations and established four-record selection.
    :raises PipelineObservationError: A required input field is malformed.
    :raises ValueError: A desired address is not IPv4.
    """
    cluster = _object(resolved.get(DnsInputField.CLUSTER))
    fqdn = (
        _dns_text(cluster, DnsInputField.NAME)
        + "."
        + _dns_text(cluster, DnsInputField.BASE_DOMAIN)
    )
    apps = DNS_APPS_PREFIX + fqdn
    api_ip = str(IPv4Address(_dns_text(resolved, DnsInputField.API_VIP)))
    ingress_ip = str(IPv4Address(_dns_text(resolved, DnsInputField.INGRESS_VIP)))
    return _DnsTargets(
        _DnsTarget(fqdn, DNS_API_PREFIX + fqdn, api_ip),
        _DnsTarget(fqdn, fqdn, ingress_ip),
        _DnsTarget(apps, apps, ingress_ip),
        _DnsTarget(fqdn, DNS_WILDCARD_PREFIX + fqdn, ingress_ip),
        _DnsTarget(apps, DNS_WILDCARD_PREFIX + apps, ingress_ip),
    )


def _require_rfc1918_publication(*addresses: str) -> None:
    """Enforce the Phase 1 address ranges at DNS publication boundaries."""
    for address in addresses:
        try:
            ip = IPv4Address(address)
        except ValueError:
            raise PipelineObservationError(
                "DNS publication requires a valid IPv4 target"
            ) from None
        if not any(ip in network for network in _RFC1918_NETWORKS):
            raise PipelineObservationError(
                "DNS publication requires RFC1918 target addresses"
            )


def _object(value: object) -> Mapping[str, object]:
    """Reject API error payloads instead of treating them as absent objects."""
    if not isinstance(value, Mapping):
        raise PipelineObservationError("pipeline API response must contain objects")
    return value


def _objects(value: object) -> tuple[Mapping[str, object], ...]:
    """Validate the complete response before making an invocation decision."""
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise PipelineObservationError("pipeline API response must be an array")
    return tuple(_object(item) for item in value)


def _identifier(value: object) -> int:
    """Accept only a native positive numeric GitLab identifier."""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise PipelineObservationError("pipeline API identifier is invalid")
    return value


def _identity_matches(record: Mapping[str, object], target: PipelineTarget) -> bool:
    """Check exact source ownership without interpreting missing fields as absence."""
    project_id = _identifier(record.get("project_id"))
    for field in ("source", "ref", "sha"):
        if not isinstance(record.get(field), str) or not record[field]:
            raise PipelineObservationError("pipeline API identity is incomplete")
    return (
        project_id == target.project_id
        and record["source"] == target.source
        and record["ref"] == target.ref
        and record["sha"] == target.sha
    )


def _request_variables(request: DnsRequest) -> dict[str, str]:
    """Define the same four submitted values for dispatch and read-back."""
    return {
        "DOMAIN": request.domain,
        "DNS_HOST": request.host,
        "DNS_TARGET_IP": request.target_ip,
        "DNS_TTL": str(request.ttl),
    }


def native_request_variables(
    request: DnsRequest, action: str, sha: str, *, require_absent: bool = False
) -> dict[str, str]:
    """Project the existing DNS-only native receiver inputs without certificate scope."""
    values = {"DNS_ACTION": action, "DNS_HOST": request.host, DNS_PRODUCER_SHA: sha}
    if action == DNS_UPSERT_ACTION:
        upsert = _request_variables(request)
        upsert.pop("DOMAIN")
        values.update(upsert)
    elif action == DNS_DELETE_ACTION:
        values["DNS_EXPECTED_IPS"] = json.dumps(
            [] if require_absent else [request.target_ip]
        )
    else:
        raise PipelineObservationError("native DNS action is invalid")
    return values


def verify_native_dns_operation(
    provider: GitLabProjectApi,
    provider_id: int,
    target: PipelineTarget,
    request: DnsRequest,
    action: str,
    *,
    deadline: float | None = None,
    require_absent: bool = False,
) -> dict[str, Mapping[str, object]]:
    """Verify a successful native provider operation against its exact request."""
    options = {} if deadline is None else {"deadline": deadline}
    native = _object(
        provider.request("GET", f"/pipelines/{provider_id}", **options).data
    )
    if not _identity_matches(native, target) or native.get("status") != "success":
        raise PipelineObservationError("native DNS provider pipeline differs")
    expected = native_request_variables(
        request, action, target.sha, require_absent=require_absent
    )
    if not _expected_variables_match(
        provider.collection(f"/pipelines/{provider_id}/variables", **options), expected
    ):
        raise PipelineObservationError("native DNS provider inputs differ")
    jobs = provider.collection(
        f"/pipelines/{provider_id}{NON_RETRIED_JOBS_QUERY}", **options
    )
    if {job.get("name") for job in jobs} != {"dns-operation"} or len(jobs) != 1:
        raise PipelineObservationError("native DNS provider required jobs differ")
    records = {}
    for name, path in (("dns-operation", "reports/dns/operation.json"),):
        job = next(item for item in jobs if item.get("name") == name)
        job_id = _identifier(job.get("id"))
        runner_id = _identifier(_object(job.get("runner")).get("id"))
        if (
            job.get("status") != "success"
            or job.get("allow_failure") is not False
            or job.get("pipeline", {}).get("id") != provider_id
            or job.get("commit", {}).get("id") != target.sha
        ):
            raise PipelineObservationError("native DNS provider job authority differs")
        record = _object(
            decode_json(provider.raw_get(f"/jobs/{job_id}/artifacts/{path}", **options))
        )
        checks = record.get("checks")
        if (
            record.get("project_id") != target.project_id
            or record.get("pipeline_id") != str(provider_id)
            or record.get("job_id") != str(job_id)
            or record.get("commit") != target.sha
            or record.get("job") != name
            or record.get("runner_id") != str(runner_id)
            or record.get("profile") != "operation"
            or record.get("runner_attestation") != "configured"
            or any(
                not isinstance(record.get(field), str)
                or SHA256.fullmatch(record[field]) is None
                for field in ("artifact_digest", "runner_digest")
            )
            or record.get("status") != "passed"
            or record.get("eligible") is not False
            or record.get("warnings") != 0
            or record.get("errors") != []
            or record.get("skipped_required_tests") != 0
            or record.get("evidence_sanitized") is not True
            or record.get("cleanup") != {"status": "passed", "remaining": []}
            or not isinstance(checks, Mapping)
            or not all(
                checks.get(check) is True
                for check in (
                    "startup",
                    "tools",
                    "entrypoint",
                    "read_back",
                    "cleanup",
                )
            )
            or not all(value is True for value in checks.values())
        ):
            raise PipelineObservationError(
                "native DNS provider evidence is not accepted"
            )
        records[name] = record
    operation = records["dns-operation"]
    if (
        operation.get("operation") != action
        or operation.get("host") != request.host
        or operation.get("result")
        not in (
            {"UPSERTED", "UNCHANGED"}
            if action == DNS_UPSERT_ACTION
            else {"DELETED", "ABSENT"}
        )
        or (
            action == DNS_UPSERT_ACTION
            and (
                operation.get("target_ip") != request.target_ip
                or operation.get("ttl") != request.ttl
            )
        )
        or (
            action == DNS_DELETE_ACTION
            and (
                operation.get("expected_ips")
                != json.loads(expected["DNS_EXPECTED_IPS"])
                or operation.get("after") != []
                or (
                    require_absent
                    and (
                        operation.get("result") != "ABSENT"
                        or operation.get("before") != []
                        or operation.get("delete_attempted") is not False
                        or type(operation.get("put_attempts")) is not int
                        or operation["put_attempts"] != 0
                    )
                )
            )
        )
    ):
        raise PipelineObservationError(
            "native DNS provider result differs from requested operation"
        )
    return records


def dns_record_bridge_name(index: int) -> str:
    """Name the native DNS bridge for one record in canonical declaration order."""
    return f"dns.record.{index}"


def observe_native_dns(
    consumer,
    provider,
    *,
    pipeline_id,
    commit,
    ref,
    target,
    resolved,
    action,
    ttl,
    require_absent=False,
    deadline=None,
):
    """Verify the existing native bridge chain and provider-owned runtime results.

    A bridge has no runner Pod. Its authority comes from native downstream links;
    the provider's sole operation job owns DNS read-back and cleanup evidence.
    """
    bridge_name = "dns.call" if action == DNS_UPSERT_ACTION else "dns.delete"
    options = {} if deadline is None else {"deadline": deadline}

    def selected(api, pipeline, kind, name, *, items=None):
        if items is None:
            items = api.collection(f"/pipelines/{pipeline}/{kind}", **options)
        matches = [item for item in items if item.get("name") == name]
        if len(matches) != 1:
            raise PipelineObservationError("native DNS source is missing or duplicated")
        job = matches[0]
        if (
            job.get("status") != "success"
            or job.get("allow_failure") is not False
            or job.get("pipeline", {}).get("id") != pipeline
        ):
            raise PipelineObservationError("native DNS source is not successful")
        _identifier(job.get("id"))
        return job

    parent = selected(consumer, pipeline_id, "bridges", bridge_name)
    if parent.get("commit", {}).get("id") != commit:
        raise PipelineObservationError("native DNS parent source differs")
    child_link = _object(parent.get("downstream_pipeline"))
    if child_link.get("project_id") != consumer.project_id:
        raise PipelineObservationError("native DNS child project differs")
    child_id = _identifier(child_link.get("id"))
    child = _object(consumer.request("GET", f"/pipelines/{child_id}", **options).data)
    if (
        not _identity_matches(
            child,
            PipelineTarget(
                consumer.project_id, ref, commit, PipelineSource.PARENT_PIPELINE
            ),
        )
        or child.get("status") != "success"
    ):
        raise PipelineObservationError("native DNS child identity differs")
    bridges = consumer.collection(f"/pipelines/{child_id}/bridges", **options)
    desired = _dns_targets(resolved).selected
    if {item.get("name") for item in bridges} != {
        dns_record_bridge_name(number) for number in range(len(desired))
    } or len(bridges) != len(desired):
        raise PipelineObservationError("native DNS record set differs")

    def read_operation(number: int) -> dict[str, object]:
        """Read one finished producer and verify its exact record declaration."""
        declaration = desired[number]
        bridge = selected(
            consumer, child_id, "bridges", dns_record_bridge_name(number), items=bridges
        )
        if bridge.get("commit", {}).get("id") != commit:
            raise PipelineObservationError("native DNS record bridge source differs")
        downstream = _object(bridge.get("downstream_pipeline"))
        if downstream.get("project_id") != target.project_id:
            raise PipelineObservationError("native DNS provider bridge project differs")
        provider_id = _identifier(downstream.get("id"))
        request = DnsRequest(
            declaration.domain, declaration.host, declaration.target_ip, ttl
        )
        records = verify_native_dns_operation(
            provider,
            provider_id,
            target,
            request,
            action,
            require_absent=require_absent,
            deadline=deadline,
        )
        return {
            "bridge_job_id": bridge["id"],
            "pipeline_id": provider_id,
            "records": records,
        }

    return {
        "status": "passed",
        "bridge_job_id": parent["id"],
        "child_pipeline_id": child_id,
        "provider_project_id": target.project_id,
        "provider_sha": target.sha,
        "operations": list(
            _ordered_reads(read_operation, range(len(desired)), len(desired))
        ),
    }


def _variables_match(value: object, request: DnsRequest) -> bool:
    """Match the exact submitted request, without reading inherited secrets."""
    return _expected_variables_match(value, _request_variables(request))


def _expected_variables_match(
    value: object, expected: Mapping[str, str], *, required_subset: bool = False
) -> bool:
    """Compare a complete variable collection with explicit nonsecret inputs."""
    observed: dict[str, tuple[str, str]] = {}
    for variable in _objects(value):
        key = variable.get("key")
        content = variable.get("value")
        kind = variable.get("variable_type", GITLAB_ENV_VARIABLE)
        if (
            not isinstance(key, str)
            or not key
            or key in observed
            or not isinstance(content, str)
            or kind not in (GITLAB_ENV_VARIABLE, "file")
        ):
            raise PipelineObservationError("pipeline API variables are invalid")
        observed[key] = (content, kind)
    required = {key: (value, GITLAB_ENV_VARIABLE) for key, value in expected.items()}
    if required_subset:
        return required.items() <= observed.items()
    return observed == required


def _observe(
    target: PipelineTarget,
    request: DnsRequest,
    client: PipelineClient,
    pipeline_id: int,
) -> PipelineObservation | None:
    """Read current details and submitted inputs independently of discovery/POST."""
    record = _object(client.get_pipeline(target, pipeline_id))
    if _identifier(record.get("id")) != pipeline_id or not _identity_matches(
        record, target
    ):
        raise PipelineObservationError("pipeline identity changed during read-back")
    try:
        status = PipelineStatus(record.get("status"))
    except ValueError:
        raise PipelineObservationError("pipeline API status is unknown") from None
    if not _variables_match(client.get_variables(target, pipeline_id), request):
        return None
    return PipelineObservation(pipeline_id, status)


def observe_or_invoke(
    target: PipelineTarget, request: DnsRequest, client: PipelineClient
) -> PipelineProgress:
    """Read existing execution state before deciding whether to invoke the provider.

    This is a dependency observation, not atomic exclusion between concurrent
    callers. Every call discovers current provider state, with no cached receipt
    or automatic retry of an ambiguous POST. Terminal status requests result
    inspection; it does not prove the DNS records are currently correct.

    :param target: Existing provider project and exact source selection.
    :param request: Existing four-variable DNS request.
    :param client: Provider discovery, read-back and creation interface.
    :returns: Current matching executions and the established next action.
    :raises PipelineObservationError: Discovery, creation or read-back failed.
    """
    observations = list(_existing_observations(target, request, client))
    if not observations:
        observations.append(_created_observation(target, request, client))
    action = (
        PipelineAction.READ_RESULT
        if all(item.status.terminal for item in observations)
        else PipelineAction.WAIT
    )
    return PipelineProgress(action, tuple(observations))


def _existing_observations(
    target: PipelineTarget, request: DnsRequest, client: PipelineClient
) -> tuple[PipelineObservation, ...]:
    """Read all matching provider executions without dispatching a request.

    :param target: Verified provider project and immutable source.
    :param request: Exact desired DNS request.
    :param client: Existing bounded provider transport.
    :returns: Complete matching execution observations.
    :raises PipelineObservationError: Discovery or identity read-back failed.
    """
    observations: list[PipelineObservation] = []
    for record in _objects(client.list_pipelines(target)):
        pipeline_id = _identifier(record.get("id"))
        if not _identity_matches(record, target):
            continue
        observed = _observe(target, request, client, pipeline_id)
        if observed is not None:
            observations.append(observed)
    return tuple(observations)


def _created_observation(
    target: PipelineTarget, request: DnsRequest, client: PipelineClient
) -> PipelineObservation:
    """Submit one existing authorized request and independently read its identity.

    :param target: Verified provider project and immutable source.
    :param request: Exact desired DNS request.
    :param client: Existing bounded provider transport.
    :returns: Independently verified newly created pipeline observation.
    :raises PipelineObservationError: Creation or request read-back failed.
    """
    _require_rfc1918_publication(request.target_ip)
    created = _object(client.create_pipeline(target, request))
    pipeline_id = _identifier(created.get("id"))
    observed = _observe(target, request, client, pipeline_id)
    if observed is None:
        raise PipelineObservationError("created pipeline request read-back differs")
    return observed


def _provider_target(
    resolved_spec: Mapping[str, object], api: GitLabProjectApi, expected_project: str
) -> PipelineTarget:
    """Resolve the protected provider revision directly from GitLab.

    :param resolved_spec: Existing resolved provider-ref input.
    :param api: Existing provider transport.
    :param expected_project: Configured provider project path.
    :returns: Verified project, ref and immutable provider revision.
    :raises PipelineObservationError: Provider reads, ownership or ref checks fail.
    """
    ref = cast("str", resolved_spec["DNS_PIPELINE_REF"])
    try:
        project = _object(api.request("GET", "").data)
        branch = _object(
            api.request("GET", "/repository/branches/" + quote(ref, safe="")).data
        )
    except GitLabApiError:
        raise PipelineObservationError("provider project or ref read failed") from None
    commit = _object(branch.get("commit"))
    sha = commit.get("id")
    if (
        project.get("id") != api.project_id
        or project.get("path_with_namespace") != expected_project
        or branch.get("name") != ref
        or branch.get("protected") is not True
        or not isinstance(sha, str)
        or len(sha) != 40
    ):
        raise PipelineObservationError("provider project or protected ref differs")
    return PipelineTarget(api.project_id, ref, sha, source=PipelineSource.WEB)


def _dns_upsert_job(
    client: GitLabPipelineClient, pipeline_id: int
) -> Mapping[str, object]:
    """Read the unique upsert job before reuse, play or acceptance.

    :param client: Existing provider transport.
    :param pipeline_id: Independently verified pipeline identifier.
    :returns: The unique native upsert job with valid ownership and status.
    :raises PipelineObservationError: Job discovery or ownership is invalid.
    """
    jobs = client.api.collection(f"/pipelines/{pipeline_id}{NON_RETRIED_JOBS_QUERY}")
    writes = [job for job in jobs if job.get("name") == DNS_PROVIDER_JOB]
    if len(writes) != 1:
        raise PipelineObservationError(
            "provider pipeline must contain exactly one dns-upsert job"
        )
    job = writes[0]
    _identifier(job.get("id"))
    if _object(job.get("pipeline")).get("id") != pipeline_id:
        raise PipelineObservationError("DNS job belongs to another pipeline")
    try:
        PipelineStatus(job.get("status"))
    except ValueError:
        raise PipelineObservationError("DNS job status is unknown") from None
    return job


def _wait_for_dns_upsert(
    client: GitLabPipelineClient,
    target: PipelineTarget,
    request: DnsRequest,
    pipeline_id: int,
    deadline: float,
) -> None:
    """Play only the selected DNS job once, then read its authoritative result.

    :param client: Existing bounded provider transport.
    :param target: Verified provider source identity.
    :param request: Exact DNS request checked before play.
    :param pipeline_id: Independently verified provider pipeline identifier.
    :param deadline: Shared monotonic operation deadline.
    :raises PipelineObservationError: Native status, identity or timeout failed.
    """
    played = False
    previous = ""
    while time.monotonic() < deadline:
        job = _dns_upsert_job(client, pipeline_id)
        job_id = _identifier(job.get("id"))
        status = job.get("status")
        if status != previous:
            print(
                f"DNS provider job: dns-upsert id={job_id} "
                f"status={status} url={job.get('web_url')}",
                flush=True,
            )
            previous = status
        if status == "success":
            print(
                f"DNS write verified: {request.host}; already-run={not played}",
                flush=True,
            )
            return
        if status in ("failed", "canceled", "skipped"):
            raise PipelineObservationError(f"provider dns-upsert ended with {status}")
        if status == "manual" and not played:
            if _observe(target, request, client, pipeline_id) is None:
                raise PipelineObservationError("DNS request changed before job play")
            print(f"DNS provider action: play dns-upsert id={job_id}", flush=True)
            client.api.request("POST", f"/jobs/{job_id}/play")
            played = True
        pipeline = client.get_pipeline(target, pipeline_id)
        if pipeline.get("status") in ("failed", "canceled", "skipped"):
            raise PipelineObservationError(
                "provider pipeline stopped before DNS upsert succeeded"
            )
        time.sleep(min(DNS_POLL_SECONDS, max(0, deadline - time.monotonic())))
    raise PipelineObservationError("timed out waiting for provider dns-upsert")


def _verify_named_dns(
    request: DnsRequest, resolvers: Sequence[str], deadline: float
) -> None:
    """Preserve the existing named-read interface using classified responses.

    :param request: Named A record and expected address.
    :param resolvers: Configured resolver addresses.
    :param deadline: Shared monotonic operation deadline.
    :raises PipelineObservationError: A read failed or did not converge.
    """
    queries = tuple(
        _DnsQuery(
            resolver, request.host, DnsLookup.RECORD, request.host, (request.target_ip,)
        )
        for resolver in dict.fromkeys(resolvers)
    )
    _verify_queries(queries, deadline)


def _run_dig(
    record_type: str, name: str, server: str
) -> subprocess.CompletedProcess[str]:
    """Run one bounded dig query against one explicit server.

    :param record_type: DNS record type to ask for.
    :param name: Owner name to ask about.
    :param server: Resolver or name server IPv4 address.
    :returns: The completed dig process; its exit status is not checked here.
    :raises DnsReadTransientError: dig exceeded DNS_QUERY_TIMEOUT_SECONDS.
    :raises PipelineObservationError: dig could not run.
    """
    try:
        return subprocess.run(
            (DNS_TOOL, *DNS_QUERY_OPTIONS, record_type, name, "@" + server),
            capture_output=True,
            text=True,
            timeout=DNS_QUERY_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise DnsReadTransientError("DNS read-back command failed") from None
    except OSError:
        raise PipelineObservationError("DNS read-back command failed") from None


def _ipv4_answer(value: str) -> str:
    """Normalize one A answer value.

    :raises PipelineObservationError: The value is not an IPv4 address.
    """
    try:
        return str(IPv4Address(value))
    except ValueError:
        raise PipelineObservationError("DNS read-back address is invalid") from None


def _host_answer(value: str) -> str:
    """Normalize one NS answer value to a lower-case name without the root dot."""
    return value.rstrip(".").lower()


def _dig_answers(
    result: subprocess.CompletedProcess[str],
    name: str,
    record_type: str,
    answer: Callable[[str], str],
) -> tuple[DnsStatus, tuple[str, ...]]:
    """Check one dig response and return its status and normalized answers.

    :param result: dig run with DNS_QUERY_OPTIONS.
    :param name: Owner name that was asked about.
    :param record_type: Record type that was asked for.
    :param answer: Normalizes and validates one answer value.
    :returns: Response status and the answer values in response order.
    :raises DnsReadTransientError: dig failed, wrote to stderr, printed no
        single status header, or the status is not NOERROR or NXDOMAIN.
    :raises PipelineObservationError: An answer line has another owner, class,
        type or field count, or answer() rejected its value.
    """
    statuses = DNS_RESPONSE_STATUS.findall(result.stdout)
    if result.returncode != 0 or result.stderr.strip() or len(statuses) != 1:
        raise DnsReadTransientError("DNS read-back response is incomplete")
    try:
        (response_status,) = statuses
        status = DnsStatus(response_status)
    except ValueError:
        raise DnsReadTransientError("DNS read-back response status failed") from None
    values: list[str] = []
    for line in result.stdout.splitlines():
        if not line.strip() or line.startswith(";"):
            continue
        parts = line.split()
        if len(parts) != DNS_ANSWER_FIELD_COUNT:
            raise PipelineObservationError("DNS read-back answer is ambiguous")
        owner, cache_ttl, record_class, answer_type, value = parts
        if (
            owner.rstrip(".").lower() != name.rstrip(".").lower()
            or not cache_ttl.isascii()
            or not cache_ttl.isdecimal()
            or record_class != DNS_RECORD_CLASS
            or answer_type != record_type
        ):
            raise PipelineObservationError("DNS read-back answer is ambiguous")
        values.append(answer(value))
    return status, tuple(values)


def _read_dns(query: _DnsQuery) -> DnsObservation:
    """Read one A answer, separating explicit absence from failed or ambiguous reads.

    :param query: Desired record, actual lookup name and explicit resolver.
    :returns: Fresh response with normalized stable A values; TTL is excluded.
    :raises PipelineObservationError: The command, response status or answer is invalid.
    """
    status, addresses = _dig_answers(
        _run_dig(DNS_RECORD_TYPE, query.query, query.resolver),
        query.query,
        DNS_RECORD_TYPE,
        _ipv4_answer,
    )
    if status == DnsStatus.NXDOMAIN and addresses:
        raise PipelineObservationError("DNS absence response contains an answer")
    return DnsObservation(
        query.resolver,
        query.record,
        query.lookup,
        query.query,
        DNS_RECORD_TYPE,
        status,
        query.expected,
        tuple(sorted(set(addresses))),
    )


_ReadInput = TypeVar("_ReadInput")
_ReadResult = TypeVar("_ReadResult")


def _ordered_reads(
    read: Callable[[_ReadInput], _ReadResult], items: Sequence[_ReadInput], workers: int
) -> tuple[_ReadResult, ...]:
    """Join independent reads and return results or raise in declaration order."""
    with ThreadPoolExecutor(max_workers=workers) as executor:
        return tuple(executor.map(read, items))


def _read_queries(queries: tuple[_DnsQuery, ...]) -> tuple[DnsObservation, ...]:
    """Collect the complete read set with bounded parallelism and joined workers.

    :param queries: Explicit desired lookups, in deterministic evidence order.
    :returns: All fresh observations; partial results are never returned.
    :raises PipelineObservationError: Any required lookup failed.
    """
    workers = len({query.resolver for query in queries})
    return _ordered_reads(_read_dns, queries, workers)


def _verify_queries(
    queries: tuple[_DnsQuery, ...], deadline: float
) -> tuple[DnsObservation, ...]:
    """Wait for DNS absence or drift to converge, retrying transient reads.

    A read round that fails with DnsReadTransientError is printed as
    DNS_READBACK_RETRY_LINE and read again after DNS_POLL_SECONDS, like a
    mismatch, until the deadline. Any other read failure is raised at once.

    :param queries: Complete explicit DNS read set.
    :param deadline: Shared monotonic operation deadline.
    :returns: Fresh observations matching every desired value.
    :raises DnsReadBackMismatchError: Drift or transient read failures outlast
        the deadline; it carries the last complete read set, the failed-round
        count and the last failure message.
    :raises PipelineObservationError: A read failed in a way a retry cannot fix.
    """
    started = time.monotonic()
    observations: tuple[DnsObservation, ...] = ()
    read_failures = 0
    last_failure = ""
    while time.monotonic() < deadline:
        try:
            observations = _read_queries(queries)
        except DnsReadTransientError as error:
            read_failures += 1
            last_failure = str(error)
            print(
                DNS_READBACK_RETRY_LINE.format(
                    round=read_failures,
                    seconds=int(time.monotonic() - started),
                    cause=last_failure,
                ),
                flush=True,
            )
        else:
            if all(observation.matches for observation in observations):
                return observations
        time.sleep(min(DNS_POLL_SECONDS, max(0, deadline - time.monotonic())))
    raise DnsReadBackMismatchError(
        observations, read_failures=read_failures, last_failure=last_failure
    )


def _resolve_through(
    name: str,
    record_type: str,
    resolvers: Sequence[str],
    answer: Callable[[str], str],
) -> tuple[str, ...]:
    """Read one record set through the first configured resolver that answers.

    Each failed attempt is printed as DNS_AUTHORITATIVE_LOOKUP_LINE.

    :param name: Owner name to look up.
    :param record_type: Record type to look up.
    :param resolvers: Configured resolver addresses, in order.
    :param answer: Normalizes and validates one answer value.
    :returns: Sorted unique answer values; empty for NXDOMAIN or a NOERROR
        response without answers.
    :raises PipelineObservationError: Every resolver failed; the last failure.
    """
    failure = PipelineObservationError("DNS read-back has no configured resolver")
    for resolver in resolvers:
        try:
            status, values = _dig_answers(
                _run_dig(record_type, name, resolver), name, record_type, answer
            )
        except PipelineObservationError as error:
            failure = error
            print(
                DNS_AUTHORITATIVE_LOOKUP_LINE.format(
                    name=name, record_type=record_type, resolver=resolver, cause=error
                ),
                flush=True,
            )
            continue
        return tuple(sorted(set(values))) if status == DnsStatus.NOERROR else ()
    raise failure


def _zone_name_servers(
    zone: str, resolvers: Sequence[str]
) -> tuple[tuple[str, str], ...]:
    """Find every name server of the zone and its IPv4 address.

    Both lookups go through the configured resolvers, so reading a name server
    does not depend on how the runner resolves host names.

    :param zone: Provider zone, DnsInputField.DOMAIN.
    :param resolvers: Configured resolver addresses, in order.
    :returns: (name server, address) pairs sorted by name and address; empty
        when the zone's NS answer holds no server.
    :raises PipelineObservationError: A lookup failed on every resolver, or a
        name server has no IPv4 address.
    """
    servers: list[tuple[str, str]] = []
    for host in _resolve_through(zone, DNS_NS_RECORD_TYPE, resolvers, _host_answer):
        addresses = _resolve_through(host, DNS_RECORD_TYPE, resolvers, _ipv4_answer)
        if not addresses:
            raise PipelineObservationError(
                "DNS name server has no IPv4 address: " + host
            )
        servers.extend((host, address) for address in addresses)
    return tuple(servers)


def _print_authoritative(
    zone: str,
    servers: Sequence[tuple[str, str]],
    step: DnsAuthoritativeStep,
    started: float,
) -> None:
    """Print one DNS_AUTHORITATIVE_LINE with whole seconds since started."""
    print(
        DNS_AUTHORITATIVE_LINE.format(
            zone=zone,
            servers=",".join(f"{host}/{address}" for host, address in servers)
            or DNS_READBACK_NONE,
            step=step,
            seconds=int(time.monotonic() - started),
        ),
        flush=True,
    )


def authoritative_name_servers(
    zone: str, resolvers: Sequence[str], started: float
) -> tuple[tuple[str, str], ...]:
    """Find the zone's own name servers and print which servers will be read.

    Prints one DNS_AUTHORITATIVE_LINE: polling with the servers, skipped when
    the zone's NS answer holds no server, or lookup-failed when no configured
    resolver answered. On the last two the caller reads only the configured
    resolvers.

    :param zone: Zone whose NS records name the servers.
    :param resolvers: Configured resolver addresses, in order.
    :param started: Monotonic start of the caller's step, for the seconds field.
    :returns: (name server, address) pairs from _zone_name_servers; empty when
        the lookup failed or named no server.
    """
    try:
        servers = _zone_name_servers(zone, resolvers)
    except PipelineObservationError:
        _print_authoritative(zone, (), DnsAuthoritativeStep.LOOKUP_FAILED, started)
        return ()
    step = DnsAuthoritativeStep.POLLING if servers else DnsAuthoritativeStep.SKIPPED
    _print_authoritative(zone, servers, step, started)
    return servers


def name_server_queries(
    servers: Sequence[tuple[str, str]], queries: tuple[_DnsQuery, ...]
) -> tuple[_DnsQuery, ...]:
    """Repeat the first configured resolver's reads at every name server address.

    :param servers: (name server, address) pairs from authoritative_name_servers.
    :param queries: Reads planned for the configured resolvers by _dns_queries.
    :returns: The first resolver's reads once per server pair, in server order;
        empty when servers is empty.
    """
    first = queries[0].resolver
    return tuple(
        replace(query, resolver=address)
        for _host, address in servers
        for query in queries
        if query.resolver == first
    )


def verify_bootstrap_dns(
    resolved: Mapping[str, object], deadline: float
) -> tuple[DnsObservation, ...]:
    """Wait for the provider zone's own servers, then the configured resolvers.

    The PH-001 plan requires querying every authoritative server of the zone
    and both configured resolvers. A configured resolver asked before the
    authoritative servers serve a new record caches the answer it got (for
    example a zone wildcard address) for that answer's TTL, so every
    authoritative server is read first, by address, and the configured
    resolvers only after all of them match. When the zone's NS answer holds no
    server, or the lookup fails on every resolver, only the configured
    resolvers are read, as before this step existed; the job log names which.

    :param resolved: Resolved deployment input with the DNS fields.
    :param deadline: Shared monotonic deadline for both steps.
    :returns: Fresh configured-resolver observations matching every desired value.
    :raises DnsReadBackMismatchError: Either step did not match by the deadline.
    :raises PipelineObservationError: A DNS input field, DOMAIN included, is
        missing or malformed, or a read failed in a way a retry cannot fix.
    """
    started = time.monotonic()
    queries = _dns_queries(resolved, _dns_targets(resolved))
    zone = _dns_text(resolved, DnsInputField.DOMAIN)
    resolvers = tuple(dict.fromkeys(query.resolver for query in queries))
    servers = authoritative_name_servers(zone, resolvers, started)
    if servers:
        _verify_queries(name_server_queries(servers, queries), deadline)
        _print_authoritative(zone, servers, DnsAuthoritativeStep.MATCHED, started)
    return _verify_queries(queries, deadline)


def _dns_queries(
    resolved: Mapping[str, object], targets: _DnsTargets
) -> tuple[_DnsQuery, ...]:
    """Plan the unchanged named/wildcard read set and one fresh wildcard probe.

    :param resolved: Validated DNS input fields.
    :param targets: Canonically derived desired records.
    :returns: Each selected owner and wildcard probe for each configured resolver.
    :raises PipelineObservationError: A resolver input is absent or malformed.
    """
    resolvers = dict.fromkeys(
        _dns_text(resolved, key)
        for key in (DnsInputField.RESOLVER_ONE, DnsInputField.RESOLVER_TWO)
    )
    probe = DNS_PROBE_PREFIX + uuid.uuid4().hex + "." + targets.apps.host
    return tuple(
        query
        for resolver in resolvers
        for query in (
            *(
                _DnsQuery(
                    resolver,
                    target.host,
                    DnsLookup.RECORD,
                    target.host,
                    (target.target_ip,),
                )
                for target in targets.selected
            ),
            _DnsQuery(
                resolver,
                targets.apps_wildcard.host,
                DnsLookup.WILDCARD_PROBE,
                probe,
                (targets.apps.target_ip,),
            ),
        )
    )


def _reconcile_dns_request(
    target: PipelineTarget,
    request: DnsRequest,
    client: GitLabPipelineClient,
    deadline: float,
) -> None:
    """Reuse in-flight upserts, while stale completed history cannot hide live drift.

    :param target: Verified provider project and immutable source.
    :param request: Already-observed missing or drifted desired record.
    :param client: Existing provider mutation path.
    :param deadline: Shared monotonic deadline.
    :raises PipelineObservationError: Discovery, mutation or native verification failed.
    """
    observations = _existing_observations(target, request, client)
    selected: PipelineObservation | None = None
    for observation in sorted(
        observations, key=lambda item: item.pipeline_id, reverse=True
    ):
        if observation.status.terminal:
            continue
        job = _dns_upsert_job(client, observation.pipeline_id)
        if not PipelineStatus(job.get("status")).terminal:
            selected = observation
            break
    if time.monotonic() >= deadline:
        raise PipelineObservationError(
            "DNS reconciliation deadline expired before mutation"
        )
    if selected is None:
        selected = _created_observation(target, request, client)
    _wait_for_dns_upsert(client, target, request, selected.pipeline_id, deadline)


def call_cluster_dns(
    resolved_spec: Mapping[str, object],
    schema: Mapping[str, object],
    api: GitLabProjectApi,
    expected_project: str,
    *,
    ttl: int,
    timeout_seconds: int = DNS_DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """Preserve the existing caller interface through the read-first DNS core.

    :param resolved_spec: Validated final deployment values.
    :param schema: Existing deployment schema.
    :param api: Existing provider API transport and mutation authority.
    :param expected_project: Configured provider project path.
    :param ttl: Existing requested DNS TTL.
    :param timeout_seconds: Shared operation budget in seconds.
    :raises InputValidationError: Deployment input does not satisfy its schema.
    :raises PipelineObservationError: Observation or reconciliation failed.
    """
    reconcile_cluster_dns(
        resolved_spec,
        schema,
        api,
        expected_project,
        ttl=ttl,
        timeout_seconds=timeout_seconds,
    )


def reconcile_cluster_dns(
    resolved_spec: Mapping[str, object],
    schema: Mapping[str, object],
    api: GitLabProjectApi,
    expected_project: str,
    *,
    ttl: int,
    timeout_seconds: int = DNS_DEFAULT_TIMEOUT_SECONDS,
) -> DnsResult:
    """Read DNS before deciding whether its existing provider must reconcile it.

    :param resolved_spec: Final deployment values consumed by the existing caller.
    :param schema: Existing deployment input schema.
    :param api: Existing provider transport; no writes occur for matching DNS.
    :param expected_project: Configured protected provider project path.
    :param ttl: DNS TTL used only for an authorized missing/drifted record upsert.
    :param timeout_seconds: Shared bounded observation/reconciliation budget.
    :returns: Current decision and fresh BEFORE/AFTER DNS observations.
    :raises InputValidationError: Deployment input does not satisfy its schema.
    :raises PipelineObservationError: A read fails, input differs or reconciliation fails.
    """
    validate_input(
        resolved_spec, schema, mode=InputMode.RESOLVED, expected_action="create"
    )
    targets = _dns_targets(resolved_spec)
    deadline = time.monotonic() + timeout_seconds
    target = _provider_target(resolved_spec, api, expected_project)
    queries = _dns_queries(resolved_spec, targets)
    before = _read_queries(queries)
    before_at = datetime.now(UTC).isoformat()
    drifted = {observation.record for observation in before if not observation.matches}
    decision = DnsDecision.RECONCILE if drifted else DnsDecision.NOOP
    if drifted:
        targets.require_rfc1918_publication()
        client = GitLabPipelineClient(api, expected_project)
        domain = _dns_text(resolved_spec, DnsInputField.DOMAIN)
        for record in targets.selected:
            if record.host in drifted:
                request = DnsRequest(domain, record.host, record.target_ip, ttl)
                print(f"DNS request: {_request_variables(request)}", flush=True)
                _reconcile_dns_request(target, request, client, deadline)
        after = _verify_queries(queries, deadline)
    else:
        after = _read_queries(queries)
        if tuple(item.stable for item in before) != tuple(
            item.stable for item in after
        ):
            raise PipelineObservationError("DNS no-op BEFORE/AFTER state differs")
    after_at = datetime.now(UTC).isoformat()
    print(f"Cluster named and wildcard DNS verified: decision={decision}.", flush=True)
    return DnsResult(decision, before, after, before_at, after_at)


def _dns_addresses(value: object) -> tuple[str, ...]:
    """Validate normalized observation addresses at the JSON boundary.

    :param value: Address array from supporting DNS evidence.
    :returns: Unique sorted canonical IPv4 addresses.
    :raises PipelineObservationError: The array or an address is malformed.
    """
    if not isinstance(value, (list, tuple)) or any(
        not isinstance(item, str) for item in value
    ):
        raise PipelineObservationError("DNS observation addresses are invalid")
    try:
        result = tuple(str(IPv4Address(item)) for item in value)
    except ValueError:
        raise PipelineObservationError("DNS observation address is invalid") from None
    if result != tuple(sorted(set(result))):
        raise PipelineObservationError("DNS observation addresses are not normalized")
    return result


def _dns_snapshot(
    value: object, inputs: Mapping[str, object]
) -> tuple[DnsObservation, ...]:
    """Verify the exact configured read set rather than trusting a producer flag.

    :param value: Serialized BEFORE or AFTER observation rows.
    :param inputs: Existing selected DNS inputs retained by the producer.
    :returns: Validated rows in canonical stable order.
    :raises PipelineObservationError: A row, desired value or required lookup differs.
    """
    targets = _dns_targets(inputs)
    resolvers = {
        _dns_text(inputs, key)
        for key in (DnsInputField.RESOLVER_ONE, DnsInputField.RESOLVER_TWO)
    }
    expected = {
        (resolver, target.host, DnsLookup.RECORD): (target.target_ip,)
        for resolver in resolvers
        for target in targets.selected
    }
    expected.update(
        {
            (resolver, targets.apps_wildcard.host, DnsLookup.WILDCARD_PROBE): (
                targets.apps.target_ip,
            )
            for resolver in resolvers
        }
    )
    rows: dict[tuple[str, str, DnsLookup], DnsObservation] = {}
    for document in _objects(value):
        if set(document) != {field.name for field in fields(DnsObservation)}:
            raise PipelineObservationError("DNS observation fields differ")
        try:
            row = DnsObservation(
                _dns_text(document, DnsEvidenceField.RESOLVER),
                _dns_text(document, DnsEvidenceField.RECORD),
                DnsLookup(_dns_text(document, DnsEvidenceField.LOOKUP)),
                _dns_text(document, DnsEvidenceField.QUERY),
                _dns_text(document, DnsEvidenceField.TYPE),
                DnsStatus(_dns_text(document, DnsEvidenceField.STATUS)),
                _dns_addresses(document.get(DnsEvidenceField.EXPECTED)),
                _dns_addresses(document.get(DnsEvidenceField.OBSERVED)),
            )
        except ValueError:
            raise PipelineObservationError(
                "DNS observation kind or status is invalid"
            ) from None
        key = (row.resolver, row.record, row.lookup)
        if key in rows or key not in expected or row.expected != expected[key]:
            raise PipelineObservationError("DNS observation desired set differs")
        if row.type != DNS_RECORD_TYPE or (
            row.status == DnsStatus.NXDOMAIN and row.observed
        ):
            raise PipelineObservationError("DNS observation response is ambiguous")
        if row.lookup == DnsLookup.RECORD:
            query_matches = row.query == row.record
        else:
            suffix = "." + targets.apps.host
            query_matches = (
                row.query.endswith(suffix)
                and DNS_PROBE_NAME.fullmatch(row.query.removesuffix(suffix)) is not None
            )
        if not query_matches:
            raise PipelineObservationError(
                "DNS observation query differs from its configured owner"
            )
        rows[key] = row
    if set(rows) != set(expected):
        raise PipelineObservationError(
            "DNS observation required read set is incomplete"
        )
    return tuple(rows[key] for key in sorted(rows))


def validate_dns_result(document: object, inputs: Mapping[str, object]) -> DnsResult:
    """Validate branch-specific DNS proof for both its producer and aggregate.

    :param document: DNS result fields, without the independently checked write journal.
    :param inputs: Existing selected desired DNS inputs.
    :returns: Typed result after checking complete observations and stable state.
    :raises PipelineObservationError: Identity-independent DNS proof is invalid.
    :raises ValueError: A desired input address is not IPv4.
    """
    value = _object(document)
    if set(value) != {field.name for field in fields(DnsResult)}:
        raise PipelineObservationError("DNS result fields differ")
    try:
        decision = DnsDecision(_dns_text(value, DnsEvidenceField.DECISION))
        before_at = _dns_text(value, DnsEvidenceField.BEFORE_AT)
        after_at = _dns_text(value, DnsEvidenceField.AFTER_AT)
        before_time = datetime.fromisoformat(before_at)
        after_time = datetime.fromisoformat(after_at)
    except ValueError:
        raise PipelineObservationError(
            "DNS decision or observation time is invalid"
        ) from None
    if (
        before_time.tzinfo is None
        or after_time.tzinfo is None
        or after_time < before_time
    ):
        raise PipelineObservationError(
            "DNS observation times do not establish BEFORE/AFTER"
        )
    before = _dns_snapshot(value.get(DnsEvidenceField.BEFORE), inputs)
    after = _dns_snapshot(value.get(DnsEvidenceField.AFTER), inputs)
    if not all(row.matches for row in after):
        raise PipelineObservationError("DNS AFTER state does not match desired values")
    if decision == DnsDecision.NOOP:
        if tuple(row.stable for row in before) != tuple(row.stable for row in after):
            raise PipelineObservationError("DNS no-op BEFORE/AFTER state differs")
    elif all(row.matches for row in before):
        raise PipelineObservationError(
            "DNS reconciliation was not required by BEFORE state"
        )
    return DnsResult(decision, before, after, before_at, after_at)


def _certificate_schedule(
    api: GitLabProjectApi,
    target: PipelineTarget,
    scope: str,
    cadence: tuple[str, str],
) -> Mapping[str, object]:
    """Reconcile one scope's schedule and read back every submitted variable."""
    description = "Weekly wildcard renewal - " + scope
    expected = {"DOMAIN": scope, "SYNC_OPENSHIFT": "false"}
    matches = []
    untouched = {}
    for candidate in api.collection("/pipeline_schedules"):
        path = f"/pipeline_schedules/{_identifier(candidate.get('id'))}"
        schedule = _object(api.request("GET", path).data)
        variables = _objects(schedule.get("variables"))
        if any(v.get("key") == "DOMAIN" and v.get("value") == scope for v in variables):
            matches.append(schedule)
        elif schedule.get("description") == description:
            if variables:
                raise PipelineObservationError(
                    "schedule description belongs to other inputs"
                )
            matches.append(schedule)
        else:
            untouched[path] = _schedule_configuration(schedule)
    if len(matches) > 1:
        raise PipelineObservationError("duplicate certificate schedules for this scope")
    if matches:
        schedule = matches[0]
        variables = _objects(schedule.get("variables"))
        if not _expected_variables_match(variables, expected) and not (
            schedule.get("description") == description
            and schedule.get("active") is False
            and all(
                v.get("key") in expected
                and v.get("value") == expected[v["key"]]
                and v.get("variable_type") == GITLAB_ENV_VARIABLE
                for v in variables
            )
        ):
            raise PipelineObservationError(
                "existing schedule is not certificate-only; leave it unchanged"
            )
    else:
        schedule = _object(
            api.request(
                "POST",
                "/pipeline_schedules",
                {
                    "description": description,
                    "ref": target.ref,
                    "cron": cadence[0],
                    "cron_timezone": cadence[1],
                    "active": False,
                },
            ).data
        )
    identifier = _identifier(schedule.get("id"))
    path = f"/pipeline_schedules/{identifier}"
    schedule = _object(api.request("GET", path).data)
    existing = {str(v.get("key")): v for v in _objects(schedule.get("variables"))}
    if set(existing) - set(expected):
        raise PipelineObservationError("certificate schedule has unexpected variables")
    for key, value in expected.items():
        variable = existing.get(key)
        if variable is None:
            api.request(
                "POST",
                path + "/variables",
                {
                    "key": key,
                    "value": value,
                    "variable_type": GITLAB_ENV_VARIABLE,
                },
            )
        elif (
            variable.get("value") != value
            or variable.get("variable_type") != GITLAB_ENV_VARIABLE
        ):
            api.request(
                "PUT",
                path + "/variables/" + key,
                {
                    "value": value,
                    "variable_type": GITLAB_ENV_VARIABLE,
                },
            )
        observed = _object(api.request("GET", path).data)
        selected = [
            v for v in _objects(observed.get("variables")) if v.get("key") == key
        ]
        if not _expected_variables_match(selected, {key: value}):
            raise PipelineObservationError("schedule variable read-back differs")
        print(
            f"Certificate schedule variable verified: id={identifier} {key}={value}",
            flush=True,
        )
    desired = {
        "ref": "refs/heads/" + target.ref,
        "cron": cadence[0],
        "cron_timezone": cadence[1],
        "active": True,
    }
    if any(schedule.get(key) != value for key, value in desired.items()):
        api.request("PUT", path, desired)
    observed = _object(api.request("GET", path).data)
    if (
        _identifier(observed.get("id")) != identifier
        or any(observed.get(key) != value for key, value in desired.items())
        or not _expected_variables_match(observed.get("variables"), expected)
    ):
        raise PipelineObservationError("certificate schedule read-back differs")
    for other_path, before in untouched.items():
        after = _object(api.request("GET", other_path).data)
        if _schedule_configuration(after) != before:
            raise PipelineObservationError(
                "another consumer schedule changed during reconciliation"
            )
        print(f"Other consumer schedule unchanged: id={after.get('id')}", flush=True)
    print(
        f"Certificate schedule verified: id={identifier} scope={scope} cron={cadence[0]} timezone={cadence[1]}",
        flush=True,
    )
    return observed


def _schedule_configuration(schedule: Mapping[str, object]) -> Mapping[str, object]:
    """Compare schedule configuration without volatile progress or timestamps."""
    configuration = {
        key: schedule.get(key)
        for key in (
            "id",
            "description",
            "ref",
            "cron",
            "cron_timezone",
            "active",
            "inputs",
        )
    }
    configuration["variables"] = sorted(
        _objects(schedule.get("variables")),
        key=lambda variable: str(variable.get("key")),
    )
    return configuration


def call_certificate_schedule(
    resolved_spec: Mapping[str, object],
    schema: Mapping[str, object],
    api: GitLabProjectApi,
    expected_project: str,
    cadence: tuple[str, str],
) -> None:
    """Observe or run the apps renewal schedule after independent DNS completion."""
    validate_input(
        resolved_spec, schema, mode=InputMode.RESOLVED, expected_action="create"
    )
    cluster = cast("Mapping[str, str]", resolved_spec["cluster"])
    scope = "apps." + cluster["name"] + "." + cluster["baseDomain"]
    target = _provider_target(resolved_spec, api, expected_project)
    schedule = _certificate_schedule(api, target, scope, cadence)
    path = f"/pipeline_schedules/{_identifier(schedule.get('id'))}"
    candidates = [
        p for p in api.collection(path + "/pipelines") if p.get("sha") == target.sha
    ]
    previous = {p.get("id") for p in candidates}
    if not candidates:
        api.request("POST", path + "/play")
        print(f"Certificate schedule action: POST {path}/play", flush=True)
    deadline = time.monotonic() + 2700
    last_status = ""
    while time.monotonic() < deadline:
        if not candidates:
            candidates = [
                p
                for p in api.collection(path + "/pipelines")
                if p.get("id") not in previous and p.get("sha") == target.sha
            ]
        if candidates:
            identifier = max(_identifier(p.get("id")) for p in candidates)
            pipeline = _object(api.request("GET", f"/pipelines/{identifier}").data)
            expected_target = PipelineTarget(
                target.project_id,
                target.ref,
                target.sha,
                source=PipelineSource.SCHEDULE,
            )
            if not _identity_matches(pipeline, expected_target):
                raise PipelineObservationError("scheduled pipeline identity differs")
            jobs = api.collection(f"/pipelines/{identifier}{NON_RETRIED_JOBS_QUERY}")
            renewals = [job for job in jobs if job.get("name") == "renew-and-sync"]
            if len(renewals) != 1:
                raise PipelineObservationError(
                    "scheduled pipeline lacks its renewal job"
                )
            job = renewals[0]
            status = str(job.get("status"))
            if status != last_status:
                print(
                    f"Certificate scheduled pipeline: {pipeline.get('web_url')} job={job.get('web_url')} status={status}",
                    flush=True,
                )
                last_status = status
            if status == "success":
                trace = api.raw_get(
                    f"/jobs/{_identifier(job.get('id'))}/trace"
                ).decode()
                names = {n.strip() for n in re.findall(r"DNS:([^,\s]+)", trace)}
                marker = f"Certificate-only renewal complete for {scope}; OpenShift Route sync disabled."
                if not {scope, "*." + scope}.issubset(names) or marker not in trace:
                    raise PipelineObservationError(
                        "certificate job lacks scope or Route-independent evidence"
                    )
                for line in trace.splitlines():
                    if (
                        line.startswith(
                            ("subject=", "issuer=", "notBefore=", "notAfter=")
                        )
                        or "DNS:" in line
                        or "Certificate is not due" in line
                        or marker in line
                    ):
                        print(line, flush=True)
                print("Certificate schedule execution verified.", flush=True)
                return
            if status in ("failed", "canceled", "skipped", "manual") or pipeline.get(
                "status"
            ) in ("failed", "canceled", "skipped"):
                raise PipelineObservationError(
                    "scheduled certificate renewal did not succeed"
                )
        time.sleep(5)
    raise PipelineObservationError(
        "timed out waiting for scheduled certificate renewal"
    )
