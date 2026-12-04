"""Fingerprint retained and native historical recovery source consistently.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import re
import tarfile
import tempfile
import urllib.parse
from pathlib import Path, PurePosixPath
from typing import Final, Protocol

from scripts.lib.toolbox.toolbox_archive import extract_archive, validated_members

from .models import IpamError

SOURCE_COMMIT: Final = re.compile(r"[0-9a-f]{40}")
ARCHIVE_BYTES: Final = 16 * 1024 * 1024
ARCHIVE_MEMBERS: Final = 4096


class SourceApi(Protocol):
    """Read bounded historical source from the selected native project."""

    def raw_get(self, endpoint: str) -> bytes:
        """Return bounded native archive bytes without changing HTTP limits."""


def source_digest(root: Path, *, prefix: str = "") -> str:
    """Bind ordinary source files and relative names without following symlinks."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise IpamError("Recovery source contains a symbolic link")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            relative = str(path.relative_to(root))
            name = prefix + "/" + relative if prefix else relative
            digest.update(name.encode() + b"\0")
            digest.update(path.read_bytes())
    return digest.hexdigest()


def source_snapshot_digest(api: SourceApi, commit: str) -> str:
    """Hash the original native commit independently of the current checkout.

    :param api: Existing authenticated, bounded project API reader.
    :param commit: Exact source identity verified against the original native job.
    :returns: The canonical retained-source hash for that commit's scripts.
    :raises IpamError: Source identity, archive structure or size is invalid.
    """
    if not isinstance(commit, str) or SOURCE_COMMIT.fullmatch(commit) is None:
        raise IpamError("Recovery source commit is invalid")
    endpoint = "/repository/archive.tar.gz?" + urllib.parse.urlencode(
        {"sha": commit, "path": "scripts"}
    )
    raw = api.raw_get(endpoint)
    if not isinstance(raw, bytes) or not raw or len(raw) > ARCHIVE_BYTES:
        raise IpamError("Recovery source archive is unavailable or oversized")
    with tempfile.TemporaryDirectory(prefix="ipam-origin-source-") as temporary:
        root = Path(temporary)
        archive = root / "source.tar.gz"
        archive.write_bytes(raw)
        try:
            with tarfile.open(archive, mode="r|gz") as bundle:
                members = []
                roots: set[str] = set()
                expanded = 0
                for member in bundle:
                    parts = PurePosixPath(member.name).parts
                    roots.add(parts[0] if parts else "")
                    if (
                        len(members) >= ARCHIVE_MEMBERS
                        or not (member.isdir() or member.isfile())
                        or member.size < 0
                        or (len(parts) > 1 and parts[1] != "scripts")
                    ):
                        raise IpamError("Recovery source archive member is invalid")
                    expanded += member.size
                    if expanded > ARCHIVE_BYTES:
                        raise IpamError("Recovery source archive is oversized")
                    members.append(member)
                if not members or len(roots) != 1 or "" in roots:
                    raise IpamError("Recovery source archive root is invalid")
                validated_members(members, 1)
            destination = root / "extracted"
            extract_archive(archive, destination, 1)
            scripts = destination / "scripts"
            if not scripts.is_dir() or not any(
                path.is_file() for path in scripts.rglob("*")
            ):
                raise IpamError("Recovery source archive lacks scripts")
            return source_digest(scripts, prefix="scripts")
        except (tarfile.TarError, EOFError, OSError, ValueError) as error:
            raise IpamError("Recovery source archive is invalid") from error
