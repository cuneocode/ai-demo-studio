"""Resolve project-owned configuration and explicitly supplied CI inputs.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import importlib
import os
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Final, Protocol, Self, cast

IMMUTABLE_IMAGE: Final = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
CI_NAMESPACE: Final = "CI_NAMESPACE"
STATE_REF_VARIABLE: Final = "STATE_REPOSITORY_REF"
WORKSPACE_STORAGE_CLASS: Final = "WORKSPACE_STORAGE_CLASS"
REGISTRY_SECRET: Final = "REGISTRY_SECRET"
TOOLBOX_REPOSITORY: Final = "TOOLBOX_REPOSITORY"
TOOLBOX_BOOTSTRAP_IMAGE: Final = "TOOLBOX_BOOTSTRAP_IMAGE"
TOOLBOX_BASE_IMAGE: Final = "TOOLBOX_BASE_IMAGE"
BOOTSTRAP_KUBECONFIG: Final = "BOOTSTRAP_KUBECONFIG"
TOOLBOX_IMAGE: Final = "PRISM_TOOLBOX_IMAGE"
# Prism subnet every cluster VM is created on (the dedicated deployer VLAN).
PRISM_SUBNET_VARIABLE: Final = "PRISM_SUBNET_UUID"
HARBOR_USERNAME: Final = "HARBOR_USERNAME"
HARBOR_PASSWORD: Final = "HARBOR_PASSWORD"
OPENSHIFT_PULL_SECRET: Final = "OPENSHIFT_PULL_SECRET_FILE"
OPENSHIFT_RELEASE_IMAGE: Final = "OPENSHIFT_RELEASE_IMAGE"
# Set by Kubernetes in every Pod; its presence proves an in-cluster CI job.
KUBERNETES_HOST: Final = "KUBERNETES_SERVICE_HOST"
# Refusal of an --apply outside a Pod or for another commit (require_cluster_apply).
CLUSTER_APPLY_REFUSAL: Final = (
    "--apply requires Kubernetes and --confirm-commit matching the checkout"
)
# Release mirror CI setting suffixes; ci_key(project, suffix) gives the full name.
MIRROR_SETTING: Final = "RELEASE_MIRROR"
DIGEST_SOURCES_SETTING: Final = "RELEASE_MIRROR_DIGEST_SOURCES"
CHANNEL_SETTING: Final = "RELEASE_MIRROR_CHANNEL"
TIMEOUT_SETTING: Final = "RELEASE_MIRROR_TIMEOUT_SECONDS"
CONCURRENCY_SETTING: Final = "RELEASE_MIRROR_CONCURRENCY"
# Settings without the project prefix.
VERSION_SETTING: Final = "OPENSHIFT_VERSION"
TRUST_BUNDLE_SETTING: Final = "NODE_TRUST_BUNDLE_FILE"
OPERATION_LIMIT_SUFFIXES: Final = (
    ("total_seconds", "OPERATION_TIMEOUT_SECONDS"),
    ("create_seconds", "CREATE_TIMEOUT_SECONDS"),
    ("noop_seconds", "NOOP_TIMEOUT_SECONDS"),
    ("combined_seconds", "COMBINED_TIMEOUT_SECONDS"),
)


class _YamlReader(Protocol):
    """Describe only the safe YAML parser used by configuration readers."""

    def safe_load(self, text: str) -> object:
        """Decode a YAML document without constructing arbitrary objects.

        :param text: Bounded configuration contents.
        :returns: Decoded configuration data.
        """
        ...

    def safe_load_all(self, text: str) -> Iterable[object]:
        """Decode every YAML document without constructing arbitrary objects."""
        ...


def _yaml_text(path: Path) -> str:
    """Read bounded ordinary YAML bytes for both supported document readers."""
    if path.is_symlink() or path.stat().st_size > 1024 * 1024:
        raise ValueError("Configuration must be a bounded ordinary file")
    return path.read_text(encoding="utf-8")


def read_yaml(path: Path) -> object:
    """Read bounded YAML with a lazily imported, preinstalled safe parser.

    :param path: Project-owned ordinary configuration file.
    :returns: Safely decoded document.
    :raises ValueError: The configuration file is oversized or a symlink.
    :raises OSError: The configuration is unavailable.
    :raises ImportError: The calling runtime does not supply PyYAML.
    """
    yaml = cast(_YamlReader, importlib.import_module("yaml"))
    return yaml.safe_load(_yaml_text(path))


def read_yaml_documents(path: Path) -> tuple[object, ...]:
    """Read an explicitly multi-document CI file through the same bounded reader.

    :param path: Project-owned ordinary YAML file.
    :returns: Every safely decoded document in its original order.
    :raises ValueError: The file is oversized or a symlink.
    :raises OSError: The configuration is unavailable.
    :raises ImportError: The runtime does not supply the existing YAML parser.
    """
    yaml = cast(_YamlReader, importlib.import_module("yaml"))
    return tuple(yaml.safe_load_all(_yaml_text(path)))


def read_yaml_alias(root: Path, alias: Path, expected_target: str) -> object:
    """Read one explicitly approved alias without relaxing ordinary readers.

    :param root: Checkout that must contain both the alias and its target.
    :param alias: Absolute path of the approved symbolic link.
    :param expected_target: Exact relative link text accepted by the caller.
    :returns: The ordinary target's safely decoded YAML document.
    :raises ValueError: The alias escapes, changes, chains, or is not ordinary.
    :raises OSError: The alias or target is unavailable.
    """
    root = root.resolve(strict=True)
    if (
        not alias.is_absolute()
        or not expected_target
        or Path(expected_target).is_absolute()
    ):
        raise ValueError("An absolute alias and explicit relative target are required")
    alias = Path(os.path.abspath(alias))
    target = Path(os.path.abspath(alias.parent / expected_target))
    for path, include_leaf in ((alias, False), (target, True)):
        if not path.is_relative_to(root):
            raise ValueError("Configuration alias must stay inside the checkout")
        candidates = (path, *path.parents) if include_leaf else path.parents
        for candidate in candidates:
            if candidate == root:
                break
            if candidate.is_symlink():
                raise ValueError("Configuration alias cannot contain chained links")
    if not alias.is_symlink() or os.readlink(alias) != expected_target:
        raise ValueError("Configuration alias must match its approved literal target")
    if not target.is_file():
        raise ValueError("Configuration alias requires an ordinary existing target")
    return read_yaml(target)


def find_spec(root: Path, filename: str) -> Path:
    """Find exactly one canonical spec in the nonignored project file set.

    :param root: Current Git checkout, including untracked nonignored changes.
    :param filename: Canonical basename declared by the project contract.
    :returns: Unique ordinary spec file inside the checkout.
    :raises ValueError: Discovery fails or finds no unique safe spec.
    :raises OSError: Git or the selected file is unavailable.
    """
    if not filename or Path(filename).name != filename:
        raise ValueError("A canonical spec basename is required")
    result = subprocess.run(
        (
            "git",
            "-C",
            str(root),
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode or len(result.stdout) > 1024 * 1024:
        raise ValueError("Canonical spec discovery requires a readable Git checkout")
    candidates = {
        root / relative
        for relative in result.stdout.split("\0")
        if relative
        and Path(relative).name == filename
        and not {".internal", ".git"}.intersection(Path(relative).parts)
    }
    if len(candidates) != 1:
        raise ValueError("Exactly one canonical " + filename + " is required")
    path = candidates.pop()
    if (
        path.is_symlink()
        or not path.is_file()
        or not path.resolve().is_relative_to(root.resolve())
    ):
        raise ValueError("Canonical spec must be an ordinary project file")
    return path


def binding_project(document: object) -> str:
    """Resolve the canonical project name from an already parsed binding.

    :param document: Actual project Standards binding document.
    :returns: Validated canonical project name.
    :raises ValueError: The binding or project name is invalid.
    """
    if (
        not isinstance(document, dict)
        or document.get("kind") != "ProjectStandardsBinding"
        or document.get("apiVersion") != "standards.spyroot.dev/v1alpha2"
    ):
        raise ValueError("A project Standards binding is required")
    metadata = document.get("metadata")
    name = metadata.get("name") if isinstance(metadata, dict) else None
    if not isinstance(name, str) or re.fullmatch(r"[a-z][a-z0-9-]*", name) is None:
        raise ValueError("A canonical project name is required")
    return name


def project_name(root: Path) -> str:
    """Read the project's name from its tracked root binding.

    :param root: Current project checkout.
    :returns: Canonical project name from binding metadata.
    :raises ValueError: Binding metadata is invalid.
    :raises OSError: The tracked binding is unavailable.
    """
    return binding_project(read_yaml(root / "standards-binding.yaml"))


def ci_key(project: str, suffix: str) -> str:
    """Construct one project-prefixed CI key without embedding project names.

    :param project: Canonical lowercase project name.
    :param suffix: Canonical uppercase CI input suffix.
    :returns: Uppercase key with project hyphens replaced by underscores.
    :raises ValueError: Either input cannot form the declared CI key.
    """
    if (
        re.fullmatch(r"[a-z][a-z0-9-]*", project) is None
        or re.fullmatch(r"[A-Z][A-Z0-9_]*", suffix) is None
    ):
        raise ValueError("Invalid project CI key components")
    return project.upper().replace("-", "_") + "_" + suffix


def require_cluster_apply(
    environment: Mapping[str, str], head: str, confirm_commit: str | None
) -> None:
    """Allow an --apply only in a Kubernetes Pod and for the checked-out commit.

    :param environment: Caller-owned process environment; KUBERNETES_HOST
        must be set in it.
    :param head: Commit the caller read from its checkout.
    :param confirm_commit: Value of --confirm-commit, or None.
    :raises ValueError: CLUSTER_APPLY_REFUSAL, when either condition fails.
    """
    if not environment.get(KUBERNETES_HOST) or confirm_commit != head:
        raise ValueError(CLUSTER_APPLY_REFUSAL)


def required_file(environment: Mapping[str, str], key: str) -> Path:
    """Return the path of one nonempty CI File variable.

    The message names only the key: a variable stored as text instead of a File
    holds the secret itself, and an OSError would repeat it as the file name.

    :param environment: Caller-owned CI input mapping.
    :param key: CI File variable name; its value is the file path.
    :returns: Path of a nonempty regular file.
    :raises ValueError: The input is missing, or does not name a nonempty file.
    """
    value = required_env(environment, key)
    try:
        path = Path(value)
        nonempty = path.is_file() and path.stat().st_size > 0
    except (OSError, ValueError):
        nonempty = False
    if not nonempty:
        raise ValueError(key + " must name a nonempty file")
    return path


def required_env(environment: Mapping[str, str], key: str) -> str:
    """Require a nonempty input from the explicitly supplied CI mapping.

    :param environment: Caller-owned CI input mapping.
    :param key: Required exact CI variable name.
    :returns: Original nonempty value, without logging or implicit fallback.
    :raises ValueError: The required input is absent or empty.
    """
    value = environment.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Required CI input is missing: " + key)
    return value


def required_image(environment: Mapping[str, str], key: str) -> str:
    """Require a digest-pinned image from the explicitly supplied CI mapping.

    :param environment: Caller-owned CI input mapping.
    :param key: Required exact CI variable name.
    :returns: Original immutable image reference, without implicit fallback.
    :raises ValueError: The input is absent, empty or not pinned by digest.
    """
    value = required_env(environment, key)
    if IMMUTABLE_IMAGE.fullmatch(value) is None:
        raise ValueError(key + " must pin an image by digest")
    return value


def positive_integer(value: object, key: str) -> int:
    """Parse positive ASCII decimal text without normalizing an invalid setting.

    :param value: Explicit runtime text, never an ambient environment lookup.
    :param key: Safe configuration key used in diagnostics.
    :returns: The positive integer represented by the supplied text.
    :raises ValueError: Input is missing, non-ASCII, malformed or nonpositive.
    """
    diagnostic = key + " requires positive ASCII decimal text"
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError(diagnostic)
    try:
        result = int(value)
    except ValueError:
        raise ValueError(diagnostic) from None
    if result <= 0:
        raise ValueError(diagnostic)
    return result


def required_positive_integer(environment: Mapping[str, str], key: str) -> int:
    """Require one explicit CI input and parse it through the shared numeric owner.

    :param environment: Caller-supplied CI mapping.
    :param key: Exact required runtime setting name.
    :returns: Validated positive integer with no default or ambient lookup.
    :raises ValueError: The setting is absent or malformed.
    """
    return positive_integer(required_env(environment, key), key)


@dataclass(frozen=True, slots=True)
class OperationLimits:
    """Carry explicit operation and reserve limits independently of CI transport."""

    total_seconds: int
    create_seconds: int
    noop_seconds: int
    combined_seconds: int

    def __post_init__(self) -> None:
        """Reject invalid direct construction without changing reserve accounting."""
        for item in fields(self):
            value = getattr(self, item.name)
            if type(value) is not int or value <= 0:
                raise ValueError(item.name + " requires a positive integer")

    @classmethod
    def environment_keys(cls, project: str) -> tuple[str, ...]:
        """Return the original CI names for explicitly transporting these limits.

        :param project: Canonical project name supplied by the caller.
        :returns: The four configuration keys in field order.
        """
        return tuple(ci_key(project, suffix) for _, suffix in OPERATION_LIMIT_SUFFIXES)

    @classmethod
    def from_environment(cls, environment: Mapping[str, str], project: str) -> Self:
        """Read all four limits from the explicit selected CI configuration.

        :param environment: Caller-owned mapping; no ambient environment is read.
        :param project: Canonical project name supplied by the existing owner.
        :returns: Immutable limits without numeric fallbacks.
        :raises ValueError: Any required setting is missing or invalid.
        """
        return cls(
            **{
                name: required_positive_integer(environment, ci_key(project, suffix))
                for name, suffix in OPERATION_LIMIT_SUFFIXES
            }
        )

    def as_environment(self, project: str) -> dict[str, str]:
        """Carry selected values across native jobs under their original CI names.

        :param project: Canonical project name supplied by the caller.
        :returns: Original setting names mapped to validated decimal text.
        """
        return {
            ci_key(project, suffix): str(getattr(self, name))
            for name, suffix in OPERATION_LIMIT_SUFFIXES
        }


def resolve_dev_cluster_name(environment: Mapping[str, str]) -> str:
    """Resolve the development name from the run's explicitly supplied CI input.

    :param environment: Run-owned mapping containing ``DEV_CLUSTER``.
    :returns: Supplied development-cluster name without a fallback or mutation.
    :raises ValueError: ``DEV_CLUSTER`` is absent, empty or whitespace-only.
    """
    return required_env(environment, "DEV_CLUSTER")
