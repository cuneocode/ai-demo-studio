"""Checkpoint one cluster generation through the existing GitLab project client.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Final
from urllib.parse import quote, urlencode

from scripts.lib.git_modes import GIT_EXECUTABLE_FILE_MODE, GIT_FILE_MODE
from scripts.lib.gitlab_api import GitLabApiError, GitLabProjectApi, decode_json
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import run_command

from .contracts import (
    CREDENTIAL_FIELDS,
    INSTALLER_KUBECONFIG_PATH,
    STATE_FAILURES,
    ClaimField,
    ClusterCredentials,
    CredentialFileReference,
    CredentialOutcome,
    CredentialReceipt,
    InventoryKind,
    StateConflict,
    StateError,
    StateManifest,
    StateReceipt,
    StateSnapshot,
    claim_path,
    cluster_access_paths,
    stored_claim,
    validate_manifest,
)

# Repository directory that holds one directory per retained cluster FQDN.
CLUSTERS_DIRECTORY: Final = "clusters"


def _regular_git_file(
    entry: Mapping[str, object], *, allow_executable: bool = False
) -> bool:
    """Identify a plain Git blob and optionally accept the executable bit."""
    if entry.get("type") != "blob":
        return False
    mode = entry.get("mode")
    return mode == GIT_FILE_MODE or (
        allow_executable and mode == GIT_EXECUTABLE_FILE_MODE
    )


def generate_ssh_credentials(
    directory: Path, execute: NativeRunner = run_command
) -> ClusterCredentials:
    """Generate an original RSA pair with the existing OpenSSL executable.

    :param directory: Explicit private working directory owned by this invocation.
    :param execute: Existing bounded native command executor.
    :returns: Exact PEM private bytes and the corresponding OpenSSH public line.
    :raises StateError: OpenSSL returns an invalid public modulus.
    """
    private = directory / "ssh_private_key"
    descriptor = os.open(private, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    exponent = 65537
    execute(
        (
            "openssl",
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:3072",
            "-pkeyopt",
            "rsa_keygen_pubexp:" + str(exponent),
            "-out",
            str(private),
        ),
        timeout=60,
    )
    observed = execute(
        ("openssl", "rsa", "-in", str(private), "-noout", "-modulus"),
        timeout=30,
    )
    match = re.fullmatch(r"Modulus=([0-9a-fA-F]+)\s*", observed.stdout)
    if match is None:
        raise StateError("generated SSH public modulus is unavailable")
    try:
        modulus = bytes.fromhex(match[1]).lstrip(b"\x00")
    except ValueError:
        raise StateError("generated SSH public modulus is invalid") from None
    if not modulus:
        raise StateError("generated SSH public modulus is empty")

    def ssh_string(value: bytes) -> bytes:
        """Encode one RFC4253 length-prefixed public field."""
        return len(value).to_bytes(4, "big") + value

    def positive_mpint(value: bytes) -> bytes:
        """Encode a positive public integer without changing its value."""
        return ssh_string(b"\x00" + value if value[0] & 0x80 else value)

    public_exponent = exponent.to_bytes((exponent.bit_length() + 7) // 8, "big")
    blob = (
        ssh_string(b"ssh-rsa")
        + positive_mpint(public_exponent)
        + positive_mpint(modulus)
    )
    public = b"ssh-rsa " + base64.b64encode(blob) + b"\n"
    return ClusterCredentials(private.read_bytes(), public)


def credential_fingerprints(credentials: ClusterCredentials) -> dict[str, str]:
    """Identify a complete original credential set without publishing its bytes.

    :param credentials: Independently read original files for one cluster.
    :returns: SHA-256 digests keyed by the existing credential fingerprint names.
    :raises StateError: Any original file is absent.
    """
    values = credentials.variables
    if any(value is None for value in values.values()):
        raise StateError("complete original cluster credentials are unavailable")
    return {
        key: hashlib.sha256(value).hexdigest()
        for key, value in values.items()
        if value is not None
    }


def validated_cluster_name(fqdn: str) -> str:
    """Return a cluster FQDN that is safe as one repository path segment.

    :param fqdn: Caller cluster FQDN.
    :returns: The same FQDN.
    :raises StateError: The name is not lowercase DNS text or contains traversal.
    """
    if (
        not isinstance(fqdn, str)
        or len(fqdn) > 253
        or re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", fqdn) is None
        or any(label in ("", ".", "..") for label in fqdn.split("."))
    ):
        raise StateError("state cluster path identity is invalid")
    return fqdn


class StateRepository:
    """Bind generation reads and guarded commits to one explicit project/ref."""

    def __init__(
        self,
        api: GitLabProjectApi,
        ref: str,
        *,
        schema: Mapping[str, object],
        spec_schema: Mapping[str, object],
        deadline: float,
    ) -> None:
        """Configure the existing backend without network calls or hidden defaults.

        :param api: Shared project-bound authenticated GitLab client.
        :param ref: Existing selected state ref; first initialization uses its default.
        :param schema: Exact approved state manifest schema.
        :param spec_schema: Existing deployment schema for offline references.
        :param deadline: Existing absolute monotonic operation deadline.
        :raises StateError: The selected ref is missing or malformed.
        """
        if not isinstance(ref, str) or not ref.strip() or ref != ref.strip():
            raise StateError("state repository ref is missing")
        self.api = api
        self.ref = ref
        self.schema = schema
        self.spec_schema = spec_schema
        self.deadline = deadline
        self._admission_claim: tuple[str, str, bytes, str] | None = None

    def bind_admission_claim(
        self, fqdn: str, path: str, content: bytes, claim_commit: str
    ) -> None:
        """Bind a worker's authenticated parent claim to its retirement reads."""
        if (
            path != claim_path(fqdn)
            or stored_claim(content)[ClaimField.CLUSTER] != fqdn
            or self.read_file(path) != (content, claim_commit)
        ):
            raise StateConflict(
                "worker admission differs from the active cluster claim"
            )
        self._admission_claim = (fqdn, path, content, claim_commit)

    def _request(
        self, method: str, endpoint: str, payload: Mapping[str, object] | None = None
    ) -> object:
        """Keep safe GET retries and mutation uncertainty in the shared owner."""
        return self.api.request(
            method,
            endpoint,
            payload,
            deadline=self.deadline,
            max_attempts=3 if method == "GET" else 1,
        ).data

    def _project(self) -> Mapping[str, object]:
        """Read the exact selected project before interpreting missing state."""
        project = self._request("GET", "")
        if not isinstance(project, Mapping) or project.get("id") != self.api.project_id:
            raise StateError("state project identity differs")
        return project

    @staticmethod
    def _path(fqdn: str) -> str:
        """Construct one cluster path without accepting path traversal."""
        return (
            CLUSTERS_DIRECTORY + "/" + validated_cluster_name(fqdn) + "/manifest.json"
        )

    def retained_clusters(self) -> tuple[str, ...]:
        """List every cluster that has a directory below clusters/ at the ref.

        :returns: Sorted cluster FQDNs; empty for an empty repository.
        :raises StateError: Project or tree read-back cannot be proven.
        """
        try:
            commit = self._pin_access_ref()
            if commit is None:
                return ()
            return tuple(
                sorted(
                    str(entry["name"])
                    for entry in self._tree(CLUSTERS_DIRECTORY, commit)
                    if entry.get("type") == "tree"
                )
            )
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("retained cluster listing failed") from None

    def _pin_access_ref(self) -> str | None:
        """Resolve the selected branch once before reading an immutable snapshot."""
        project = self._project()
        if project.get("empty_repo") is True:
            if project.get("default_branch") != self.ref:
                raise StateError("empty state repository default ref differs")
            if self.api.collection(
                "/repository/branches", deadline=self.deadline, max_attempts=3
            ):
                raise StateError("empty state repository has unexpected branches")
            return None
        observed = self._request(
            "GET", "/repository/branches/" + quote(self.ref, safe="")
        )
        if not isinstance(observed, Mapping) or observed.get("name") != self.ref:
            raise StateError("state repository ref identity differs")
        native = observed.get("commit")
        commit = native.get("id") if isinstance(native, Mapping) else None
        if not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
            raise StateError("state branch commit identity is invalid")
        return commit

    def _tree(
        self,
        directory: str,
        commit: str,
        *,
        missing_ok: bool = True,
        selected_paths: set[str] | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        """Read immediate tree members at one immutable revision."""
        query = {"ref": commit}
        if directory:
            query["path"] = directory
        try:
            entries = self.api.collection(
                "/repository/tree?" + urlencode(query),
                deadline=self.deadline,
                max_attempts=3,
            )
        except GitLabApiError as error:
            if error.status_code == 404 and missing_ok:
                return ()
            raise
        if selected_paths is not None:
            entries = tuple(
                entry for entry in entries if entry["path"] in selected_paths
            )
        paths: set[str] = set()
        for entry in entries:
            if (
                not isinstance(entry, Mapping)
                or not isinstance(entry.get("path"), str)
                or entry["path"].rpartition("/")[0] != directory
                or entry.get("name") != entry["path"].rpartition("/")[2]
                or entry.get("type") not in ("blob", "tree")
                or entry["path"] in paths
            ):
                raise StateError("state tree entry identity differs")
            paths.add(entry["path"])
        return tuple(entries)

    def read_directory(self, directory: str) -> dict[str, bytes]:
        """Read every regular file in one top-level directory at a pinned commit.

        :param directory: Single top-level directory such as the cluster book.
        :returns: File paths and bytes from the same complete directory snapshot.
        :raises StateError: The ref, directory listing, or a listed file is unverified.
        """
        return dict(self.iter_directory(directory))

    def iter_directory(self, directory: str) -> Iterator[tuple[str, bytes]]:
        """Yield verified files one at a time from an immutable directory.

        :param directory: Single top-level directory such as the cluster book.
        :yields: Verified relative path and file bytes from one pinned commit.
        :raises StateError: The ref, directory listing, or a listed file is unverified.
        """
        _revision, files = self.pin_directory(directory)
        yield from files

    def pin_directory(
        self, directory: str
    ) -> tuple[str | None, Iterator[tuple[str, bytes]]]:
        """Bind a directory read and its receipt to the same repository revision.

        :param directory: Single top-level directory to read.
        :returns: The pinned commit (None for a verified empty repository) and files.
        :raises StateError: The requested directory or branch is unverified.
        """
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", directory) is None:
            raise StateError("state snapshot directory name is invalid")
        try:
            commit = self._pin_access_ref()
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("state directory snapshot read-back failed") from None
        return commit, self._iter_pinned_directory(directory, commit)

    def _iter_pinned_directory(
        self, directory: str, commit: str | None
    ) -> Iterator[tuple[str, bytes]]:
        """Yield one verified directory from an already authenticated revision."""
        if commit is None:
            return
        try:
            root = self._tree("", commit, missing_ok=False)
            if not root:
                raise StateError("nonempty state repository has an empty root tree")
            target = next((entry for entry in root if entry["path"] == directory), None)
            if target is None:
                return
            if target["type"] != "tree":
                raise StateError("state snapshot directory is not a tree")
            members = self._tree(directory, commit, missing_ok=False)
            if not members:
                raise StateError("listed state directory has an empty tree")
            for entry in members:
                if not _regular_git_file(entry, allow_executable=True):
                    raise StateError("state snapshot member is not a regular file")
                path = str(entry["path"])
                current = self._read_file(path, commit, expected_revision=commit)
                if current is None:
                    raise StateError("listed state file is absent from its revision")
                yield path, current[0]
                del current
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("state directory snapshot read-back failed") from None

    @staticmethod
    def _access_paths(fqdn: str) -> dict[str, str]:
        """Split only a validated single-label cluster name and complete domain."""
        name, separator, base_domain = validated_cluster_name(fqdn).partition(".")
        if not separator:
            raise StateError("cluster access identity requires its full base domain")
        return cluster_access_paths(name, base_domain)

    def _access_owner(self, fqdn: str, commit: str) -> StateSnapshot | None:
        """Bind the A3 name directory to its existing full-FQDN manifest."""
        requested = self._access_paths(fqdn)
        for entry in self._tree(CLUSTERS_DIRECTORY, commit):
            if entry["type"] != "tree":
                continue
            other_fqdn = entry["name"]
            if self._access_paths(other_fqdn) == requested and other_fqdn != fqdn:
                path = self._path(other_fqdn)
                other = self._snapshot(
                    other_fqdn,
                    path,
                    self._read_file(path, commit, expected_revision=commit),
                )
                if other is None:
                    raise StateError("cluster access directory ownership is unproven")
                raise StateConflict("cluster access directory belongs to another FQDN")
        path = self._path(fqdn)
        current = self._read_file(path, commit, expected_revision=commit)
        snapshot = self._snapshot(fqdn, path, current)
        if snapshot is not None:
            identity = snapshot.manifest.document["identity"]
            if (
                cluster_access_paths(identity["clusterName"], identity["baseDomain"])
                != requested
            ):
                raise StateConflict("cluster access manifest path identity differs")
        return snapshot

    def _access_receipt(
        self, fqdn: str, commit: str | None, *, for_delivery: bool = False
    ) -> CredentialReceipt:
        """Read the named credential originals at the same immutable commit."""
        paths = self._access_paths(fqdn)
        empty = ClusterCredentials()
        if commit is None:
            return CredentialReceipt(
                CredentialOutcome.NO_OP,
                empty,
                False,
                state_project_id=self.api.project_id,
                state_ref=self.ref,
            )
        owner = self._access_owner(fqdn, commit)
        directory = next(iter(paths.values())).rpartition("/")[0]
        required = set(paths.values())
        entries = self._tree(
            directory, commit, selected_paths=required if for_delivery else None
        )
        if not for_delivery and self._admission_claim:
            cluster, path, content, claim_commit = self._admission_claim
            if cluster == fqdn:
                marker = next(
                    (entry for entry in entries if entry["path"] == path), None
                )
                if (
                    marker is None
                    or not _regular_git_file(marker)
                    or self._read_file(path, commit, expected_revision=commit)
                    != (content, claim_commit)
                ):
                    raise StateConflict("cluster cleanup no longer owns its admission")
                entries = tuple(entry for entry in entries if entry["path"] != path)
        if not for_delivery and any(entry["path"] not in required for entry in entries):
            raise StateConflict("cluster access directory contains other state")
        if not entries:
            return CredentialReceipt(
                CredentialOutcome.NO_OP,
                empty,
                False,
                generation_commit=None if owner is None else owner.commit,
                state_project_id=self.api.project_id,
                state_ref=self.ref,
            )
        if owner is None:
            raise StateError("cluster access originals have no identity manifest")
        by_path = {entry["path"]: entry for entry in entries}
        for path in paths.values():
            if path not in by_path or not _regular_git_file(by_path[path]):
                raise StateError(
                    f"required cluster credential is missing or invalid: {path}"
                )
        values: dict[str, bytes] = {}
        commits: set[str] = set()
        for name, path in paths.items():
            observed = self._read_file(path, commit, expected_revision=commit)
            if observed is None:
                raise StateError("cluster access original disappeared from its commit")
            values[name], original_commit = observed
            commits.add(original_commit)
        if len(commits) != 1:
            raise StateError("cluster access originals were not published atomically")
        publication = commits.pop()
        self._verify_commit(publication)
        original_owner = (
            owner if publication == commit else self._access_owner(fqdn, publication)
        )
        if original_owner is None or not owner.manifest.preserves_original_identity(
            original_owner.manifest
        ):
            raise StateConflict("cluster access publication belongs to another owner")
        if publication != commit:
            for name, path in paths.items():
                original = self._read_file(
                    path, publication, expected_revision=publication
                )
                if original is None or original != (values[name], publication):
                    raise StateError("cluster access publication read-back differs")
                values[name] = original[0]
        credentials = ClusterCredentials(**values)
        installer_kubeconfig_sha256 = next(
            (
                entry["sha256"]
                for entry in original_owner.manifest.document["workspace"]["files"]
                if entry["path"] == INSTALLER_KUBECONFIG_PATH
                and entry["kind"] == InventoryKind.FILE
            ),
            None,
        )
        references = tuple(
            CredentialFileReference(
                name,
                path,
                hashlib.sha256(values[name]).hexdigest(),
                self.api.project_url
                + "/repository/files/"
                + quote(path, safe="")
                + "/raw?"
                + urlencode({"ref": publication}),
            )
            for name, path in paths.items()
        )
        return CredentialReceipt(
            CredentialOutcome.NO_OP,
            credentials,
            False,
            publication,
            references,
            owner.commit,
            self.api.project_id,
            self.ref,
            installer_kubeconfig_sha256=installer_kubeconfig_sha256,
        )

    def read_credential_receipt(
        self, fqdn: str, *, commit: str | None = None, for_delivery: bool = False
    ) -> CredentialReceipt:
        """Read original bytes and immutable locations for one complete access set.

        :param fqdn: Exact full caller identity, validated against its manifest.
        :param commit: Optional immutable publication commit; otherwise pin the branch.
        :param for_delivery: Select the caller credentials. Whole-directory reads
            used by retirement must also account for other entries.
        :returns: Original access files and safe locations, or a wholly absent set.
        :raises StateError: Identity, membership, atomicity or read-back is unproven.
        """
        try:
            self._access_paths(fqdn)
            if commit is None:
                selected = self._pin_access_ref()
            else:
                if (
                    not isinstance(commit, str)
                    or re.fullmatch(r"[0-9a-f]{40}", commit) is None
                ):
                    raise StateError("cluster access commit identity is invalid")
                self._project()
                self._verify_commit(commit)
                selected = commit
            return self._access_receipt(fqdn, selected, for_delivery=for_delivery)
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("cluster access read-back failed") from None

    def read_credentials(self, fqdn: str) -> ClusterCredentials:
        """Read the exact A3 directory without a legacy variable fallback.

        :param fqdn: Exact caller cluster identity bound by its original manifest.
        :returns: The complete originals, or three absent values.
        :raises StateError: A partial set or unverified identity is observed.
        """
        return self.read_credential_receipt(fqdn, for_delivery=True).credentials

    def _commit_access_actions(
        self, actions: list[dict[str, object]], message: str
    ) -> str | None:
        """Issue one atomic commit; uncertain responses require caller read-back."""
        try:
            observed = self._request(
                "POST",
                "/repository/commits",
                {
                    "branch": self.ref,
                    "commit_message": message,
                    "actions": actions,
                },
            )
        except GitLabApiError as error:
            if error.status_code in (401, 403):
                raise StateError("cluster access commit authorization failed") from None
            if error.status_code in (400, 409):
                raise StateConflict("cluster access commit conflicted") from None
            return None
        if not isinstance(observed, Mapping) or not isinstance(observed.get("id"), str):
            return None
        commit = observed["id"]
        self._verify_commit(commit)
        return commit

    def store_credentials(
        self, fqdn: str, credentials: ClusterCredentials
    ) -> CredentialReceipt:
        """Publish exactly three originals in one commit after installation.

        :param fqdn: Exact caller cluster identity bound by an existing manifest.
        :param credentials: Complete original SSH pair and installer kubeconfig.
        :returns: Immutable verified locations; matching repeats perform no write.
        :raises StateConflict: Any existing original or selected owner differs.
        :raises StateError: A partial input or unverified read-back is encountered.
        """
        if not isinstance(credentials, ClusterCredentials) or any(
            getattr(credentials, name) is None for name in CREDENTIAL_FIELDS
        ):
            raise StateError("cluster access publication requires all three originals")
        try:
            current = self.read_credential_receipt(fqdn, for_delivery=True)
            if current.state_commit is not None:
                if current.credentials != credentials:
                    raise StateConflict("cluster access would replace an original")
                return current
            if current.generation_commit is None:
                raise StateError(
                    "cluster access publication requires its identity manifest"
                )
            paths = self._access_paths(fqdn)
            commit = self._commit_access_actions(
                [
                    {
                        "action": "create",
                        "file_path": path,
                        "encoding": "base64",
                        "content": base64.b64encode(getattr(credentials, name)).decode(
                            "ascii"
                        ),
                    }
                    for name, path in paths.items()
                ],
                "Publish complete original cluster access files",
            )
            after = self.read_credential_receipt(fqdn, for_delivery=True)
            if after.credentials != credentials or after.state_commit is None:
                raise StateConflict("cluster access independent read-back differs")
            if commit is not None and after.state_commit != commit:
                raise StateConflict("cluster access publication commit differs")
            if after.generation_commit != current.generation_commit:
                raise StateConflict(
                    "cluster access identity changed during publication"
                )
            return replace(after, status=CredentialOutcome.STORED, changed=True)
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("cluster access publication failed") from None

    def retire_credentials(
        self,
        fqdn: str,
        expected: CredentialReceipt,
        *,
        expected_state: StateSnapshot,
    ) -> bool:
        """Atomically remove selected originals after the caller proves deletion.

        The lifecycle owner must hold its existing cluster lock and independently
        prove complete resource and dependency absence before calling this method.

        :param fqdn: Full identity whose original generation has been deleted.
        :param expected: Exact original access receipt selected before cleanup.
        :param expected_state: Current original manifest selected by that cleanup.
        :returns: Whether a removal commit was needed; absence repeats are no-ops.
        :raises StateConflict: Generation or original bytes changed before retirement.
        :raises StateError: Independent current-branch absence is unproven.
        """
        try:
            if (
                not isinstance(expected, CredentialReceipt)
                or not isinstance(expected_state, StateSnapshot)
                or expected_state.manifest.fqdn != fqdn
            ):
                raise StateError("cluster access retirement identity is invalid")
            commit = self._pin_access_ref()
            if commit is None:
                raise StateConflict("cluster access retirement lost its generation")
            if self._access_owner(fqdn, commit) != expected_state:
                raise StateConflict(
                    "cluster access generation changed before retirement"
                )
            current = self._access_receipt(fqdn, commit)
            if current.state_commit is None:
                return False
            if (
                current.credentials != expected.credentials
                or current.state_commit != expected.state_commit
                or current.files != expected.files
                or expected.state_project_id != self.api.project_id
                or expected.state_ref != self.ref
            ):
                raise StateConflict(
                    "cluster access originals changed before retirement"
                )
            self._commit_access_actions(
                [
                    {
                        "action": "delete",
                        "file_path": reference.path,
                        "last_commit_id": current.state_commit,
                    }
                    for reference in current.files
                ],
                "Retire original access files after verified cluster deletion",
            )
            after = self.read_credential_receipt(fqdn)
            if after.state_commit is not None:
                raise StateError("cluster access directory remains after retirement")
            if after.generation_commit != expected_state.commit:
                raise StateConflict(
                    "cluster access generation changed during retirement"
                )
            return True
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("cluster access retirement failed") from None

    def read_file(self, path: str) -> tuple[bytes, str] | None:
        """Read one file at the selected ref or prove its absence.

        :param path: Repository-relative path built from a validated cluster name.
        :returns: Raw file bytes and the file's last commit, or None when absent.
        :raises StateError: Project, ref or file identity or transport cannot be proven.
        """
        try:
            project = self._project()
            if project.get("empty_repo") is True:
                if project.get("default_branch") != self.ref:
                    raise StateError("empty state repository default ref differs")
                branches = self.api.collection(
                    "/repository/branches", deadline=self.deadline, max_attempts=3
                )
                if branches:
                    raise StateError("empty state repository has unexpected branches")
                return None
            branch = self._request(
                "GET", "/repository/branches/" + quote(self.ref, safe="")
            )
            if not isinstance(branch, Mapping) or branch.get("name") != self.ref:
                raise StateError("state repository ref identity differs")
            return self._read_file(path, self.ref)
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("state generation read-back failed") from None

    def _read_file(
        self,
        path: str,
        ref: str,
        *,
        expected_commit: str | None = None,
        expected_revision: str | None = None,
    ) -> tuple[bytes, str] | None:
        """Decode one independently identified file through the shared transport."""
        try:
            endpoint = (
                "/repository/files/"
                + quote(path, safe="")
                + "?"
                + urlencode({"ref": ref})
            )
            try:
                observed = self._request("GET", endpoint)
            except GitLabApiError as error:
                if error.status_code == 404:
                    return None
                raise
            if (
                not isinstance(observed, Mapping)
                or observed.get("file_path") != path
                or observed.get("encoding") != "base64"
            ):
                raise StateError("state file read-back identity differs")
            commit = observed.get("last_commit_id")
            if (
                not isinstance(commit, str)
                or re.fullmatch(r"[0-9a-f]{40}", commit) is None
            ):
                raise StateError("state per-file commit identity is invalid")
            if expected_commit is not None and (
                observed.get("commit_id") != expected_commit
                or commit != expected_commit
            ):
                raise StateError("state immutable file commit identity differs")
            if (
                expected_revision is not None
                and observed.get("commit_id") != expected_revision
            ):
                raise StateError("state immutable file revision differs")
            return base64.b64decode(observed["content"], validate=True), commit
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("state generation read-back failed") from None

    def read(self, fqdn: str) -> StateSnapshot | None:
        """Read the exact selected cluster or prove its absence in the selected ref.

        :param fqdn: Original validated logical cluster identity.
        :returns: Validated generation bound to its per-file commit, or proven absence.
        :raises StateError: Project/ref/content identity or transport cannot be proven.
        """
        path = self._path(fqdn)
        current = self.read_file(path)
        return self._snapshot(fqdn, path, current)

    def read_at(self, fqdn: str, commit: str) -> StateSnapshot | None:
        """Read the immutable original generation identified by a delivery receipt.

        :param fqdn: Exact caller identity bound by the producing verification job.
        :param commit: Full lowercase per-file commit from that job's state locator.
        :returns: Original verified snapshot, or None when its file is absent.
        :raises StateError: The commit, provider or manifest identity differs.
        """
        return self._read_snapshot_at(fqdn, commit, publication=True)

    def read_at_revision(self, fqdn: str, revision: str) -> StateSnapshot | None:
        """Read one manifest at a pinned tree revision and retain its file commit.

        :param fqdn: Exact cluster name from the same immutable book snapshot.
        :param revision: Full repository revision that pinned the book scan.
        :returns: Validated snapshot with its own CAS commit, or None if absent.
        """
        return self._read_snapshot_at(fqdn, revision, publication=False)

    def _read_snapshot_at(
        self, fqdn: str, revision: str, *, publication: bool
    ) -> StateSnapshot | None:
        """Share immutable lookup while enforcing the caller's commit authority."""
        if (
            not isinstance(revision, str)
            or re.fullmatch(r"[0-9a-f]{40}", revision) is None
        ):
            raise StateError("state immutable commit identity is invalid")
        path = self._path(fqdn)
        try:
            self._project()
            current = self._read_file(
                path,
                revision,
                expected_commit=revision if publication else None,
                expected_revision=revision,
            )
            return self._snapshot(fqdn, path, current)
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("state immutable generation read-back failed") from None

    def _snapshot(
        self, fqdn: str, path: str, current: tuple[bytes, str] | None
    ) -> StateSnapshot | None:
        """Validate the same canonical manifest for current and immutable reads."""
        if current is None:
            return None
        raw, commit = current
        try:
            manifest = validate_manifest(
                decode_json(raw), schema=self.schema, spec_schema=self.spec_schema
            )
            if manifest.fqdn != fqdn or manifest.content != raw:
                raise StateError("state file content or cluster identity differs")
            return StateSnapshot(manifest, commit, path)
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("state generation read-back failed") from None

    def list_files(self, directory: str) -> list[str]:
        """List the file paths directly below one repository directory at the ref.

        :param directory: Repository-relative directory, for example ``book``.
        :returns: Sorted file paths; empty when the directory or repository is empty.
        :raises StateError: Project or tree read-back cannot be proven.
        """
        try:
            if self._project().get("empty_repo") is True:
                return []
            try:
                entries = self.api.collection(
                    "/repository/tree?"
                    + urlencode({"path": directory, "ref": self.ref}),
                    deadline=self.deadline,
                    max_attempts=3,
                )
            except GitLabApiError as error:
                if error.status_code == 404:
                    return []
                raise
            return sorted(
                str(entry["path"])
                for entry in entries
                if isinstance(entry, Mapping) and entry.get("type") == "blob"
            )
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("state directory read-back failed") from None

    def checkpoint(
        self, manifest: StateManifest, expected: StateSnapshot | None
    ) -> StateReceipt:
        """Commit one expected predecessor and independently verify exact delivery.

        :param manifest: Complete desired immutable generation.
        :param expected: Actual previously read generation, absent for first checkpoint.
        :returns: Exact delivered generation; equal repeats have ``changed=False``.
        :raises StateConflict: Same-cluster state changed or conflicts with the predecessor.
        :raises StateError: The desired content or independent read-back cannot be proven.
        """
        desired = validate_manifest(
            manifest.document, schema=self.schema, spec_schema=self.spec_schema
        )
        selected = self._pin_access_ref()
        if selected is not None:
            self._access_owner(desired.fqdn, selected)
        current = self.read(desired.fqdn)
        if current is not None and current.manifest.content == desired.content:
            return StateReceipt("no-op", current, False)
        if current != expected:
            raise StateConflict("state generation changed before checkpoint")
        document = desired.document
        if expected is None:
            if (
                document["previousGeneration"] != 0
                or document["previousCommit"] is not None
            ):
                raise StateConflict("initial state has an unexpected predecessor")
        elif (
            document["previousGeneration"] != expected.manifest.generation
            or document["previousCommit"] != expected.commit
        ):
            raise StateConflict("state checkpoint predecessor differs")
        if expected is not None:
            original = expected.manifest.document
            if not desired.preserves_original_identity(expected.manifest):
                raise StateConflict("state checkpoint would replace original identity")
            if any(
                original["workspace"][key] != document["workspace"][key]
                for key in ("claimUID", "volumeUID", "relativeDirectory")
            ):
                raise StateConflict("state checkpoint would replace original storage")
        path = self._path(desired.fqdn)
        raw, commit = self.commit_file(
            path,
            desired.content,
            None if expected is None else expected.commit,
            "Checkpoint cluster state generation",
        )
        try:
            manifest = validate_manifest(
                decode_json(raw), schema=self.schema, spec_schema=self.spec_schema
            )
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("state checkpoint failed") from None
        if manifest.fqdn != desired.fqdn or manifest.content != desired.content:
            raise StateConflict("state checkpoint independent read-back differs")
        return StateReceipt("checkpointed", StateSnapshot(manifest, commit, path), True)

    def commit_file(
        self, path: str, content: bytes, expected_commit: str | None, message: str
    ) -> tuple[bytes, str]:
        """Create or replace one file only when its last commit is still expected.

        :param path: Repository-relative path built from a validated cluster name.
        :param content: Complete UTF-8 file bytes to deliver.
        :param expected_commit: The file's last commit when read, or None to create.
        :param message: Commit message.
        :returns: Independently read-back file bytes and the delivered commit.
        :raises StateConflict: The file changed, or concurrency control rejected it.
        :raises StateError: Authorization, delivery or read-back cannot be proven.
        """
        action: dict[str, object] = {
            "action": "create" if expected_commit is None else "update",
            "file_path": path,
            "content": content.decode("utf-8"),
        }
        if expected_commit is not None:
            action["last_commit_id"] = expected_commit
        try:
            project = self._project()
            actions = [action]
            if project.get("empty_repo") is True:
                if (
                    expected_commit is not None
                    or project.get("default_branch") != self.ref
                ):
                    raise StateConflict(
                        "state repository initialization identity differs"
                    )
                actions.insert(
                    0, {"action": "create", "file_path": ".gitkeep", "content": ""}
                )
            try:
                native = self._request(
                    "POST",
                    "/repository/commits",
                    {
                        "branch": self.ref,
                        "commit_message": message,
                        "actions": actions,
                    },
                )
            except GitLabApiError as error:
                if error.status_code in (401, 403):
                    raise StateError("state checkpoint authorization failed") from None
                # A disconnected POST may have committed. Resolve its exact outcome;
                # never replay it or convert a conflicting file into success.
                after = self.read_file(path)
                if after is not None and after[0] == content:
                    self._verify_commit(after[1])
                    return after
                if error.status_code in (400, 409):
                    raise StateConflict(
                        "state checkpoint was rejected by concurrency control"
                    ) from None
                raise StateError(
                    "state checkpoint outcome could not be verified"
                ) from None
            if not isinstance(native, Mapping) or not isinstance(native.get("id"), str):
                raise StateError("state commit response identity is invalid")
            commit = native["id"]
            self._verify_commit(commit)
            after = self.read_file(path)
            if after is None or after != (content, commit):
                raise StateConflict("state checkpoint independent read-back differs")
            return after
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("state checkpoint failed") from None

    def release_admission_claim(
        self, path: str, expected_commit: str, *, require_directory_absent: bool
    ) -> None:
        """Remove the owner's marker and prove its release at one immutable revision."""
        directory = path.rpartition("/")[0]
        if require_directory_absent:
            before = self._pin_access_ref()
            if before is None or any(
                entry["path"] != path for entry in self._tree(directory, before)
            ):
                raise StateConflict("cluster access remains before admission release")
        released = self._commit_access_actions(
            [
                {
                    "action": "delete",
                    "file_path": path,
                    "last_commit_id": expected_commit,
                }
            ],
            "Release completed cluster request",
        )
        # On an ambiguous POST, prove absence at one independently pinned head.
        revision = released or self._pin_access_ref()
        if revision is None or self._read_file(
            path, revision, expected_revision=revision
        ):
            raise StateError("cluster admission release is unverified")
        if require_directory_absent and self._tree(directory, revision):
            raise StateError("cluster access directory remains at the release commit")

    def _verify_commit(self, commit: str) -> None:
        """Read the immutable native commit before accepting its file contents."""
        if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
            raise StateError("state commit identity is invalid")
        observed = self._request("GET", "/repository/commits/" + commit)
        if not isinstance(observed, Mapping) or observed.get("id") != commit:
            raise StateError("state commit read-back differs")

    def remove(self, snapshot: StateSnapshot) -> str:
        """Remove only an exact synthetic checkpoint selected by its current owner.

        :param snapshot: Run-owned synthetic manifest with its exact per-file commit.
        :returns: Verified cleanup commit, or an empty string for proven prior absence.
        :raises StateConflict: The selected state changed before removal.
        :raises StateError: Cleanup or independent absence cannot be proven.
        """
        current = self.read(snapshot.manifest.fqdn)
        if current is None:
            return ""
        if current != snapshot:
            raise StateConflict("synthetic state changed before cleanup")
        try:
            response = self._request(
                "POST",
                "/repository/commits",
                {
                    "branch": self.ref,
                    "commit_message": "Remove run-owned synthetic state checkpoint",
                    "actions": [
                        {
                            "action": "delete",
                            "file_path": snapshot.path,
                            "last_commit_id": snapshot.commit,
                        }
                    ],
                },
            )
            if not isinstance(response, Mapping) or not isinstance(
                response.get("id"), str
            ):
                raise StateError("synthetic cleanup commit identity is invalid")
            self._verify_commit(response["id"])
            if self.read(snapshot.manifest.fqdn) is not None:
                raise StateError("synthetic state remains after cleanup")
            return response["id"]
        except StateError:
            raise
        except STATE_FAILURES:
            raise StateError("synthetic state cleanup failed") from None
