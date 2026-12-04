"""Exercise run-owned marker files and descriptor locks on retained storage.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import time
from collections.abc import Callable
from pathlib import Path

from .contracts import (
    LOCK_NAME,
    MARKER_NAME,
    PROBE_DIRECTORY,
    RUN_ID,
    WorkerOutcome,
    WorkerRole,
    WorkspaceError,
)


def worker(
    role: str,
    root: Path,
    run_id: str,
    deadline_epoch: float,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    pod_uid: str = "",
    node_name: str = "",
    emit: Callable[[str], None] | None = None,
) -> int:
    """Exercise one run-owned marker and the installer's FD9 flock contract.

    :param role: Approved probe worker role.
    :param root: Existing retained filesystem mount; unrelated state is preserved.
    :param run_id: DNS-safe unique run identity below the probe directory.
    :param deadline_epoch: Absolute Unix deadline shared with the orchestrator.
    :param clock: Injectable wall clock.
    :param sleep: Injectable bounded wait.
    :param pod_uid: Explicit downward-API Pod identity for evidence.
    :param node_name: Explicit downward-API node identity for evidence.
    :param emit: Optional caller-owned evidence sink; workers otherwise flush stdout.
    :returns: Zero only when the selected behavior was observed.
    :raises WorkspaceError: Identity, deadline, lock, marker or cleanup fails.
    """
    try:
        selected = WorkerRole(role)
    except ValueError as error:
        raise WorkspaceError("unknown probe worker role") from error
    if (
        RUN_ID.fullmatch(run_id) is None
        or not math.isfinite(deadline_epoch)
        or clock() >= deadline_epoch
    ):
        raise WorkspaceError("probe identity or absolute deadline is invalid")
    parent = root / PROBE_DIRECTORY
    directory = parent / run_id
    for path in (root, parent, directory):
        if path.is_symlink():
            raise WorkspaceError("probe paths cannot be symbolic links")
    if not root.is_dir():
        raise WorkspaceError("workspace mount is unavailable")
    marker = directory / MARKER_NAME
    lock = directory / LOCK_NAME
    expected = ("workspace-probe " + run_id + "\n").encode()
    if selected == WorkerRole.CLEANUP and not directory.exists():
        return 0
    if selected == WorkerRole.WRITER:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if marker.is_symlink() or lock.is_symlink():
            raise WorkspaceError("probe files cannot be symbolic links")
        try:
            descriptor = os.open(
                marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
        except FileExistsError:
            if marker.read_bytes() != expected:
                raise WorkspaceError("existing marker belongs to another run") from None
        else:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(expected)
                stream.flush()
                os.fsync(stream.fileno())
    if marker.is_symlink() or lock.is_symlink() or marker.read_bytes() != expected:
        raise WorkspaceError("neutral marker does not match the probe run")
    flags = os.O_RDWR | os.O_NOFOLLOW
    if selected == WorkerRole.WRITER:
        flags |= os.O_CREAT
    descriptor = os.open(lock, flags, 0o600)
    if descriptor != 9:
        os.dup2(descriptor, 9, inheritable=False)
        os.close(descriptor)
    with os.fdopen(9, "r+b", buffering=0) as stream:
        inode = os.fstat(stream.fileno()).st_ino
        while True:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN):
                    raise WorkspaceError("probe descriptor lock failed") from error
                if selected == WorkerRole.EXCLUDED:
                    outcome = WorkerOutcome.EXCLUDED
                    break
                if selected != WorkerRole.CONTENDER or clock() >= deadline_epoch:
                    raise WorkspaceError(
                        "probe lock acquisition exceeded its bound"
                    ) from error
                sleep(min(0.1, max(0, deadline_epoch - clock())))
            else:
                if selected == WorkerRole.EXCLUDED:
                    raise WorkspaceError("competing descriptor was not excluded")
                outcome = WorkerOutcome.ACQUIRED
                break
        evidence = json.dumps(
            {
                "role": selected.value,
                "run_id": run_id,
                "outcome": outcome.value,
                "inode": inode,
                "pod_uid": pod_uid,
                "node": node_name,
                "time": clock(),
            },
            sort_keys=True,
        )
        if emit is None:
            print(evidence, flush=True)
        else:
            emit(evidence)
        if selected == WorkerRole.HOLDER:
            while clock() < deadline_epoch:
                sleep(min(0.2, max(0, deadline_epoch - clock())))
            raise WorkspaceError("probe holder reached its absolute deadline")
        if selected == WorkerRole.CLEANUP:
            if {path.name for path in directory.iterdir()} != {MARKER_NAME, LOCK_NAME}:
                raise WorkspaceError("probe cleanup found an unknown file")
            marker.unlink()
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    if selected == WorkerRole.CLEANUP:
        if lock.stat().st_ino != inode:
            raise WorkspaceError("probe lock inode changed before cleanup")
        lock.unlink()
        directory.rmdir()
        try:
            parent.rmdir()
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
    return 0
