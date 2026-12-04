"""Expose the single original-state backend and retained-workspace core.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from .backend import StateRepository
from .contracts import (
    ClusterCredentials,
    CredentialFileReference,
    CredentialOutcome,
    CredentialReceipt,
    StateConflict,
    StateError,
    StateManifest,
    StateReceipt,
    StateSnapshot,
    StorageIdentity,
    cluster_access_paths,
    validate_manifest,
)
from .workspace import (
    capture_manifest,
    inventory_directory,
    operation_lock,
    verify_workspace,
)

__all__ = (
    "ClusterCredentials",
    "CredentialFileReference",
    "CredentialOutcome",
    "CredentialReceipt",
    "StateConflict",
    "StateError",
    "StateManifest",
    "StateReceipt",
    "StateRepository",
    "StateSnapshot",
    "StorageIdentity",
    "capture_manifest",
    "cluster_access_paths",
    "inventory_directory",
    "operation_lock",
    "validate_manifest",
    "verify_workspace",
)
