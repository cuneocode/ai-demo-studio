"""Install and read back the project's declared Linux toolbox dependencies.

The manifest-first package/archive/Go/npm/uv routes are adopted from Brain-net.
Installation happens only while building the dedicated image.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import argparse
import hashlib
import importlib.metadata
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Final, cast

from scripts.lib.project_config import read_yaml
from scripts.lib.ssh_keys import public_key_identity, sha256_fingerprint

from .toolbox_archive import archive_entries as archive_entries  # noqa: PLC0414
from .toolbox_archive import extract_archive
from .toolbox_manifest import (
    MINIFORGE_RECEIPT,
    PRISM_COMMAND,
    SHA256_LIST_FIELD,
    DistributionPin,
    ToolboxSpec,
    parse_toolbox_spec,
    render_manifest,
    required_commands,
    validate_toolbox_checksums,
    verify_commands,
)
from .toolbox_output import NativeRunner
from .toolbox_process import run_command
from .toolbox_signals import recoverable_signals
from .toolbox_toolchain import package_pins

MUTMUT_COMMAND: Final = "mutmut"
SOURCE_RECEIPTS: Final = "source-receipts.json"


def installed_distribution_versions(
    pins: Mapping[str, DistributionPin],
) -> dict[str, str]:
    """Read installed versions and compare them with the canonical toolbox pins."""
    versions: dict[str, str] = {}
    for name, pin in pins.items():
        version = importlib.metadata.version(name)
        if version != pin.version:
            raise RuntimeError("installed distribution version differs from its pin")
        versions[name] = version
    return versions


def install_pinned_wheels(
    pins: Mapping[str, DistributionPin], directory: Path
) -> dict[str, str]:
    """Verify and install already-built wheels from the read-only build volume.

    :param pins: Version, artifact filename and SHA256 declared in toolbox.yaml.
    :param directory: Read-only directory populated by the verified ConfigMap.
    :returns: Independently read-back installed versions.
    :raises ValueError: Wheel bytes differ from the pinned build artifact.
    :raises RuntimeError: Installation, version read-back or the CLI probe fails.
    """
    if not pins:
        raise ValueError("an installed distribution pin is required")
    for pin in pins.values():
        wheel = directory / pin.filename
        with wheel.open("rb") as source:
            observed = hashlib.file_digest(source, "sha256").hexdigest()
        if observed != pin.sha256:
            raise ValueError("wheel checksum differs from the canonical toolbox pin")
        run_command(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-deps",
                str(wheel),
            ],
            timeout=120,
        )
    versions = installed_distribution_versions(pins)
    command_readback(PRISM_COMMAND)
    return versions


def source_url(template: str, machine: str) -> str:
    """Resolve existing manifest architecture placeholders without shell code.

    :param template: HTTPS archive URL declared in the manifest.
    :param machine: Actual Linux machine architecture.
    :returns: Concrete HTTPS source URL.
    :raises ValueError: Architecture, scheme or placeholder is unsupported.
    """
    if machine in ("x86_64", "amd64"):
        values = {
            "arch": "amd64",
            "conda_arch": "x86_64",
            "node_arch": "x64",
            "shell_arch": "x86_64",
            "oc_arch": "linux",
        }
    elif machine in ("aarch64", "arm64"):
        values = {
            "arch": "arm64",
            "conda_arch": "aarch64",
            "node_arch": "arm64",
            "shell_arch": "aarch64",
            "oc_arch": "linux-arm64",
        }
    else:
        raise ValueError("unsupported toolbox architecture")
    try:
        url = template.format_map(values)
    except (KeyError, ValueError) as error:
        raise ValueError("unsupported archive placeholder") from error
    if not url.startswith("https://") or "{" in url or "}" in url:
        raise ValueError("archive source must be HTTPS")
    return url


def download_source(source: Mapping[str, object], target: Path) -> dict[str, str]:
    """Download a declared HTTPS source and verify its optional checksum.

    :param source: Manifest source with URL and optional SHA256.
    :param target: Owned destination for downloaded bytes.
    :returns: Resolved source URL and observed SHA256 receipt.
    :raises ValueError: Source declaration, redirect or checksum is invalid.
    """
    template = source.get("url")
    if not isinstance(template, str):
        raise ValueError("source URL is required")  # noqa: TRY004
    url = source_url(template, platform.machine())
    digest = hashlib.sha256()
    with (
        urllib.request.urlopen(url, timeout=120) as response,
        target.open("wb") as destination,
    ):
        if not response.geturl().startswith("https://"):
            raise ValueError("source redirected outside HTTPS")
        while block := response.read(1024 * 1024):
            digest.update(block)
            destination.write(block)
    actual = digest.hexdigest()
    expected = source.get("sha256")
    if expected is not None and expected != actual:
        raise ValueError("source checksum does not match its declaration")
    return {"url": url, "sha256": actual}


def install_archive(
    source: Mapping[str, object], receipts: list[dict[str, str]]
) -> None:
    """Download, validate and install one manifest-owned archive.

    :param source: Existing Linux archive declaration.
    :param receipts: Mutable build receipt for resolved URL and actual SHA256.
    :raises ValueError: Archive declarations, checksums or members are unsafe.
    """
    strip = source.get("stripComponents", 0)
    if type(strip) is not int:
        raise ValueError("archive stripComponents must be an integer")
    with tempfile.TemporaryDirectory(prefix="toolbox-download-") as temporary:
        archive = Path(temporary) / "archive"
        receipt = download_source(source, archive)
        extracted = Path(temporary) / "files"
        extracted.mkdir()
        extract_archive(archive, extracted, strip)
        files = source.get("files")
        if files is None:
            shutil.copytree(
                extracted,
                "/usr/local",
                dirs_exist_ok=True,
                symlinks=True,
            )
        elif isinstance(files, list) and all(isinstance(item, str) for item in files):
            for item in files:
                member_path = PurePosixPath(item)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise ValueError("archive executable path is unsafe")
                installed_target = Path("/usr/local/bin") / member_path.name
                shutil.copyfile(extracted / item, installed_target)
                installed_target.chmod(0o755)
        else:
            raise ValueError("archive files must be a list of relative paths")
        receipts.append(receipt)


def install_manifest(manifest: Mapping[str, object], root: Path) -> None:
    """Install all declared Linux routes while building the image as root.

    :param manifest: Complete project dependency declaration.
    :param root: Directory containing the manifest and optional version files.
    :raises ValueError: A required dependency has no supported installation route.
    """
    required = required_commands(manifest)
    dependencies = manifest["dependencies"]
    if not isinstance(dependencies, list):
        raise ValueError("dependencies must be a list")  # noqa: TRY004
    packages: set[str] = set()
    for dependency in dependencies:
        if not isinstance(dependency, dict):
            raise ValueError("dependency must be an object")  # noqa: TRY004
        apt = dependency.get("apt", [])
        if not isinstance(apt, list) or any(not isinstance(item, str) for item in apt):
            raise ValueError("apt packages must be a list of names")
        if dependency.get("platform", "linux") == "linux":
            packages.update(apt)
    install_packages(sorted(packages))
    receipt_file = root / SOURCE_RECEIPTS
    receipts: list[dict[str, str]] = (
        json.loads(receipt_file.read_text()) if receipt_file.is_file() else []
    )
    for dependency in dependencies:
        if dependency.get("platform", "linux") != "linux":
            continue
        commands = dependency["commands"]
        source = dependency.get("linux")
        if all(shutil.which(command) for command in commands) and not isinstance(
            source, dict
        ):
            continue
        if not isinstance(source, dict):
            raise ValueError(  # noqa: TRY004
                "required dependency has no supported Linux source"
            )
        method = source.get("method")
        if method == "archive":
            install_archive(source, receipts)
        elif method == "download" and isinstance(source.get("destination"), str):
            destination = Path(source["destination"])
            with tempfile.TemporaryDirectory(prefix="toolbox-binary-") as temporary:
                binary = Path(temporary) / "binary"
                receipts.append(download_source(source, binary))
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(binary, destination)
                destination.chmod(0o755)
        elif method == "go" and isinstance(source.get("module"), str):
            run_command(["go", "install", source["module"]], timeout=1500)
        elif method in ("npm", "uv") and isinstance(source.get("package"), str):
            package = source["package"]
            version_file = dependency.get("versionFile")
            if isinstance(version_file, str) and (root / version_file).is_file():
                version = (root / version_file).read_text().strip()
                package += ("@" if method == "npm" else "==") + version
            arguments = (
                ["npm", "install", "--global", package]
                if method == "npm"
                else ["uv", "tool", "install", "--python", sys.executable, package]
            )
            run_command(arguments, timeout=600)
        else:
            raise ValueError("unsupported Linux installation method")
        if method in ("archive", "download"):
            receipts[-1]["name"] = dependency["name"]
    verify_commands(
        required, [command for command in required if shutil.which(command)]
    )
    receipt_file.write_text(json.dumps(receipts, indent=2) + "\n")


def install_packages(packages: Sequence[str]) -> None:
    """Install explicit bootstrap or manifest packages through one shared route.

    :param packages: Nonempty Debian package names declared by the caller.
    :raises ValueError: A package name is missing or looks like a CLI option.
    """
    if not packages or any(
        not package or package.startswith("-") for package in packages
    ):
        raise ValueError("explicit bootstrap package names are required")
    run_command(["apt-get", "update"])
    run_command(["apt-get", "install", "-y", "--no-install-recommends", *packages])


def bootstrap_environment(
    spec: ToolboxSpec, directory: Path, url: str, sha256: str
) -> None:
    """Install the verified Conda bootstrap and the manifest-owned environment."""
    install_packages(cast(list[str], spec.image_settings["bootstrapPackages"]))
    with tempfile.TemporaryDirectory(prefix="toolbox-miniforge-") as temporary:
        installer = Path(temporary) / "miniforge.sh"
        receipt = download_source({"url": url, "sha256": sha256}, installer)
        receipt["name"] = MINIFORGE_RECEIPT
        run_command(["bash", str(installer), "-b", "-p", "/opt/conda"], timeout=600)
    conda: list[object] = []
    pip: list[str] = []
    for name, pin in spec.packages.items():
        separator = "==" if pin["manager"] == "pip" else "="
        package = name + (separator + pin["version"] if "version" in pin else "")
        (pip if pin["manager"] == "pip" else conda).append(package)
    if pip:
        conda.append({"pip": pip})
    environment_file = directory / "environment.yml"
    environment_file.write_text(
        json.dumps(
            {
                "name": spec.image_settings["environmentName"],
                "channels": spec.image_settings["channels"],
                "dependencies": conda,
            },
            indent=2,
        )
        + "\n"
    )
    run_command(
        ["/opt/conda/bin/conda", "env", "create", "--file", str(environment_file)],
        timeout=1500,
    )
    (directory / SOURCE_RECEIPTS).write_text(json.dumps([receipt], indent=2) + "\n")


def ssh_keygen_readback(execute: NativeRunner | None = None) -> str:
    """Prove key generation, derivation, fingerprinting and private cleanup.

    :param execute: Optional native executor; omission resolves the current shared runner.
    :returns: Bounded public-key fingerprint evidence.
    :raises RuntimeError: OpenSSH behavior or cleanup differs from the contract.
    """
    runner = run_command if execute is None else execute
    with (
        recoverable_signals(),
        tempfile.TemporaryDirectory(prefix="toolbox-ssh-keygen-") as temporary,
    ):
        directory = Path(temporary)
        private_key = directory / "id_ed25519"
        public_key = directory / "id_ed25519.pub"
        runner(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                "toolbox-readback",
                "-f",
                str(private_key),
            ],
            timeout=30,
        )
        derived = public_key_identity(
            runner(["ssh-keygen", "-y", "-f", str(private_key)], timeout=30).stdout
        )
        try:
            published = public_key_identity(public_key.read_text())
        except OSError as error:
            raise RuntimeError(
                "ssh-keygen functional probe did not create a public key"
            ) from error
        if derived is None or published is None or derived != published:
            raise RuntimeError("ssh-keygen derived public key differs")
        fingerprint = runner(
            ["ssh-keygen", "-lf", str(public_key)], timeout=30
        ).stdout.strip()
        fields = fingerprint.split()
        if (
            len(fields) < 4
            or fields[0] != "256"
            or sha256_fingerprint(fingerprint) is None
            or fields[-1] != "(ED25519)"
        ):
            raise RuntimeError("ssh-keygen fingerprint evidence is invalid")
    if directory.exists():
        raise RuntimeError("ssh-keygen functional probe was not removed")
    return fingerprint.splitlines()[0][:300]


def command_readback(command: str, probe: Mapping[str, object] | None = None) -> str:
    """Run the command-specific bounded verification selected by the manifest.

    :param command: Required executable name from the validated manifest.
    :returns: Bounded first-line version or functional evidence.
    :raises RuntimeError: The selected probe fails or emits no evidence.
    """
    if probe is None:
        root = Path(__file__).resolve().parents[3]
        path = root / "toolbox.yaml"
        if not path.is_file():
            path = root / "platforms/component/toolbox/toolbox.yaml"
        document = cast(dict[str, object], read_yaml(path))
        metadata = cast(dict[str, str], document["metadata"])
        spec = parse_toolbox_spec(document, root, metadata["name"])
        probe = spec.probes[command]
    if probe.get("functional") == "ssh-keygen":
        return ssh_keygen_readback()
    arguments = [command, *cast(list[str], probe["arguments"])]
    # Mutmut discovers a source tree during import, before parsing --version.
    # The image copies scripts/lib, which Mutmut recognizes from scripts/.
    options = {}
    if probe.get("cwd") == "scripts":
        options["cwd"] = Path(__file__).resolve().parents[2]
    result = run_command(arguments, timeout=30, **options)
    output = result.stdout.strip().splitlines()
    if not output:
        raise RuntimeError("toolbox command read-back is empty")
    return output[0][:300]


def check_manifest(
    manifest: Mapping[str, object],
    spec_file: Path,
    *,
    verify_pins: bool = True,
    pins: Mapping[str, DistributionPin] | None = None,
) -> dict[str, object]:
    """Independently inspect tools, Python pins and positive/negative wiring.

    :param manifest: Exact image-bundled project declaration.
    :param spec_file: Image-bundled canonical toolbox declaration.
    :param verify_pins: Require current Python distribution versions when building.
    :param pins: Installed distribution pins declared by the canonical ToolboxSpec.
    :returns: JSON-compatible read-back with expected and actual commands.
    :raises RuntimeError: A required tool, Python pin or functional probe fails.
    """
    required = required_commands(manifest)
    observed = [command for command in required if shutil.which(command)]
    verify_commands(required, observed)
    packages = cast(dict[str, dict[str, str]], manifest["packages"])
    expected_python = packages["python"]["version"]
    if not platform.python_version().startswith(expected_python + "."):
        raise RuntimeError("toolbox Python version differs from its pin")
    versions: dict[str, str] = {"python": platform.python_version()}
    versions.update(installed_distribution_versions(pins or {}))
    if verify_pins:
        for package, expected in package_pins(spec_file).items():
            actual = importlib.metadata.version(package)
            if actual != expected:
                raise RuntimeError("validation package version differs from its pin")
            versions[package] = actual
    probes = cast(dict[str, dict[str, object]], manifest["probes"])
    for command in required:
        versions[command] = command_readback(command, probes[command])
    run_command(["bash", "-c", "test \"$(printf '%s' toolbox)\" = toolbox"], timeout=30)
    with tempfile.TemporaryDirectory(prefix="toolbox-smoke-") as temporary:
        directory = Path(temporary)
        fixture = directory / "fixture.py"
        fixture.write_text("print('toolbox')\n")
        run_command(
            ["ruff", "check", "--isolated", "--no-cache", str(fixture)], timeout=30
        )
        fixture.write_text("import os\n")
        negative = subprocess.run(
            ["ruff", "check", "--isolated", "--no-cache", str(fixture)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if negative.returncode != 1 or "F401" not in negative.stdout:
            raise RuntimeError("negative validation probe did not reject the fixture")
    if directory.exists():
        raise RuntimeError("toolbox smoke directory was not removed")
    source_receipts = json.loads((spec_file.parent / SOURCE_RECEIPTS).read_text())
    return {
        "status": "passed",
        "required": required,
        "observed": observed,
        "versions": versions,
        "positive_probe": "passed",
        "negative_probe": "passed",
        "cleanup_status": "passed",
        "spec_sha256": hashlib.sha256(spec_file.read_bytes()).hexdigest(),
        "source_receipts": source_receipts,
        "checksums": {item["name"]: item["sha256"] for item in source_receipts},
        "manifest_sha256": hashlib.sha256(
            json.dumps(manifest, sort_keys=True).encode()
        ).hexdigest(),
    }


def main() -> int:
    """Translate build/check arguments into the reusable manifest operations.

    :returns: Zero only after every declared command is installed or verified.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation", choices=("bootstrap", "install", "install-wheel", "check")
    )
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--wheel-directory", type=Path)
    parser.add_argument("--miniforge-url")
    parser.add_argument("--miniforge-sha256")
    parser.add_argument("--checksums", default="{}")
    parser.add_argument("--tools-only", action="store_true")
    arguments = parser.parse_args()
    if arguments.tools_only and arguments.operation != "check":
        parser.error("--tools-only is valid only for check")
    document = read_yaml(arguments.spec)
    if not isinstance(document, dict) or not isinstance(document.get("metadata"), dict):
        parser.error("toolbox specification metadata is required")
    spec = parse_toolbox_spec(
        document, arguments.spec.parent, document["metadata"].get("name")
    )
    manifest = render_manifest(spec)
    directory = arguments.spec.resolve().parent
    if arguments.operation == "bootstrap":
        if not arguments.miniforge_url or not arguments.miniforge_sha256:
            parser.error("bootstrap requires the Miniforge URL and checksum")
        bootstrap_environment(
            spec, directory, arguments.miniforge_url, arguments.miniforge_sha256
        )
    elif arguments.operation == "install-wheel":
        if not spec.pins or arguments.wheel_directory is None:
            parser.error("install-wheel requires pins and --wheel-directory")
        print(json.dumps(install_pinned_wheels(spec.pins, arguments.wheel_directory)))
        receipt_file = directory / SOURCE_RECEIPTS
        receipts = json.loads(receipt_file.read_text())
        receipts.extend(
            {"name": name, "sha256": pin.sha256, "artifact": pin.artifact_path}
            for name, pin in spec.pins.items()
        )
        receipt_file.write_text(json.dumps(receipts, indent=2) + "\n")
    elif arguments.operation == "install":
        checksums = json.loads(arguments.checksums)
        for dependency in manifest["dependencies"]:
            source = dependency.get("linux")
            if isinstance(source, dict) and (
                "sha256" in source or SHA256_LIST_FIELD in source
            ):
                source["sha256"] = checksums[dependency["name"]]
        install_manifest(manifest, directory)
    else:
        readback = check_manifest(
            manifest,
            arguments.spec,
            verify_pins=not arguments.tools_only,
            pins=spec.pins,
        )
        validate_toolbox_checksums(spec, readback["checksums"])
        print(json.dumps(readback))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
