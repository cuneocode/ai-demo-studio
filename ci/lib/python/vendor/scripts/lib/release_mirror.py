"""Push the pinned OpenShift release into the Harbor mirror and check it is complete.

The push (release.mirror.scheduled) logs in with the CI Harbor account,
creates the public mirror project when it is missing (harbor_project), runs
the oc-mirror plugin v2 in mirror-to-mirror mode and passes only on its own
read-back. The check (release.mirror.complete) only reads Harbor, without a
credential as the nodes do, and proves that every image of
OPENSHIFT_RELEASE_IMAGE is present by digest. Steps M1 to M11, V1 to V7 and
decision DEC-30 are defined in docs/exec-plans/active/release-image-mirror.md.

The CI account's registry entry is written at run time into a private
temporary directory and removed when the run ends.

Every value comes from CI settings registered in
scripts/lib/bash/core/constants.bash and written by scripts/bootstrap_civars.sh.
"""

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Final

from jsonschema import Draft202012Validator

from scripts.lib.smoke.smoke_contract import (
    EVIDENCE_SCAN_TIMEOUT,
    JOB_FINISH_MARGIN,
    JOB_TIMEOUT,
    RELEASE_MIRROR_JOB,
    RELEASE_MIRROR_SCHEDULED_JOB,
)
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_output import NativeRunner, sanitized_tail
from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

from .deployment_spec import load_schema
from .harbor_project import HarborLogin, ensure_public_project, harbor_project
from .http_api import HttpApiError
from .image_mirror import combined_registry_authentication
from .native_job import (
    ERROR_TEXT_MAX_CHARS,
    error_reason,
    private_registered_output,
    registered_job,
    write_registered_record,
)
from .project_config import (
    CHANNEL_SETTING,
    CONCURRENCY_SETTING,
    DIGEST_SOURCES_SETTING,
    HARBOR_PASSWORD,
    HARBOR_USERNAME,
    IMMUTABLE_IMAGE,
    MIRROR_SETTING,
    OPENSHIFT_PULL_SECRET,
    OPENSHIFT_RELEASE_IMAGE,
    TIMEOUT_SETTING,
    TRUST_BUNDLE_SETTING,
    VERSION_SETTING,
    ci_key,
    positive_integer,
    project_name,
    read_yaml_documents,
    required_env,
    required_file,
    required_positive_integer,
)
from .registry_account import (
    TrustSource,
    node_trust_environment,
    registry_credential,
    registry_repository,
    verify_registry_digests,
    verify_registry_trust,
)

RELEASE_MIRROR_RECEIPT: Final = "reports/release-mirror/receipt.json"
RELEASE_MIRROR_PUSH_RECORD: Final = "reports/release-mirror/push.json"
RELEASE_MIRROR_WORKSPACE: Final = ".release-mirror"
RECEIPT_SCHEMA: Final = "inventory/ci/release-mirror.schema.json"
PUSH_RECORD_SCHEMA: Final = "inventory/ci/release-mirror-push.schema.json"
SCHEMA_VERSION: Final = "1.0.0"
CHECK_GATE: Final = "release.mirror.complete"
PUSH_GATE: Final = "release.mirror.pushed"


class Mode(StrEnum):
    """Release mirror mode: the --mode value and the plan's mode field."""

    CHECK = "check"
    PUSH = "push"


class RunStatus(StrEnum):
    """Status of a push record or a check receipt, or of a push plan."""

    PASSED = "passed"
    FAILED = "failed"
    PLANNED = "planned"


class StepStatus(StrEnum):
    """Status of one push step."""

    OK = "ok"
    FAILED = "failed"


class PushStep(StrEnum):
    """Push step names, in run order, as printed in release-mirror-step lines."""

    VERSION = "version"
    TRUST = "trust"
    PROJECT = "project"
    IMAGESET = "imageset-config"
    AUTH = "auth"
    DRY_RUN = "dry-run"
    PUSH = "push"
    MAPPING = "mapping-read-back"
    GENERATED = "generated-set"
    CHECK = "check"


PUSH_STEPS: Final = tuple(PushStep)
SCHEDULE_HINT: Final = "start the pipeline schedule that runs release.mirror.scheduled"
# Job-log line prefixes of a failed run, written by the push and the check.
FAILED_LINE: Final = "release-mirror-failed "
MISSING_LINE: Final = "release-mirror-missing "
# Note on an error re-raised after the registered smoke record is written.
SMOKE_RECORD_WRITTEN: Final = "release-mirror smoke record written"
MIRROR_SOURCE_POLICY: Final = "NeverContactSource"
IDMS_NAME: Final = "release-mirror"
IDMS_ACCESS_FILE: Final = "release-mirror-idms.json"
# Registry configuration of the check: no entry, so every read is anonymous.
MIRROR_ACCESS_FILE: Final = "release-mirror-auth.json"
# Prefix of the check's private IDMS and registry configuration directory.
CHECK_SCRATCH_PREFIX: Final = "release-mirror-check-"
# The CI Harbor account's entry for the mirror host, merged into the push file.
PUSH_LOGIN_FILE: Final = "push-login.json"

# oc-mirror workspace layout (oc-mirror release-4.22, internal/pkg/cli/const.go).
IMAGESET_CONFIG_FILE: Final = "imageset-config.yaml"
CACHE_DIRECTORY: Final = "cache"
WORKING_DIRECTORY: Final = "working-dir"
LOGS_DIRECTORY: Final = WORKING_DIRECTORY + "/logs"
CLUSTER_RESOURCES_DIRECTORY: Final = WORKING_DIRECTORY + "/cluster-resources"
MAPPING_FILE: Final = WORKING_DIRECTORY + "/dry-run/mapping.txt"
GENERATED_IDMS_FILE: Final = CLUSTER_RESOURCES_DIRECTORY + "/idms-oc-mirror.yaml"
OC_MIRROR_LOG_FILE: Final = "oc-mirror.log"
OC_MIRROR_UMASK: Final = 0o022
DOCKER_TRANSPORT: Final = "docker://"
VERSION_OUTPUT_MAX_CHARS: Final = 200
# The version line oc-mirror's root command logs before every subcommand runs,
# version included (oc-mirror release-4.22, internal/pkg/cli/executor.go,
# PersistentPreRunE: "environment version: %s" of GitVersion).
OC_MIRROR_VERSION_LINE: Final = re.compile(r"environment version: (\S+)")
# oc output kept in a failed payload read's reason: half of error_reason's
# bound, so the cut reason still ends with the end of oc's output.
OC_ERROR_TAIL_CHARS: Final = ERROR_TEXT_MAX_CHARS // 2
# Seed of absent_digest, the digest the push's mapping read-back and the
# check's component read must report missing (negative path); hashed with the
# source commit, so no image can have it.
ABSENT_DIGEST_SEED: Final = "release-mirror-absent:"
PLATFORM_CHANNEL: Final = re.compile(r"[a-z0-9][a-z0-9.-]*")
RELEASE_VERSION: Final = re.compile(r"\d+\.\d+\.\d+")


class ReleaseMirrorInputError(ValueError):
    """A setting or credential file is missing or malformed (exit 2)."""


class ReleaseMirrorCheckError(RuntimeError):
    """A trust, project, oc-mirror, read or read-back check failed (exit 78).

    :param message: What failed, without credentials.
    :param missing: <mirror repository>@<digest> references not present.
    :param absent_refused: The read that failed had Harbor report the absent
        digest of probed_missing_references missing (negative path held).
    """

    def __init__(
        self,
        message: str,
        missing: Sequence[str] = (),
        *,
        absent_refused: bool = False,
    ) -> None:
        """Keep the failure, the missing references and the probe outcome."""
        super().__init__(message)
        self.missing = tuple(missing)
        self.absent_refused = absent_refused


@dataclass(frozen=True, slots=True)
class DigestSource:
    """One source repository and the mirror repository that replaces it."""

    source: str
    mirror: str


@dataclass(frozen=True, slots=True)
class ReleasePayload:
    """The release digest and every component reference of one release."""

    release_digest: str
    components: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MirrorSettings:
    """CI settings of one run; push-only fields are empty for the check.

    harbor_login is the CI Harbor account; its password is hidden from repr.
    """

    release_image: str
    digest_sources: tuple[DigestSource, ...]
    trust_bundle: Path | None
    timeout: int
    concurrency: int
    destination: str = ""
    version: str = ""
    channel: str = ""
    pull_secret: Path | None = None
    harbor_login: HarborLogin | None = None


def _repository(reference: str, label: str) -> str:
    """Return <host>/<path> of a repository written without tag or digest.

    :param reference: Repository reference.
    :param label: Name used in the error.
    :returns: The unchanged reference.
    :raises ReleaseMirrorInputError: It carries a tag or digest or has no path.
    """
    try:
        host, path = registry_repository(reference)
    except ValueError:
        raise ReleaseMirrorInputError(label + " must be <host>/<path>") from None
    if host + "/" + path != reference:
        raise ReleaseMirrorInputError(label + " must not carry a tag or digest")
    return reference


def parse_digest_sources(
    text: str, *, destination: str | None
) -> tuple[DigestSource, ...]:
    """Parse K8S_DEPLOYER_RELEASE_MIRROR_DIGEST_SOURCES.

    :param text: JSON list of {"source": ..., "mirror": ...} objects.
    :param destination: When given, every mirror must be under <destination>/.
    :returns: The pairs in their configured order.
    :raises ReleaseMirrorInputError: Not a nonempty list of such objects, a
        repeated source, a repository with tag or digest, or a mirror outside
        destination.
    """
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        raise ReleaseMirrorInputError(DIGEST_SOURCES_SETTING + " is not JSON") from None
    if not isinstance(document, list) or not document:
        raise ReleaseMirrorInputError(
            DIGEST_SOURCES_SETTING + " must be a nonempty JSON list"
        )
    pairs = []
    for item in document:
        if (
            not isinstance(item, dict)
            or set(item) != {"source", "mirror"}
            or not all(isinstance(value, str) for value in item.values())
        ):
            raise ReleaseMirrorInputError(
                DIGEST_SOURCES_SETTING + " entries must be {source, mirror} strings"
            )
        pairs.append(
            DigestSource(
                _repository(item["source"], "digest source"),
                _repository(item["mirror"], "digest source mirror"),
            )
        )
    if len({pair.source for pair in pairs}) != len(pairs):
        raise ReleaseMirrorInputError(DIGEST_SOURCES_SETTING + " repeats a source")
    if destination is not None and any(
        not pair.mirror.startswith(destination + "/") for pair in pairs
    ):
        raise ReleaseMirrorInputError(
            "every digest source mirror must be under the release mirror destination"
        )
    return tuple(pairs)


def digest_source_documents(
    digest_sources: Sequence[DigestSource],
) -> list[dict[str, str]]:
    """Return the pairs as [{"source": ..., "mirror": ...}] in their order."""
    return [{"source": pair.source, "mirror": pair.mirror} for pair in digest_sources]


def mirror_host(digest_sources: Sequence[DigestSource]) -> str:
    """Return the one registry host every mirror is on.

    :param digest_sources: Configured pairs.
    :returns: Registry host of the mirrors.
    :raises ReleaseMirrorInputError: The mirrors are on more than one host.
    """
    hosts = {registry_repository(pair.mirror)[0] for pair in digest_sources}
    if len(hosts) != 1:
        raise ReleaseMirrorInputError("every digest source mirror must use one host")
    return hosts.pop()


def _credential_entry(path: Path, host: str, label: str) -> str:
    """Return the user name of the one entry a credential file has for host.

    :param path: Docker authentication file.
    :param host: Registry host.
    :param label: Setting name used in the error.
    :returns: Entry user name.
    :raises ReleaseMirrorInputError: The file has no complete entry for host.
    """
    try:
        username = registry_credential(path, host)[0]
    except (OSError, TypeError, ValueError, HttpApiError):
        raise ReleaseMirrorInputError(
            label + " has no complete entry for the mirror host"
        ) from None
    return username


def _optional_file(environment: Mapping[str, str], key: str) -> Path | None:
    """Return the path of an optional File setting, or None when it is empty.

    :param environment: CI job environment.
    :param key: File setting name.
    :returns: Path of a nonempty file, or None.
    """
    value = environment.get(key, "")
    if not value:
        return None
    path = Path(value)
    if not path.is_file():
        raise ReleaseMirrorInputError(key + " must name a file or be empty")
    return path if path.stat().st_size else None


def read_settings(
    environment: Mapping[str, str], project: str, *, push: bool
) -> MirrorSettings:
    """Read and validate the settings of the check (V1) or the push (M1).

    The check reads no credential. The push also reads the CI Harbor account
    and OPENSHIFT_PULL_SECRET_FILE, whose source registry entries oc-mirror
    uses to read the release; the pull secret needs no mirror entry (DEC-30).

    :param environment: CI job environment.
    :param project: Project name that prefixes the K8S_DEPLOYER_* keys.
    :param push: Also read the push-only settings.
    :returns: Validated settings; nothing is read over the network.
    :raises ReleaseMirrorInputError: A setting is missing or malformed.
    """
    login_key = ci_key(project, HARBOR_USERNAME)
    try:
        release_image = required_env(environment, OPENSHIFT_RELEASE_IMAGE)
        timeout = positive_integer(
            environment.get(ci_key(project, TIMEOUT_SETTING)),
            ci_key(project, TIMEOUT_SETTING),
        )
        concurrency = positive_integer(
            environment.get(ci_key(project, CONCURRENCY_SETTING)),
            ci_key(project, CONCURRENCY_SETTING),
        )
        sources_text = required_env(
            environment, ci_key(project, DIGEST_SOURCES_SETTING)
        )
        destination = (
            required_env(environment, ci_key(project, MIRROR_SETTING)) if push else ""
        )
        version = required_env(environment, VERSION_SETTING) if push else ""
        channel = (
            required_env(environment, ci_key(project, CHANNEL_SETTING)) if push else ""
        )
        pull_secret = (
            required_file(environment, OPENSHIFT_PULL_SECRET) if push else None
        )
        login = (
            HarborLogin(
                required_env(environment, login_key),
                required_env(environment, ci_key(project, HARBOR_PASSWORD)),
                login_key,
            )
            if push
            else None
        )
    except ValueError as error:
        raise ReleaseMirrorInputError(str(error)) from None
    if IMMUTABLE_IMAGE.fullmatch(release_image) is None:
        raise ReleaseMirrorInputError(OPENSHIFT_RELEASE_IMAGE + " must pin a digest")
    if push:
        if (
            PLATFORM_CHANNEL.fullmatch(channel) is None
            or RELEASE_VERSION.fullmatch(version) is None
        ):
            raise ReleaseMirrorInputError("release channel or version is malformed")
        _repository(destination, ci_key(project, MIRROR_SETTING))
    digest_sources = parse_digest_sources(
        sources_text, destination=destination if push else None
    )
    mirror_host(digest_sources)
    return MirrorSettings(
        release_image=release_image,
        digest_sources=digest_sources,
        trust_bundle=_optional_file(environment, TRUST_BUNDLE_SETTING),
        timeout=timeout,
        concurrency=concurrency,
        destination=destination,
        version=version,
        channel=channel,
        pull_secret=pull_secret,
        harbor_login=login,
    )


def render_imageset_config(*, channel: str, version: str) -> str:
    """Return the ImageSetConfiguration of step M4.

    :param channel: K8S_DEPLOYER_RELEASE_MIRROR_CHANNEL, such as stable-<x.y>.
    :param version: OPENSHIFT_VERSION; used as minVersion and maxVersion.
    :returns: YAML text; architecture is oc-mirror's default, amd64.
    :raises ReleaseMirrorInputError: The channel or version is malformed.
    """
    if (
        PLATFORM_CHANNEL.fullmatch(channel) is None
        or RELEASE_VERSION.fullmatch(version) is None
    ):
        raise ReleaseMirrorInputError("release channel or version is malformed")
    return (
        "kind: ImageSetConfiguration\n"
        "apiVersion: mirror.openshift.io/v2alpha1\n"
        "mirror:\n"
        "  platform:\n"
        "    channels:\n"
        f"    - name: {channel}\n"
        f"      minVersion: {version}\n"
        f"      maxVersion: {version}\n"
        "    graph: false\n"
    )


def _strip_transport(reference: str) -> str:
    """Remove the docker:// prefix oc-mirror writes."""
    return reference.removeprefix(DOCKER_TRANSPORT)


def read_mapping(path: Path) -> tuple[tuple[str, str], ...]:
    """Read oc-mirror's dry-run mapping file.

    :param path: <workspace>/working-dir/dry-run/mapping.txt.
    :returns: One (source, destination) pair per line, docker:// removed.
    :raises ValueError: A line is not <source>=<destination>, or the file is empty.
    """
    pairs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        source, separator, destination = line.strip().partition("=")
        if not separator or not source or not destination or "=" in destination:
            raise ValueError("oc-mirror mapping line is malformed")
        pairs.append((_strip_transport(source), _strip_transport(destination)))
    if not pairs:
        raise ValueError("oc-mirror mapping file is empty")
    return tuple(pairs)


def read_generated_digest_mirrors(path: Path) -> tuple[DigestSource, ...]:
    """Read every source and mirror pair of the ImageDigestMirrorSet oc-mirror wrote.

    :param path: <workspace>/working-dir/cluster-resources/idms-oc-mirror.yaml.
    :returns: One pair per mirror of every entry of every ImageDigestMirrorSet.
    :raises ValueError: No ImageDigestMirrorSet, or an entry is malformed.
    """
    pairs = []
    for document in read_yaml_documents(path):
        if (
            not isinstance(document, dict)
            or document.get("kind") != "ImageDigestMirrorSet"
        ):
            continue
        spec = document.get("spec")
        entries = spec.get("imageDigestMirrors") if isinstance(spec, dict) else None
        if not isinstance(entries, list) or not entries:
            raise ValueError("generated ImageDigestMirrorSet has no entries")
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("source"), str)
                or not isinstance(entry.get("mirrors"), list)
                or not entry["mirrors"]
                or not all(isinstance(mirror, str) for mirror in entry["mirrors"])
            ):
                raise ValueError("generated ImageDigestMirrorSet entry is malformed")
            mirrors = entry["mirrors"]
            pairs.extend(DigestSource(entry["source"], mirror) for mirror in mirrors)
    if not pairs:
        raise ValueError("oc-mirror wrote no ImageDigestMirrorSet")
    return tuple(pairs)


def json_object_output(output: str) -> object:
    """Return the JSON value that starts on the first line beginning with "{".

    run_command merges stderr into stdout, so a warning oc prints before its
    JSON document stays in the captured output.

    :param output: Captured output of one oc call.
    :returns: The decoded value.
    :raises ValueError: No line starts a JSON value.
    """
    decoder = json.JSONDecoder()
    offset = 0
    for line in output.splitlines(keepends=True):
        if line.startswith("{"):
            try:
                return decoder.raw_decode(output, offset)[0]
            except json.JSONDecodeError:
                pass
        offset += len(line)
    raise ValueError("oc output holds no JSON object")


def _release_info(
    image: str,
    options: Sequence[str],
    *,
    timeout: int,
    execute: NativeRunner,
) -> object:
    """Run oc adm release info --output=json and return the value it prints.

    :param image: Release image, by digest or by tag.
    :param options: Registry configuration and IDMS file options.
    :param timeout: Budget in seconds for oc.
    :param execute: Native command runner; tests replace it.
    :returns: The decoded JSON value.
    :raises NativeCommandError: oc exits nonzero.
    :raises ValueError: oc printed no JSON object.
    """
    result = execute(
        ("oc", "adm", "release", "info", "--output=json", *options, image),
        timeout=timeout,
    )
    return json_object_output(result.stdout)


def _names_release(document: object, digest: str) -> bool:
    """Return whether oc's release info names digest as the release or its list."""
    return isinstance(document, dict) and digest in (
        document.get("digest"),
        document.get("listDigest"),
    )


def resolve_release_tag(
    image: str,
    *,
    registry_config: Path,
    timeout: int,
    execute: NativeRunner = run_command,
) -> object:
    """Read the release a tag names at its source registry (M6).

    :param image: <repository>:<tag> of the release, from the dry-run mapping.
    :param registry_config: Credential file of M5; its source entries read it.
    :param timeout: Budget in seconds for oc.
    :param execute: Native command runner; tests replace it.
    :returns: oc's release info; _names_release tests its digest.
    :raises NativeCommandError: oc exits nonzero.
    :raises ValueError: oc printed no JSON object.
    """
    return _release_info(
        image,
        ("--registry-config=" + str(registry_config),),
        timeout=timeout,
        execute=execute,
    )


def release_tag_source(mapping: Sequence[tuple[str, str]], release_image: str) -> str:
    """Return the one mapping source that names the release by tag (M6).

    oc-mirror maps the release image by tag and every component by digest.

    :param mapping: read_mapping's pairs.
    :param release_image: OPENSHIFT_RELEASE_IMAGE.
    :returns: <repository of release_image>:<tag>.
    :raises ReleaseMirrorCheckError: Not exactly one source is a tag, or the
        tag is not in the repository of release_image.
    """
    tagged = [
        source for source, _ in mapping if IMMUTABLE_IMAGE.fullmatch(source) is None
    ]
    if len(tagged) != 1:
        raise ReleaseMirrorCheckError(
            "oc-mirror mapping must name the release by exactly one tag; "
            + str(len(tagged))
            + " sources are not digests"
        )
    source = tagged[0]
    refused = ReleaseMirrorCheckError(
        "oc-mirror mapping tag source is not a tag of the repository of "
        + OPENSHIFT_RELEASE_IMAGE
        + ": "
        + source
    )
    try:
        host, path = registry_repository(source)
        same_repository = (host, path) == registry_repository(release_image)
    except ValueError as error:
        raise refused from error
    if host + "/" + path == source or not same_repository:
        raise refused
    return source


def read_release_payload(
    image: str,
    *,
    registry_config: Path,
    idms_file: Path,
    timeout: int,
    execute: NativeRunner = run_command,
) -> ReleasePayload:
    """Read a release's component references through the mirror (V4).

    :param image: Digest-pinned release image, OPENSHIFT_RELEASE_IMAGE.
    :param registry_config: Registry configuration holding only the mirror entry.
    :param idms_file: ImageDigestMirrorSet file with NeverContactSource entries.
    :param timeout: Budget in seconds for oc.
    :param execute: Native command runner; tests replace it.
    :returns: The release digest and the sorted distinct component references.
    :raises NativeCommandError: oc exits nonzero.
    :raises ValueError: oc printed no JSON object, oc names another release,
        or a component is not digest-pinned.
    """
    document = _release_info(
        image,
        (
            "--registry-config=" + str(registry_config),
            "--idms-file=" + str(idms_file),
        ),
        timeout=timeout,
        execute=execute,
    )
    pinned = image.rsplit("@", 1)[1]
    if not isinstance(document, dict) or not _names_release(document, pinned):
        raise ValueError("oc release info names another release than the pinned one")
    references = document.get("references")
    spec = references.get("spec") if isinstance(references, dict) else None
    tags = spec.get("tags") if isinstance(spec, dict) else None
    if not isinstance(tags, list) or not tags:
        raise ValueError("release payload lists no components")
    components = set()
    for tag in tags:
        origin = tag.get("from") if isinstance(tag, dict) else None
        name = origin.get("name") if isinstance(origin, dict) else None
        if not isinstance(name, str) or IMMUTABLE_IMAGE.fullmatch(name) is None:
            raise ValueError("release payload component is not digest-pinned")
        components.add(name)
    return ReleasePayload(pinned, tuple(sorted(components)))


def _remaining(deadline: float) -> int:
    """Return whole seconds left before deadline.

    :raises ReleaseMirrorCheckError: Less than one second is left.
    """
    left = int(deadline - time.monotonic())
    if left < 1:
        raise ReleaseMirrorCheckError("release mirror run reached its deadline")
    return left


def _write_private(path: Path, document: object) -> None:
    """Write JSON readable only by the job user."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(document, stream)


def write_login_auth(path: Path, host: str, login: HarborLogin) -> Path:
    """Write a registry configuration with one entry, the login's, for host.

    :param path: New file in a private directory; it must not exist.
    :param host: Mirror registry host.
    :param login: CI Harbor account.
    :returns: path, mode 0600.
    """
    _write_private(path, {"auths": {host: {"auth": login.basic()}}})
    return path


def write_mirror_access(
    digest_sources: Sequence[DigestSource], directory: Path
) -> tuple[Path, Path]:
    """Write the IDMS file and the registry configuration of V1.

    The registry configuration has no entry, so oc reads the mirror without a
    credential, as the nodes do (DEC-30), and holds no credential for the
    source registries.

    :param digest_sources: Configured pairs.
    :param directory: Private directory owned by the caller.
    :returns: IDMS file path and registry configuration path, both mode 0600.
    """
    idms = directory / IDMS_ACCESS_FILE
    _write_private(
        idms,
        {
            "apiVersion": "config.openshift.io/v1",
            "kind": "ImageDigestMirrorSet",
            "metadata": {"name": IDMS_NAME},
            "spec": {
                "imageDigestMirrors": [
                    {
                        "source": pair.source,
                        "mirrors": [pair.mirror],
                        "mirrorSourcePolicy": MIRROR_SOURCE_POLICY,
                    }
                    for pair in digest_sources
                ]
            },
        },
    )
    access = directory / MIRROR_ACCESS_FILE
    _write_private(access, {"auths": {}})
    return idms, access


def _group_by_mirror(
    references: Sequence[str], digest_sources: Sequence[DigestSource]
) -> dict[str, list[str]]:
    """Group digest references by the mirror repository of their source.

    :raises ReleaseMirrorCheckError: A source repository has no configured pair.
    """
    mirrors = {pair.source: pair.mirror for pair in digest_sources}
    grouped: dict[str, list[str]] = {}
    for reference in references:
        repository, _, digest = reference.rpartition("@")
        if repository not in mirrors:
            raise ReleaseMirrorCheckError(
                "release payload source repository has no digest source pair: "
                + repository
            )
        grouped.setdefault(mirrors[repository], []).append(digest)
    return grouped


def _missing_references(
    grouped: Mapping[str, Sequence[str]], deadline: float, concurrency: int
) -> list[str]:
    """Return <mirror>@<digest> for every digest not present in its mirror.

    Every read is anonymous, as the nodes read the public project (DEC-30).
    """
    missing = []
    for mirror, digests in grouped.items():
        result = verify_registry_digests(
            None,
            mirror,
            digests,
            timeout=_remaining(deadline),
            concurrency=concurrency,
        )
        missing.extend(mirror + "@" + digest for digest in result["missing"])
    return sorted(missing)


def absent_digest(seed: str) -> str:
    """Return the digest no image has: ABSENT_DIGEST_SEED and seed, hashed.

    :param seed: The run's source commit.
    :returns: sha256:<hex>.
    """
    return "sha256:" + hashlib.sha256((ABSENT_DIGEST_SEED + seed).encode()).hexdigest()


def probed_missing_references(
    grouped: Mapping[str, Sequence[str]],
    seed: str,
    deadline: float,
    concurrency: int,
) -> list[str]:
    """Read grouped like _missing_references, with one absent digest added.

    Negative path: absent_digest(seed) is read in the first repository, and
    Harbor must report it missing. It is left out of the result.

    :param grouped: Digests by mirror repository; not changed.
    :param seed: The run's source commit.
    :param deadline: Monotonic deadline of the whole run.
    :param concurrency: Maximum presence reads at once.
    :returns: <mirror>@<digest> of every digest of grouped not present.
    :raises ReleaseMirrorCheckError: Harbor reported the absent digest present.
    """
    probe_repository = next(iter(grouped))
    absent = absent_digest(seed)
    probed = {repository: list(digests) for repository, digests in grouped.items()}
    probed[probe_repository].append(absent)
    missing = _missing_references(probed, deadline, concurrency)
    probe = probe_repository + "@" + absent
    if probe not in missing:
        raise ReleaseMirrorCheckError(
            "mirror read-back reported an absent digest as present: " + probe
        )
    missing.remove(probe)
    return missing


def _output_tail(output: str) -> str:
    """Return the sanitized end of native output on one line, for a reason.

    :param output: Complete native capture, NativeCommandError.capture.
    :returns: At most OC_ERROR_TAIL_CHARS characters, whitespace collapsed.
    """
    return " ".join(sanitized_tail(output, (), limit=OC_ERROR_TAIL_CHARS).split())


def _run_trust(trust: Mapping[str, object], trust_bundle: Path | None) -> Path | None:
    """Return the bundle the run's HTTPS clients use after the trust check.

    DEC-15: only when the system store alone did not verify the mirror host,
    the run's own registry calls use the system store plus the bundle.

    :param trust: verify_registry_trust's result.
    :param trust_bundle: NODE_TRUST_BUNDLE_FILE, or None.
    :returns: trust_bundle when it verified the mirror host, otherwise None.
    """
    return (
        trust_bundle if trust["verifiedBy"] == TrustSource.SYSTEM_AND_BUNDLE else None
    )


def check_release_mirror(
    release_image: str,
    digest_sources: Sequence[DigestSource],
    *,
    trust_bundle: Path | None,
    source_commit: str,
    timeout: int,
    concurrency: int,
    execute: NativeRunner = run_command,
    scratch: Path | None = None,
) -> dict[str, object]:
    """Prove that Harbor holds every image of the pinned release (V1 to V5).

    Reads only Harbor, without a credential. oc reads the payload through an
    IDMS file with NeverContactSource and a registry configuration without
    entries, so it cannot reach the source with a credential.

    :param release_image: OPENSHIFT_RELEASE_IMAGE.
    :param digest_sources: Configured pairs.
    :param trust_bundle: NODE_TRUST_BUNDLE_FILE, or None.
    :param source_commit: Commit of the running checkout.
    :param timeout: One deadline in seconds for the whole check.
    :param concurrency: Maximum presence reads at once.
    :param execute: Native command runner; tests replace it.
    :param scratch: Parent of the private IDMS and registry configuration
        directory; None uses the system temporary directory.
    :returns: The receipt document (status passed, missing 0).
    :raises ReleaseMirrorCheckError: Trust fails, a payload source pair or a
        digest is missing, or Harbor reports the absent digest present; .missing
        lists the missing references.
    :raises ValueError: Anonymous pull is not granted, as on a private project.
    """
    started = time.monotonic()
    deadline = started + timeout
    host = mirror_host(digest_sources)
    with tempfile.TemporaryDirectory(
        prefix=CHECK_SCRATCH_PREFIX, dir=scratch
    ) as directory:
        idms, auth = write_mirror_access(digest_sources, Path(directory))
        try:
            trust = verify_registry_trust(
                host,
                trust_bundle=trust_bundle,
                timeout=_remaining(deadline),
                execute=execute,
            )
        except ValueError as error:
            raise ReleaseMirrorCheckError(str(error)) from None
        with node_trust_environment(_run_trust(trust, trust_bundle)):
            release_grouped = _group_by_mirror((release_image,), digest_sources)
            missing = _missing_references(release_grouped, deadline, concurrency)
            if missing:
                raise ReleaseMirrorCheckError(
                    "release image is not in the mirror", missing
                )
            try:
                payload = read_release_payload(
                    release_image,
                    registry_config=auth,
                    idms_file=idms,
                    timeout=_remaining(deadline),
                    execute=execute,
                )
            except NativeCommandError as error:
                raise ReleaseMirrorCheckError(
                    "release payload read failed, oc exit "
                    + str(error.returncode)
                    + ": "
                    + _output_tail(error.capture)
                ) from None
            except ValueError as error:
                raise ReleaseMirrorCheckError(
                    "release payload read through the mirror failed: " + str(error)
                ) from None
            grouped = _group_by_mirror(payload.components, digest_sources)
            missing = probed_missing_references(
                grouped, source_commit, deadline, concurrency
            )
    if missing:
        raise ReleaseMirrorCheckError(
            str(len(missing)) + " release images are not in the mirror",
            missing,
            absent_refused=True,
        )
    digests = {reference.rsplit("@", 1)[1] for reference in payload.components}
    return {
        "schemaVersion": SCHEMA_VERSION,
        "gate": CHECK_GATE,
        "status": RunStatus.PASSED,
        "sourceCommit": source_commit,
        "releaseImage": release_image,
        "releaseDigest": payload.release_digest,
        "digestSources": digest_source_documents(digest_sources),
        "images": len(digests) + 1,
        "missing": 0,
        "registryTrust": trust,
        "elapsedSeconds": round(time.monotonic() - started, 3),
    }


def _print_line(line: str) -> None:
    """Write one line to the job log."""
    print(line, file=sys.stderr, flush=True)


def _stream_output(chunk: str) -> None:
    """Write oc-mirror output to the job log as it arrives."""
    sys.stderr.write(chunk)
    sys.stderr.flush()


@dataclass
class _Steps:
    """Record and print one line per push step."""

    emit: Callable[[str], None]
    records: list[dict[str, object]] = field(default_factory=list)

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        """Time one step and print release-mirror-step name= status= seconds=."""
        started = time.monotonic()
        status = StepStatus.FAILED
        try:
            yield
            status = StepStatus.OK
        finally:
            seconds = round(time.monotonic() - started, 3)
            self.records.append({"name": name, "status": status, "seconds": seconds})
            self.emit(
                "release-mirror-step name="
                + name
                + " status="
                + status
                + " seconds="
                + str(seconds)
            )


def oc_mirror_command(
    workspace: Path, destination: str, authfile: Path, *, dry_run: bool
) -> tuple[str, ...]:
    """Return the oc-mirror v2 mirror-to-mirror command of M6 and M7.

    :param workspace: oc-mirror workspace directory.
    :param destination: K8S_DEPLOYER_RELEASE_MIRROR.
    :param authfile: Combined credential file of M5.
    :param dry_run: Add --dry-run (M6).
    :returns: Argument vector.
    """
    return (
        "oc",
        "mirror",
        "--v2",
        "-c",
        str(workspace / IMAGESET_CONFIG_FILE),
        "--workspace",
        "file://" + str(workspace),
        "--cache-dir",
        str(workspace / CACHE_DIRECTORY),
        "--authfile",
        str(authfile),
        "--log-level",
        "info",
        *(("--dry-run",) if dry_run else ()),
        DOCKER_TRANSPORT + destination,
    )


@contextmanager
def _oc_mirror_umask() -> Iterator[None]:
    """Run oc-mirror with umask 0022, its documented prerequisite."""
    previous = os.umask(OC_MIRROR_UMASK)
    try:
        yield
    finally:
        os.umask(previous)


def push_release_mirror(
    release_image: str,
    version: str,
    channel: str,
    destination: str,
    digest_sources: Sequence[DigestSource],
    *,
    pull_secret: Path,
    harbor_login: HarborLogin,
    trust_bundle: Path | None,
    source_commit: str,
    timeout: int,
    concurrency: int,
    workspace: Path,
    execute: NativeRunner = run_command,
    emit: Callable[[str], None] = _print_line,
    on_output: Callable[[str], None] = _stream_output,
) -> tuple[dict[str, object], dict[str, object] | None]:
    """Push the pinned release with oc-mirror and prove it by read-back (M2 to M10).

    The workspace is recreated empty. oc-mirror's output goes to the job log
    and to <workspace>/oc-mirror.log. Step project creates the public mirror
    project when it is missing (harbor_project). The CI account's entry file
    and the combined credential file live in private temporary directories
    that are removed before this returns.

    :param release_image: OPENSHIFT_RELEASE_IMAGE.
    :param version: OPENSHIFT_VERSION.
    :param channel: K8S_DEPLOYER_RELEASE_MIRROR_CHANNEL.
    :param destination: K8S_DEPLOYER_RELEASE_MIRROR.
    :param digest_sources: Configured pairs.
    :param pull_secret: OPENSHIFT_PULL_SECRET_FILE; its source registry
        entries read the release.
    :param harbor_login: K8S_DEPLOYER_HARBOR_USERNAME and _PASSWORD; it
        creates the project and pushes.
    :param trust_bundle: NODE_TRUST_BUNDLE_FILE, or None.
    :param source_commit: Commit of the running checkout.
    :param timeout: One deadline in seconds for every step.
    :param concurrency: Maximum presence reads at once.
    :param workspace: oc-mirror workspace, RELEASE_MIRROR_WORKSPACE under the checkout.
    :param execute: Native command runner; tests replace it.
    :param emit: Sink for the step lines.
    :param on_output: Sink for oc-mirror output as it runs.
    :returns: The push record and, only when every step passed, the receipt.
    """
    started = time.monotonic()
    deadline = started + timeout
    steps = _Steps(emit)
    host = mirror_host(digest_sources)
    record: dict[str, object] = {
        "schemaVersion": SCHEMA_VERSION,
        "gate": PUSH_GATE,
        "status": RunStatus.FAILED,
        "sourceCommit": source_commit,
        "ocMirrorVersion": "",
        "channel": channel,
        "releaseImage": release_image,
        "mappingLines": 0,
        "ocMirrorExitCode": None,
        "ocMirrorSeconds": None,
        "mappingMissing": [],
        "generatedDigestSources": [],
        "digestSourcesMatch": False,
        "project": None,
        "steps": steps.records,
        "elapsedSeconds": 0.0,
    }
    receipt = None
    release_digest = release_image.rsplit("@", 1)[1]
    log = workspace / OC_MIRROR_LOG_FILE
    trust_scope = ExitStack()

    def run_oc_mirror(arguments: Sequence[str]) -> int:
        """Run oc-mirror once, stream its output to the log, return its exit code.

        The output goes to oc-mirror.log and on_output as it arrives and is not
        kept in memory (retain_output=False), so its size cannot change the
        exit code. run_command raises NativeCommandError for a nonzero exit or
        a timeout (exit 124); both are returned as the exit code.
        """
        with log.open("a", encoding="utf-8") as stream:
            stream.write("$ " + " ".join(arguments) + "\n")

            def record_output(chunk: str) -> None:
                """Append one output chunk to the log and pass it on."""
                stream.write(chunk)
                on_output(chunk)

            with _oc_mirror_umask():
                try:
                    returncode = execute(
                        arguments,
                        timeout=_remaining(deadline),
                        on_output=record_output,
                        retain_output=False,
                    ).returncode
                except NativeCommandError as error:
                    returncode = error.returncode
            stream.write("\n")
        return returncode

    try:
        shutil.rmtree(workspace, ignore_errors=True)
        workspace.mkdir(parents=True)
        log.touch()
        with steps.step(PushStep.VERSION):
            result = execute(
                ("oc-mirror", "--v2", "version"), timeout=_remaining(deadline)
            )
            if result.returncode:
                raise ReleaseMirrorCheckError("oc-mirror --v2 version failed")
            found = OC_MIRROR_VERSION_LINE.search(result.stdout)
            if found is None:
                raise ReleaseMirrorCheckError(
                    "oc-mirror --v2 version printed no environment version line"
                )
            if len(found.group(1)) > VERSION_OUTPUT_MAX_CHARS:
                raise ReleaseMirrorCheckError(
                    "oc-mirror environment version is longer than "
                    + str(VERSION_OUTPUT_MAX_CHARS)
                    + " characters"
                )
            record["ocMirrorVersion"] = found.group(1)
        with steps.step(PushStep.TRUST):
            try:
                trust = verify_registry_trust(
                    host,
                    trust_bundle=trust_bundle,
                    timeout=_remaining(deadline),
                    execute=execute,
                )
            except ValueError as error:
                raise ReleaseMirrorCheckError(str(error)) from None
        # Harbor's API, the registry reads and oc-mirror trust what the check
        # needed; check_release_mirror opens its own scope after its own check.
        trust_scope.enter_context(
            node_trust_environment(_run_trust(trust, trust_bundle))
        )
        with steps.step(PushStep.PROJECT):
            project = harbor_project(destination)
            record["project"] = {
                "name": project,
                "outcome": ensure_public_project(
                    host, project, harbor_login, deadline=deadline
                ),
            }
        with steps.step(PushStep.IMAGESET):
            (workspace / IMAGESET_CONFIG_FILE).write_text(
                render_imageset_config(channel=channel, version=version),
                encoding="utf-8",
            )
        with tempfile.TemporaryDirectory(prefix="release-mirror-push-") as private:
            push_config = write_login_auth(
                Path(private) / PUSH_LOGIN_FILE, host, harbor_login
            )
            with combined_registry_authentication(
                push_config, (pull_secret,)
            ) as combined:
                with steps.step(PushStep.AUTH):
                    if (
                        _credential_entry(combined, host, harbor_login.label)
                        != harbor_login.username
                    ):
                        raise ReleaseMirrorCheckError(
                            "combined credential file does not hold the CI Harbor "
                            "account entry for the mirror host"
                        )
                with steps.step(PushStep.DRY_RUN):
                    if run_oc_mirror(
                        oc_mirror_command(
                            workspace, destination, combined, dry_run=True
                        )
                    ):
                        raise ReleaseMirrorCheckError("oc-mirror dry run failed")
                    mapping = read_mapping(workspace / MAPPING_FILE)
                    record["mappingLines"] = len(mapping)
                    release_tag = release_tag_source(mapping, release_image)
                    try:
                        resolved = resolve_release_tag(
                            release_tag,
                            registry_config=combined,
                            timeout=_remaining(deadline),
                            execute=execute,
                        )
                    except NativeCommandError as error:
                        raise ReleaseMirrorCheckError(
                            "release tag "
                            + release_tag
                            + " was not resolved at the source, oc exit "
                            + str(error.returncode)
                            + ": "
                            + _output_tail(error.capture)
                        ) from None
                    except ValueError as error:
                        raise ReleaseMirrorCheckError(
                            "release tag "
                            + release_tag
                            + " was not resolved: "
                            + str(error)
                        ) from None
                    if not _names_release(resolved, release_digest):
                        raise ReleaseMirrorCheckError(
                            "channel "
                            + channel
                            + " resolved to another release than "
                            + OPENSHIFT_RELEASE_IMAGE
                        )
                with steps.step(PushStep.PUSH):
                    pushed = time.monotonic()
                    exit_code = run_oc_mirror(
                        oc_mirror_command(
                            workspace, destination, combined, dry_run=False
                        )
                    )
                    record["ocMirrorExitCode"] = exit_code
                    record["ocMirrorSeconds"] = round(time.monotonic() - pushed, 3)
                    if exit_code:
                        raise ReleaseMirrorCheckError(
                            "oc-mirror exited " + str(exit_code)
                        )
        with steps.step(PushStep.MAPPING):
            grouped: dict[str, list[str]] = {}
            for source, target in mapping:
                target_host, target_path = registry_repository(target)
                # The release tag holds the release digest, which M6 proved.
                digest = (
                    release_digest
                    if source == release_tag
                    else source.rsplit("@", 1)[1]
                )
                grouped.setdefault(target_host + "/" + target_path, []).append(digest)
            missing = probed_missing_references(
                grouped, source_commit, deadline, concurrency
            )
            record["mappingMissing"] = missing
            if missing:
                raise ReleaseMirrorCheckError(
                    str(len(missing)) + " mapping destinations are not in the mirror",
                    missing,
                )
        with steps.step(PushStep.GENERATED):
            generated = read_generated_digest_mirrors(workspace / GENERATED_IDMS_FILE)
            record["generatedDigestSources"] = digest_source_documents(generated)
            record["digestSourcesMatch"] = set(generated) == set(digest_sources)
            if not record["digestSourcesMatch"]:
                emit(
                    "release-mirror-generated-sources "
                    + json.dumps(record["generatedDigestSources"])
                )
                emit(
                    "release-mirror-configured-sources "
                    + json.dumps(digest_source_documents(digest_sources))
                )
                raise ReleaseMirrorCheckError(
                    "generated digest sources differ from the configured digest sources"
                )
        trust_scope.close()
        with steps.step(PushStep.CHECK):
            receipt = check_release_mirror(
                release_image,
                digest_sources,
                trust_bundle=trust_bundle,
                source_commit=source_commit,
                timeout=_remaining(deadline),
                concurrency=concurrency,
                execute=execute,
            )
        record["status"] = RunStatus.PASSED
    except (
        ReleaseMirrorCheckError,
        ReleaseMirrorInputError,
        HttpApiError,
        NativeCommandError,
        OSError,
        TypeError,
        ValueError,
        KeyError,
    ) as error:
        emit(FAILED_LINE + error_reason(error))
        for reference in getattr(error, "missing", ()):
            emit(MISSING_LINE + reference)
        receipt = None
    finally:
        trust_scope.close()
    record["elapsedSeconds"] = round(time.monotonic() - started, 3)
    return record, receipt


def validate_document(
    root: Path, schema_path: str, document: Mapping[str, object]
) -> None:
    """Validate a receipt or push record against its schema.

    :param root: Project checkout holding the schema.
    :param schema_path: RECEIPT_SCHEMA or PUSH_RECORD_SCHEMA.
    :param document: Document to write.
    :raises ValueError: The document differs from the schema; the first error
        by path is named.
    """
    errors = sorted(
        Draft202012Validator(load_schema(root / schema_path)).iter_errors(document),
        key=lambda error: [str(part) for part in error.absolute_path],
    )
    if errors:
        location = "/".join(str(part) for part in errors[0].absolute_path)
        raise ValueError(
            schema_path + " rejects /" + location + ": " + errors[0].message
        )


def _write_json(path: Path, document: Mapping[str, object]) -> None:
    """Write one JSON document."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(document, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def write_receipt(root: Path, output: Path, receipt: Mapping[str, object]) -> Path:
    """Validate and write receipt.json into output.

    :returns: Path written.
    """
    validate_document(root, RECEIPT_SCHEMA, receipt)
    path = output / Path(RELEASE_MIRROR_RECEIPT).name
    _write_json(path, receipt)
    return path


def _discard_staged_result(directory: Path) -> None:
    """Remove a staged receipt and push record after a failed run or write.

    Either may be truncated, or may say passed, while the run failed; the
    smoke record and the run's failure output carry the failure.

    :param directory: Staged publication directory.
    """
    for document in (RELEASE_MIRROR_RECEIPT, RELEASE_MIRROR_PUSH_RECORD):
        (directory / Path(document).name).unlink(missing_ok=True)


def write_push_artifacts(
    root: Path,
    output: Path,
    workspace: Path,
    record: Mapping[str, object],
    receipt: Mapping[str, object] | None,
) -> None:
    """Write the push's files (M11), also after a failed push.

    Copies oc-mirror's log, logs, cluster resources, mapping file and image set
    configuration. The credential file and the cache are never copied. The
    workspace is removed afterwards.

    :param root: Project checkout holding the schemas.
    :param output: reports/release-mirror.
    :param workspace: oc-mirror workspace.
    :param record: Push record from push_release_mirror.
    :param receipt: Receipt, only when the push passed.
    :raises ValueError: The record or the receipt differs from its schema;
        both are validated before either is written.
    :raises OSError: A write failed. The receipt is written before the record,
        so a failed receipt write never leaves a staged record saying passed.
    """
    written_receipt = receipt if record.get("status") == RunStatus.PASSED else None
    try:
        output.mkdir(parents=True, exist_ok=True)
        for relative in (
            OC_MIRROR_LOG_FILE,
            IMAGESET_CONFIG_FILE,
            MAPPING_FILE,
            LOGS_DIRECTORY,
            CLUSTER_RESOURCES_DIRECTORY,
        ):
            source = workspace / relative
            target = output / relative
            if source.is_dir():
                shutil.copytree(source, target, dirs_exist_ok=True)
            elif source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        validate_document(root, PUSH_RECORD_SCHEMA, record)
        if written_receipt is not None:
            validate_document(root, RECEIPT_SCHEMA, written_receipt)
        if written_receipt is not None:
            write_receipt(root, output, written_receipt)
        _write_json(output / Path(RELEASE_MIRROR_PUSH_RECORD).name, record)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def plan_release_mirror_push(settings: MirrorSettings) -> dict[str, object]:
    """Return the push plan printed without --apply; it makes no network call.

    :param settings: Settings from read_settings(push=True).
    :returns: Planned steps and configured inputs, without credentials.
    """
    return {
        "mode": Mode.PUSH,
        "status": RunStatus.PLANNED,
        "steps": list(PUSH_STEPS),
        "releaseImage": settings.release_image,
        "version": settings.version,
        "channel": settings.channel,
        "destination": settings.destination,
        "harborProject": harbor_project(settings.destination),
        "harborAccount": settings.harbor_login.label if settings.harbor_login else "",
        "digestSources": digest_source_documents(settings.digest_sources),
        "timeoutSeconds": settings.timeout,
        "concurrency": settings.concurrency,
        "nodeTrustBundle": settings.trust_bundle is not None,
    }


def push_smoke_checks(record: Mapping[str, object], workspace: Path) -> dict[str, bool]:
    """Map the push record to the registered smoke checks.

    entrypoint: oc-mirror ran and exited 0. negative_path: the mapping
    read-back passed, which requires Harbor to report a digest no image has as
    missing. readback: every push step passed. cleanup: the workspace is
    removed.

    :param record: Push record from push_release_mirror.
    :param workspace: oc-mirror workspace.
    :returns: One boolean per check of native_job.PROBE_CHECKS.
    """
    steps = record.get("steps")
    passed = {
        step.get("name")
        for step in (steps if isinstance(steps, list) else ())
        if isinstance(step, Mapping) and step.get("status") == StepStatus.OK
    }
    return {
        "entrypoint": record.get("ocMirrorExitCode") == 0,
        "negative_path": PushStep.MAPPING in passed,
        "readback": record.get("status") == RunStatus.PASSED,
        "cleanup": not workspace.exists(),
    }


def publish_release_mirror_push(
    root: Path,
    environment: Mapping[str, str],
    settings: MirrorSettings,
    output: Path,
    *,
    source_commit: str,
    execute: NativeRunner = run_command,
    resolve_identity: Callable[..., tuple[RunIdentity, str]] | None = None,
    emit: Callable[[str], None] = _print_line,
    on_output: Callable[[str], None] = _stream_output,
) -> tuple[dict[str, object], dict[str, object]]:
    """Run the push in release.mirror.scheduled and write its files (M11).

    SIGINT, SIGTERM and SIGHUP raise SystemExit inside the push, so the CI
    account's entry file, the combined credential file and the oc-mirror
    workspace are removed when the pipeline is cancelled. A workspace left
    behind sets the smoke check cleanup to false and names it in
    remaining_resources.

    :param root: Project checkout.
    :param environment: CI job environment.
    :param settings: Settings from read_settings(push=True).
    :param output: reports/release-mirror; it must not exist. The files are
        staged privately and promoted here only when the evidence scan is clean.
    :param source_commit: Checkout commit, equal to --confirm-commit.
    :param execute: Native command runner; tests replace it.
    :param resolve_identity: Native run identity resolver; tests replace it.
    :param emit: Sink for step lines.
    :param on_output: Sink for oc-mirror output.
    :returns: The push record and the smoke record.
    :raises ReleaseMirrorInputError: Push settings are missing, output
        exists, or the run timeout plus the evidence scan and the finish
        margin does not end before the job timeout.
    :raises ValueError: CI_JOB_NAME, CI_JOB_TIMEOUT, the inventory entry or
        the runner binding is missing or invalid.
    """
    if settings.harbor_login is None or settings.pull_secret is None:
        raise ReleaseMirrorInputError(
            "the push requires settings from read_settings(push=True)"
        )
    # Local checks first: a refused run reads nothing over the network (M1).
    if output.exists():
        raise ReleaseMirrorInputError(
            str(output) + " must not exist; the push promotes fresh evidence"
        )
    project = project_name(root)
    scan_timeout = required_positive_integer(
        environment, ci_key(project, EVIDENCE_SCAN_TIMEOUT)
    )
    finish_margin = required_positive_integer(
        environment, ci_key(project, JOB_FINISH_MARGIN)
    )
    if settings.timeout + scan_timeout + finish_margin >= required_positive_integer(
        environment, JOB_TIMEOUT
    ):
        raise ReleaseMirrorInputError(
            ci_key(project, TIMEOUT_SETTING)
            + " plus "
            + ci_key(project, EVIDENCE_SCAN_TIMEOUT)
            + " and "
            + ci_key(project, JOB_FINISH_MARGIN)
            + " must be below the job timeout"
        )
    job = registered_job(
        root,
        environment,
        RELEASE_MIRROR_SCHEDULED_JOB,
        resolve_identity=resolve_identity,
    )
    deadline = time.monotonic() + settings.timeout + scan_timeout
    workspace = root / RELEASE_MIRROR_WORKSPACE
    with (
        recoverable_signals(),
        private_registered_output(
            environment, job, output.parent, deadline=deadline
        ) as publication,
    ):
        try:
            record, receipt = push_release_mirror(
                settings.release_image,
                settings.version,
                settings.channel,
                settings.destination,
                settings.digest_sources,
                pull_secret=settings.pull_secret,
                harbor_login=settings.harbor_login,
                trust_bundle=settings.trust_bundle,
                source_commit=source_commit,
                timeout=settings.timeout,
                concurrency=settings.concurrency,
                workspace=workspace,
                execute=execute,
                emit=emit,
                on_output=on_output,
            )
            try:
                write_push_artifacts(
                    root, publication.directory, workspace, record, receipt
                )
            except (OSError, ValueError) as error:
                # A record or receipt the schema rejects, or a write that
                # fails, fails the push; the staged logs are still scanned
                # and kept, and a staged record or receipt is not published.
                emit(FAILED_LINE + error_reason(error))
                record["status"] = RunStatus.FAILED
                _discard_staged_result(publication.directory)
        finally:
            shutil.rmtree(workspace, ignore_errors=True)
        sanitized, warnings = publication.publish(publication.directory, output)
    smoke = write_registered_record(
        root,
        environment,
        job,
        push_smoke_checks(record, workspace),
        evidence_sanitized=sanitized,
        warnings=warnings,
        remaining_resources=[RELEASE_MIRROR_WORKSPACE] if workspace.exists() else [],
    )
    return record, smoke


def check_smoke_checks(
    receipt: Mapping[str, object] | None, scratch: Path, *, absent_refused: bool
) -> dict[str, bool]:
    """Map the check's outcome to the registered smoke checks.

    entrypoint: Harbor's certificate chain was verified (V2). negative_path:
    Harbor reported the absent digest of the component read missing
    (probed_missing_references). readback: every digest of the release is
    present (V3 to V5). cleanup: no private check directory is left under
    scratch.

    :param receipt: Receipt from check_release_mirror, or None after a failure.
    :param scratch: The scratch parent the check was given.
    :param absent_refused: The component read refused the absent digest: the
        check passed, or it failed with ReleaseMirrorCheckError.absent_refused.
    :returns: One boolean per check of native_job.PROBE_CHECKS.
    """
    passed = (
        receipt is not None
        and receipt.get("status") == RunStatus.PASSED
        and receipt.get("missing") == 0
    )
    return {
        "entrypoint": receipt is not None and bool(receipt.get("registryTrust")),
        "negative_path": absent_refused,
        "readback": passed,
        "cleanup": not any(scratch.glob(CHECK_SCRATCH_PREFIX + "*")),
    }


def publish_release_mirror_check(
    root: Path,
    environment: Mapping[str, str],
    settings: MirrorSettings,
    output: Path,
    *,
    source_commit: str,
    execute: NativeRunner = run_command,
    resolve_identity: Callable[..., tuple[RunIdentity, str]] | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Run the check in release.mirror and write its files (V7).

    receipt.json is staged privately and promoted into output only when the
    check passed and the evidence scan is clean. The smoke record of the
    registered job is written whether the check passes or fails; a failure is
    raised after it, carrying the SMOKE_RECORD_WRITTEN note.

    :param root: Project checkout.
    :param environment: CI job environment.
    :param settings: Settings from read_settings(push=False).
    :param output: reports/release-mirror; it must not exist.
    :param source_commit: Checkout commit.
    :param execute: Native command runner; tests replace it.
    :param resolve_identity: Native run identity resolver; tests replace it.
    :returns: The receipt and the smoke record.
    :raises ReleaseMirrorInputError: output exists.
    :raises ReleaseMirrorCheckError: A digest or a payload pair is missing,
        trust fails, or Harbor reports the absent digest present; the smoke
        record is already written.
    :raises HttpApiError: A Harbor read failed (a status other than 200 or
        404, exhausted retries or a token failure); the smoke record is
        already written, with negative_path false.
    :raises NativeCommandError: openssl timed out or its output was not
        captured; the smoke record is already written, with negative_path false.
    :raises OSError: A scratch or receipt write failed; the smoke record is
        already written, with negative_path false.
    :raises ValueError: CI_JOB_NAME, the inventory entry or the runner binding
        is missing or invalid, or anonymous pull is not granted.
    """
    if output.exists():
        raise ReleaseMirrorInputError(
            str(output) + " must not exist; the check promotes fresh evidence"
        )
    scan_timeout = required_positive_integer(
        environment, ci_key(project_name(root), EVIDENCE_SCAN_TIMEOUT)
    )
    job = registered_job(
        root, environment, RELEASE_MIRROR_JOB, resolve_identity=resolve_identity
    )
    deadline = time.monotonic() + settings.timeout + scan_timeout
    receipt: dict[str, object] | None = None
    failure: (
        ReleaseMirrorCheckError
        | HttpApiError
        | NativeCommandError
        | OSError
        | ValueError
        | None
    ) = None
    with private_registered_output(
        environment, job, output.parent, deadline=deadline
    ) as publication:
        try:
            receipt = check_release_mirror(
                settings.release_image,
                settings.digest_sources,
                trust_bundle=settings.trust_bundle,
                source_commit=source_commit,
                timeout=settings.timeout,
                concurrency=settings.concurrency,
                execute=execute,
                scratch=output.parent,
            )
            write_receipt(root, publication.directory, receipt)
        except (
            ReleaseMirrorCheckError,
            HttpApiError,
            NativeCommandError,
            OSError,
            ValueError,
        ) as error:
            # An inconclusive Harbor or openssl answer is not a refused absent
            # digest; a receipt write that failed may have left a partial file.
            receipt, failure = None, error
            _discard_staged_result(publication.directory)
        sanitized, warnings = publication.publish(publication.directory, output)
    absent_refused = receipt is not None or (
        isinstance(failure, ReleaseMirrorCheckError) and failure.absent_refused
    )
    smoke = write_registered_record(
        root,
        environment,
        job,
        check_smoke_checks(receipt, output.parent, absent_refused=absent_refused),
        evidence_sanitized=sanitized,
        warnings=warnings,
    )
    if receipt is None:
        error = failure or ReleaseMirrorCheckError("the check wrote no receipt")
        error.add_note(SMOKE_RECORD_WRITTEN)
        raise error
    return receipt, smoke
