"""Share bounded HTTP exchange and strict JSON decoding across API clients.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import contextlib
import json
import logging
import math
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from types import MappingProxyType, TracebackType
from typing import Final, NoReturn, Protocol, Self, TypeVar

from .provider_timing import ProviderTimeout

REQUEST_TIMEOUT: Final = 30
RESPONSE_LIMIT: Final = 1024 * 1024
READ_METHODS: Final = frozenset(("GET", "HEAD", "OPTIONS"))
# Accept and Content-Type value of a JSON request or response.
JSON_MEDIA_TYPE: Final = "application/json"


class HttpApiError(RuntimeError):
    """Carry sanitized classification without provider bodies or credentials."""

    status: int | None
    retry_after: str | None
    uncertain: bool
    transport: bool

    def __init__(
        self,
        message: str = "HTTP request failed",
        *,
        status: int | None = None,
        retry_after: str | None = None,
        uncertain: bool = False,
        transport: bool = False,
    ) -> None:
        """Describe a failure that the provider can classify without replaying it.

        :param message: Sanitized description supplied by the transport.
        :param status: Observed HTTP status, or None for a transport failure.
        :param retry_after: Server retry guidance, if present.
        :param uncertain: Whether a mutation may have reached the provider.
        :param transport: Whether an observed transport interruption caused failure.
        """
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.uncertain = uncertain
        self.transport = transport


class HttpResponseTooLarge(HttpApiError):
    """Distinguish a response bound from a retryable transport interruption."""


class HttpStream(Protocol):
    """Describe the context-managed response provided by an external opener."""

    headers: Mapping[str, str]

    def __enter__(self) -> Self:
        """Enter the request context.

        :returns: The stream owned by this request.
        """
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        """Release the stream on success or failure.

        :param exc_type: Exception class, when the context failed.
        :param exc_value: Exception instance, when the context failed.
        :param traceback: Traceback belonging to that exception.
        :returns: Whether the context suppresses the exception.
        """
        ...

    def read(self, size: int) -> bytes:
        """Read at most the supplied byte bound.

        :param size: Maximum number of bytes to consume.
        :returns: Bytes read from the response.
        """
        ...


class HttpOpener(Protocol):
    """Allow provider-specific transport policy without duplicating exchange."""

    def __call__(
        self, request: urllib.request.Request, *, timeout: float
    ) -> HttpStream:
        """Open the supplied request using its explicit timeout.

        :param request: Complete provider request.
        :param timeout: Request timeout in seconds.
        :returns: Context-managed response stream.
        """
        ...


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """Return native decoded JSON and normalized response headers."""

    data: object
    headers: Mapping[str, str]


def parse_retry_after(
    value: str, *, now: float, require_timezone: bool = True
) -> float:
    """Interpret server retry guidance without selecting a provider retry policy.

    :param value: ASCII delta seconds or an HTTP-date header.
    :param now: Current Unix time supplied by the caller.
    :param require_timezone: Reject dates without an explicit timezone when true.
    :returns: Finite nonnegative delay in seconds.
    :raises ValueError: The header is invalid or non-finite.
    :raises TypeError: The header cannot be parsed as text.
    :raises OverflowError: The numeric delay exceeds the supported range.
    """
    if value.isascii() and value.isdecimal():
        delay = float(int(value))
    else:
        parsed = parsedate_to_datetime(value)
        if require_timezone and parsed.tzinfo is None:
            raise ValueError("Retry-After date requires a timezone")
        delay = max(0.0, parsed.timestamp() - now)
    if not math.isfinite(delay):
        raise ValueError("Retry-After is not finite")
    return delay


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Decode an object only when each JSON key occurs once.

    :param pairs: JSON object keys and values in source order.
    :returns: The decoded object without duplicate keys.
    :raises ValueError: A key occurs more than once.
    """
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def reject_constant(_value: str) -> NoReturn:
    """Reject non-finite JSON constants without disclosing response content.

    :param _value: Non-finite constant encountered by the JSON decoder.
    :raises ValueError: Every non-finite constant is invalid.
    """
    raise ValueError("Non-finite JSON constant")


def _finite_float(value: str) -> float:
    """Decode a JSON number only when its native float remains finite.

    :param value: Floating-point number token supplied by the JSON decoder.
    :returns: The same finite native float produced by ordinary JSON decoding.
    :raises ValueError: The number overflows into a non-finite float.
    """
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def decode_strict_json(raw: bytes) -> object:
    """Decode JSON without repeated object keys or non-finite numbers.

    Example: b'{"a": 1, "a": 2}', b'NaN' and b'1e999' are refused; b'{"a": 1}'
    returns {"a": 1}. decode_json uses it for HTTP responses; local input
    files use it directly.

    :param raw: Complete JSON bytes, for example a response body or a file.
    :returns: Native JSON value, preserving arrays and objects.
    :raises ValueError: The bytes are not UTF-8 JSON, repeat a key, hold a
        non-finite number or nest too deeply. The message holds no content.
    """
    try:
        return json.loads(
            raw,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
            parse_float=_finite_float,
        )
    except (ValueError, TypeError, RecursionError):
        raise ValueError("JSON is invalid") from None


def decode_json(raw: bytes) -> object:
    """Decode JSON without ambiguous keys or non-finite numerical values.

    :param raw: Complete bounded HTTP response bytes.
    :returns: Native JSON value, preserving provider arrays and objects.
    :raises HttpApiError: JSON is malformed, ambiguous, or non-finite.
    """
    try:
        return decode_strict_json(raw)
    except ValueError:
        raise HttpApiError("HTTP response JSON is invalid") from None


def exchange(
    method: str,
    url: str,
    payload: object | None,
    headers: Mapping[str, str],
    *,
    timeout: float = REQUEST_TIMEOUT,
    limit: int = RESPONSE_LIMIT,
    opener: HttpOpener | None = None,
) -> tuple[bytes, Mapping[str, str]]:
    """Execute one request and close its response, without retrying any method.

    :param method: Provider-selected HTTP method.
    :param url: Provider-validated target URL.
    :param payload: Optional JSON value, including a native bulk-update array.
    :param headers: Provider-owned authentication and content headers.
    :param timeout: Finite positive request timeout in seconds.
    :param limit: Positive maximum response size in bytes.
    :param opener: Optional provider transport policy; defaults to urllib.
    :returns: Complete bounded bytes and immutable lower-case headers.
    :raises HttpApiError: Encoding, transport, or response reading fails.
    :raises HttpResponseTooLarge: The response exceeds the supplied bound.
    """
    if (
        not isinstance(method, str)
        or not method
        or not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or timeout <= 0
        or (isinstance(timeout, float) and not math.isfinite(timeout))
        or not isinstance(limit, int)
        or isinstance(limit, bool)
        or limit <= 0
    ):
        raise HttpApiError("HTTP request settings are invalid")
    mutation = method.upper() not in READ_METHODS
    try:
        body = (
            json.dumps(
                dict(payload) if isinstance(payload, Mapping) else payload
            ).encode()
            if payload is not None
            else None
        )
        query = urllib.request.Request(
            url, data=body, headers=dict(headers), method=method
        )
    except (ValueError, TypeError, RecursionError):
        raise HttpApiError("HTTP request encoding failed") from None
    open_request = urllib.request.urlopen if opener is None else opener
    try:
        try:
            response = open_request(query, timeout=timeout)
        except urllib.error.HTTPError as error:
            status = error.code
            retry_after = (
                next(
                    (
                        value
                        for name, value in error.headers.items()
                        if name.lower() == "retry-after"
                    ),
                    None,
                )
                if error.headers is not None
                else None
            )
            error.close()
            raise HttpApiError(
                "HTTP request failed",
                status=status,
                retry_after=retry_after,
                uncertain=mutation and (status == 408 or status >= 500),
            ) from None
        with response:
            raw = response.read(limit + 1)
            normalized = {
                name.lower(): value for name, value in response.headers.items()
            }
    except ProviderTimeout:
        raise
    except (OSError, HTTPException):
        raise HttpApiError(
            "HTTP request failed", uncertain=mutation, transport=True
        ) from None
    except (ValueError, TypeError):
        raise HttpApiError("HTTP request failed", uncertain=mutation) from None
    if len(raw) > limit:
        raise HttpResponseTooLarge(
            "HTTP response exceeds the size limit", uncertain=mutation
        )
    return raw, MappingProxyType(normalized)


# Retryable network failures use bounded exponential backoff with jitter (pinned
# standards automation.md, Retry Classification). Callers bound the attempts and
# the total time: gitlab_api.GitLabProjectApi and dhcp_remote.read_only_output.
BACKOFF_JITTER_SECONDS: Final = 0.25


def backoff_base(attempt: int) -> float:
    """Return the delay without jitter before retry number attempt (1 first).

    Example: attempt 1 gives 1.0 second, attempt 3 gives 4.0 seconds.
    """
    return float(2 ** (attempt - 1))


def backoff_delay(attempt: int) -> float:
    """Return backoff_base(attempt) plus up to BACKOFF_JITTER_SECONDS."""
    return backoff_base(attempt) + random.uniform(0.0, BACKOFF_JITTER_SECONDS)


# Attempts of a request that retry_transient repeats; the same bound as
# gitlab_api.GITLAB_READ_ATTEMPTS.
TRANSIENT_ATTEMPTS: Final = 3
# Statuses a repeated request may get past; 401 and 403 stay terminal.
TRANSIENT_STATUSES: Final = frozenset({408, 429})
SERVER_ERRORS: Final = range(500, 600)
Result = TypeVar("Result")


def transient_status(status: int | None) -> bool:
    """Return whether a repeated request may get a different answer.

    Example: 408, 429, 500 and 503 are transient; 401, 403 and 404 are not.
    """
    return status is not None and (
        status in TRANSIENT_STATUSES or status in SERVER_ERRORS
    )


def _retry_pause(
    attempt: int, attempts: int, retry_after: str | None, deadline: float
) -> bool:
    """Sleep before attempt + 1; return False when none is left or it would end late.

    The pause is the Retry-After value when it is valid, else backoff_delay.
    """
    if attempt >= attempts:
        return False
    delay = backoff_delay(attempt)
    if retry_after is not None:
        with contextlib.suppress(ValueError, TypeError, OverflowError):
            delay = parse_retry_after(retry_after, now=time.time())
    if delay >= deadline - time.monotonic():
        return False
    logging.getLogger(__name__).info(
        "transient HTTP retry attempt=%s delay=%.2f", attempt, delay
    )
    time.sleep(delay)
    return True


def retry_transient(
    call: Callable[[], tuple[int, str | None, Result]],
    *,
    attempts: int,
    deadline: float,
) -> Result:
    """Repeat one request while it fails transiently (automation.md Retry Classification).

    call returns (status, Retry-After header or None, result) for an answered
    request, or raises HttpApiError. An answer with a transient_status, and an
    HttpApiError with transport=True or a transient status, is repeated at most
    attempts times in all. A pause that would reach deadline is not taken.

    :param call: One attempt; a POST caller makes it check before posting again.
    :param attempts: Total attempts, at least 1.
    :param deadline: time.monotonic() value that no pause may reach.
    :returns: The result of the last attempt; its status says what failed.
    :raises HttpApiError: The last attempt raised, or a non-transient failure.
    """
    attempt = 1
    while True:
        try:
            status, retry_after, result = call()
        except HttpApiError as error:
            if not (
                error.transport or transient_status(error.status)
            ) or not _retry_pause(attempt, attempts, error.retry_after, deadline):
                raise
        else:
            if not transient_status(status) or not _retry_pause(
                attempt, attempts, retry_after, deadline
            ):
                return result
        attempt += 1
