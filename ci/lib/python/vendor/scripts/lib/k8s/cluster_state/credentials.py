"""Prepare and privately return one cluster's original GitLab credentials.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

from scripts.lib.ssh_keys import public_key_identity
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import run_command
from scripts.lib.toolbox.toolbox_signals import (
    defer_recoverable_signals,
    recoverable_signals,
)

from .backend import StateRepository, generate_ssh_credentials, validated_cluster_name
from .contracts import (
    CREDENTIAL_FIELDS,
    INSTALLER_KUBECONFIG_PATH,
    STATE_FAILURES,
    ClusterCredentials,
    CredentialReceipt,
    StateConflict,
    StateError,
)
from .workspace import _signature, operation_lock

CREDENTIAL_FILES: Final = CREDENTIAL_FIELDS
ATTEMPT_ACCESS_DIRECTORY: Final = "access-originals"
ATTEMPT_IDENTITY_FILE: Final = "identity.json"
ATTEMPT_FILES: Final = (*CREDENTIAL_FILES[:2], ATTEMPT_IDENTITY_FILE)
DIRECTORY_MODE: Final = 0o700
FILE_MODE: Final = 0o600
DIRECTORY_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
CREATE_FLAGS: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
KEY_DERIVATION_SECONDS: Final = 30
DirectoryLink = tuple[int, str, int]


class KeyTools(Protocol):
    """Accept independently supplied, bounded native key operations."""

    def generate(self) -> tuple[bytes, bytes]:
        """Return the original private and public files from one generation."""
        ...

    def public_key(self, private_key: bytes) -> bytes:
        """Derive the public identity from the supplied original private bytes."""
        ...


@dataclass(slots=True)
class NativeKeyTools:
    """Use the existing key generator and bounded native public-key derivation.

    :param directory: Private working directory owned by the lifecycle invocation.
    :param execute: Existing command executor, including the caller's diagnostics.
    """

    directory: Path
    execute: NativeRunner = run_command
    generated: int = field(default=0, init=False)

    def generate(self) -> tuple[bytes, bytes]:
        """Return the original pair from the shared generation owner."""
        self.generated += 1
        credentials = generate_ssh_credentials(self.directory, execute=self.execute)
        if credentials.ssh_private_key is None or credentials.ssh_public_key is None:
            raise StateError("cluster key generation did not return a complete pair")
        return credentials.ssh_private_key, credentials.ssh_public_key

    def public_key(self, private_key: bytes) -> bytes:
        """Derive the supplied original in an invocation-owned private directory.

        :param private_key: Original private bytes; never a bootstrap key.
        :returns: Native OpenSSH public-key output for identity verification.
        :raises OSError: Private materialization or cleanup fails.
        :raises RuntimeError: Native public derivation fails or times out.
        """
        with (
            recoverable_signals(),
            tempfile.TemporaryDirectory(
                prefix="cluster-public-", dir=self.directory
            ) as temporary,
        ):
            path = Path(temporary) / "private"
            descriptor = os.open(path, CREATE_FLAGS, FILE_MODE)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(private_key)
            return self.execute(
                ("ssh-keygen", "-y", "-f", str(path)),
                timeout=KEY_DERIVATION_SECONDS,
            ).stdout.encode()


def _public_identity(value: bytes) -> tuple[str, str]:
    """Compare key identities without rewriting original comments or newlines."""
    if not isinstance(value, bytes) or not value:
        raise StateError("cluster public key is missing")
    lines = value.strip().splitlines()
    if len(lines) != 1:
        raise StateError("cluster public key must contain one identity")
    identity = public_key_identity(lines[0].decode("ascii"))
    if identity is None:
        raise StateError("cluster public key identity is invalid")
    return identity


def validate_credential_pair(
    credentials: ClusterCredentials, *, key_tools: KeyTools
) -> None:
    """Verify original SSH identities without rewriting either original file.

    :param credentials: Original pair from one canonical or private attempt set.
    :param key_tools: Existing bounded native public-key derivation implementation.
    :raises StateError: Either half is missing or the two identities differ.
    """
    if (
        not isinstance(credentials, ClusterCredentials)
        or credentials.ssh_private_key is None
        or credentials.ssh_public_key is None
    ):
        raise StateError("original cluster SSH pair is incomplete")
    try:
        derived = key_tools.public_key(credentials.ssh_private_key)
        if _public_identity(credentials.ssh_public_key) != _public_identity(derived):
            raise StateError("cluster public key does not match its private key")
    except StateError:
        raise
    except STATE_FAILURES:
        raise StateError("cluster SSH identity verification failed") from None


def _attempt_identity(fqdn: str, expected_identity: Mapping[str, object]) -> bytes:
    """Bind retained private inputs to the explicit producing pipeline identity."""
    validated_cluster_name(fqdn)
    if (
        not isinstance(expected_identity, Mapping)
        or expected_identity.get("clusterFQDN") != fqdn
        or not str(expected_identity.get("pipelineID", "")).isdigit()
        or int(str(expected_identity["pipelineID"])) <= 0
    ):
        raise StateError("private credential attempt identity is invalid")
    return (
        json.dumps(
            dict(expected_identity),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        + b"\n"
    )


def attempt_access_directory(
    workspace_root: Path, fqdn: str, pipeline_id: int | str
) -> Path:
    """Select private attempt inputs beside the existing retained caller request.

    :param workspace_root: Existing PVC mount selected by the lifecycle owner.
    :param fqdn: Original full caller identity.
    :param pipeline_id: Original producing pipeline, stable across its native jobs.
    :returns: Private access directory without creating any filesystem entry.
    :raises StateError: The cluster or pipeline identity is invalid.
    """
    _attempt_identity(fqdn, {"clusterFQDN": fqdn, "pipelineID": pipeline_id})
    return (
        workspace_root
        / ".caller-requests"
        / fqdn
        / str(pipeline_id)
        / ATTEMPT_ACCESS_DIRECTORY
    )


def _read_private_bytes(directory: int, name: str) -> bytes:
    """Read one unchanged ordinary private file through its held descriptor."""
    with _descriptor_stack() as stack:
        descriptor = _open_registered(stack, name, READ_FLAGS, directory=directory)
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or stat.S_IMODE(before.st_mode) != FILE_MODE
        ):
            raise StateError("private credential attempt contains an unsafe file")
        with os.fdopen(descriptor, "rb", closefd=False) as source:
            content = source.read(before.st_size + 1)
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (
            _signature(os.fstat(descriptor)) != _signature(before)
            or _signature(current) != _signature(before)
            or len(content) != before.st_size
        ):
            raise StateError("private credential attempt changed during read-back")
        return content


def _read_attempt(
    directory: int, expected_identity: bytes
) -> ClusterCredentials | None:
    """Require the complete same-attempt set, never repair a partial original."""
    observed = set(os.listdir(directory))
    if not observed:
        return None
    if observed != set(ATTEMPT_FILES):
        raise StateError("private credential attempt is incomplete or unexpected")
    if not _read_original(directory, ATTEMPT_IDENTITY_FILE, expected_identity):
        raise StateError("private credential attempt identity is missing")
    return ClusterCredentials(
        _read_private_bytes(directory, CREDENTIAL_FILES[0]),
        _read_private_bytes(directory, CREDENTIAL_FILES[1]),
    )


def read_attempt_credentials(
    fqdn: str,
    attempt_directory: Path,
    *,
    expected_identity: Mapping[str, object],
    missing_ok: bool = False,
) -> ClusterCredentials | None:
    """Read original SSH inputs retained privately on the existing attempt volume.

    :param fqdn: Full original caller identity.
    :param attempt_directory: Private directory selected by the lifecycle owner.
    :param expected_identity: Original pipeline identity, stable across its jobs.
    :param missing_ok: Accept proven absence or an empty private directory for cleanup.
    :returns: Original SSH pair, or None for permitted independently observed absence.
    :raises StateError: Identity, permissions, completeness or read-back differs.
    """
    try:
        identity = _attempt_identity(fqdn, expected_identity)
        if attempt_directory.is_symlink():
            raise StateError("private credential attempt directory is unsafe")
        if missing_ok and not attempt_directory.exists():
            return None
        if not attempt_directory.is_dir():
            raise StateError("private credential attempt directory is unavailable")
        with _private_directory(attempt_directory) as (directory, links):
            credentials = _read_attempt(directory, identity)
            _verify_directory_links(links, attempt_directory)
        if credentials is None and not missing_ok:
            raise StateError("private credential attempt originals are missing")
        return credentials
    except StateError:
        raise
    except STATE_FAILURES:
        raise StateError("private credential attempt read-back failed") from None


def retire_attempt_credentials(
    fqdn: str,
    attempt_directory: Path,
    *,
    expected_identity: Mapping[str, object],
    expected: ClusterCredentials,
) -> bool:
    """Remove only verified private originals after publication or owned cleanup.

    :param fqdn: Full original caller identity.
    :param attempt_directory: Exact directory selected for the producing attempt.
    :param expected_identity: Original pipeline identity bound to the private inputs.
    :param expected: Original pair independently read before retirement.
    :returns: Whether private files were removed; absence repeats are no-ops.
    :raises StateError: Identity, original bytes, ownership or absence is unproven.
    """
    try:
        identity = _attempt_identity(fqdn, expected_identity)
        if (
            not isinstance(expected, ClusterCredentials)
            or expected.ssh_private_key is None
            or expected.ssh_public_key is None
        ):
            raise StateError("private credential retirement requires original keys")
        if attempt_directory.is_symlink():
            raise StateError("private credential attempt directory is unsafe")
        if not attempt_directory.exists():
            return False
        with (
            recoverable_signals(),
            _private_directory(attempt_directory) as (directory, links),
        ):
            observed = _read_attempt(directory, identity)
            if observed is None:
                return False
            if observed != ClusterCredentials(
                expected.ssh_private_key, expected.ssh_public_key
            ):
                raise StateConflict(
                    "private credential originals changed before removal"
                )
            originals = {
                CREDENTIAL_FILES[0]: expected.ssh_private_key,
                CREDENTIAL_FILES[1]: expected.ssh_public_key,
                ATTEMPT_IDENTITY_FILE: identity,
            }
            owned: dict[str, tuple[int, int]] = {}
            for name, content in originals.items():
                if not _read_original(directory, name, content):
                    raise StateError("private credential original disappeared")
                owned[name] = _inode(
                    os.stat(name, dir_fd=directory, follow_symlinks=False)
                )
            _verify_directory_links(links, attempt_directory)
            with defer_recoverable_signals():
                _remove_created(directory, owned)
            if os.listdir(directory):
                raise StateError("private credential attempt files remain")
            _verify_directory_links(links, attempt_directory)
        return True
    except StateError:
        raise
    except STATE_FAILURES:
        raise StateError("private credential attempt retirement failed") from None


def prepare_credentials(
    repository: StateRepository,
    fqdn: str,
    *,
    key_tools: KeyTools,
    allow_generation: bool = True,
    attempt_directory: Path | None = None,
    expected_identity: Mapping[str, object] | None = None,
) -> ClusterCredentials:
    """Reuse canonical originals or prepare a new private attempt without publishing.

    :param repository: Existing exact-project state backend.
    :param fqdn: Full caller identity, never a shared bootstrap scope.
    :param key_tools: Existing bounded native key operations.
    :param allow_generation: Whether the caller permits a genuinely new SSH pair.
    :param attempt_directory: Explicit private location on the existing retained PVC.
    :param expected_identity: Exact producing pipeline identity for private inputs.
    :returns: Complete canonical originals or the private attempt's original pair.
    :raises StateError: Existing originals are partial, invalid or unavailable.
    :raises StateConflict: Another attempt owns the selected private files.
    """
    try:
        original = repository.read_credentials(fqdn)
        supplied = tuple(
            getattr(original, name) is not None for name in CREDENTIAL_FILES
        )
        if any(supplied):
            if not all(supplied):
                raise StateError("canonical cluster access originals are incomplete")
            validate_credential_pair(original, key_tools=key_tools)
            return original
        if attempt_directory is None or expected_identity is None:
            raise StateError("new credentials require an explicit private attempt")
        identity = _attempt_identity(fqdn, expected_identity)
        if attempt_directory.is_symlink():
            raise StateError("private credential attempt directory is unsafe")
        if not attempt_directory.exists() and (
            not allow_generation or repository.read(fqdn) is not None
        ):
            raise StateError("missing original cluster SSH credentials")
        with (
            recoverable_signals(),
            _private_directory(attempt_directory) as (directory, links),
        ):
            candidate = _read_attempt(directory, identity)
            if candidate is None:
                if not allow_generation:
                    raise StateError(
                        "delete cannot replace missing original SSH credentials"
                    )
                if repository.read(fqdn) is not None:
                    raise StateError(
                        "retained cluster cannot replace missing original SSH "
                        "credentials"
                    )
                private, public = key_tools.generate()
                candidate = ClusterCredentials(private, public)
                validate_credential_pair(candidate, key_tools=key_tools)
                _write_originals(
                    directory,
                    {
                        ATTEMPT_IDENTITY_FILE: identity,
                        CREDENTIAL_FILES[0]: private,
                        CREDENTIAL_FILES[1]: public,
                    },
                    links,
                    attempt_directory,
                )
                candidate = _read_attempt(directory, identity)
                if candidate is None:
                    raise StateError("private credential preparation was not retained")
            else:
                validate_credential_pair(candidate, key_tools=key_tools)
            _verify_directory_links(links, attempt_directory)
        return candidate
    except StateError:
        raise
    except STATE_FAILURES:
        raise StateError("cluster credential preparation failed") from None


def _inode(observed: os.stat_result) -> tuple[int, int]:
    """Bind a resource to its captured filesystem and inode identities."""
    return observed.st_dev, observed.st_ino


@contextmanager
def _descriptor_stack() -> Iterator[ExitStack]:
    """Finish registered descriptor cleanup before delivering fresh termination."""
    with ExitStack() as stack:
        try:
            yield stack
        finally:
            with defer_recoverable_signals():
                stack.close()


def _open_registered(
    stack: ExitStack, name: str, flags: int, *, directory: int | None = None
) -> int:
    """Install descriptor cleanup before a pending termination can be delivered."""
    with defer_recoverable_signals():
        descriptor = os.open(name, flags, FILE_MODE, dir_fd=directory)
        try:
            stack.callback(os.close, descriptor)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor


@contextmanager
def _private_directory(
    destination: Path,
) -> Iterator[tuple[int, tuple[DirectoryLink, ...]]]:
    """Hold the resolved caller directory without constraining its spelling."""
    destination.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
    resolved = destination.resolve(strict=True)
    anchor, parts = resolved.anchor, resolved.parts[1:]
    if not parts:
        raise StateError("credential destination path is invalid")
    with _descriptor_stack() as stack:
        parent = _open_registered(stack, anchor, DIRECTORY_FLAGS)
        links: list[DirectoryLink] = []
        for position, name in enumerate(parts):
            if position == len(parts) - 1:
                try:
                    os.mkdir(name, DIRECTORY_MODE, dir_fd=parent)
                except FileExistsError:
                    pass
            descriptor = _open_registered(
                stack, name, DIRECTORY_FLAGS, directory=parent
            )
            links.append((parent, name, descriptor))
            parent = descriptor
        if stat.S_IMODE(os.fstat(parent).st_mode) != DIRECTORY_MODE:
            raise StateError("credential destination must have private permissions")
        yield parent, tuple(links)


def _verify_directory_links(links: Sequence[DirectoryLink], destination: Path) -> None:
    """Keep canonical components and the selected spelling bound to one directory."""
    for parent, name, descriptor in links:
        observed = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if _inode(observed) != _inode(os.fstat(descriptor)):
            raise StateError("credential destination changed during export")
    if stat.S_IMODE(os.fstat(links[-1][2]).st_mode) != DIRECTORY_MODE:
        raise StateError("credential destination permissions changed during export")
    if _inode(destination.stat()) != _inode(os.fstat(links[-1][2])):
        raise StateError("credential destination changed during export")


def _read_original(
    directory: int, name: str, expected: bytes, *, mode: int | None = FILE_MODE
) -> bool:
    """Prove an existing ordinary file and its required mode, or observe absence."""
    with _descriptor_stack() as stack:
        try:
            descriptor = _open_registered(stack, name, READ_FLAGS, directory=directory)
        except FileNotFoundError:
            return False
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or (
            mode is not None and stat.S_IMODE(before.st_mode) != mode
        ):
            raise StateError("credential output must be an ordinary private file")
        with os.fdopen(descriptor, "rb", closefd=False) as source:
            if (
                before.st_size != len(expected)
                or source.read(len(expected) + 1) != expected
            ):
                raise StateConflict("credential output would replace an original")
            current = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if _signature(os.fstat(source.fileno())) != _signature(
                before
            ) or _signature(current) != _signature(before):
                raise StateError("credential output changed during read-back")
    return True


def verify_original_installer_kubeconfig(
    directory: Path, originals: CredentialReceipt
) -> None:
    """Verify the immutable publication digest and any retained kubeconfig.

    :param directory: Exact original installer directory held under its lock.
    :param originals: Verified access receipt for this cluster's original files.
    :raises StateConflict: A local or published kubeconfig differs from its original.
    :raises StateError: The retained file cannot be read or its identity is unstable.
    """
    expected = originals.credentials.kubeconfig
    if expected is None or originals.state_commit is None:
        raise StateConflict("original installer kubeconfig evidence is missing")
    auth_name, filename = Path(INSTALLER_KUBECONFIG_PATH).parts
    try:
        with _descriptor_stack() as stack:
            retained = _open_registered(stack, str(directory), DIRECTORY_FLAGS)
            try:
                auth = _open_registered(
                    stack, auth_name, DIRECTORY_FLAGS, directory=retained
                )
            except FileNotFoundError:
                auth = None
            if auth is not None:
                _read_original(auth, filename, expected, mode=None)
                observed = os.stat(auth_name, dir_fd=retained, follow_symlinks=False)
                if _inode(observed) != _inode(os.fstat(auth)):
                    raise StateError("retained installer kubeconfig directory changed")
    except StateConflict:
        raise StateConflict(
            "completed native kubeconfig differs from GitLab original"
        ) from None
    except StateError:
        raise
    except STATE_FAILURES:
        raise StateError(
            "retained installer kubeconfig could not be verified"
        ) from None
    if hashlib.sha256(expected).hexdigest() != originals.installer_kubeconfig_sha256:
        raise StateConflict(
            "published kubeconfig differs from the original installer digest"
        )


def _remove_created(directory: int, created: Mapping[str, tuple[int, int]]) -> None:
    """Remove only partial outputs whose current inode still belongs to this call."""
    failed = False
    for name, identity in created.items():
        try:
            observed = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            failed = True
            continue
        if _inode(observed) != identity or not stat.S_ISREG(observed.st_mode):
            failed = True
            continue
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass
        except OSError:
            failed = True
            continue
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            failed = True
        else:
            failed = True
    if failed:
        raise StateError("partial credential cleanup could not verify every owned file")


def _write_originals(
    directory: int,
    originals: Mapping[str, bytes],
    links: Sequence[DirectoryLink],
    destination: Path,
) -> None:
    """Precheck every original before creating and verifying missing outputs."""
    _verify_directory_links(links, destination)
    missing = [
        name
        for name, content in originals.items()
        if not _read_original(directory, name, content)
    ]
    created: dict[str, tuple[int, int]] = {}
    try:
        for name in missing:
            with _descriptor_stack() as stack:
                with defer_recoverable_signals():
                    descriptor = _open_registered(
                        stack, name, CREATE_FLAGS, directory=directory
                    )
                    created[name] = _inode(os.fstat(descriptor))
                    output = stack.enter_context(
                        os.fdopen(descriptor, "wb", closefd=False)
                    )
                os.fchmod(output.fileno(), FILE_MODE)
                output.write(originals[name])
                output.flush()
                os.fsync(output.fileno())
        for name, content in originals.items():
            if not _read_original(directory, name, content):
                raise StateError("credential output disappeared before read-back")
        _verify_directory_links(links, destination)
    except BaseException:
        with defer_recoverable_signals():
            _remove_created(directory, created)
        raise


def write_original_credentials(
    credentials: ClusterCredentials, destination: Path
) -> dict[str, Path]:
    """Return three verified private files without replacing caller-owned bytes.

    :param credentials: Complete originals already bound to the requested cluster.
    :param destination: Selected private directory; parent aliases are resolved.
    :returns: Original credential field names mapped to their verified file paths.
    :raises StateConflict: An existing file contains different original bytes.
    :raises StateError: Credentials, permissions, paths or read-back are unsafe.
    """
    try:
        if not isinstance(credentials, ClusterCredentials):
            raise StateError("cluster credential input is invalid")
        originals: dict[str, bytes] = {}
        for name in CREDENTIAL_FILES:
            content = getattr(credentials, name)
            if not isinstance(content, bytes) or not content:
                raise StateError("credential delivery requires all three originals")
            originals[name] = content
        with (
            recoverable_signals(),
            _private_directory(destination) as (directory, links),
            operation_lock(directory),
        ):
            _write_originals(directory, originals, links, destination)
        return {name: destination / name for name in originals}
    except StateError:
        raise
    except STATE_FAILURES:
        raise StateError("private credential export failed") from None
