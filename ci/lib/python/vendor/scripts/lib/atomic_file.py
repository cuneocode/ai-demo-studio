"""Replace one file atomically so a reader sees the old bytes or the new ones."""

import os
import tempfile
from pathlib import Path


def write_atomically(path: Path, payload: bytes) -> None:
    """Write ``payload`` beside ``path``, flush it to disk, then rename it over.

    The temporary file is created in the destination directory with mode 0600,
    so the rename stays on one filesystem; it is removed when any step fails.

    :param path: Destination in an existing directory.
    :param payload: Complete new content.
    :raises OSError: The temporary file cannot be written or renamed.
    """
    descriptor, name = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
