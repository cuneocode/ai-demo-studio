"""Share bounded project requests between GitLab consumers.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import logging
import math
import re
import time
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Self

from .http_api import (
    REQUEST_TIMEOUT,
    RESPONSE_LIMIT,
    TRANSIENT_ATTEMPTS,
    HttpApiError,
    HttpResponseTooLarge,
    backoff_delay,
    exchange,
    parse_retry_after,
    transient_status,
)
from .http_api import decode_json as _decode_json

# Compatibility names kept by docs/exec-plans/active/netbox-vip-pools.md
# (REFACTOR row: preserve _unique_object and _reject_constant imports).
from .http_api import reject_constant as _reject_constant
from .http_api import unique_object as _unique_object

__all__ = (
    "ARTIFACT_ABSENT",
    "GITLAB_READ_ATTEMPTS",
    "GIT_COMMIT_ID",
    "REQUEST_TIMEOUT",
    "RESPONSE_LIMIT",
    "GitLabApiError",
    "GitLabProjectApi",
    "GitLabResponse",
    "GitLabResponseTooLarge",
    "_reject_constant",
    "_unique_object",
    "decode_json",
    "protected_branch_commit",
    "verify_native_job",
)

PAGE_SIZE: Final = 100
PAGE_LIMIT: Final = 100
GIT_COMMIT_ID: Final = re.compile(r"[0-9a-f]{40}")
GITLAB_READ_ATTEMPTS: Final = TRANSIENT_ATTEMPTS
# HTTP statuses of a job artifact that expired or was never published.
ARTIFACT_ABSENT: Final = frozenset({404, 410})
# GitLab merge request state of an MR that can still merge.
MERGE_REQUEST_OPENED: Final = "opened"


class GitLabApiError(RuntimeError):
    """Expose classified metadata without private provider text or response bodies."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        """Keep sanitized failure metadata available to existing project callers.

        :param message: Library-owned diagnostic without provider text.
        :param status_code: Observed HTTP status, absent for transport failures.
        :param retryable: Whether a bounded GET may repeat the same request.
        :param retry_after: Parsed provider delay in seconds, never raw headers.
        """
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after


class GitLabResponseTooLarge(GitLabApiError):
    """Distinguish a response above its byte bound from a failed request."""


def decode_json(raw: bytes | str) -> object:
    """Decode one bounded strict JSON document using the shared transport rules.

    :param raw: UTF-8 text or response bytes, at most the shared response limit.
    :returns: Complete document with unique keys and finite JSON values.
    :raises GitLabApiError: Input is oversized, ambiguous or invalid JSON.
    """
    try:
        if isinstance(raw, str):
            encoded = raw.encode("utf-8")
        elif isinstance(raw, bytes):
            raw.decode("utf-8")
            encoded = raw
        else:
            raise TypeError("document must be bytes or text")
        if len(encoded) > RESPONSE_LIMIT:
            raise ValueError("oversized document")
        return _decode_json(encoded)
    except (HttpApiError, ValueError, TypeError):
        raise GitLabApiError("GitLab project request failed") from None


def _retry_after(value: str | None) -> float | None:
    """Convert one Retry-After header into a finite nonnegative delay.

    :param value: Optional numeric-seconds or HTTP-date header.
    :returns: Parsed seconds, or None when the provider supplied no header.
    :raises ValueError: The supplied header cannot be interpreted safely.
    """
    if value is None:
        return None
    return parse_retry_after(value, now=time.time())


@dataclass(frozen=True, slots=True)
class GitLabResponse:
    """Return decoded JSON and HTTP headers normalized to lower-case names."""

    data: object
    headers: Mapping[str, str]


class GitLabProjectApi:
    """Bind bounded HTTP operations to one supplied GitLab project."""

    __slots__ = ("_base", "_graphql", "_project_id", "_token")

    def __init__(self, origin: str, project_id: int, token: str) -> None:
        """Validate explicit connection inputs without performing I/O.

        :param origin: HTTPS API base URL, including its API version path.
        :param project_id: Positive numeric project identifier.
        :param token: Credential contents supplied by the caller.
        :raises GitLabApiError: A connection input is invalid.
        """
        if (
            not isinstance(project_id, int)
            or isinstance(project_id, bool)
            or project_id <= 0
        ):
            raise GitLabApiError("GitLab project binding is invalid")
        self._configure(origin, str(project_id), token)
        self._project_id = project_id

    def _configure(self, origin: str, project_address: str, token: str) -> None:
        """Initialize one connection using the same validation for either route.

        :param origin: Explicit HTTPS API origin, including its version path.
        :param project_address: Numeric ID text or a completely encoded project path.
        :param token: Existing credential supplied by the construction boundary.
        :raises GitLabApiError: Origin or credential validation fails.
        """
        try:
            parsed = urllib.parse.urlsplit(origin)
            valid_origin = (
                parsed.scheme == "https"
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
            )
        except (TypeError, ValueError):
            raise GitLabApiError("GitLab project binding is invalid") from None
        if not valid_origin:
            raise GitLabApiError("GitLab project binding is invalid")
        if not isinstance(token, str) or not token or "\n" in token or "\r" in token:
            raise GitLabApiError("GitLab credential is invalid")
        self._base = origin.rstrip("/") + "/projects/" + project_address
        self._graphql = origin.rstrip("/").removesuffix("/v4") + "/graphql"
        self._token = token

    @classmethod
    def from_project_path(
        cls,
        origin: str,
        project_path: str,
        token: str,
        *,
        deadline: float,
        max_attempts: int = 3,
    ) -> Self:
        """Resolve the configured namespace/path through the existing transport.

        :param origin: Explicit HTTPS API origin, including its version path.
        :param project_path: Literal namespace/project path from the configured remote.
        :param token: Existing credential; never inferred, persisted or disclosed.
        :param deadline: Original absolute monotonic deadline for the lookup.
        :param max_attempts: Shared GET attempt limit, at most three.
        :returns: A fully initialized numeric-bound instance of the selected class.
        :raises GitLabApiError: Lookup, native identity or shared read budget fails.
        """
        if not isinstance(project_path, str) or not project_path.strip():
            raise GitLabApiError("GitLab project path is invalid")
        lookup = object.__new__(GitLabProjectApi)
        lookup._configure(origin, urllib.parse.quote(project_path, safe=""), token)
        native = lookup.request(
            "GET", "", deadline=deadline, max_attempts=max_attempts
        ).data
        if (
            not isinstance(native, Mapping)
            or type(native.get("id")) is not int
            or native["id"] <= 0
            or native.get("path_with_namespace") != project_path
        ):
            raise GitLabApiError("GitLab project lookup identity is invalid")
        return cls(origin, native["id"], token)

    @property
    def project_id(self) -> int:
        """Return the immutable project binding used by every request."""
        return self._project_id

    @property
    def project_url(self) -> str:
        """Return the credential-free API URL for this exact project binding."""
        return self._base

    def request(
        self,
        method: str,
        endpoint: str,
        payload: Mapping[str, object] | None = None,
        *,
        deadline: float | None = None,
        max_attempts: int = 1,
    ) -> GitLabResponse:
        """Read bounded JSON with opt-in GET retries; mutations execute once.

        :param method: HTTP method selected by the caller.
        :param endpoint: Project-relative path and query, or an empty path.
        :param payload: Optional JSON object, including nested arrays or objects.
        :param deadline: Existing absolute monotonic deadline; required for retries.
        :param max_attempts: One by default; up to three for explicitly retried GETs.
        :returns: Decoded JSON and response headers from the selected project.
        :raises GitLabApiError: Request, retry budget or JSON decoding fails.
        """
        return self._json_request(
            method,
            self._base + endpoint,
            payload,
            deadline=deadline,
            max_attempts=max_attempts,
        )

    def graphql(self, payload: Mapping[str, object]) -> GitLabResponse:
        """Submit one native GitLab GraphQL operation without retrying writes."""
        return self._json_request("POST", self._graphql, payload)

    def trigger_pipeline(
        self,
        ref: str,
        variables: Mapping[str, str],
        job_token: str,
        *,
        deadline: float,
    ) -> GitLabResponse:
        """Create one native downstream using only the current CI job token.

        :param ref: Explicit downstream revision selected by the calling core.
        :param variables: Original string values, including intentional empty values.
        :param job_token: Current upstream job token; never the read-back credential.
        :param deadline: Original absolute monotonic deadline for this operation.
        :returns: Strictly decoded native pipeline response for independent read-back.
        :raises GitLabApiError: Input, transport, response or deadline is invalid.
        """
        if (
            not isinstance(ref, str)
            or not ref
            or ref != ref.strip()
            or "\r" in ref
            or "\n" in ref
            or not isinstance(job_token, str)
            or not job_token
            or "\r" in job_token
            or "\n" in job_token
            or not isinstance(variables, Mapping)
            or any(
                not isinstance(key, str) or not key or not isinstance(value, str)
                for key, value in variables.items()
            )
            or deadline is None
        ):
            raise GitLabApiError("GitLab downstream trigger input is invalid")
        return self._json_request(
            "POST",
            self._base + "/trigger/pipeline",
            {"token": job_token, "ref": ref, "variables": dict(variables)},
            deadline=deadline,
            request_headers={"Content-Type": "application/json"},
        )

    def _json_request(
        self,
        method: str,
        url: str,
        payload: Mapping[str, object] | None,
        *,
        deadline: float | None = None,
        max_attempts: int = 1,
        request_headers: Mapping[str, str] | None = None,
    ) -> GitLabResponse:
        """Apply one strict decoder after the bounded shared transport completes."""
        raw, headers = self._exchange(
            method,
            url,
            payload,
            deadline=deadline,
            max_attempts=max_attempts,
            request_headers=request_headers,
        )
        return GitLabResponse(decode_json(raw), headers)

    def raw_get(
        self,
        endpoint: str,
        *,
        deadline: float | None = None,
        max_attempts: int = 1,
        response_limit: int = RESPONSE_LIMIT,
    ) -> bytes:
        """Read one bounded native trace or artifact with optional GET retries.

        :param endpoint: Existing project-relative native evidence path.
        :param deadline: Existing absolute monotonic deadline; required for retries.
        :param max_attempts: One by default; at most three safe GET attempts.
        :param response_limit: Maximum native response bytes for this read.
        :returns: Exact bounded native bytes without JSON decoding.
        :raises GitLabApiError: Request, response bound or retry budget fails.
        """
        raw, _headers = self._exchange(
            "GET",
            self._base + endpoint,
            None,
            deadline=deadline,
            max_attempts=max_attempts,
            response_limit=response_limit,
        )
        return raw

    def _exchange(
        self,
        method: str,
        url: str,
        payload: Mapping[str, object] | None,
        *,
        deadline: float | None = None,
        max_attempts: int = 1,
        request_headers: Mapping[str, str] | None = None,
        response_limit: int = RESPONSE_LIMIT,
    ) -> tuple[bytes, Mapping[str, str]]:
        """Keep opt-in GET retries inside one caller deadline.

        :param method: Selected HTTP method.
        :param url: Fully resolved request URL.
        :param payload: Optional request body.
        :param deadline: Original absolute monotonic deadline.
        :param max_attempts: Maximum safe GET attempts.
        :param request_headers: Explicit headers for the selected request.
        :param response_limit: Maximum bytes accepted from each response.
        :returns: Exact response bytes and normalized headers.
        :raises GitLabApiError: Transport, bound or retry budget fails.
        """
        if (
            not isinstance(max_attempts, int)
            or isinstance(max_attempts, bool)
            or not 1 <= max_attempts <= GITLAB_READ_ATTEMPTS
            or (max_attempts > 1 and (method != "GET" or deadline is None))
            or (
                deadline is not None
                and (
                    not isinstance(deadline, (int, float))
                    or isinstance(deadline, bool)
                    or not math.isfinite(deadline)
                )
            )
        ):
            raise GitLabApiError("GitLab retry budget is invalid")
        for attempt in range(1, max_attempts + 1):
            remaining = (
                REQUEST_TIMEOUT if deadline is None else deadline - time.monotonic()
            )
            if remaining <= 0:
                raise GitLabApiError("GitLab request deadline expired")
            try:
                result = self._exchange_once(
                    method,
                    url,
                    payload,
                    min(REQUEST_TIMEOUT, remaining),
                    request_headers=request_headers,
                    response_limit=response_limit,
                )
                if deadline is not None and time.monotonic() >= deadline:
                    raise GitLabApiError("GitLab request completed after its deadline")
                return result
            except GitLabApiError as error:
                if not error.retryable or attempt == max_attempts:
                    raise
                delay = error.retry_after
                if delay is None:
                    delay = backoff_delay(attempt)
                if deadline is None or delay >= deadline - time.monotonic():
                    raise GitLabApiError(
                        "GitLab read retry exceeds the operation deadline",
                        status_code=error.status_code,
                    ) from None
                logging.getLogger(__name__).info(
                    "GitLab read retry attempt=%s status=%s delay=%s",
                    attempt,
                    error.status_code,
                    delay,
                )
                time.sleep(delay)
        raise GitLabApiError("GitLab read retry budget exhausted")

    def _exchange_once(
        self,
        method: str,
        url: str,
        payload: Mapping[str, object] | None,
        timeout: float,
        *,
        request_headers: Mapping[str, str] | None = None,
        response_limit: int = RESPONSE_LIMIT,
    ) -> tuple[bytes, Mapping[str, str]]:
        """Classify the shared exchange without duplicating transport or decoding.

        :param method: Selected HTTP method.
        :param url: Fully resolved request URL.
        :param payload: Optional request body.
        :param timeout: Remaining request budget in seconds.
        :param request_headers: Explicit headers for the selected request.
        :param response_limit: Maximum bytes accepted from this response.
        :returns: Exact response bytes and normalized headers.
        :raises GitLabApiError: Transport or response bound fails.
        """
        try:
            return exchange(
                method,
                url,
                payload,
                {
                    "PRIVATE-TOKEN": self._token,
                    "Content-Type": "application/json",
                }
                if request_headers is None
                else request_headers,
                timeout=timeout,
                limit=response_limit,
            )
        except HttpResponseTooLarge:
            raise GitLabResponseTooLarge(
                "GitLab response exceeds the size limit"
            ) from None
        except HttpApiError as error:
            retryable = method == "GET" and (
                error.transport or transient_status(error.status)
            )
            try:
                delay = _retry_after(error.retry_after) if retryable else None
            except (ValueError, TypeError, OverflowError):
                delay = None
            raise GitLabApiError(
                "GitLab project request failed",
                status_code=error.status,
                retryable=retryable,
                retry_after=delay,
            ) from None

    def collection(
        self, endpoint: str, *, deadline: float | None = None, max_attempts: int = 1
    ) -> tuple[Mapping[str, object], ...]:
        """Read every collection page or fail without returning a partial result.

        :param endpoint: Project-relative collection path and selection filters.
        :param deadline: Existing absolute monotonic deadline shared by all pages.
        :param max_attempts: One by default; up to three GET attempts per page.
        :returns: All JSON objects observed across at most 100 pages.
        :raises GitLabApiError: A page fails or completion cannot be established.
        """
        parsed = urllib.parse.urlsplit(endpoint)
        filters = [
            (key, value)
            for key, value in urllib.parse.parse_qsl(
                parsed.query, keep_blank_values=True
            )
            if key not in ("page", "per_page")
        ]
        result: list[Mapping[str, object]] = []
        page = 1
        for _ in range(PAGE_LIMIT):
            query = urllib.parse.urlencode(
                [*filters, ("per_page", str(PAGE_SIZE)), ("page", str(page))]
            )
            response = self.request(
                "GET",
                parsed.path + "?" + query,
                deadline=deadline,
                max_attempts=max_attempts,
            )
            if not isinstance(response.data, list) or any(
                not isinstance(item, Mapping) for item in response.data
            ):
                raise GitLabApiError("GitLab collection must contain JSON objects")
            result.extend(response.data)
            next_page = response.headers.get("x-next-page")
            if next_page == "" or (
                next_page is None and len(response.data) < PAGE_SIZE
            ):
                return tuple(result)
            if (
                not isinstance(next_page, str)
                or not next_page.isascii()
                or not next_page.isdecimal()
            ):
                raise GitLabApiError("GitLab collection pagination is incomplete")
            try:
                following = int(next_page)
            except ValueError:
                raise GitLabApiError(
                    "GitLab collection pagination is invalid"
                ) from None
            if following != page + 1:
                raise GitLabApiError("GitLab collection pagination is incomplete")
            page = following
        raise GitLabApiError("GitLab collection exceeds the page limit")


def protected_branch_commit(
    api: GitLabProjectApi,
    ref: str,
    *,
    deadline: float,
    expected_sha: str | None = None,
) -> str:
    """Read the exact head of a protected branch through its project authority.

    :param api: Existing GitLab project transport.
    :param ref: Exact branch name to read.
    :param deadline: Original absolute monotonic deadline shared by the caller.
    :param expected_sha: Exact commit when the caller has already verified the source.
    :returns: Validated Git commit ID of the requested branch.
    :raises ValueError: The branch name, protection or commit differs.
    :raises GitLabApiError: The bounded project read fails.
    """
    branch = api.request(
        "GET",
        "/repository/branches/" + urllib.parse.quote(ref, safe=""),
        deadline=deadline,
        max_attempts=GITLAB_READ_ATTEMPTS,
    ).data
    commit = branch.get("commit") if isinstance(branch, Mapping) else None
    sha = commit.get("id") if isinstance(commit, Mapping) else None
    if (
        not isinstance(branch, Mapping)
        or branch.get("name") != ref
        or branch.get("protected") is not True
        or not isinstance(sha, str)
        or GIT_COMMIT_ID.fullmatch(sha) is None
        or (expected_sha is not None and sha != expected_sha)
    ):
        raise ValueError("native branch identity is not protected and exact")
    return sha


def merge_request_endpoint(iid: int) -> str:
    """Return the project-relative endpoint of one merge request."""
    return f"/merge_requests/{iid}"


def read_open_merge_request(
    api: GitLabProjectApi,
    iid: int,
    *,
    project_id: int,
    commit: str,
    deadline: float,
) -> Mapping[str, object] | None:
    """Read one merge request and return it only when it is open at commit.

    :param api: Existing GitLab project transport.
    :param iid: Merge request IID from the pipeline.
    :param project_id: Project that must be both source and target.
    :param commit: Exact pipeline commit the merge request head must be.
    :param deadline: Absolute monotonic deadline for the bounded read.
    :returns: The merge request document, or None when its IID, source or
        target project, head commit or open state differs.
    :raises GitLabApiError: The bounded project read fails.
    """
    request = api.request(
        "GET",
        merge_request_endpoint(iid),
        deadline=deadline,
        max_attempts=GITLAB_READ_ATTEMPTS,
    ).data
    if not isinstance(request, Mapping) or any(
        request.get(key) != value
        for key, value in (
            ("iid", iid),
            ("source_project_id", project_id),
            ("target_project_id", project_id),
            ("sha", commit),
            ("state", MERGE_REQUEST_OPENED),
        )
    ):
        return None
    return request


def verified_native_pipeline(
    api: GitLabProjectApi, pipeline_id: int, *, sha: str, deadline: float
) -> Mapping[str, object]:
    """Read one pipeline of this project and refuse any other identity.

    :param api: Existing GitLab project transport.
    :param pipeline_id: Native pipeline ID to read.
    :param sha: Exact commit the pipeline must have run.
    :param deadline: Absolute monotonic deadline for the bounded read.
    :returns: The native pipeline document.
    :raises ValueError: The document is not that pipeline of this project at sha.
    :raises GitLabApiError: The bounded project read fails.
    """
    pipeline = api.request(
        "GET",
        f"/pipelines/{pipeline_id}",
        deadline=deadline,
        max_attempts=GITLAB_READ_ATTEMPTS,
    ).data
    if not isinstance(pipeline, Mapping) or any(
        pipeline.get(key) != value
        for key, value in (
            ("id", pipeline_id),
            ("project_id", api.project_id),
            ("sha", sha),
        )
    ):
        raise ValueError("native pipeline identity differs")
    return pipeline


def verify_native_job(
    api: GitLabProjectApi,
    job_id: int,
    job_name: str,
    pipeline: Mapping[str, object],
    *,
    status: str,
    deadline: float,
) -> Mapping[str, object]:
    """Bind a required branch job to its independently verified native pipeline.

    :param api: Existing GitLab project transport.
    :param job_id: Exact native job ID for this execution.
    :param job_name: Registered name expected in that job.
    :param pipeline: Independently verified pipeline identity with project, ID, ref and SHA.
    :param status: Required lifecycle status of the job.
    :param deadline: Original absolute monotonic deadline shared by the caller.
    :returns: Verified native job for any caller-specific runner checks.
    :raises TypeError: The native job document is missing or malformed.
    :raises ValueError: Native job, pipeline, or source identity differs.
    :raises GitLabApiError: The bounded project read fails.
    """
    job = api.request(
        "GET", f"/jobs/{job_id}", deadline=deadline, max_attempts=GITLAB_READ_ATTEMPTS
    ).data
    if not isinstance(job, Mapping):
        raise TypeError("native job identity is missing")
    commit, native_pipeline = (job.get(key) for key in ("commit", "pipeline"))
    if (
        job.get("id") != job_id
        or job.get("name") != job_name
        or job.get("status") != status
        or job.get("allow_failure") is not False
        or job.get("tag") is not False
        or job.get("ref") != pipeline["ref"]
        or not isinstance(commit, Mapping)
        or commit.get("id") != pipeline["sha"]
        or not isinstance(native_pipeline, Mapping)
        or any(
            native_pipeline.get(key) != pipeline[key]
            for key in ("id", "project_id", "ref", "sha")
        )
    ):
        raise ValueError("native job does not match the verified pipeline")
    return job
