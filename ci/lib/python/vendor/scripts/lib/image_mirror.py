"""Mirror immutable image sets with complete independent registry read-back.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import base64
import json
import platform
import re
import tempfile
import time
import urllib.parse
from collections.abc import Iterator, Mapping, MutableMapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from scripts.lib.toolbox.toolbox_gates import SHA256
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command

from .diagnostics import warning_count
from .http_api import decode_json
from .project_config import IMMUTABLE_IMAGE
from .registry_account import (
    HARBOR_PROJECTS_PATH,
    bounded_request,
    registry_credential,
    registry_repository,
    verify_registry_account,
    verify_registry_accounts,
)

MANIFEST_ABSENT: Final = re.compile(
    r"manifest unknown|MANIFEST_UNKNOWN|NAME_UNKNOWN|unknown: artifact [^\n]+ not found"
)
REGISTRY_CONFIG_KEY: Final = ".dockerconfigjson"
INSPECTION_WORKERS: Final = 4
IMAGE_TAG: Final = re.compile(r"[^\s@]+:[A-Za-z0-9_][A-Za-z0-9_.-]*")


@dataclass(frozen=True, slots=True)
class ImageMapping:
    """Bind a source and destination that must retain the same digest.

    :param source: Immutable source image reference.
    :param destination: Immutable destination image reference, with the same digest.
    """

    source: str
    destination: str


@dataclass(frozen=True, slots=True)
class ImageIdentity:
    """Retain the complete manifest membership observed by the registry client.

    :param digest: Requested manifest or index digest.
    :param manifests: Sorted child digest, operating system and architecture tuples.
    """

    digest: str
    manifests: tuple[tuple[str, str, str], ...]


def validate_mappings(mappings: Sequence[ImageMapping]) -> tuple[ImageMapping, ...]:
    """Reject mutable, conflicting or duplicate image mappings before I/O.

    :param mappings: Explicit operator-selected source and destination references.
    :returns: Validated mappings in their supplied order.
    :raises ValueError: Any reference or digest pairing is invalid or ambiguous.
    """
    result = tuple(mappings)
    if not result or len({item.destination for item in result}) != len(result):
        raise ValueError("image destinations must be nonempty and unique")
    for item in result:
        if (
            IMMUTABLE_IMAGE.fullmatch(item.source) is None
            or IMMUTABLE_IMAGE.fullmatch(item.destination) is None
            or item.source.rsplit("@", 1)[1] != item.destination.rsplit("@", 1)[1]
        ):
            raise ValueError("image mirror mappings must preserve immutable digests")
    return result


def inspect_image(
    image: str,
    registry_config: Path,
    *,
    timeout: int,
    execute: NativeRunner = run_command,
    allow_tag: bool = False,
) -> ImageIdentity:
    """Read every manifest from one immutable image through the native client.

    :param image: Immutable image reference to inspect.
    :param registry_config: Caller-owned registry authentication file.
    :param timeout: Maximum native command duration in seconds.
    :param execute: Bounded native executor, replaceable by the existing harness.
    :param allow_tag: Resolve an explicit tag to its observed immutable identity.
    :returns: Complete digest and manifest membership observed independently.
    :raises ValueError: The registry output or artifact identity differs.
    :raises NativeCommandError: The native registry read fails or times out.
    """
    immutable = IMMUTABLE_IMAGE.fullmatch(image) is not None
    if (
        not immutable and not (allow_tag and IMAGE_TAG.fullmatch(image))
    ) or timeout < 1:
        raise ValueError("immutable image and positive timeout are required")
    result = execute(
        (
            "oc",
            "image",
            "info",
            "--show-multiarch",
            "--output=json",
            "--registry-config=" + str(registry_config),
            image,
        ),
        timeout=timeout,
    )
    diagnostics = result.stdout + (result.stderr or "")
    if result.returncode:
        raise NativeCommandError(diagnostics, result.returncode)
    if warning_count(diagnostics):
        raise ValueError("image inspection produced warning-bearing evidence")
    document = decode_json(result.stdout.encode())
    records = document if isinstance(document, list) else [document]
    expected = image.rsplit("@", 1)[1] if immutable else None
    manifests = []
    for record in records:
        if not isinstance(record, Mapping):
            raise TypeError("registry manifest metadata is malformed")
        digest = record.get("digest")
        config = record.get("config")
        if expected is None:
            expected = record.get("listDigest") or digest
        if (
            record.get("listDigest", "") not in ("", expected)
            or (record.get("listDigest") or digest) != expected
            or not isinstance(digest, str)
            or SHA256.fullmatch(digest) is None
            or record.get("contentDigest") != digest
            or not isinstance(config, Mapping)
            or not isinstance(config.get("os"), str)
            or not isinstance(config.get("architecture"), str)
        ):
            raise ValueError(
                "registry manifest identity differs from the requested pin"
            )
        manifests.append((digest, str(config["os"]), str(config["architecture"])))
    if (
        not isinstance(expected, str)
        or SHA256.fullmatch(expected) is None
        or not manifests
        or len({item[0] for item in manifests}) != len(manifests)
    ):
        raise ValueError("registry manifest membership is empty or duplicated")
    return ImageIdentity(expected, tuple(sorted(manifests)))


def resolve_image_tag(
    image: str,
    registry_config: Path,
    *,
    timeout: int,
    execute: NativeRunner = run_command,
) -> str | None:
    """Resolve one registry tag, accepting only an explicit missing manifest as absence."""
    if IMAGE_TAG.fullmatch(image) is None:
        raise ValueError("registry lookup requires one tagged image")
    try:
        identity = inspect_image(
            image, registry_config, timeout=timeout, execute=execute, allow_tag=True
        )
    except NativeCommandError as error:
        if MANIFEST_ABSENT.search(error.output) is None:
            raise
        return None
    return image.rsplit(":", 1)[0] + "@" + identity.digest


def publish_image_tag(
    image: str,
    tag: str,
    registry_config: Path,
    *,
    timeout: int,
    execute: NativeRunner = run_command,
) -> None:
    """Publish a verified immutable image under a tag and independently read it back."""
    if IMMUTABLE_IMAGE.fullmatch(image) is None or not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9_.-]*", tag
    ):
        raise ValueError("immutable source and valid destination tag are required")
    destination = image.rsplit("@", 1)[0] + ":" + tag
    started = time.monotonic()
    source = inspect_image(image, registry_config, timeout=timeout, execute=execute)
    result = execute(
        (
            "oc",
            "image",
            "mirror",
            "--keep-manifest-list=true",
            "--filter-by-os=.*",
            "--registry-config=" + str(registry_config),
            image + "=" + destination,
        ),
        timeout=max(1, timeout - int(time.monotonic() - started)),
    )
    if result.returncode:
        raise NativeCommandError(result.stdout, result.returncode)
    if warning_count(result.stdout):
        raise ValueError("image tag publication produced warning-bearing evidence")
    observed = inspect_image(
        destination,
        registry_config,
        timeout=max(1, timeout - int(time.monotonic() - started)),
        execute=execute,
        allow_tag=True,
    )
    if observed != source:
        raise ValueError("published image tag differs from the verified image")


def remove_image_tag(
    image: str,
    tag: str,
    registry_config: Path,
    *,
    timeout: int,
    execute: NativeRunner = run_command,
) -> None:
    """Remove only this run's tag from its exact Harbor artifact and prove absence."""
    if IMMUTABLE_IMAGE.fullmatch(image) is None or not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9_.-]*", tag
    ):
        raise ValueError("immutable image and valid tag are required")
    started = time.monotonic()
    destination = image.rsplit("@", 1)[0] + ":" + tag
    current = resolve_image_tag(
        destination, registry_config, timeout=timeout, execute=execute
    )
    if current is None:
        return
    if current != image:
        raise ValueError("image tag changed before compensation")
    host, repository = registry_repository(image)
    project, separator, name = repository.partition("/")
    if not separator or not name:
        raise ValueError("Harbor tag removal requires a project and repository")
    encoded_name = urllib.parse.quote(urllib.parse.quote(name, safe=""), safe="")
    url = (
        "https://"
        + host
        + HARBOR_PROJECTS_PATH
        + "/"
        + urllib.parse.quote(project, safe="")
        + "/repositories/"
        + encoded_name
        + "/artifacts/"
        + urllib.parse.quote(image.rsplit("@", 1)[1], safe="")
        + "/tags/"
        + urllib.parse.quote(tag, safe="")
    )
    authorization = "Basic " + registry_credential(registry_config, host)[2]
    request = bounded_request(started + timeout)
    status, _, _ = request("DELETE", url, authorization)
    if status not in (200, 404):
        raise ValueError("Harbor tag-only removal failed")
    remaining = timeout - int(time.monotonic() - started)
    if (
        remaining < 1
        or resolve_image_tag(
            destination, registry_config, timeout=remaining, execute=execute
        )
        is not None
    ):
        raise ValueError("removed image tag absence was not verified")


def mirror_images(
    mappings: Sequence[ImageMapping],
    registry_config: Path,
    *,
    source_commit: str,
    timeout: int,
    account: str,
    expected_password: str | None = None,
    execute: NativeRunner = run_command,
) -> dict[str, object]:
    """Copy missing images and prove every original manifest remains identical.

    :param mappings: Explicit immutable mappings, preserving each source digest.
    :param registry_config: Existing caller-owned source/destination authentication.
    :param source_commit: Exact originating source commit for the publication receipt.
    :param timeout: Shared operation deadline in seconds, including registry read-back.
    :param account: Explicit or existing CI-configured Harbor account username.
    :param expected_password: Existing CI password; omitted for explicit native auth files.
    :param execute: Shared bounded native executor.
    :returns: Sanitized publication facts, timings and verified immutable identities.
    :raises ValueError: Inputs, warnings, membership or independent read-back differ.
    :raises NativeCommandError: A native registry operation fails or times out.
    """
    selected = validate_mappings(mappings)
    if not registry_config.is_file() or timeout < 1:
        raise ValueError(
            "readable registry configuration and positive timeout required"
        )
    if re.fullmatch(r"[0-9a-f]{40}", source_commit) is None:
        raise ValueError("exact source commit is required for image publication")
    started = time.monotonic()
    deadline = started + timeout

    def remaining() -> int:
        """Return the unchanged operation budget for the next native request."""
        seconds = int(deadline - time.monotonic())
        if seconds < 1:
            raise ValueError("image mirror deadline expired")
        return seconds

    def inspect(reference: str) -> ImageIdentity:
        """Read a selected reference within the one shared operation deadline."""
        return inspect_image(
            reference, registry_config, timeout=remaining(), execute=execute
        )

    def inspect_destination(reference: str) -> ImageIdentity | None:
        """Accept only a registry's explicit missing-manifest result as absence."""
        try:
            return inspect(reference)
        except NativeCommandError as error:
            if MANIFEST_ABSENT.search(error.output) is None:
                raise
            return None

    account_evidence = verify_registry_accounts(
        registry_config,
        tuple(item.destination for item in selected),
        account,
        timeout=remaining(),
        expected_password=expected_password,
    )
    client = decode_json(
        execute(
            ("oc", "version", "--client", "-o", "json"), timeout=remaining()
        ).stdout.encode()
    )

    with ThreadPoolExecutor(max_workers=INSPECTION_WORKERS) as workers:
        source_reads = tuple(workers.submit(inspect, item.source) for item in selected)
        destination_reads = tuple(
            workers.submit(inspect_destination, item.destination) for item in selected
        )
        sources = tuple(item.result() for item in source_reads)
        before = tuple(item.result() for item in destination_reads)
    missing = tuple(
        item
        for item, original, observed in zip(selected, sources, before, strict=True)
        if original != observed
    )
    copy_started = time.monotonic()
    if missing:
        result = execute(
            (
                "oc",
                "image",
                "mirror",
                "--keep-manifest-list=true",
                "--filter-by-os=.*",
                "--registry-config=" + str(registry_config),
                *(
                    item.source + "=" + item.destination.rsplit("@", 1)[0]
                    for item in missing
                ),
            ),
            timeout=remaining(),
        )
        if result.returncode:
            raise NativeCommandError(result.stdout, result.returncode)
        if warning_count(result.stdout):
            raise ValueError("image publication produced warning-bearing evidence")
    copy_seconds = time.monotonic() - copy_started
    with ThreadPoolExecutor(max_workers=INSPECTION_WORKERS) as workers:
        after = tuple(workers.map(inspect, (item.destination for item in selected)))
    if after != sources:
        raise ValueError(
            "mirrored image digest or complete manifest membership differs"
        )
    return {
        "schema_version": 1,
        "measurement_name": "required-image-mirror",
        "status": "passed",
        "source_commit": source_commit,
        "baseline_ref": None,
        "candidate_ref": source_commit,
        "environment": {
            "python": platform.python_version(),
            "system": platform.system(),
            "oc_client": client,
        },
        "observed_at": datetime.now(UTC).isoformat(),
        "sample_count": 1,
        "warmup_count": 0,
        "images": [
            {
                **asdict(item),
                "outcome": "no-op" if previous == original else "mirrored",
                "identity": asdict(original),
            }
            for item, original, previous in zip(selected, sources, before, strict=True)
        ],
        "account_preflight": account_evidence,
        "expected_password_checked": expected_password is not None,
        "metrics": {
            "image_count": {"value": len(selected), "unit": "images"},
            "mirror_count": {"value": len(missing), "unit": "images"},
            "copy_duration": {"value": copy_seconds, "unit": "seconds"},
            "total_duration": {"value": time.monotonic() - started, "unit": "seconds"},
        },
        "warnings": 0,
        "blocking_reasons": [],
    }


@contextmanager
def combined_registry_authentication(
    destination: Path, sources: Sequence[Path]
) -> Iterator[Path]:
    """Combine explicit native auth files without persisting their credentials.

    :param destination: Existing destination-registry authentication file.
    :param sources: Explicit additional source-registry authentication files.
    :yields: Original file when no sources are supplied, otherwise private merged file.
    :raises ValueError: A supplied authentication document is malformed.
    """
    if not sources:
        yield destination
        return
    auths = {}
    for path in (*sources, destination):
        document = decode_json(path.read_bytes())
        if not isinstance(document, Mapping) or not isinstance(
            document.get("auths"), Mapping
        ):
            raise TypeError("registry authentication requires an auths object")
        auths.update(document["auths"])
    with tempfile.TemporaryDirectory(prefix="image-source-auth-") as directory:
        path = Path(directory) / REGISTRY_CONFIG_KEY
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(json.dumps({"auths": auths}))
        yield path


def prepare_build_base(
    source_image: str,
    toolbox_image: str,
    registry_config: Path,
    *,
    source_commit: str,
    timeout: int,
    account: str,
    expected_password: str | None = None,
    execute: NativeRunner = run_command,
) -> tuple[str, dict[str, object]]:
    """Mirror the CI-selected immutable base into the existing build namespace.

    :param source_image: CI-selected immutable base reference; the single base pin.
    :param toolbox_image: Existing selected build destination; supplies registry/project.
    :param registry_config: Existing native registry authentication.
    :param source_commit: Exact source revision associated with the build.
    :param timeout: Shared mirror deadline in seconds.
    :param account: Existing configured Harbor username, selected by argument or CI.
    :param expected_password: Existing CI-selected password, never persisted.
    :param execute: Bounded native executor.
    :returns: Verified immutable base reference and its publication receipt.
    :raises ValueError: The selected base is not pinned by digest.
    :raises NativeCommandError: Registry publication or read-back fails.
    """
    if IMMUTABLE_IMAGE.fullmatch(source_image) is None:
        raise ValueError("the toolbox base image must pin an immutable digest")
    prefix = toolbox_image.rsplit("/", 1)[0]
    destination = (
        source_image
        if source_image.startswith(prefix + "/")
        else prefix + "/" + source_image
    )
    output_started = time.monotonic()
    output_account = verify_registry_account(
        registry_config,
        toolbox_image,
        account,
        timeout=timeout,
        expected_password=expected_password,
    )
    remaining = timeout - int(time.monotonic() - output_started)
    result = mirror_images(
        (ImageMapping(source_image, destination),),
        registry_config,
        source_commit=source_commit,
        timeout=remaining,
        account=account,
        expected_password=expected_password,
        execute=execute,
    )
    result["build_output_account"] = output_account
    return destination, result


@contextmanager
def registry_authentication(
    kubeconfig: Path | None,
    namespace: str,
    secret: str,
    *,
    execute: NativeRunner = run_command,
    identity: MutableMapping[str, str] | None = None,
) -> Iterator[Path]:
    """Expose the existing native pull Secret only in a private temporary file.

    :param kubeconfig: Explicit credential for the selected CI cluster.
    :param namespace: Namespace that already owns the pull Secret.
    :param secret: Existing Docker registry Secret name.
    :param execute: Shared bounded native executor.
    :param identity: Optional metadata-only native credential provenance output.
    :yields: Mode0600 authentication file, removed on every exit.
    :raises ValueError: The existing Secret type, data or authentication is invalid.
    :raises NativeCommandError: The native Secret read fails.
    """
    result = execute(
        (
            "oc",
            *(("--kubeconfig", str(kubeconfig)) if kubeconfig else ()),
            "-n",
            namespace,
            "get",
            "secret",
            secret,
            "-o",
            "json",
        ),
        timeout=30,
    )
    if result.returncode:
        raise NativeCommandError("registry Secret read failed", result.returncode)
    document = decode_json(result.stdout.encode())
    if (
        not isinstance(document, Mapping)
        or document.get("type") != "kubernetes.io/dockerconfigjson"
    ):
        raise ValueError("registry Secret is not a Docker authentication object")
    data = document.get("data")
    if not isinstance(data, Mapping) or not isinstance(
        data.get(REGISTRY_CONFIG_KEY), str
    ):
        raise TypeError("registry Secret authentication data is missing")
    content = base64.b64decode(str(data[REGISTRY_CONFIG_KEY]), validate=True)
    if identity is not None:
        metadata = document.get("metadata", {})
        observed = {
            "namespace": metadata.get("namespace"),
            "name": metadata.get("name"),
            "uid": metadata.get("uid"),
            "resource_version": metadata.get("resourceVersion"),
        }
        if (
            observed["namespace"] != namespace
            or observed["name"] != secret
            or any(
                not isinstance(value, str) or not value for value in observed.values()
            )
        ):
            raise ValueError("native registry Secret identity evidence is incomplete")
        identity.update({key: str(value) for key, value in observed.items()})
    credentials = decode_json(content)
    if not isinstance(credentials, Mapping) or not credentials.get("auths"):
        raise ValueError("registry Secret authentication configuration is empty")
    with tempfile.TemporaryDirectory(prefix="image-registry-auth-") as directory:
        path = Path(directory) / REGISTRY_CONFIG_KEY
        path.touch(mode=0o600, exist_ok=False)
        path.write_bytes(content)
        yield path


def registry_secret_identity(
    kubeconfig: Path | None,
    namespace: str,
    secret: str,
    *,
    execute: NativeRunner = run_command,
) -> dict[str, str]:
    """Read only the current selected Secret metadata for independent matching.

    :param kubeconfig: Explicit existing credential, or native service account.
    :param namespace: Operator-selected native namespace.
    :param secret: Operator-selected registry Secret.
    :param execute: Shared bounded native executor.
    :returns: Namespace, name, UID and resource version without credential contents.
    :raises ValueError: Current native object identity is incomplete or different.
    """
    projection = '{.metadata.namespace}{"\\t"}{.metadata.name}{"\\t"}{.metadata.uid}{"\\t"}{.metadata.resourceVersion}'
    result = execute(
        (
            "oc",
            *(("--kubeconfig", str(kubeconfig)) if kubeconfig else ()),
            "-n",
            namespace,
            "get",
            "secret",
            secret,
            "-o",
            "jsonpath=" + projection,
        ),
        timeout=30,
    )
    values = result.stdout.strip().split("\t")
    if len(values) != 4 or not all(values) or values[:2] != [namespace, secret]:
        raise ValueError("current registry Secret identity evidence is incomplete")
    return dict(
        zip(("namespace", "name", "uid", "resource_version"), values, strict=True)
    )


def write_report(output: Path, document: Mapping[str, object]) -> None:
    """Write machine facts and their concise human summary to the explicit path.

    :param output: Caller-selected evidence directory.
    :param document: Sanitized result returned by the mirror operation.
    """
    output.mkdir(parents=True, exist_ok=True)
    (output / "measurement.json").write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n"
    )
    images = document.get("images", [])
    rows = ["| Source | Destination | Result |", "| --- | --- | --- |"]
    if isinstance(images, list):
        rows.extend(
            f"| {item['source']} | {item['destination']} | {item['outcome']} |"
            for item in images
        )
    metrics = document.get("metrics", {})
    measurements = (
        [
            f"- {name}: {metric['value']} {metric['unit']}"
            for name, metric in metrics.items()
        ]
        if isinstance(metrics, Mapping)
        else []
    )
    blockers = document.get("blocking_reasons", [])
    (output / "report.md").write_text(
        "\n".join(
            [
                "# Required image mirror",
                "",
                "Status: " + str(document.get("status")),
                "",
                *rows,
                "",
                *measurements,
                "",
                "Blocking reasons: " + json.dumps(blockers),
                "",
            ]
        )
    )
