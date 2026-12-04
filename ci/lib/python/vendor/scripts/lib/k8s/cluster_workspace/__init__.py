"""Expose the stable workspace library interface from its owning modules.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_process import NativeCommandError

from .cli import main
from .configuration import (
    merge_runner_config,
    read_documents,
    render_probe,
    storage_matches,
    verify_probe_placement,
)
from .contracts import (
    LOCK_NAME,
    MARKER_NAME,
    NATIVE_LIMIT,
    OWNER_LABEL,
    PROBE_DIRECTORY,
    PROBE_OWNER,
    QUANTITY,
    RUN_ID,
    RUN_LABEL,
    Executor,
    Operation,
    OwnedJob,
    ProjectApi,
    WorkerOutcome,
    WorkerRole,
    WorkspaceConfig,
    WorkspaceDocuments,
    WorkspaceError,
)
from .lifecycle import LOGGER, WorkspaceSession, execute_workspace
from .worker import worker

__all__ = (
    "LOCK_NAME",
    "LOGGER",
    "MARKER_NAME",
    "NATIVE_LIMIT",
    "OWNER_LABEL",
    "PROBE_DIRECTORY",
    "PROBE_OWNER",
    "QUANTITY",
    "RUN_ID",
    "RUN_LABEL",
    "Executor",
    "NativeCommandError",
    "Operation",
    "OwnedJob",
    "ProjectApi",
    "RunIdentity",
    "WorkerOutcome",
    "WorkerRole",
    "WorkspaceConfig",
    "WorkspaceDocuments",
    "WorkspaceError",
    "WorkspaceSession",
    "execute_workspace",
    "main",
    "merge_runner_config",
    "read_documents",
    "render_probe",
    "storage_matches",
    "verify_probe_placement",
    "worker",
)
