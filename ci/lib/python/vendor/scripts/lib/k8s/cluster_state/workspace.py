"""Inventory and verify original installer files without copying private contents.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Final

from scripts.lib.gitlab_api import decode_json
from scripts.lib.toolbox.toolbox_signals import defer_recoverable_signals

from .backend import validated_cluster_name
from .contracts import (
    LIFECYCLE_STATE_SCHEMA_VERSION,
    STATE_FAILURES,
    STATE_SCHEMA_VERSION,
    InventoryKind,
    OperationResult,
    StateError,
    StateManifest,
    StorageIdentity,
    validate_manifest,
)

# The retained volume keeps one installer directory per cluster FQDN under
# CLUSTERS_SUBDIRECTORY; a finished generation is renamed to
# completed_directory_name(FQDN, infrastructure ID) beside it.
CLUSTERS_SUBDIRECTORY: Final = "clusters"
COMPLETED_PREFIX: Final = "completed-"
INSTALLER_METADATA_FILE: Final = "metadata.json"
DESTROY_COMPLETION: Final = "evidence/installer-destroy-completion.json"
INSTALLER_CLUSTER_NAME_KEY: Final = "clusterName"
# openshift-install has recorded the infrastructure ID under each of these keys.
INSTALLER_INFRA_ID_KEYS: Final = ("infraID", "infraId", "infrastructureName")
# Retained identity file written by ocp_nutanix_write_retained_identity and
# rebound by ocp_nutanix_record_metadata_identity in openshift_nutanix.sh.
RETAINED_IDENTITY_FILE: Final = "selected-infrastructure.json"
# Inventory fields of the retained identity file that a bind leaves unchanged.
BIND_STABLE_ENTRY_FIELDS: Final = ("path", "kind", "mode")
# Proofs ocp_nutanix_verify_cluster (openshift_nutanix.sh, OCP_NUTANIX_*_PROOF and
# OCP_NUTANIX_PRISM_VM_OPTIONS) removes or truncates and rewrites in the retained
# directory on each health read, the readback included.
CLUSTER_CREATED_PROOF: Final = "evidence/cluster-created.json"
TARGET_OBSERVATIONS_PROOF: Final = "evidence/target-observations.json"
VM_STORAGE_PROOF: Final = "evidence/prism-vm-storage.json"
VM_OPTIONS_PROOF: Final = "evidence/prism-vm-options.json"
FEATURE_SET_PROOF: Final = "evidence/feature-set.json"
READBACK_PROOF_FILES: Final = (
    CLUSTER_CREATED_PROOF,
    TARGET_OBSERVATIONS_PROOF,
    VM_STORAGE_PROOF,
    VM_OPTIONS_PROOF,
    FEATURE_SET_PROOF,
)
# Refusals verify_workspace and _verify_identity raise.
INVENTORY_DIFFERS: Final = "original retained directory inventory differs"
# Most differing paths verify_workspace names when asked to describe them.
INVENTORY_DIFFERENCE_LIMIT: Final = 10
# appended_inventory_refusal: the only fields an appended file may change, and
# the directory every added path must sit under.
APPENDED_FIELDS: Final = frozenset(("size", "sha256"))
APPENDED_EVIDENCE_DIRECTORY: Final = PurePosixPath("evidence")
# Refusal appended_inventory_refusal raises for a grown file it cannot read.
APPENDED_FILE_UNREADABLE: Final = "appended retained file could not be read"
# Bytes read per call when hashing a retained file.
HASH_BLOCK_BYTES: Final = 1024 * 1024
RETAINED_IDENTITY_DIFFERS: Final = "retained original identity differs"
IDENTITY_VERIFICATION_FAILED: Final = "retained identity verification failed"
# Refusals restored_readback_proofs raises.
READBACK_PROOF_NOT_FILE: Final = "retained readback proof is not an ordinary file"
READBACK_PROOF_UNREADABLE: Final = "retained readback proof could not be read"
READBACK_PROOF_RESTORE_FAILED: Final = "retained readback proof restore failed"
# Evidence remove_installer_directory returns.
REMOVED_PATH_FIELD: Final = "removedPath"
ABSENT_FIELD: Final = "absent"


class InventoryChange(StrEnum):
    """How one retained path differs from the inventory a manifest records."""

    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"


class AppendedRefusal(StrEnum):
    """Why appended_inventory_refusal refuses one differing path."""

    REMOVED = "removed"
    ADDED_OUTSIDE_EVIDENCE = "added outside evidence"
    ADDED_NOT_FILE = "added entry is not a regular file"
    KIND_OR_MODE = "kind or mode differs"
    NOT_APPENDED = "recorded bytes differ"


class InventoryDiffers(StateError):
    """verify_workspace's INVENTORY_DIFFERS refusal, apart from its other refusals.

    Only this refusal can be an appended tail that a caller may record.
    """


@dataclass(frozen=True, slots=True)
class InventoryDifference:
    """One retained path that differs from the recorded inventory.

    :ivar path: Path relative to the installer directory.
    :ivar change: Whether the path was added, removed or changed.
    :ivar fields: Inventory fields that differ for a changed path, such as size
        or sha256; empty for an added or removed path.
    """

    path: str
    change: InventoryChange
    fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class InstallerDirectory:
    """One directory directly under the retained volume's clusters/.

    :ivar name: Entry name: a cluster FQDN, a completed-<digest> generation
        or anything else a past workflow left.
    :ivar cluster_name: clusterName its metadata.json records, or None.
    :ivar infrastructure_id: Infrastructure ID its metadata.json records, or None.
    """

    name: str
    cluster_name: str | None = None
    infrastructure_id: str | None = None


def completed_directory_name(fqdn: str, infrastructure_id: str) -> str:
    """Return the name a finished generation's installer directory takes.

    :param fqdn: Cluster FQDN.
    :param infrastructure_id: The generation's installer infrastructure ID.
    :returns: COMPLETED_PREFIX and the SHA-256 of both, NUL-separated.
    """
    digest = hashlib.sha256((fqdn + "\x00" + infrastructure_id).encode()).hexdigest()
    return COMPLETED_PREFIX + digest


def recorded_infrastructure_id(document: Mapping[str, object]) -> object | None:
    """Return the value of the first INSTALLER_INFRA_ID_KEYS key the document has.

    :param document: Decoded metadata.json.
    :returns: That value as recorded, or None when no key is present.
    """
    return next(
        (document[key] for key in INSTALLER_INFRA_ID_KEYS if key in document), None
    )


def installer_metadata_identity(directory: Path) -> tuple[str | None, str | None]:
    """Read the cluster name and infrastructure ID the installer recorded.

    Only those two fields are kept; every other field of the file is dropped.

    :param directory: One installer directory.
    :returns: clusterName and the infrastructure ID, each None when absent or
        when the file is missing, a link, unreadable or not a JSON object.
    """
    path = directory / INSTALLER_METADATA_FILE
    try:
        if path.is_symlink() or not path.is_file():
            return None, None
        document = decode_json(path.read_bytes())
    except STATE_FAILURES:
        return None, None
    if not isinstance(document, Mapping):
        return None, None
    name = document.get(INSTALLER_CLUSTER_NAME_KEY)
    infra = recorded_infrastructure_id(document)
    return (
        name if isinstance(name, str) else None,
        infra if isinstance(infra, str) else None,
    )


def list_installer_directories(mount: Path) -> tuple[InstallerDirectory, ...]:
    """List every directory directly under the mount's CLUSTERS_SUBDIRECTORY.

    Lock files and symbolic links are skipped; a volume without clusters/
    lists nothing.

    :param mount: Verified retained volume mount.
    :returns: Each directory, by name, with its recorded installer identity.
    :raises StateError: clusters/ is a link or not a directory.
    """
    root = mount / CLUSTERS_SUBDIRECTORY
    if not root.exists() and not root.is_symlink():
        return ()
    if root.is_symlink() or not root.is_dir():
        raise StateError("retained clusters directory is not ordinary")
    with os.scandir(root) as entries:
        names = sorted(
            entry.name for entry in entries if entry.is_dir(follow_symlinks=False)
        )
    return tuple(
        InstallerDirectory(name, *installer_metadata_identity(root / name))
        for name in names
    )


def remove_installer_directory(
    mount: Path,
    cluster: str,
    directory: InstallerDirectory,
    running: Callable[[], Iterable[str]],
) -> dict[str, object]:
    """Delete one dead cluster's installer directory under the cluster's lock.

    The lock is the one create and delete hold on clusters/<FQDN>, so no
    workflow of the cluster runs while the directory goes.

    :param mount: Verified retained volume mount.
    :param cluster: Cluster FQDN that owns the directory.
    :param directory: The planned directory; its recorded identity must not
        have changed since the plan.
    :param running: Reads, now, the cluster FQDNs running requests name.
    :returns: The removed path below the mount and its absence read-back.
    :raises StateError: The lock is held, a running request names the cluster,
        or the directory changed, is not ordinary or remains.
    """
    root = mount / CLUSTERS_SUBDIRECTORY
    name = directory.name
    if not name or PurePosixPath(name).name != name or name in (".", ".."):
        raise StateError("installer directory name is invalid")
    path = root / name
    with operation_lock(root / validated_cluster_name(cluster)):
        if cluster in frozenset(running()):
            raise StateError("a running request names the cluster")
        if path.is_symlink() or not path.is_dir():
            raise StateError("installer directory is not ordinary")
        if installer_metadata_identity(path) != (
            directory.cluster_name,
            directory.infrastructure_id,
        ):
            raise StateError("installer directory changed since the plan")
        shutil.rmtree(path)
        if path.exists() or path.is_symlink():
            raise StateError("installer directory remains after removal")
    return {
        REMOVED_PATH_FIELD: (PurePosixPath(CLUSTERS_SUBDIRECTORY) / name).as_posix(),
        ABSENT_FIELD: True,
    }


def _signature(observed: os.stat_result) -> tuple[int, ...]:
    """Compare inode, ownership-relevant mode and content stability observations."""
    return (
        observed.st_dev,
        observed.st_ino,
        observed.st_mode,
        observed.st_size,
        observed.st_mtime_ns,
        observed.st_ctime_ns,
    )


def _directory(root: Path, relative: str) -> Path:
    """Select an ordinary retained directory beneath its supplied mount."""
    parts = PurePosixPath(relative)
    if (
        not relative
        or parts.is_absolute()
        or str(parts) != relative
        or any(part in (".", "..") for part in parts.parts)
        or "\\" in relative
        or any(ord(char) < 32 or ord(char) == 127 for char in relative)
    ):
        raise StateError("retained directory path is invalid")
    if root.is_symlink() or not root.is_dir():
        raise StateError("original retained mount is unavailable")
    directory = root / relative
    for part in (directory, *directory.parents):
        if part == root:
            break
        if part.is_symlink():
            raise StateError("retained directory cannot traverse symbolic links")
    if not directory.is_dir() or not directory.resolve().is_relative_to(root.resolve()):
        raise StateError("original retained directory is unavailable")
    return directory


@contextmanager
def operation_lock(directory: Path | int) -> Iterator[int]:
    """Hold exclusion on a retained state path or verified directory descriptor.

    :param directory: State path (lock is ``directory.lock``) or verified directory fd.
    :yields: Held descriptor, optionally inherited by a native operation child.
    :raises StateError: The lock is unavailable, unsafe or currently held.
    """
    descriptor = -1
    try:
        try:
            with defer_recoverable_signals():
                if isinstance(directory, int):
                    descriptor = os.open(
                        ".",
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=directory,
                    )
                else:
                    descriptor = os.open(
                        str(directory) + ".lock",
                        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                        0o600,
                    )
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise StateError("original cluster operation lock is unavailable") from None
        yield descriptor
    finally:
        with defer_recoverable_signals():
            if descriptor >= 0:
                os.close(descriptor)


def inventory_directory(directory: Path) -> tuple[dict[str, object], ...]:
    """Hash every original entry while rejecting escapes and unstable snapshots.

    :param directory: Ordinary original installer directory under an owned lock.
    :returns: Stable sorted relative entries, including hidden and sensitive files.
    :raises StateError: An entry escapes, changes, is special or cannot be read.
    """
    try:
        if directory.is_symlink() or not directory.is_dir():
            raise StateError("original installer directory is unavailable")
        base = directory.resolve()
        records: list[dict[str, object]] = []
        observed: list[tuple[Path, tuple[int, ...]]] = []

        def traversal_error(error: OSError) -> None:
            """Refuse a partial inventory when a directory cannot be traversed."""
            raise error

        for parent, dirs, files in os.walk(
            directory, followlinks=False, onerror=traversal_error
        ):
            path_parent = Path(parent)
            observed.append((path_parent, _signature(path_parent.stat())))
            for name in sorted(dirs + files):
                path = path_parent / name
                before = path.lstat()
                relative = path.relative_to(directory).as_posix()
                entry: dict[str, object] = {
                    "path": relative,
                    "mode": stat.S_IMODE(before.st_mode),
                }
                if stat.S_ISLNK(before.st_mode):
                    target = os.readlink(path)
                    if Path(target).is_absolute() or not path.resolve().is_relative_to(
                        base
                    ):
                        raise StateError(
                            "retained symbolic link escapes its original directory"
                        )
                    entry.update(kind=InventoryKind.SYMLINK, target=target)
                elif stat.S_ISDIR(before.st_mode):
                    entry["kind"] = InventoryKind.DIRECTORY
                elif stat.S_ISREG(before.st_mode):
                    with os.fdopen(
                        os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb"
                    ) as source:
                        if _signature(os.fstat(source.fileno())) != _signature(before):
                            raise StateError("retained file changed before hashing")
                        digest, _read = _sha256_prefix(source)
                        if _signature(os.fstat(source.fileno())) != _signature(before):
                            raise StateError("retained file changed while hashing")
                    entry.update(
                        kind=InventoryKind.FILE, size=before.st_size, sha256=digest
                    )
                else:
                    raise StateError("retained directory contains a special file")
                observed.append((path, _signature(before)))
                records.append(entry)
        if any(_signature(path.lstat()) != signature for path, signature in observed):
            raise StateError("retained directory changed during inventory")
        return tuple(sorted(records, key=lambda entry: str(entry["path"])))
    except StateError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise StateError("original installer inventory could not be verified") from None


def inventory_differences(
    recorded: Sequence[Mapping[str, object]], observed: Sequence[Mapping[str, object]]
) -> tuple[InventoryDifference, ...]:
    """Compare two inventories path by path without reading any file content.

    :param recorded: Inventory a manifest records, as inventory_directory returns it.
    :param observed: Current inventory of the same directory.
    :returns: One difference per added, removed or changed path, sorted by path.
    """
    before = {str(entry["path"]): entry for entry in recorded}
    after = {str(entry["path"]): entry for entry in observed}
    differences = []
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old is None:
            differences.append(InventoryDifference(path, InventoryChange.ADDED))
        elif new is None:
            differences.append(InventoryDifference(path, InventoryChange.REMOVED))
        elif old != new:
            fields = sorted(
                field
                for field in old.keys() | new.keys()
                if old.get(field) != new.get(field)
            )
            differences.append(
                InventoryDifference(path, InventoryChange.CHANGED, tuple(fields))
            )
    return tuple(differences)


def inventory_differs_text(differences: Sequence[InventoryDifference]) -> str:
    """Name the differing paths and fields, never their sizes, digests or targets.

    :param differences: Differences inventory_differences returned.
    :returns: INVENTORY_DIFFERS followed by at most INVENTORY_DIFFERENCE_LIMIT paths.
    """
    if not differences:
        return INVENTORY_DIFFERS
    shown = differences[:INVENTORY_DIFFERENCE_LIMIT]
    named = ", ".join(
        f"{item.path} ({item.change}"
        + (": " + " ".join(item.fields) if item.fields else "")
        + ")"
        for item in shown
    )
    return f"{INVENTORY_DIFFERS}: {len(shown)} of {len(differences)} paths: {named}"


def _sha256_prefix(source: BinaryIO, limit: int | None = None) -> tuple[str, int]:
    """Hash an open file from its position to its end, or its next limit bytes.

    :param source: File opened for binary reading.
    :param limit: Most bytes to read; None reads to the end.
    :returns: Hex SHA-256 of the bytes read, and how many were read.
    """
    digest = hashlib.sha256()
    read = 0
    while limit is None or read < limit:
        wanted = (
            HASH_BLOCK_BYTES if limit is None else min(HASH_BLOCK_BYTES, limit - read)
        )
        block = source.read(wanted)
        if not block:
            break
        digest.update(block)
        read += len(block)
    return digest.hexdigest(), read


def _keeps_prefix(directory: Path, relative: str, size: int, sha256: str) -> bool:
    """Return True when the first size bytes of one retained file hash to sha256.

    :raises StateError: APPENDED_FILE_UNREADABLE naming the relative path.
    """
    try:
        with os.fdopen(
            os.open(directory / relative, os.O_RDONLY | os.O_NOFOLLOW), "rb"
        ) as source:
            digest, read = _sha256_prefix(source, size)
    except OSError as failure:
        raise StateError(f"{APPENDED_FILE_UNREADABLE}: {relative}") from failure
    return read == size and digest == sha256


def appended_inventory_refusal(
    directory: Path,
    recorded: Sequence[Mapping[str, object]],
    observed: Sequence[Mapping[str, object]],
    differences: Sequence[InventoryDifference],
) -> tuple[str, AppendedRefusal] | None:
    """Find the first difference that is more than an appended tail.

    An appended tail adds regular files under APPENDED_EVIDENCE_DIRECTORY and
    grows regular files whose recorded bytes are unchanged: the first recorded
    size bytes still hash to the recorded sha256. Nothing is removed and no
    kind or mode changes.

    :param directory: Installer directory the differences were observed in.
    :param recorded: Inventory the manifest records.
    :param observed: Current inventory of the directory.
    :param differences: inventory_differences(recorded, observed).
    :returns: The first refused path and why, or None when every difference
        is part of an appended tail.
    :raises StateError: APPENDED_FILE_UNREADABLE when a grown file cannot be read.
    """
    entries = {str(entry["path"]): entry for entry in recorded}
    current = {str(entry["path"]): entry for entry in observed}
    for item in differences:
        if item.change == InventoryChange.REMOVED:
            return item.path, AppendedRefusal.REMOVED
        if item.change == InventoryChange.ADDED:
            if APPENDED_EVIDENCE_DIRECTORY not in PurePosixPath(item.path).parents:
                return item.path, AppendedRefusal.ADDED_OUTSIDE_EVIDENCE
            if current[item.path]["kind"] != InventoryKind.FILE:
                return item.path, AppendedRefusal.ADDED_NOT_FILE
            continue
        entry = entries[item.path]
        if entry["kind"] != InventoryKind.FILE or not APPENDED_FIELDS.issuperset(
            item.fields
        ):
            return item.path, AppendedRefusal.KIND_OR_MODE
        if not _keeps_prefix(
            directory, item.path, int(entry["size"]), str(entry["sha256"])
        ):
            return item.path, AppendedRefusal.NOT_APPENDED
    return None


def _verify_identity(directory: Path, document: Mapping[str, object]) -> None:
    """Compare the existing owner identity, installer binary and original metadata."""
    try:
        identity = document["identity"]
        retained = decode_json((directory / RETAINED_IDENTITY_FILE).read_bytes())
        if retained != identity:
            raise StateError(RETAINED_IDENTITY_DIFFERS)
        entries = {entry["path"]: entry for entry in document["workspace"]["files"]}
        installer = entries.get("tools/openshift-install", {})
        if (
            installer.get("kind") != InventoryKind.FILE
            or installer.get("sha256") != identity["installer"]["sha256"]
        ):
            raise StateError("original retained installer identity differs")
        if identity["infrastructureID"] is not None:
            metadata = decode_json((directory / INSTALLER_METADATA_FILE).read_bytes())
            if (
                metadata.get(INSTALLER_CLUSTER_NAME_KEY) != identity["clusterName"]
                or recorded_infrastructure_id(metadata) != identity["infrastructureID"]
            ):
                raise StateError("original installer metadata identity differs")
    except StateError:
        raise
    except STATE_FAILURES:
        raise StateError(IDENTITY_VERIFICATION_FAILED) from None


def capture_manifest(
    root: Path,
    relative_directory: str,
    identity: Mapping[str, object],
    storage: StorageIdentity,
    run: Mapping[str, str],
    *,
    generation: int,
    previous_generation: int,
    previous_commit: str | None,
    dependencies: Sequence[Mapping[str, str]],
    operation_result: str,
    schema: Mapping[str, object],
    spec_schema: Mapping[str, object],
    operation: Mapping[str, object] | None = None,
) -> StateManifest:
    """Capture complete original state while its caller holds operation ownership.

    :param root: Existing retained filesystem mount.
    :param relative_directory: Original directory relative to that mount.
    :param identity: Existing selected-infrastructure owner document.
    :param storage: Independently observed original PVC/PV UIDs.
    :param run: Captured run/pipeline/job/Standards/image identity.
    :param generation: New positive cluster generation.
    :param previous_generation: Exact previous generation, zero for first save.
    :param previous_commit: Previous per-file GitLab commit, absent for first save.
    :param dependencies: Sanitized dependency receipt names and digests.
    :param operation_result: Approved prepared/creating/created/failed state.
    :param schema: Exact approved state schema.
    :param spec_schema: Existing deployment schema.
    :param operation: Original lifecycle deadline and accounting, when present.
    :returns: Immutable schema-valid original-directory bookkeeping.
    :raises StateError: Any identity, directory, generation or input differs.
    """
    directory = _directory(root, relative_directory)
    document = {
        "schemaVersion": (
            LIFECYCLE_STATE_SCHEMA_VERSION
            if operation is not None
            else STATE_SCHEMA_VERSION
        ),
        "generation": generation,
        "previousGeneration": previous_generation,
        "previousCommit": previous_commit,
        "identity": dict(identity),
        "workspace": {
            "claimUID": storage.claim_uid,
            "volumeUID": storage.volume_uid,
            "relativeDirectory": relative_directory,
            "files": list(inventory_directory(directory)),
        },
        "run": dict(run),
        "dependencies": [dict(item) for item in dependencies],
        "operationResult": operation_result,
    }
    if operation is not None:
        document["operation"] = dict(operation)
    result = validate_manifest(document, schema=schema, spec_schema=spec_schema)
    _verify_identity(directory, result.document)
    return result


def _bind_stable(entries: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Return inventory entries without the retained identity file's size and digest."""
    return [
        {field: entry[field] for field in BIND_STABLE_ENTRY_FIELDS}
        if entry["path"] == RETAINED_IDENTITY_FILE
        else entry
        for entry in entries
    ]


def unrecorded_bind_document(
    directory: Path,
    document: Mapping[str, object],
    inventory: Sequence[Mapping[str, object]],
) -> Mapping[str, object] | None:
    """Return the document a stopped infrastructure bind would have recorded.

    ocp_nutanix_record_metadata_identity rewrites the retained identity file
    before checkpoint_cleanup_inventory records it. A run stopped between the
    two leaves the file bound and the manifest unbound.

    :param directory: Original installer directory.
    :param document: Accepted manifest document.
    :param inventory: Current complete inventory of directory.
    :returns: document with infrastructureID set to the metadata.json ID when the
        manifest is unbound and only the retained identity file's size and digest
        differ, otherwise None. The caller still verifies the returned identity.
    """
    identity = document["identity"]
    _name, infrastructure = installer_metadata_identity(directory)
    if (
        identity["infrastructureID"] is not None
        or not infrastructure
        or _bind_stable(inventory) != _bind_stable(document["workspace"]["files"])
    ):
        return None
    return {**document, "identity": {**identity, "infrastructureID": infrastructure}}


def _without_readback_proofs(
    entries: Sequence[Mapping[str, object]],
) -> list[Mapping[str, object]]:
    """Return inventory entries other than the readback proof files."""
    return [entry for entry in entries if entry["path"] not in READBACK_PROOF_FILES]


def unrecorded_readback(
    document: Mapping[str, object], inventory: Sequence[Mapping[str, object]]
) -> bool:
    """Recognize a readback stopped between its proof writes and its checkpoint.

    The health read removes and rewrites each proof file before the readback
    checkpoint records them, so a readback that fails or is killed in between
    leaves those files changed, re-moded or absent and the manifest unchanged.

    :param document: Accepted manifest document of a created original.
    :param inventory: Current complete inventory of its directory.
    :returns: True when every other entry equals the manifest and each proof file
        that is present is still a regular file.
    """
    return (
        document["operationResult"] == OperationResult.CREATED
        and _without_readback_proofs(inventory)
        == _without_readback_proofs(document["workspace"]["files"])
        and all(
            entry["kind"] == InventoryKind.FILE
            for entry in inventory
            if entry["path"] in READBACK_PROOF_FILES
        )
    )


@contextmanager
def restored_readback_proofs(
    directory: Path, *, recorded: Callable[[], bool]
) -> Iterator[None]:
    """Put the readback proof files back as checkpointed when the readback fails.

    The caller has just verified directory against its manifest. On any exception,
    signals included, each proof file gets its earlier bytes and mode back, or is
    removed when it was absent, before the exception propagates. No restore runs
    when recorded() reports that a newer generation already records the proofs.

    :param directory: Original installer directory verified against its manifest.
    :param recorded: True when the state repository holds a generation newer than
        the verified one; a StateError or OSError from it counts as False.
    :yields: Control to the health read and its checkpoint.
    :raises StateError: A proof file is not a regular file, or the restore fails.
    """
    saved: dict[str, tuple[bytes, int] | None] = {}
    try:
        for relative in READBACK_PROOF_FILES:
            path = directory / relative
            try:
                before = path.lstat()
            except FileNotFoundError:
                saved[relative] = None
                continue
            if not stat.S_ISREG(before.st_mode):
                raise StateError(READBACK_PROOF_NOT_FILE)
            saved[relative] = (path.read_bytes(), stat.S_IMODE(before.st_mode))
    except OSError:
        raise StateError(READBACK_PROOF_UNREADABLE) from None
    try:
        yield
    except BaseException:
        with defer_recoverable_signals():
            try:
                newer = recorded()
            except (StateError, OSError):
                newer = False
            if newer:
                raise
            try:
                for relative, before in saved.items():
                    path = directory / relative
                    if before is None:
                        path.unlink(missing_ok=True)
                        continue
                    payload, mode = before
                    descriptor = os.open(
                        path,
                        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                        mode,
                    )
                    with os.fdopen(descriptor, "wb") as target:
                        target.write(payload)
                        os.fchmod(target.fileno(), mode)
            except OSError:
                raise StateError(READBACK_PROOF_RESTORE_FAILED) from None
        raise


def retained_directory(
    root: Path, workspace: Mapping[str, object], storage: StorageIdentity
) -> Path:
    """Select a manifest's retained directory on its own PVC and PV.

    :param root: Original retained workspace mount.
    :param workspace: The manifest's workspace record.
    :param storage: Independently observed PVC and PV identities.
    :returns: The ordinary retained directory beneath root.
    :raises StateError: The storage identity differs or the directory is unsafe.
    """
    if (
        workspace["claimUID"] != storage.claim_uid
        or workspace["volumeUID"] != storage.volume_uid
    ):
        raise StateError("original retained PVC or PV identity differs")
    return _directory(root, str(workspace["relativeDirectory"]))


def verify_workspace(
    root: Path,
    manifest: StateManifest,
    storage: StorageIdentity,
    *,
    unrecorded_bind: bool = False,
    describe_differences: bool = False,
) -> Path:
    """Verify original storage and every retained entry without resolving new CI input.

    :param root: Mounted original retained volume.
    :param manifest: Accepted generation read independently from the state repository.
    :param storage: Actual current PVC/PV UIDs.
    :param unrecorded_bind: Also accept a retained identity file bound to the
        metadata.json infrastructure ID that the manifest does not record yet,
        and readback proof files a stopped readback left unrecorded
        (unrecorded_readback). Only callers on the delete and scheduled-cleanup
        paths pass True; the delete owners then record a bind through
        bind_installer_infrastructure.
    :param describe_differences: Name the differing paths and fields after
        INVENTORY_DIFFERS (inventory_differs_text). Other callers keep the
        fixed refusal text.
    :returns: Verified original directory, suitable for the existing lifecycle owner.
    :raises StateError: Storage, identity or any retained entry differs.
    """
    document = manifest.document
    workspace = document["workspace"]
    directory = retained_directory(root, workspace, storage)
    inventory = list(inventory_directory(directory))
    if inventory != workspace["files"]:
        bound = (
            unrecorded_bind_document(directory, document, inventory)
            if unrecorded_bind
            else None
        )
        if bound is not None:
            document = bound
        elif not (unrecorded_bind and unrecorded_readback(document, inventory)):
            raise InventoryDiffers(
                inventory_differs_text(
                    inventory_differences(workspace["files"], inventory)
                )
                if describe_differences
                else INVENTORY_DIFFERS
            )
    _verify_identity(directory, document)
    return directory
