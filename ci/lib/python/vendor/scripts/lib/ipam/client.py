"""Read complete NetBox snapshots and expose uncertain writes without replay.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import time
import urllib.parse
import urllib.request
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from typing import Final

from ..http_api import (
    REQUEST_TIMEOUT,
    HttpApiError,
    HttpOpener,
    HttpResponse,
    HttpResponseTooLarge,
    HttpStream,
    decode_json,
    exchange,
    parse_retry_after,
)
from ..provider_timing import ACTIVE_PHASE, CALL_SECONDS, CallTiming, ProviderTimeout
from .models import Client, IpamError
from .netbox_auth import NetBoxAuth
from .netbox_transport import bounded_open

ADDRESSES: Final = "/ipam/ip-addresses/"
PAGE_SIZE: Final = 100
ADDRESS_PAGE_SIZE: Final = 500
INVENTORY_ADDRESS_PAGE_SIZE: Final = 1000
INVENTORY_ADDRESS_FIELDS: Final = (
    "id",
    "address",
    "status",
    "role",
    "assigned_object_type",
    "assigned_object_id",
    "vrf",
    "dns_name",
    "description",
    "tags",
)
ADDRESS_PAGE_WORKERS: Final = 4
PAGE_LIMIT: Final = 100
RECORD_LIMIT: Final = PAGE_LIMIT * PAGE_SIZE
READ_ATTEMPTS: Final = 3
RETRY_DELAY: Final = 1.0
MAX_RETRY_DELAY: Final = 30.0
TRANSIENT_STATUS: Final = frozenset((408, 429, 502, 503, 504))
PAGINATION_KEYS: Final = frozenset(("limit", "offset"))


class ReadOnlyClient:
    """Enforce GET-only inspection at the actual provider boundary."""

    def __init__(self, client: Client) -> None:
        """Bind the provider whose collection implementation owns pagination."""
        self.client = client

    def request(
        self, method: str, endpoint: str, payload: object = None
    ) -> HttpResponse:
        """Reject a write before forwarding any request to the provider."""
        if method != "GET" or payload is not None:
            raise IpamError("Read-only inventory rejects provider mutations")
        return self.client.request(method, endpoint)

    def collection(self, endpoint: str) -> tuple[Mapping[str, object], ...]:
        """Read the complete native collection through its existing owner."""
        return self.client.collection(endpoint)


class NetBoxError(IpamError):
    """Expose only sanitized provider status and mutation uncertainty."""

    status: int | None
    retry_after: str | None
    uncertain: bool

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: str | None = None,
        uncertain: bool = False,
    ) -> None:
        """Describe a failed request without retaining its secret-bearing cause.

        :param message: Sanitized failure description.
        :param status: Native HTTP status, or None when unavailable.
        :param retry_after: Server retry guidance, if supplied.
        :param uncertain: Whether the caller must reconcile a possible mutation.
        """
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.uncertain = uncertain


class _ResponseTooLarge(NetBoxError):
    """Identify a bounded transport read that cannot fit its response."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep authentication on the validated origin by rejecting all redirects."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: Mapping[str, str],
        newurl: str,
    ) -> None:
        """Decline redirected requests before urllib can forward their headers.

        :param req: Original request.
        :param fp: Original response stream.
        :param code: Redirect status.
        :param msg: Provider status message.
        :param headers: Provider response headers.
        :param newurl: Proposed redirect target.
        :returns: None, leaving urllib to raise the original HTTP error.
        """
        return


def _open_without_redirects(
    request: urllib.request.Request, *, timeout: int
) -> HttpStream:
    """Open a request without creating transport state during construction.

    :param request: Validated request, including its authentication headers.
    :param timeout: Request timeout in seconds.
    :returns: The context-managed HTTP response.
    """
    return urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout)


def _retry_delay(value: str | None, attempt: int) -> float:
    """Honor bounded server guidance without retrying earlier than requested.

    :param value: Retry-After delta seconds or HTTP date, when present.
    :param attempt: Zero-based failed read attempt.
    :returns: A bounded delay in seconds.
    :raises NetBoxError: The requested delay exceeds this operation's budget.
    """
    delay = RETRY_DELAY * (attempt + 1)
    if value is not None:
        try:
            delay = parse_retry_after(value, now=time.time(), require_timezone=False)
        except (ValueError, TypeError, OverflowError):
            raise NetBoxError("NetBox retry guidance is invalid") from None
    if delay > MAX_RETRY_DELAY:
        raise NetBoxError("NetBox retry guidance exceeds the retry budget")
    return delay


class NetBoxClient:
    """Bind native JSON operations to one HTTPS NetBox API origin."""

    __slots__ = ("_auth", "_authority", "_opener", "_origin", "_phase")
    _origin: str
    _authority: tuple[str | None, int]
    _auth: NetBoxAuth
    _opener: HttpOpener

    def __init__(
        self,
        origin: str,
        auth: NetBoxAuth,
        *,
        opener: HttpOpener | None = None,
    ) -> None:
        """Validate the explicit target and authentication without performing I/O.

        :param origin: HTTPS origin, optionally ending in /api/.
        :param auth: Complete v2 authentication owned by NetBoxAuth.
        :param opener: Optional external HTTP transport for an existing boundary.
        :raises NetBoxError: The target or authentication object is invalid.
        """
        try:
            parsed = urllib.parse.urlsplit(origin)
            valid = (
                isinstance(origin, str)
                and not any(ord(character) <= 32 for character in origin)
                and parsed.scheme == "https"
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and parsed.path in ("", "/", "/api", "/api/")
                and not parsed.query
                and not parsed.fragment
            )
            authority = (parsed.hostname, parsed.port or 443)
        except (TypeError, ValueError, AttributeError):
            raise NetBoxError("NetBox API origin is invalid") from None
        if not valid:
            raise NetBoxError("NetBox API origin is invalid")
        if not isinstance(auth, NetBoxAuth):
            raise NetBoxError("NetBox authentication requires NetBoxAuth")
        self._origin = urllib.parse.urlunsplit(("https", parsed.netloc, "", "", ""))
        self._authority = authority
        self._auth = auth
        self._phase = ACTIVE_PHASE.get()
        self._opener = opener or (
            bounded_open if self._phase else _open_without_redirects
        )

    def _url(self, endpoint: str) -> str:
        """Resolve one API-only target without permitting authority changes.

        :param endpoint: Relative API path or same-origin API URL.
        :returns: Validated absolute URL.
        :raises NetBoxError: The endpoint escapes the selected API.
        """
        try:
            if (
                not isinstance(endpoint, str)
                or not endpoint
                or any(
                    ord(character) <= 32 or ord(character) == 127
                    for character in endpoint
                )
            ):
                raise ValueError
            parsed = urllib.parse.urlsplit(endpoint)
            if parsed.scheme or parsed.netloc:
                if (
                    parsed.scheme != "https"
                    or (parsed.hostname, parsed.port or 443) != self._authority
                    or parsed.username is not None
                    or parsed.password is not None
                ):
                    raise ValueError
                path = parsed.path
            else:
                path = "/" + parsed.path.lstrip("/")
                if not path.startswith("/api/"):
                    path = "/api" + path
            decoded = urllib.parse.unquote(path)
            if (
                parsed.fragment
                or not path.startswith("/api/")
                or decoded != path
                or "\\" in path
                or "//" in path
                or any(part in (".", "..") for part in path.split("/"))
            ):
                raise ValueError
            return self._origin + path + ("?" + parsed.query if parsed.query else "")
        except (TypeError, ValueError, AttributeError):
            raise NetBoxError(
                "NetBox request must remain inside the selected API"
            ) from None

    def request(
        self, method: str, endpoint: str, payload: object | None = None
    ) -> HttpResponse:
        """Return native JSON, retrying bounded transient reads only.

        :param method: HTTP method; mutations are sent at most once.
        :param endpoint: API-relative path or same-origin API URL.
        :param payload: Optional JSON object or native bulk-update array.
        :returns: Complete JSON snapshot and normalized response headers.
        :raises NetBoxError: Request fails, is uncertain, or JSON is invalid.
        """
        url = self._url(endpoint)
        if not isinstance(method, str) or method not in (
            "GET",
            "HEAD",
            "OPTIONS",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        ):
            raise NetBoxError("NetBox request method is invalid")
        headers = {**self._auth.headers, "Content-Type": "application/json"}
        deadline = time.monotonic() + CALL_SECONDS
        if self._phase is not None:
            from .ownership import ADDRESSES, PREFIXES, RANGES, TAGS

            path = urllib.parse.urlsplit(url).path
            resource = next(
                (
                    kind.strip("/").replace("/", ".")
                    for kind in (ADDRESSES, PREFIXES, RANGES, TAGS)
                    if path.startswith("/api" + kind)
                ),
                "other",
            )
            operation = f"netbox.{resource}.{method}"
        for attempt in range(READ_ATTEMPTS):
            try:
                timer = (
                    self._phase.call(operation, deadline)
                    if self._phase is not None
                    else nullcontext(CallTiming(REQUEST_TIMEOUT))
                )
                with timer as call:
                    raw, observed_headers = exchange(
                        method,
                        url,
                        payload,
                        headers,
                        opener=self._opener,
                        timeout=call.seconds,
                    )
                break
            except HttpApiError as error:
                if isinstance(error, HttpResponseTooLarge):
                    raise _ResponseTooLarge(
                        "NetBox API request failed", uncertain=error.uncertain
                    ) from None
                transient = error.status is None or error.status in TRANSIENT_STATUS
                if method == "GET" and transient and attempt + 1 < READ_ATTEMPTS:
                    delay = _retry_delay(error.retry_after, attempt)
                    if self._phase and time.monotonic() + delay >= min(
                        deadline, self._phase.deadline
                    ):
                        raise ProviderTimeout(
                            "NetBox retry would exceed its budget"
                        ) from None
                    time.sleep(delay)
                    continue
                raise NetBoxError(
                    "NetBox API request failed",
                    status=error.status,
                    retry_after=error.retry_after,
                    uncertain=error.uncertain,
                ) from None
        try:
            data = None if method == "DELETE" and not raw else decode_json(raw)
        except HttpApiError:
            raise NetBoxError(
                "NetBox API response JSON is invalid",
                uncertain=method not in ("GET", "HEAD", "OPTIONS"),
            ) from None
        return HttpResponse(data, observed_headers)

    def collection(self, endpoint: str) -> tuple[Mapping[str, object], ...]:
        """Read every page or reject incomplete and drifting inventory.

        :param endpoint: Collection path with immutable selection filters.
        :returns: Complete native records with unique positive object IDs.
        :raises NetBoxError: Pages fail, exceed bounds, or disagree on identity.
        """
        with ThreadPoolExecutor(max_workers=ADDRESS_PAGE_WORKERS) as executor:
            return self._collection(endpoint, executor)

    def _collection(
        self, endpoint: str, executor: ThreadPoolExecutor
    ) -> tuple[Mapping[str, object], ...]:
        """Read larger address pages concurrently and validate their native chain in order."""
        initial = urllib.parse.urlsplit(self._url(endpoint))
        filters = [
            (key, value)
            for key, value in urllib.parse.parse_qsl(
                initial.query, keep_blank_values=True
            )
            if key not in PAGINATION_KEYS
        ]
        full_addresses = initial.geturl() == self._url(ADDRESSES)
        address_page_size = ADDRESS_PAGE_SIZE
        if full_addresses and self._phase is not None:
            # Keep every row and all ownership checks while avoiding unrelated serializers.
            filters.append(("fields", ",".join(INVENTORY_ADDRESS_FIELDS)))
            address_page_size = INVENTORY_ADDRESS_PAGE_SIZE
        page_size = address_page_size if full_addresses else PAGE_SIZE
        current = self._page_url(initial.path, filters, 0, page_size)
        expected_count: int | None = None
        records: list[Mapping[str, object]] = []
        seen: set[int] = set()
        pending: dict[int, Future[HttpResponse]] = {}
        for page_number in range(PAGE_LIMIT):
            try:
                cached = pending.pop(len(records), None)
                response = cached.result() if cached else self.request("GET", current)
                data = response.data
            except _ResponseTooLarge:
                if page_size == PAGE_SIZE:
                    raise
                for future in pending.values():
                    future.cancel()
                pending.clear()
                page_size = PAGE_SIZE
                current = self._page_url(initial.path, filters, len(records), page_size)
                data = self.request("GET", current).data
            if not isinstance(data, Mapping):
                raise NetBoxError("NetBox collection must be a paginated object")
            count, page = data.get("count"), data.get("results")
            if (
                not isinstance(count, int)
                or isinstance(count, bool)
                or count < 0
                or not isinstance(page, list)
                or len(page) > page_size
                or "next" not in data
                or (expected_count is not None and count != expected_count)
            ):
                raise NetBoxError("NetBox collection pagination is inconsistent")
            if count > RECORD_LIMIT or len(records) + len(page) > count:
                raise NetBoxError("NetBox collection exceeds its record count or limit")
            expected_count = count
            for record in page:
                if not isinstance(record, Mapping):
                    raise NetBoxError("NetBox collection must contain JSON objects")
                identity = record.get("id")
                if (
                    not isinstance(identity, int)
                    or isinstance(identity, bool)
                    or identity <= 0
                    or identity in seen
                ):
                    raise NetBoxError(
                        "NetBox collection object identity is inconsistent"
                    )
                seen.add(identity)
                records.append(record)
            following = data["next"]
            if following is None:
                if len(records) != expected_count:
                    raise NetBoxError("NetBox collection pagination is incomplete")
                return tuple(records)
            if not isinstance(following, str) or not page or len(records) >= count:
                raise NetBoxError("NetBox collection pagination is incomplete")
            current, page_size = self._following(
                following, initial.path, filters, len(records), page_size, len(page)
            )
            if page_size != address_page_size or len(page) != page_size:
                for future in pending.values():
                    future.cancel()
                pending.clear()
            elif not pending and count - len(records) > page_size:
                batch_size = min(ADDRESS_PAGE_WORKERS, PAGE_LIMIT - page_number - 1)
                stop = min(count, len(records) + batch_size * page_size)
                for offset in range(len(records), stop, page_size):
                    url = self._page_url(initial.path, filters, offset, page_size)
                    pending[offset] = executor.submit(self.request, "GET", url)
        raise NetBoxError("NetBox collection exceeds the page limit")

    def _page_url(
        self, path: str, filters: list[tuple[str, str]], offset: int, size: int
    ) -> str:
        """Build a GET URL for one page of the original collection.

        :param path: Validated API collection path on this NetBox instance.
        :param filters: Original query parameters excluding pagination.
        :param offset: Number of records already accepted from this collection.
        :param size: Maximum number of records requested in this page.
        :returns: Absolute URL with the original filters, limit and offset.
        """
        query = urllib.parse.urlencode([*filters, ("limit", size), ("offset", offset)])
        return self._origin + path + "?" + query

    def _following(
        self,
        following: str,
        path: str,
        filters: list[tuple[str, str]],
        offset: int,
        page_size: int,
        returned: int,
    ) -> tuple[str, int]:
        """Require contiguous pages with the original path and selection filters.

        :param following: Provider-supplied next page.
        :param path: Original collection path.
        :param filters: Original non-pagination query parameters.
        :param offset: Exact number of records already observed.
        :param page_size: Requested limit for the completed page.
        :param returned: Number of objects on that page.
        :returns: Validated next URL and the limit for that request.
        :raises NetBoxError: The next page changes or skips the selection.
        """
        target = self._url(following)
        parsed = urllib.parse.urlsplit(target)
        values = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        selected = [(key, value) for key, value in values if key not in PAGINATION_KEYS]
        offsets = [value for key, value in values if key == "offset"]
        limits = [value for key, value in values if key == "limit"]
        if (
            parsed.path != path
            or sorted(selected) != sorted(filters)
            or offsets != [str(offset)]
        ):
            raise NetBoxError("NetBox collection pagination changes the selection")
        if limits == [str(page_size)]:
            return target, page_size
        if PAGE_SIZE <= returned < page_size and limits == [str(returned)]:
            # A provider cap matched the received window. Resume at the standard size.
            return self._page_url(path, filters, offset, PAGE_SIZE), PAGE_SIZE
        raise NetBoxError("NetBox collection pagination changes the selection")
