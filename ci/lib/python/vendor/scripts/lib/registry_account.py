"""Prove the selected Harbor account through the OCI registry protocol.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import base64
import hmac
import os
import re
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Final, cast

from scripts.lib.toolbox.toolbox_gates import SHA256
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import (
    CAPTURE_FAILED_EXIT,
    TIMEOUT_EXIT,
    NativeCommandError,
    run_command,
)

from .bounded_calls import bounded_results
from .http_api import (
    JSON_MEDIA_TYPE,
    REQUEST_TIMEOUT,
    TRANSIENT_ATTEMPTS,
    HttpApiError,
    HttpStream,
    decode_json,
    exchange,
    retry_transient,
)
from .project_config import IMMUTABLE_IMAGE, TRUST_BUNDLE_SETTING

RegistryRequest = Callable[..., tuple[int, Mapping[str, str], bytes]]
# Statuses of a refused login; harbor_project names the account in its error.
TOKEN_REFUSED: Final = (401, 403)
# Methods bounded_request may repeat; a POST is never repeated blindly.
REPEATABLE_METHODS: Final = frozenset({"GET", "HEAD"})
RETRY_AFTER_HEADER: Final = "retry-after"
DEFAULT_TLS_PORT: Final = "443"
# openssl s_client -showcerts prints " <depth> s:<subject>" for each certificate.
CERTIFICATE_SUBJECT: Final = re.compile(r"^\s*\d+ s:(.+)$", re.MULTILINE)
# A line openssl s_client prints only after the server sent a certificate: its
# verify callback's "depth=<n> <subject>", also when verification fails, or a
# chain subject. Without one, the TLS handshake never started.
CERTIFICATE_RECEIVED: Final = re.compile(r"^(depth=\d+ |\s*\d+ s:)", re.MULTILINE)
# CA file read by OpenSSL, the openssl command, Python's ssl module and Go
# programs such as oc and oc-mirror when it is set.
SSL_CERT_FILE_VARIABLE: Final = "SSL_CERT_FILE"
# Harbor project API (swagger.yaml in goharbor/harbor); harbor_project and
# image_mirror build their project URLs from it.
HARBOR_PROJECTS_PATH: Final = "/api/v2.0/projects"
# A release image is a multi-architecture index; accept index and single manifests.
MANIFEST_MEDIA_TYPES: Final = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)


class TrustSource(StrEnum):
    """CA store that verified a registry chain (verify_registry_trust)."""

    SYSTEM = "system"
    SYSTEM_AND_BUNDLE = "system-and-node-trust-bundle"


class _RegistryOpener:
    """Retain protocol status while reusing the bounded shared HTTP transport."""

    def __init__(self) -> None:
        """Initialize one request's observed status."""
        self.status = 0

    def __call__(
        self, request: urllib.request.Request, *, timeout: float
    ) -> HttpStream:
        """Return successful or challenged responses for explicit OCI handling.

        :param request: Shared transport request, including private authentication.
        :param timeout: Existing remaining operation budget.
        :returns: Response whose bounded read/close remains owned by exchange.
        """
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        self.status = response.status
        return cast(HttpStream, response)


def registry_repository(image: str) -> tuple[str, str]:
    """Resolve the actual selected registry and repository without tag or digest.

    :param image: Explicit destination image, tagged or immutable.
    :returns: Registry authority and repository path.
    :raises ValueError: The selected image has no registry/repository identity.
    """
    prefix = image.split("@", 1)[0]
    if ":" in prefix.rsplit("/", 1)[-1]:
        prefix = prefix.rsplit(":", 1)[0]
    host, separator, repository = prefix.partition("/")
    if not separator or not host or not repository:
        raise ValueError("account preflight requires the selected registry/repository")
    return host, repository


def verify_registry_accounts(
    registry_config: Path,
    images: Sequence[str],
    account: str,
    *,
    timeout: int,
    expected_password: str | None = None,
) -> list[dict[str, object]]:
    """Prove each selected repository once using the actual selected credentials.

    :param registry_config: Native selected registry authentication file.
    :param images: Explicit selected immutable destination images.
    :param account: Configured account required by the caller.
    :param timeout: One shared native account-preflight budget.
    :param expected_password: Existing CI value, when selection comes from CI.
    :returns: Independent account evidence for each distinct repository.
    """
    deadline = time.monotonic() + timeout
    seen = set()
    proofs = []
    for image in images:
        repository = registry_repository(image)
        if repository not in seen:
            proofs.append(
                verify_registry_account(
                    registry_config,
                    image,
                    account,
                    timeout=int(deadline - time.monotonic()),
                    expected_password=expected_password,
                )
            )
            seen.add(repository)
    return proofs


def validate_account_proofs(
    images: Sequence[str],
    proofs: object,
    account: str,
    password_checked: object,
) -> None:
    """Validate the native account facts used by both mirror and Secret consumers.

    :param images: Actual destination images the consumer will use.
    :param proofs: Native provider account evidence collection.
    :param account: Explicit configured account required by the consumer.
    :param password_checked: Producer's declared CI-password comparison result.
    :raises ValueError: Account, repository or authenticated permission facts differ.
    :raises TypeError: Native provider evidence is incomplete or malformed.
    """
    if not isinstance(password_checked, bool) or not isinstance(proofs, list):
        raise TypeError("native report lacks configured credential binding evidence")
    for image in images:
        host, repository = registry_repository(image)
        matching = [
            item
            for item in proofs
            if isinstance(item, Mapping)
            and item.get("registry") == host
            and item.get("repository") == repository
        ]
        if len(matching) != 1 or any(
            matching[0].get(key) != expected
            for key, expected in {
                "status": "passed",
                "account": account,
                "token_subject_matches": True,
                "pull_granted": True,
                "push_granted": True,
                "pull_authenticated": True,
                "push_authenticated": True,
                "upload_absent": True,
                "expected_password_checked": password_checked,
            }.items()
        ):
            raise ValueError("native registry account permission evidence differs")


def registry_credential(registry_config: Path, host: str) -> tuple[str, str, str]:
    """Return the username, password and Basic value of the entry for one host.

    :param registry_config: Docker authentication file with an auths object.
    :param host: Registry authority the entry must name.
    :returns: Username, password and base64 Basic value, kept in memory only.
    :raises TypeError: The auths object or the entry fields are incomplete.
    :raises ValueError: Not exactly one entry names host, or its fields conflict.
    """
    document = decode_json(registry_config.read_bytes())
    auths = document.get("auths", {}) if isinstance(document, Mapping) else {}
    if not isinstance(auths, Mapping):
        raise TypeError("registry authentication requires an auths object")
    matches = [
        value
        for key, value in auths.items()
        if urllib.parse.urlsplit(key if "://" in key else "https://" + key).netloc
        == host
    ]
    if len(matches) != 1 or not isinstance(matches[0], Mapping):
        raise ValueError("selected registry requires one existing authentication entry")
    credential = matches[0]
    if credential.get("auth"):
        basic = str(credential["auth"])
        username, password = (
            base64.b64decode(basic, validate=True).decode().split(":", 1)
        )
        if (
            credential.get("username", username) != username
            or credential.get("password", password) != password
        ):
            raise ValueError("registry authentication contains conflicting credentials")
    else:
        username, password = credential.get("username"), credential.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            raise TypeError("registry account credentials are incomplete")
        basic = base64.b64encode((username + ":" + password).encode()).decode()
    return username, password, basic


def bounded_request(deadline: float, *, attempts: int = 1) -> RegistryRequest:
    """Return a registry request function that spends one monotonic deadline.

    A cleanup request gets a full REQUEST_TIMEOUT so it still runs after the
    deadline. A payload is sent as a JSON body with Content-Type
    application/json; the project create of harbor_project uses it. With
    attempts above 1, a GET or HEAD that answers a transient status or fails in
    transport is repeated by http_api.retry_transient; other methods run once.

    :param deadline: time.monotonic() value at which the budget ends.
    :param attempts: Total attempts of a GET or HEAD; 1 repeats nothing.
    :returns: Function returning status, lower-case headers and body.
    """

    def request(
        method: str,
        url: str,
        authorization: str = "",
        *,
        cleaning: bool = False,
        accept: str = "",
        payload: object | None = None,
    ) -> tuple[int, Mapping[str, str], bytes]:
        """Keep authentication private and spend one bounded operation budget."""
        sent: dict[str, str] = {}
        if authorization:
            sent["Authorization"] = authorization
        if accept:
            sent["Accept"] = accept
        if payload is not None:
            sent["Content-Type"] = JSON_MEDIA_TYPE

        def once() -> tuple[int, str | None, tuple[int, Mapping[str, str], bytes]]:
            """Send the request once and return its status and Retry-After."""
            budget = (
                REQUEST_TIMEOUT
                if cleaning
                else min(REQUEST_TIMEOUT, deadline - time.monotonic())
            )
            opener = _RegistryOpener()
            raw, observed = exchange(
                method, url, payload, sent, timeout=budget, opener=opener
            )
            answer = (opener.status, observed, raw)
            return opener.status, observed.get(RETRY_AFTER_HEADER), answer

        if cleaning or method not in REPEATABLE_METHODS:
            return once()[2]
        return retry_transient(once, attempts=attempts, deadline=deadline)

    return request


def token_realm(request: RegistryRequest, origin: str) -> tuple[str, str]:
    """Read the registry's OCI Bearer challenge.

    :param request: Bounded request function from bounded_request.
    :param origin: https://<registry host>.
    :returns: Token realm URL and service name.
    :raises ValueError: No Bearer challenge, or the realm is on another authority.
    """
    status, headers, _ = request("GET", origin + "/v2/")
    challenge = headers.get("www-authenticate", "")
    if status != 401 or not challenge.startswith("Bearer "):
        raise ValueError("selected registry did not return its OCI Bearer challenge")
    parameters = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = parameters.get("realm", "")
    if urllib.parse.urlsplit(realm)[:2] != urllib.parse.urlsplit(origin)[:2]:
        raise ValueError(
            "registry authentication realm differs from selected authority"
        )
    return realm, parameters.get("service", "")


def request_token(
    request: RegistryRequest,
    realm: str,
    service: str,
    repository: str,
    actions: Sequence[str],
    account: str = "",
    basic: str = "",
) -> tuple[int, str, Mapping[str, object]]:
    """Request one repository-scoped token; without basic the request is anonymous.

    :param request: Bounded request function from bounded_request.
    :param realm: Token realm from token_realm.
    :param service: Token service from token_realm.
    :param repository: Repository path the scope names.
    :param actions: Scope actions, such as ("pull",) or ("pull", "push").
    :param account: Account query parameter; omitted when empty.
    :param basic: base64 Basic value; omitted when empty.
    :returns: HTTP status, token and JWT claims. Token and claims are empty
        unless the status is 200; claims are empty when they are not an object.
    :raises TypeError: A 200 response has no token.
    :raises ValueError: The token is not a JWT.
    """
    fields = {
        "service": service,
        "scope": "repository:" + repository + ":" + ",".join(actions),
    }
    if account:
        fields["account"] = account
    status, _, raw = request(
        "GET",
        realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(fields),
        "Basic " + basic if basic else "",
    )
    if status != 200:
        return status, "", {}
    token_document = decode_json(raw)
    if not isinstance(token_document, Mapping):
        raise TypeError("registry token response is not an object")
    token = token_document.get("token") or token_document.get("access_token")
    if not isinstance(token, str):
        raise TypeError("registry token response is incomplete")
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("registry token does not expose its account identity")
    payload = parts[1]
    claims = decode_json(
        base64.b64decode(
            payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True
        )
    )
    return status, token, claims if isinstance(claims, Mapping) else {}


def granted_actions(claims: Mapping[str, object], repository: str) -> set[str]:
    """Return the actions a token grants on one repository.

    :param claims: JWT claims from request_token.
    :param repository: Repository path.
    :returns: Granted actions, such as {"pull", "push"}.
    """
    access = claims.get("access", [])
    return {
        action
        for item in (access if isinstance(access, list) else [])
        if isinstance(item, Mapping)
        and item.get("type") == "repository"
        and item.get("name") == repository
        for action in item.get("actions", [])
    }


def repository_url(origin: str, repository: str) -> str:
    """Return the OCI distribution URL of one repository.

    :param origin: https://<registry host>.
    :param repository: Repository path.
    :returns: <origin>/v2/<quoted repository>.
    """
    return origin + "/v2/" + urllib.parse.quote(repository, safe="/")


def _probe_upload(
    request: RegistryRequest, origin: str, path: str, authorization: str
) -> None:
    """Open one blob upload session, delete it and prove it is gone.

    :param request: Bounded request function from bounded_request.
    :param origin: https://<registry host>.
    :param path: Repository URL from repository_url.
    :param authorization: Bearer authorization with push.
    :raises HttpApiError: Creation or cleanup fails.
    :raises ValueError: The session is on another authority or still exists.
    """
    location = ""
    try:
        status, headers, _ = request("POST", path + "/blobs/uploads/", authorization)
        if status != 202 or not headers.get("location"):
            raise HttpApiError(
                "authenticated repository upload creation failed", status=status
            )
        selected_location = urllib.parse.urljoin(origin, headers["location"])
        if (
            urllib.parse.urlsplit(selected_location)[:2]
            != urllib.parse.urlsplit(origin)[:2]
        ):
            raise ValueError("upload cleanup authority differs from selected registry")
        location = selected_location
        status, _, _ = request("DELETE", location, authorization, cleaning=True)
        if status != 204:
            raise HttpApiError(
                "registry account probe upload cleanup failed", status=status
            )
        status, _, _ = request("GET", location, authorization, cleaning=True)
        if status != 404:
            raise ValueError("registry account probe upload absence was not verified")
        location = ""
    finally:
        if location:
            status, _, _ = request("DELETE", location, authorization, cleaning=True)
            if status not in (204, 404):
                raise HttpApiError(
                    "registry account probe cleanup incomplete", status=status
                )


def verify_registry_account(
    registry_config: Path,
    image: str,
    account: str,
    *,
    timeout: int,
    expected_password: str | None = None,
    probe_upload: bool = True,
) -> dict[str, object]:
    """Authenticate the configured account and prove repository pull/push access.

    :param registry_config: Existing native Docker authentication file.
    :param image: Actual intended destination, including the build output repository.
    :param account: Explicit account or existing CI-configured Harbor username.
    :param timeout: Shared operation budget in seconds.
    :param expected_password: Existing CI-selected password, kept only in memory.
    :param probe_upload: Open and delete one blob upload session to prove push;
        False proves push by the token grant only and writes nothing.
    :returns: Sanitized identity, permission and upload cleanup evidence;
        push_authenticated is True only when the upload was probed.
    :raises ValueError: Principal, token grant or registry evidence differs.
    :raises HttpApiError: A registry request or required cleanup fails.
    """
    if not account or timeout < 1:
        raise ValueError("configured Harbor account and positive deadline are required")
    host, repository = registry_repository(image)
    origin = "https://" + host
    username, password, basic = registry_credential(registry_config, host)
    if username != account or not password:
        raise ValueError(
            "registry credential differs from the configured Harbor account"
        )
    if expected_password is not None and not hmac.compare_digest(
        password.encode(), expected_password.encode()
    ):
        raise ValueError(
            "registry credential differs from the configured Harbor CI password"
        )
    started = time.monotonic()
    request = bounded_request(started + timeout)
    realm, service = token_realm(request, origin)
    status, token, claims = request_token(
        request, realm, service, repository, ("pull", "push"), account, basic
    )
    if status != 200:
        raise HttpApiError(
            "Harbor registry account token authentication failed", status=status
        )
    if claims.get("sub") != account:
        raise ValueError("registry token principal differs from the configured account")
    if not {"pull", "push"} <= granted_actions(claims, repository):
        raise ValueError(
            "configured Harbor account lacks intended repository pull/push grants"
        )
    authorization = "Bearer " + token
    path = repository_url(origin, repository)
    status, _, _ = request("GET", path + "/tags/list?n=1", authorization)
    if status not in (200, 404):
        raise HttpApiError("authenticated repository read failed", status=status)
    repository_present = status == 200
    if probe_upload:
        _probe_upload(request, origin, path, authorization)
    return {
        "status": "passed",
        "account": account,
        "registry": host,
        "repository": repository,
        "token_subject_matches": True,
        "pull_granted": True,
        "push_granted": True,
        "pull_authenticated": True,
        "push_authenticated": probe_upload,
        "repository_present": repository_present,
        "upload_absent": True,
        "expected_password_checked": expected_password is not None,
        "duration_seconds": time.monotonic() - started,
    }


def verify_registry_pull(
    registry_config: Path, image: str, *, timeout: int
) -> dict[str, object]:
    """Authenticate the config's entry for a digest-pinned image and read its manifest.

    A public repository also issues tokens without credentials, so the token
    principal must equal the entry's username; anonymous_token_subject is the
    matching negative check.

    :param registry_config: Docker authentication file, such as an OpenShift
        pull secret.
    :param image: Digest-pinned image, such as OPENSHIFT_RELEASE_IMAGE.
    :param timeout: Shared operation budget in seconds.
    :returns: Registry, repository, digest and the checks that passed; no
        username or password.
    :raises ValueError: The image is not digest-pinned, or the principal differs.
    :raises HttpApiError: Token authentication or the manifest read fails.
    """
    digest = image.partition("@")[2]
    if not IMMUTABLE_IMAGE.fullmatch(image) or timeout < 1:
        raise ValueError("a sha256-pinned image and positive deadline are required")
    host, repository = registry_repository(image)
    started = time.monotonic()
    result = verify_registry_digests(
        registry_config,
        host + "/" + repository,
        (digest,),
        timeout=timeout,
        concurrency=1,
    )
    if result["missing"]:
        raise HttpApiError("authenticated manifest read by digest failed", status=404)
    return {
        "status": "passed",
        "registry": host,
        "repository": repository,
        "digest": digest,
        "token_subject_matches": True,
        "manifest_digest_matches": True,
        "duration_seconds": time.monotonic() - started,
    }


def verify_registry_digests(
    registry_config: Path | None,
    repository: str,
    digests: Sequence[str],
    *,
    timeout: int,
    concurrency: int,
) -> dict[str, object]:
    """Report which manifests of one repository are present, read by digest.

    One pull token is requested for the repository with the config's entry for
    its host; the token principal must be that entry's user. Without a config
    the token request is anonymous and the token must grant pull, as it does
    for a public Harbor project. Each digest is then read with
    HEAD /v2/<path>/manifests/<digest>. A transient answer of the token
    request or a read is repeated, TRANSIENT_ATTEMPTS attempts in all.

    :param registry_config: Docker authentication file with an entry for the
        host, or None for an anonymous read.
    :param repository: <host>/<path>, without tag or digest.
    :param digests: sha256 digests to read; a repeated digest is read once.
    :param timeout: One budget in seconds for the token and every read.
    :param concurrency: Maximum reads in flight at the same time.
    :returns: registry, repository, sorted present and missing digests and
        duration_seconds; no credentials.
    :raises ValueError: An input is invalid, the entry is incomplete, the token
        principal differs, an anonymous token grants no pull, or the deadline
        is reached.
    :raises HttpApiError: The token request or a read returns a status other
        than 200 or 404, or a 200 names another digest.
    """
    wanted = tuple(dict.fromkeys(digests))
    if (
        timeout < 1
        or concurrency < 1
        or not wanted
        or any(SHA256.fullmatch(digest) is None for digest in wanted)
    ):
        raise ValueError(
            "sha256 digests, a positive deadline and a positive concurrency are required"
        )
    host, path = registry_repository(repository)
    if host + "/" + path != repository:
        raise ValueError("repository must be <host>/<path> without tag or digest")
    origin = "https://" + host
    username = password = basic = ""
    if registry_config is not None:
        username, password, basic = registry_credential(registry_config, host)
        if not username or not password:
            raise ValueError("registry entry credentials are incomplete")
    started = time.monotonic()
    deadline = started + timeout
    request = bounded_request(deadline, attempts=TRANSIENT_ATTEMPTS)
    realm, service = token_realm(request, origin)
    status, token, claims = request_token(
        request, realm, service, path, ("pull",), username, basic
    )
    if status != 200:
        raise HttpApiError("registry pull token authentication failed", status=status)
    if registry_config is None and "pull" not in granted_actions(claims, path):
        raise ValueError("anonymous pull is not granted on " + repository)
    if registry_config is not None and claims.get("sub") != username:
        raise ValueError("registry token principal differs from the configured entry")
    manifests = repository_url(origin, path) + "/manifests/"
    authorization = "Bearer " + token

    def present(digest: str) -> bool:
        """Read one manifest by digest; False only for HTTP 404."""
        if time.monotonic() >= deadline:
            raise ValueError("registry digest read reached its deadline")
        status, headers, _ = request(
            "HEAD", manifests + digest, authorization, accept=MANIFEST_MEDIA_TYPES
        )
        if status == 404:
            return False
        if status != 200 or headers.get("docker-content-digest") != digest:
            raise HttpApiError(
                "authenticated manifest read by digest failed", status=status
            )
        return True

    observed = dict(bounded_results(present, wanted, concurrency))
    return {
        "registry": host,
        "repository": path,
        "present": sorted(digest for digest, found in observed.items() if found),
        "missing": sorted(digest for digest, found in observed.items() if not found),
        "duration_seconds": time.monotonic() - started,
    }


def _openssl_result(
    execute: NativeRunner, command: Sequence[str], timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run one openssl s_client call and return its exit code and output.

    run_command raises NativeCommandError for a nonzero exit; that exit is
    returned as a result so the caller can try the trust bundle.

    :raises NativeCommandError: The call timed out or its output was not captured.
    """
    try:
        return execute(command, input_text="", timeout=timeout)
    except NativeCommandError as error:
        if error.returncode in (TIMEOUT_EXIT, CAPTURE_FAILED_EXIT):
            raise
        return subprocess.CompletedProcess(command, error.returncode, error.capture)


@contextmanager
def node_trust_store(trust_bundle: Path) -> Iterator[Path]:
    """Yield a private CA file: the system trust store plus trust_bundle.

    :param trust_bundle: PEM bundle the nodes also trust (NODE_TRUST_BUNDLE_FILE).
    :yields: The combined file, removed when the context exits.
    """
    paths = ssl.get_default_verify_paths()
    # cafile is SSL_CERT_FILE, or the compiled default, when that file exists.
    system_store = paths.cafile or paths.openssl_cafile
    with tempfile.TemporaryDirectory(prefix="registry-trust-") as directory:
        combined = Path(directory) / "ca.pem"
        combined.write_bytes(
            Path(system_store).read_bytes() + b"\n" + trust_bundle.read_bytes()
        )
        yield combined


@contextmanager
def node_trust_environment(trust_bundle: Path | None) -> Iterator[None]:
    """Make every HTTPS client trust what the nodes trust, inside the context.

    SSL_CERT_FILE names node_trust_store's file for this process and the
    commands it starts (oc, oc-mirror). urllib's default opener holds the SSL
    context it built on first use, so it is rebuilt on entry and again on
    exit, after SSL_CERT_FILE is restored. Without trust_bundle nothing
    changes. The openssl trust check must run outside: it reads SSL_CERT_FILE
    too, so it could not tell the system store from the bundle.

    Precondition: SSL_CERT_FILE and urllib's default opener are process-wide,
    so no other thread may make an HTTPS call while the context is entered or
    exited. Threads started inside it, such as the digest reads, use the
    opener installed on entry.

    :param trust_bundle: NODE_TRUST_BUNDLE_FILE, or None.
    """
    if trust_bundle is None:
        yield
        return
    previous = os.environ.get(SSL_CERT_FILE_VARIABLE)
    with node_trust_store(trust_bundle) as combined:
        os.environ[SSL_CERT_FILE_VARIABLE] = str(combined)
        try:
            urllib.request.install_opener(urllib.request.build_opener())
            yield
        finally:
            if previous is None:
                os.environ.pop(SSL_CERT_FILE_VARIABLE, None)
            else:
                os.environ[SSL_CERT_FILE_VARIABLE] = previous
            urllib.request.install_opener(urllib.request.build_opener())


def verify_registry_trust(
    registry: str,
    *,
    trust_bundle: Path | None,
    timeout: int,
    execute: NativeRunner = run_command,
) -> dict[str, object]:
    """Verify a registry's certificate chain the way cluster nodes trust it.

    The chain is verified against the system trust store first. Only when that
    fails and trust_bundle is set, it is verified again against the system
    store plus the bundle.

    :param registry: Registry authority, <host> or <host>:<port>.
    :param trust_bundle: Optional PEM bundle the nodes also trust
        (NODE_TRUST_BUNDLE_FILE).
    :param timeout: Budget in seconds for each openssl call.
    :param execute: Native command runner; tests replace it.
    :returns: registry, verifiedBy (system or system-and-node-trust-bundle) and
        chain, the certificate subjects leaf first.
    :raises ValueError: The registry is unreachable (openssl received no
        certificate), the chain does not verify, or openssl printed no chain.
    :raises NativeCommandError: openssl timed out or its output was not captured.
    """
    host, _, port = registry.partition(":")
    if not host or timeout < 1:
        raise ValueError("a registry host and a positive deadline are required")
    command = (
        "openssl",
        "s_client",
        "-connect",
        host + ":" + (port or DEFAULT_TLS_PORT),
        "-servername",
        host,
        "-showcerts",
        "-verify_return_error",
    )
    result = _openssl_result(execute, command, timeout)
    verified_by = TrustSource.SYSTEM
    if result.returncode:
        if CERTIFICATE_RECEIVED.search(result.stdout) is None:
            raise ValueError(
                "registry "
                + command[3]
                + " is unreachable: openssl received no certificate"
            )
        if trust_bundle is None:
            raise ValueError(
                "registry certificate chain does not verify against the system "
                "trust store"
            )
        with node_trust_store(trust_bundle) as combined:
            result = _openssl_result(
                execute, (*command, "-CAfile", str(combined)), timeout
            )
        if result.returncode:
            raise ValueError(
                "registry certificate chain does not verify against the system "
                "trust store plus " + TRUST_BUNDLE_SETTING
            )
        verified_by = TrustSource.SYSTEM_AND_BUNDLE
    chain = [subject.strip() for subject in CERTIFICATE_SUBJECT.findall(result.stdout)]
    if not chain:
        raise ValueError("openssl reported no certificate chain for the registry")
    return {"registry": registry, "verifiedBy": verified_by, "chain": chain}


def anonymous_token_subject(
    image: str, actions: Sequence[str], *, timeout: int
) -> tuple[int, object]:
    """Request a token for the image's repository without credentials.

    :param image: Image whose registry and repository the scope names.
    :param actions: Scope actions.
    :param timeout: Operation budget in seconds.
    :returns: HTTP status and the token principal; None unless the status is 200.
    :raises ValueError: The registry has no Bearer challenge on its authority.
    """
    host, repository = registry_repository(image)
    request = bounded_request(time.monotonic() + timeout)
    realm, service = token_realm(request, "https://" + host)
    status, _, claims = request_token(request, realm, service, repository, actions)
    return status, claims.get("sub")
