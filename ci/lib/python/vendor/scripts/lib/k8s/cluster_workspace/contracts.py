"""Define workspace identities, operation values and shared constants.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol

from scripts.lib.k8s import kubernetes_jobs

OwnedJob = kubernetes_jobs.OwnedJob

RUN_LABEL: Final = kubernetes_jobs.RUN_LABEL
OWNER_LABEL: Final = kubernetes_jobs.OWNER_LABEL
CLUSTER_SCOPED_KINDS: Final = ("namespace", "storageclass", "pv", "nodes")
PROBE_OWNER: Final = "workspace-smoke"
PROBE_DIRECTORY: Final = ".workspace-probes"
MARKER_NAME: Final = "marker"
LOCK_NAME: Final = "probe.lock"
NATIVE_LIMIT: Final = 1024 * 1024
STRATEGIC_REMOVAL_DIRECTIVES: Final[tuple[str, ...]] = ("replace", "delete")
RUN_ID: Final = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,61}[a-z0-9])?")
QUANTITY: Final = re.compile(
    r"([0-9]+(?:\.[0-9]+)?)([KMGTPE]i|[kKMGTPE]|m|[eE][+-]?[0-9]+)?"
)
Executor = Callable[..., subprocess.CompletedProcess[str]]


class WorkspaceError(RuntimeError):
    """Report a classified workspace failure without private native output."""


class Operation(StrEnum):
    """Identify the three executable workspace responsibilities."""

    RECONCILE = "reconcile"
    PROBE = "probe"
    WORKER = "worker"


class WorkerRole(StrEnum):
    """Identify the bounded roles used by the native probe Job template."""

    WRITER = "writer"
    READER = "reader"
    HOLDER = "holder"
    EXCLUDED = "excluded"
    CONTENDER = "contender"
    CLEANUP = "cleanup"


class WorkerOutcome(StrEnum):
    """Identify the observed descriptor-lock outcomes in worker receipts."""

    ACQUIRED = "acquired"
    EXCLUDED = "excluded"


class ProjectApi(Protocol):
    """Expose only existing project reads needed for mutation authorization."""

    def request(self, method: str, endpoint: str, payload: object = None) -> object:
        """Read one project object through the already configured transport."""

    def collection(self, endpoint: str) -> tuple[Mapping[str, object], ...]:
        """Read a complete bounded project collection."""


@dataclass(frozen=True, slots=True)
class WorkspaceDocuments:
    """Keep the three independently loaded native inputs together."""

    workspace: Mapping[str, object]
    runner_values: Mapping[str, object]
    probe_template: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class WorkspaceConfig:
    """Carry resolved project inputs without hidden environment lookups."""

    root: Path
    kubeconfig: Path
    namespace: str
    release: str
    image: str
    registry_secret: str
    project_path: str
    ref: str
    pod_name: str
    pod_uid: str
    runner_id: str
    run_id: str
    output: Path
    deadline_epoch: float
    chart: str = ""
    chart_repository: str = ""
    chart_version: str = ""
    secrets: tuple[str, ...] = ()
