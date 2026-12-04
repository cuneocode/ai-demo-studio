"""Persist bounded, private recovery evidence before provider mutations.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from scripts.lib.ipam.models import IpamError

from ..http_api import HttpApiError, decode_json

MAX_DOCUMENT_BYTES: Final = 4 * 1024 * 1024


def encode_document(document: Mapping[str, object]) -> bytes:
    """Encode one bounded JSON object using the canonical evidence representation."""
    if not isinstance(document, Mapping):
        raise IpamError("IPAM evidence must be a JSON object")
    try:
        raw = (
            json.dumps(dict(document), sort_keys=True, indent=2, allow_nan=False) + "\n"
        ).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise IpamError("IPAM evidence cannot be encoded as strict JSON") from None
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise IpamError("IPAM evidence exceeds its byte limit")
    return raw


def write_document(path: Path, document: Mapping[str, object]) -> None:
    """Atomically replace a caller-owned evidence file with private permissions.

    :param path: Explicit destination; an existing symbolic link is rejected.
    :param document: Allowlisted evidence, never a secret-bearing deployment input.
    :raises IpamError: Encoding or durable publication cannot be established.
    """
    raw = encode_document(document)
    temporary: Path | None = None
    try:
        if path.is_symlink():
            raise IpamError("IPAM evidence destination must not be a symbolic link")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".ipam-evidence-", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if path.is_symlink():
            raise IpamError("IPAM evidence destination became a symbolic link")
        os.replace(temporary, path)
    except OSError:
        raise IpamError("IPAM evidence could not be atomically persisted") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class SmokeJournal:
    """Bind explicit recovery storage without performing I/O at construction."""

    path: Path

    def save(self, document: Mapping[str, object]) -> str:
        """Persist and read back exactly the same strict document and byte digest."""
        write_document(self.path, document)
        observed, digest = self.load()
        if (
            observed != document
            or digest != hashlib.sha256(encode_document(document)).hexdigest()
        ):
            raise IpamError("Persisted IPAM recovery evidence differs from its input")
        return digest

    def load(self) -> tuple[dict[str, object], str]:
        """Read a bounded regular file without following a symbolic link."""
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                metadata = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_size > MAX_DOCUMENT_BYTES
                ):
                    raise IpamError("IPAM recovery evidence is not a bounded file")
                raw = stream.read(MAX_DOCUMENT_BYTES + 1)
            if len(raw) > MAX_DOCUMENT_BYTES:
                raise IpamError("IPAM recovery evidence exceeds its byte limit")
            document = decode_json(raw)
        except (OSError, HttpApiError):
            raise IpamError(
                "IPAM recovery evidence cannot be read as strict JSON"
            ) from None
        if not isinstance(document, dict):
            raise IpamError("IPAM recovery evidence must be a JSON object")
        return document, hashlib.sha256(raw).hexdigest()
