"""Load the canonical toolbox specification and render installer metadata.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import Final

from scripts.lib.http_api import (
    REQUEST_TIMEOUT,
    TRANSIENT_ATTEMPTS,
    exchange,
    retry_transient,
)
from scripts.lib.project_config import find_spec, project_name, read_yaml

API_VERSION: Final = "standards.spyroot.dev/v1alpha1"
KIND: Final = "ToolboxSpec"
TOOL: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
VARIABLE: Final = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")
SHA256: Final = re.compile(r"[a-f0-9]{64}")
# Linux installer field naming a sha256sum list file in the archive URL's
# directory, read when the build arguments are resolved, instead of a literal
# or CI-variable sha256.
SHA256_LIST_FIELD: Final = "sha256List"
# sha256sum marks a file hashed in binary mode with "*" before its name.
BINARY_MODE_MARKER: Final = "*"
# Exit status of the checksum-from-list command for a list without the file.
CHECKSUM_LIST_INVALID_EXIT: Final = os.EX_DATAERR
PRISM_DISTRIBUTION: Final = "nutanix-prism-common"
PRISM_COMMAND: Final = "nutanixctl"
MINIFORGE_RECEIPT: Final = "miniforge"
WHEEL_DIRECTORY: Final = "/opt/toolbox/wheels"
WHEEL_VOLUME_NAME: Final = "prism-wheel"
WHEEL_FILE_MODE: Final = 0o644
RUNTIME_PIN_FIELDS: Final = frozenset(("packages", "probes", "image"))


@dataclass(frozen=True, slots=True)
class DistributionPin:
    """Identify one exact distribution and its already-built GitLab artifact."""

    version: str
    sha256: str
    project_id: int
    job_id: int
    artifact_path: str

    @property
    def filename(self) -> str:
        """Return the artifact's wheel filename for the build-volume lookup."""
        return PurePosixPath(self.artifact_path).name


def distribution_pins(value: object) -> dict[str, DistributionPin]:
    """Validate the optional installed Prism distribution declaration."""
    if value == {}:
        return {}
    if not isinstance(value, dict) or set(value) - RUNTIME_PIN_FIELDS != {
        PRISM_DISTRIBUTION
    }:
        raise ValueError("distribution pins must declare the Prism package")
    pin = value[PRISM_DISTRIBUTION]
    if not isinstance(pin, dict) or set(pin) != {"version", "sha256", "artifact"}:
        raise ValueError("distribution pin fields are invalid")
    version, sha256, artifact = pin["version"], pin["sha256"], pin["artifact"]
    if (
        not isinstance(version, str)
        or TOOL.fullmatch(version) is None
        or not isinstance(sha256, str)
        or SHA256.fullmatch(sha256) is None
        or not isinstance(artifact, dict)
        or set(artifact) != {"projectId", "jobId", "path"}
        or not isinstance(artifact["path"], str)
        or any(
            type(artifact[key]) is not int or artifact[key] <= 0
            for key in ("projectId", "jobId")
        )
    ):
        raise ValueError("distribution pin identity is invalid")
    path = artifact["path"]
    relative = PurePosixPath(path)
    expected = f"{PRISM_DISTRIBUTION.replace('-', '_')}-{version}-py3-none-any.whl"
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or relative.as_posix() != path
        or relative.name != expected
    ):
        raise ValueError("distribution artifact must name the pinned wheel")
    return {
        PRISM_DISTRIBUTION: DistributionPin(
            version, sha256, artifact["projectId"], artifact["jobId"], path
        )
    }


@dataclass(frozen=True, slots=True)
class LinuxInstall:
    """Describe one non-Apt Linux installation route."""

    method: str
    package: str | None = None
    url: str | None = None
    destination: str | None = None
    sha256: str | None = None
    strip_components: int | None = None
    files: tuple[str, ...] = ()
    sha256_list: str | None = None

    def rendered(self) -> dict[str, object]:
        """Return the nonempty installer fields in canonical order."""
        result: dict[str, object] = {"method": self.method}
        for key, value in (
            ("package", self.package),
            ("url", self.url),
            ("destination", self.destination),
            ("sha256", self.sha256),
            (SHA256_LIST_FIELD, self.sha256_list),
            ("stripComponents", self.strip_components),
        ):
            if value is not None:
                result[key] = value
        if self.files:
            result["files"] = list(self.files)
        return result


@dataclass(frozen=True, slots=True)
class DependencySpec:
    """Bind one toolbox dependency to commands and an installation route."""

    name: str
    commands: tuple[str, ...]
    apt: tuple[str, ...] = ()
    linux: LinuxInstall | None = None

    def rendered(self) -> dict[str, object]:
        """Return one toolchain-manifest dependency record."""
        result: dict[str, object] = {
            "name": self.name,
            "commands": list(self.commands),
        }
        if self.apt:
            result["apt"] = list(self.apt)
        if self.linux is not None:
            result["linux"] = self.linux.rendered()
        return result


@dataclass(frozen=True, slots=True)
class ToolboxSpec:
    """Retain validated canonical toolbox inputs without environment values."""

    name: str
    tools: tuple[str, ...]
    dependencies: tuple[DependencySpec, ...]
    environment_file: Path
    image_variable: str
    pins: Mapping[str, DistributionPin] = field(default_factory=dict)
    packages: Mapping[str, dict[str, str]] = field(default_factory=dict)
    probes: Mapping[str, dict[str, object]] = field(default_factory=dict)
    image_settings: Mapping[str, object] = field(default_factory=dict)


def _runtime_pins(
    value: object, commands: tuple[str, ...]
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, object]], dict[str, object]]:
    """Read package, probe and image declarations from the canonical pins."""
    if not isinstance(value, dict):
        raise ValueError("toolbox pins must be an object")  # noqa: TRY004 - preserve parser ValueError API
    if not RUNTIME_PIN_FIELDS.intersection(value):
        return {}, {}, {}
    packages, probes, image = (
        value.get(key) for key in ("packages", "probes", "image")
    )
    if not isinstance(packages, dict) or not packages:
        raise ValueError("toolbox package pins are required")
    for name, pin in packages.items():
        if (
            not isinstance(name, str)
            or TOOL.fullmatch(name) is None
            or not isinstance(pin, dict)
            or set(pin) - {"version", "manager"}
            or pin.get("manager") not in ("conda", "pip")
            or (
                "version" in pin
                and (
                    not isinstance(pin["version"], str)
                    or TOOL.fullmatch(pin["version"]) is None
                )
            )
        ):
            raise ValueError("toolbox package pin is invalid")
    if any(
        not isinstance(packages.get(name), dict) or "version" not in packages[name]
        for name in ("python", "PyYAML")
    ):
        raise ValueError("Python and PyYAML versions are required for bootstrap")
    if (
        not isinstance(probes, dict)
        or set(probes) != {"default", "commands"}
        or not isinstance(probes["default"], dict)
        or not isinstance(probes["commands"], dict)
        or set(probes["commands"]) - set(commands)
        or any(not isinstance(value, dict) for value in probes["commands"].values())
    ):
        raise ValueError("toolbox probe overrides must name declared commands")
    resolved_probes = {
        command: dict(probes["default"], **probes["commands"].get(command, {}))
        for command in commands
    }
    for probe in resolved_probes.values():
        if not isinstance(probe, dict) or set(probe) - {
            "arguments",
            "cwd",
            "functional",
        }:
            raise ValueError("toolbox command probe is invalid")
        arguments = probe.get("arguments")
        if (
            not isinstance(arguments, list)
            or any(not isinstance(item, str) or "\n" in item for item in arguments)
            or probe.get("cwd") not in (None, "scripts")
            or probe.get("functional") not in (None, "ssh-keygen")
        ):
            raise ValueError("toolbox command probe arguments are invalid")
    if not isinstance(image, dict) or set(image) != {
        "environmentName",
        "channels",
        "bootstrapPackages",
        "miniforgeUrl",
        "miniforgeSha256",
        "baseImage",
    }:
        raise ValueError("toolbox image settings are invalid")
    if (
        not isinstance(image["environmentName"], str)
        or TOOL.fullmatch(image["environmentName"]) is None
    ):
        raise ValueError("toolbox environment name is invalid")
    _strings(image["channels"], "toolbox channels")
    _strings(image["bootstrapPackages"], "toolbox bootstrap packages")
    for key in ("miniforgeUrl", "miniforgeSha256", "baseImage"):
        if not isinstance(image[key], str) or VARIABLE.fullmatch(image[key]) is None:
            raise ValueError("toolbox bootstrap source must reference CI variables")
    return packages, resolved_probes, image


def _resolved(value: str, environment: Mapping[str, str]) -> str:
    """Resolve a declared CI variable and reject missing bindings."""
    match = VARIABLE.fullmatch(value)
    if match is None:
        return value
    resolved = environment.get(match.group(1), "")
    if not resolved:
        raise ValueError(f"Required CI variable is missing: {match.group(1)}")
    return resolved


def checksum_from_list(text: str, filename: str) -> str:
    """Return the sha256 a sha256sum list gives for one file.

    Every line whose second whitespace field is the file name, after the
    binary-mode marker "*" is removed, matches. Exactly one line must match,
    and its first field must be a lowercase 64-hex sha256. This is the one
    parser of such lists; scripts/lib/openshift_nutanix.sh calls it through
    main().

    :param text: sha256sum output, one "<sha256>  <file>" or
        "<sha256> *<file>" line per file, as in sha256sum.txt of a
        mirror.openshift.com release directory.
    :param filename: File name, the last path segment of the archive URL.
    :returns: The file's sha256.
    :raises ValueError: No line or several lines name the file, or its
        checksum is not 64 lowercase hex characters.
    """
    found = [
        fields[0]
        for line in text.splitlines()
        if len(fields := line.split()) > 1
        and fields[1].removeprefix(BINARY_MODE_MARKER) == filename
    ]
    if len(found) != 1 or SHA256.fullmatch(found[0]) is None:
        raise ValueError(
            "checksum list must name " + filename + " exactly once with a sha256"
        )
    return found[0]


def read_checksum_list(url: str, deadline: float) -> str:
    """Read a sha256sum list over HTTPS within the caller's deadline.

    Each attempt gets REQUEST_TIMEOUT seconds or what is left of the deadline,
    whichever is less. A transport failure or a transient status is repeated,
    TRANSIENT_ATTEMPTS attempts in all (http_api.retry_transient).

    :param url: sha256sum list URL.
    :param deadline: time.monotonic() value at which the budget ends.
    :raises ValueError: The deadline is reached before an attempt.
    :raises HttpApiError: The last attempt fails, or a non-transient status.
    """

    def read() -> tuple[int, str | None, bytes]:
        """Read the list once; exchange raises for every non-2xx status."""
        budget = min(REQUEST_TIMEOUT, deadline - time.monotonic())
        if budget <= 0:
            raise ValueError("checksum list read reached its deadline: " + url)
        raw, _ = exchange("GET", url, None, {}, timeout=budget)
        return HTTPStatus.OK, None, raw

    raw = retry_transient(read, attempts=TRANSIENT_ATTEMPTS, deadline=deadline)
    return raw.decode("utf-8")


def _download_checksum(
    source: LinuxInstall,
    environment: Mapping[str, str],
    read_text: Callable[[str], str],
) -> str | None:
    """Return the sha256 of one download: declared, or read from its list."""
    if source.sha256 is not None:
        return _resolved(source.sha256, environment)
    if source.sha256_list is None or source.url is None:
        return None
    filename = urllib.parse.urlsplit(source.url).path.rsplit("/", 1)[-1]
    return checksum_from_list(
        read_text(urllib.parse.urljoin(source.url, source.sha256_list)), filename
    )


def toolbox_build_arguments(
    spec: ToolboxSpec,
    environment: Mapping[str, str],
    *,
    deadline: float,
    read_text: Callable[[str, float], str] = read_checksum_list,
) -> dict[str, str]:
    """Resolve the bootstrap inputs passed to the existing image build.

    A download declared with sha256List gets the sha256 that list, read from
    the archive URL's directory, gives for the archive file name.

    :param spec: Loaded toolbox specification.
    :param environment: CI job environment.
    :param deadline: time.monotonic() value that ends every sha256List read.
    :param read_text: Reader of a sha256List URL and the deadline; tests
        replace it.
    :returns: Build arguments of platforms/component/toolbox/Containerfile.
    :raises ValueError: A CI variable is missing, or a checksum is invalid.
    """
    image = spec.image_settings
    url = _resolved(str(image["miniforgeUrl"]), environment)
    sha256 = _resolved(str(image["miniforgeSha256"]), environment)
    if not url.startswith("https://") or SHA256.fullmatch(sha256) is None:
        raise ValueError("Miniforge source or checksum is invalid")
    downloads = {
        dependency.name: checksum
        for dependency in spec.dependencies
        if dependency.linux is not None
        and (
            checksum := _download_checksum(
                dependency.linux,
                environment,
                lambda url: read_text(url, deadline),
            )
        )
        is not None
    }
    if any(SHA256.fullmatch(value) is None for value in downloads.values()):
        raise ValueError("toolbox download checksum is invalid")
    return {
        "TOOLBOX_PYYAML_VERSION": spec.packages["PyYAML"]["version"],
        "TOOLBOX_MINIFORGE_URL": url,
        "TOOLBOX_MINIFORGE_SHA256": sha256,
        "TOOLBOX_ENVIRONMENT": str(image["environmentName"]),
        "TOOLBOX_DOWNLOAD_CHECKSUMS": json.dumps(downloads, sort_keys=True),
    }


def toolbox_base_image(spec: ToolboxSpec, environment: Mapping[str, str]) -> str:
    """Resolve the manifest-owned base before the existing registry mirror."""
    return _resolved(str(spec.image_settings["baseImage"]), environment)


def validate_toolbox_checksums(spec: ToolboxSpec, observed: object) -> dict[str, str]:
    """Validate the image's download receipts against their manifest owners."""
    declared: dict[str, str | None] = {
        name: pin.sha256 for name, pin in spec.pins.items()
    }
    declared.update(
        (dependency.name, dependency.linux.sha256)
        for dependency in spec.dependencies
        if dependency.linux is not None and dependency.linux.url is not None
    )
    declared[MINIFORGE_RECEIPT] = str(spec.image_settings["miniforgeSha256"])
    if not isinstance(observed, dict) or set(observed) != set(declared):
        raise ValueError("toolbox download receipt names differ from the manifest")
    if any(
        not isinstance(value, str) or SHA256.fullmatch(value) is None
        for value in observed.values()
    ):
        raise ValueError("toolbox download receipt checksum is invalid")
    for name, expected in declared.items():
        if (
            expected is not None
            and VARIABLE.fullmatch(expected) is None
            and observed[name] != expected
        ):
            raise ValueError("toolbox download receipt differs from its literal pin")
    return dict(observed)


def declared_tool_version(spec: ToolboxSpec, command: str) -> str:
    """Read a package-manager version without discovering a Git checkout."""
    if command in spec.packages:
        return spec.packages[command]["version"]
    for dependency in spec.dependencies:
        source = dependency.linux
        if command in dependency.commands and source is not None and source.package:
            package, separator, version = source.package.rpartition("@")
            if package and separator and version:
                return version
    raise ValueError("toolbox tool has no declared package version")


def _strings(value: object, field: str) -> tuple[str, ...]:
    """Require a nonempty duplicate-free sequence of controlled names."""
    if (
        not isinstance(value, list)
        or not value
        or any(
            not isinstance(item, str) or TOOL.fullmatch(item) is None for item in value
        )
        or len(set(value)) != len(value)
    ):
        raise ValueError(f"{field} must contain unique executable names")
    return tuple(value)


def _archive_files(value: object) -> tuple[str, ...]:
    """Require safe, unique relative archive member paths when selected."""
    if value is None:
        return ()
    if not isinstance(value, list) or not value:
        raise ValueError("archive files must contain relative member paths")
    files: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError("archive files must contain relative member paths")
        relative = PurePosixPath(item)
        if (
            relative.is_absolute()
            or "." in relative.parts
            or ".." in relative.parts
            or relative.as_posix() != item
        ):
            raise ValueError("archive files must contain relative member paths")
        files.append(item)
    if len(set(files)) != len(files):
        raise ValueError("archive files must contain unique member paths")
    return tuple(files)


def _linux(value: object) -> LinuxInstall | None:
    """Validate one supported canonical Linux installer declaration."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value).difference(
        {
            "method",
            "package",
            "url",
            "destination",
            "sha256",
            SHA256_LIST_FIELD,
            "stripComponents",
            "files",
        }
    ):
        raise ValueError("linux installer declaration is invalid")
    method = value.get("method")
    if method not in ("archive", "download", "npm"):
        raise ValueError("linux installer method is unsupported")
    fields: dict[str, str | None] = {}
    for key in ("package", "url", "destination", "sha256", SHA256_LIST_FIELD):
        item = value.get(key)
        if item is not None and (not isinstance(item, str) or not item):
            raise ValueError("linux installer value is invalid")
        fields[key] = item
    sha256 = fields["sha256"]
    sha256_list = fields[SHA256_LIST_FIELD]
    if (
        sha256 is not None
        and SHA256.fullmatch(sha256) is None
        and VARIABLE.fullmatch(sha256) is None
    ):
        raise ValueError("linux installer sha256 is invalid")
    if sha256_list is not None and (
        sha256 is not None
        or fields["url"] is None
        or not fields["url"].startswith("https://")
        or "/" in sha256_list
        or sha256_list in (".", "..")
    ):
        raise ValueError(
            "linux installer sha256List needs a URL and no sha256; "
            "it names a file beside the HTTPS archive"
        )
    strip_components = value.get("stripComponents")
    if strip_components is not None and (
        type(strip_components) is not int or strip_components < 0
    ):
        raise ValueError("archive stripComponents must be a nonnegative integer")
    files = _archive_files(value.get("files"))
    if method == "npm" and fields["package"] is None:
        raise ValueError("npm installer requires a package")
    if method == "download" and (
        fields["url"] is None or fields["destination"] is None
    ):
        raise ValueError("download installer requires URL and destination")
    if method == "archive" and (
        fields["url"] is None
        or (sha256 is None and sha256_list is None)
        or strip_components is None
    ):
        raise ValueError(
            "archive installer requires URL, sha256 or sha256List and stripComponents"
        )
    if method != "archive" and (strip_components is not None or files):
        raise ValueError("archive fields require the archive installer method")
    return LinuxInstall(
        method,
        package=fields["package"],
        url=fields["url"],
        destination=fields["destination"],
        sha256=sha256,
        strip_components=strip_components,
        files=files,
        sha256_list=sha256_list,
    )


def _dependency(value: object) -> DependencySpec:
    """Validate one dependency from the project ToolboxSpec extension."""
    if not isinstance(value, dict) or set(value).difference(
        {"name", "commands", "apt", "linux"}
    ):
        raise ValueError("toolbox dependency declaration is invalid")
    name = value.get("name")
    if not isinstance(name, str) or TOOL.fullmatch(name) is None:
        raise ValueError("toolbox dependency name is invalid")
    commands = _strings(value.get("commands"), "dependency commands")
    apt_value = value.get("apt", [])
    apt = () if apt_value == [] else _strings(apt_value, "apt packages")
    return DependencySpec(name, commands, apt, _linux(value.get("linux")))


def parse_toolbox_spec(document: object, root: Path, expected_name: str) -> ToolboxSpec:
    """Validate one canonical project ToolboxSpec document."""
    if not isinstance(document, dict) or set(document) != {
        "apiVersion",
        "kind",
        "metadata",
        "spec",
    }:
        raise ValueError("toolbox specification fields are invalid")
    metadata, body = document.get("metadata"), document.get("spec")
    if (
        document.get("apiVersion") != API_VERSION
        or document.get("kind") != KIND
        or not isinstance(metadata, dict)
        or set(metadata) != {"name"}
        or metadata.get("name") != expected_name
        or not isinstance(body, dict)
        or set(body).difference(
            {"tools", "dependencies", "environmentFile", "image", "pins"}
        )
        or not {"tools", "dependencies", "image"} <= set(body)
    ):
        raise ValueError("toolbox identity or spec fields are invalid")
    tools = _strings(body.get("tools"), "spec.tools")
    raw_dependencies = body.get("dependencies")
    if not isinstance(raw_dependencies, list) or not raw_dependencies:
        raise ValueError("spec.dependencies must be a nonempty list")
    dependencies = tuple(_dependency(item) for item in raw_dependencies)
    names = [item.name for item in dependencies]
    if len(set(names)) != len(names):
        raise ValueError("dependency names must be unique")
    commands = tuple(
        sorted(
            {command for dependency in dependencies for command in dependency.commands}
        )
    )
    if tuple(sorted(tools)) != commands:
        raise ValueError("spec.tools must equal the dependency command set")
    environment = body.get("environmentFile", "environment.yml")
    if not isinstance(environment, str):
        raise ValueError("environmentFile must be a repository-relative path")  # noqa: TRY004 - preserve parser ValueError API
    relative = PurePosixPath(environment)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or relative.as_posix() != environment
    ):
        raise ValueError("environmentFile must be a repository-relative path")
    environment_file = root / Path(*relative.parts)
    if "environmentFile" in body and (
        environment_file.is_symlink() or not environment_file.is_file()
    ):
        raise ValueError("environmentFile must be an ordinary checkout file")
    image = body.get("image")
    if not isinstance(image, str) or (match := VARIABLE.fullmatch(image)) is None:
        raise ValueError("toolbox image must reference one CI variable")
    packages, probes, image_settings = _runtime_pins(body.get("pins", {}), tools)
    return ToolboxSpec(
        expected_name,
        tuple(sorted(tools)),
        dependencies,
        environment_file,
        match.group(1),
        distribution_pins(body.get("pins", {})),
        packages,
        probes,
        image_settings,
    )


def load_toolbox_spec(root: Path) -> ToolboxSpec:
    """Find and load the repository's unique canonical ToolboxSpec."""
    return parse_toolbox_spec(
        read_yaml(find_spec(root, "toolbox.yaml")), root, project_name(root)
    )


def render_manifest(spec: ToolboxSpec) -> dict[str, object]:
    """Render installer data from the canonical toolbox specification."""
    return {
        "kind": "toolchain_dependencies",
        "schema_version": "1.0",
        "dependencies": [dependency.rendered() for dependency in spec.dependencies],
        "packages": dict(spec.packages),
        "probes": dict(spec.probes),
        "image": dict(spec.image_settings),
    }


def write_manifest(path: Path, spec: ToolboxSpec) -> None:
    """Write deterministic rendered installer metadata to an ordinary path."""
    if path.is_symlink():
        raise ValueError("rendered manifest destination cannot be a symlink")
    path.write_text(
        json.dumps(render_manifest(spec), indent=2) + "\n", encoding="utf-8"
    )


def required_commands(manifest: Mapping[str, object]) -> tuple[str, ...]:
    """Derive the exact executable set from rendered installer metadata."""
    dependencies = manifest.get("dependencies")
    if not isinstance(dependencies, list) or not dependencies:
        raise ValueError("dependencies must be a nonempty list")
    names: set[str] = set()
    commands: set[str] = set()
    for dependency in dependencies:
        if not isinstance(dependency, dict):
            raise ValueError("dependency must be an object")  # noqa: TRY004 - preserve parser ValueError API
        name, values = dependency.get("name"), dependency.get("commands")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError("dependency names must be nonempty and unique")
        names.add(name)
        commands.update(_strings(values, "dependency commands"))
    if not commands:
        raise ValueError("no commands declared")
    return tuple(sorted(commands))


def verify_commands(required: Sequence[str], observed: Sequence[str]) -> None:
    """Require duplicate-free exact equality of declared and observed tools."""
    if (
        not required
        or len(set(required)) != len(required)
        or len(set(observed)) != len(observed)
        or set(required) != set(observed)
    ):
        raise ValueError("observed toolbox commands differ from spec.tools")


def main(arguments: Sequence[str] | None = None) -> int:
    """Print the sha256 a sha256sum list file gives for one file name.

    python3 -m scripts.lib.toolbox.toolbox_manifest checksum-from-list LIST NAME

    :param arguments: Command-line arguments; None reads sys.argv.
    :returns: 0 with the sha256 printed, or CHECKSUM_LIST_INVALID_EXIT when
        the list cannot be read or does not name the file once with a sha256.
    """
    parser = argparse.ArgumentParser(
        prog="python3 -m scripts.lib.toolbox.toolbox_manifest"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("checksum-from-list")
    command.add_argument("list", type=Path)
    command.add_argument("name")
    options = parser.parse_args(arguments)
    try:
        text = options.list.read_text(encoding="utf-8")
        print(checksum_from_list(text, options.name))
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return CHECKSUM_LIST_INVALID_EXIT
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
