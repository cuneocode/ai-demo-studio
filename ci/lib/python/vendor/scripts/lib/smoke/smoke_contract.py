"""Share native CI job and required DNS phase artifact identities.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final


@dataclass(frozen=True, slots=True)
class DnsPhase:
    """Bind one DNS phase to its smoke envelope and supporting observations."""

    name: str
    evidence: str
    observations: str


DNS_JOB: Final = "dns.call"
DNS_PHASES: Final = tuple(
    DnsPhase(
        name,
        "reports/smoke/dns-" + name + ".json",
        "reports/dns-call/" + name + "/observations.json",
    )
    for name in ("create", "noop")
)

WORKSPACE_JOB: Final = "workspace.smoke"
WORKSPACE_RECONCILE_JOB: Final = "workspace.reconcile"
WORKSPACE_ACTION: Final = "WORKSPACE_ACTION"
WORKSPACE_VERIFY: Final = "verify"
WORKSPACE_RECONCILE: Final = "reconcile"

STATIC_JOB: Final = "static"
# Markdown-only merge check in .gitlab/ci/docs.yml, triggered by mr.validation.
DOCS_REQUIRED_JOB: Final = "docs.required"
TOOLBOX_BUILD_JOB: Final = "build.toolbox"
TOOLBOX_PRESENT_JOB: Final = "toolbox.present"
AGGREGATE_JOB: Final = "aggregate.required"
AGGREGATE_SMOKE: Final = "reports/smoke/result-required.json"
# Directory of the smoke record every required job writes.
SMOKE_EVIDENCE_DIRECTORY: Final = "reports/smoke"


def smoke_evidence_path(job: str) -> str:
    """Name the smoke record a job writes, for example build.toolbox.

    :param job: Native GitLab job name.
    :returns: ``reports/smoke/<job with dots replaced by dashes>.json``.
    """
    return SMOKE_EVIDENCE_DIRECTORY + "/" + job.replace(".", "-") + ".json"


REQUEST_JOB: Final = "cluster.request"
CLEANUP_ARM_JOB: Final = "cluster.cleanup.arm"
DHCP_ACCESS_JOB: Final = "dhcp.access"
NETWORK_PRESENT_JOB: Final = "network.present"
HARBOR_ACCESS_JOB: Final = "harbor.access"
PULL_SECRET_ACCESS_JOB: Final = "ocp.pull-secret"
# Job of scripts/ci/release_mirror.py that runs the scheduled push.
RELEASE_MIRROR_SCHEDULED_JOB: Final = "release.mirror.scheduled"
# Job of scripts/ci/release_mirror.py that runs the check in every create.
RELEASE_MIRROR_JOB: Final = "release.mirror"
RUNTIME_CI_JOB: Final = "runtime.ci.present"
ALL_SECRETS_JOB: Final = "all.secretes.present"
RUNTIME_JOBS: Final = (RUNTIME_CI_JOB, ALL_SECRETS_JOB)
SMOKE_INVENTORY: Final = "inventory/ci/smoke-tests.yaml"
ALLOCATION_JOB: Final = "vip.allocate"
ALLOCATION_RECEIPT: Final = "reports/ipam/allocation.json"
# Delete job in .gitlab/ci/lifecycle.yml; publishes cluster_dispatch.DELETION_RECEIPT.
DESTROY_JOB: Final = "cluster.destroy"
# Native job that runs openshift-install create cluster.
INSTALL_JOB: Final = "cluster.install"
REQUEST_ENV_KEYS: Final = (
    "K8S_DEPLOYER_SPEC_B64_FILE",
    "K8S_DEPLOYER_SPEC_SHA256",
    "K8S_DEPLOYER_SOURCE_SHA",
)
# ./k8s-deployer --apply sets this pipeline variable on the request it dispatches.
REQUEST_ORIGIN: Final = "K8S_DEPLOYER_REQUEST_ORIGIN"
ADMISSION_PARENT_PIPELINE_ID: Final = "K8S_DEPLOYER_ADMISSION_PARENT_PIPELINE_ID"
CLI_ORIGIN: Final = "cli"
# Pipeline-only qualification inputs, created and read back by the caller smoke.
LIFECYCLE_JOB: Final = "cluster.lifecycle"
LIFECYCLE_RESULT: Final = "reports/cluster-lifecycle/result.json"
# Native cluster.cleanup collection artifact, written by collect_supervisor.
CLEANUP_RESULT: Final = "reports/cluster-lifecycle/cleanup.json"
CALLER_LIFECYCLE_JOB: Final = "caller.lifecycle.smoke"
CALLER_SMOKE_SPEC: Final = "K8S_DEPLOYER_SMOKE_SPEC_B64_FILE"
CALLER_SMOKE_CREATE_PIPELINE: Final = "K8S_DEPLOYER_SMOKE_CREATE_PIPELINE_ID"
PIPELINE_SOURCE: Final = "CI_PIPELINE_SOURCE"
COMMIT_REF_PROTECTED: Final = "CI_COMMIT_REF_PROTECTED"
COMMIT_BRANCH: Final = "CI_COMMIT_BRANCH"
# GitLab passes the parent's CI_MERGE_REQUEST_* variables to its child pipelines.
MERGE_REQUEST_IID: Final = "CI_MERGE_REQUEST_IID"
MERGE_REQUEST_EVENT_TYPE: Final = "CI_MERGE_REQUEST_EVENT_TYPE"
MERGE_REQUEST_DIFF_BASE: Final = "CI_MERGE_REQUEST_DIFF_BASE_SHA"
DEFAULT_BRANCH: Final = "CI_DEFAULT_BRANCH"
COMMIT_SHA: Final = "CI_COMMIT_SHA"
JOB_NAME: Final = "CI_JOB_NAME"
PROJECT_ID: Final = "CI_PROJECT_ID"
API_URL: Final = "CI_API_V4_URL"
PIPELINE_ID: Final = "CI_PIPELINE_ID"
JOB_ID: Final = "CI_JOB_ID"
JOB_TIMEOUT: Final = "CI_JOB_TIMEOUT"
JOB_STARTED: Final = "CI_JOB_STARTED_AT"
# CI setting suffixes of the time a job keeps after its work; ci_key(project,
# suffix) gives the full name (scripts/lib/bash/core/constants.bash).
EVIDENCE_SCAN_TIMEOUT: Final = "EVIDENCE_SCAN_TIMEOUT_SECONDS"
JOB_FINISH_MARGIN: Final = "JOB_FINISH_MARGIN_SECONDS"


class Action(StrEnum):
    """Identify a requested cluster lifecycle operation."""

    CREATE = "create"
    DELETE = "delete"


class PipelineSource(StrEnum):
    """Name each GitLab CI_PIPELINE_SOURCE value used by scripts or .gitlab/ci rules.

    GitLab fixes these values. Tests pin each value and tie the deployment and
    operator rules in .gitlab/ci to the two source sets below.
    """

    # Pipelines API (POST /projects/:id/pipeline); the k8s-deployer CLI uses it.
    API = "api"
    # Run pipeline page in the GitLab UI.
    WEB = "web"
    # Trigger API with a pipeline trigger token (POST /projects/:id/trigger/pipeline).
    TRIGGER = "trigger"
    # Multi-project pipeline started by another project's pipeline or CI job token.
    PIPELINE = "pipeline"
    # Merge request pipeline.
    MERGE_REQUEST_EVENT = "merge_request_event"
    # Branch or tag push.
    PUSH = "push"
    # Pipeline schedule; the DNS project runs certificate renewal this way.
    SCHEDULE = "schedule"
    # Child pipeline of this project; the native DNS bridge runs this way.
    PARENT_PIPELINE = "parent_pipeline"


# rules:if expressions written into generated child configurations.
MERGE_REQUEST_RULE: Final = (
    f'${PIPELINE_SOURCE} == "{PipelineSource.MERGE_REQUEST_EVENT}"'
)
PARENT_PIPELINE_RULE: Final = (
    f'${PIPELINE_SOURCE} == "{PipelineSource.PARENT_PIPELINE}"'
)


# A caller spec from these sources is a deployment request: no code CI, no promotion.
DEPLOYMENT_PIPELINE_SOURCES: Final = (
    PipelineSource.API,
    PipelineSource.WEB,
    PipelineSource.TRIGGER,
    PipelineSource.PIPELINE,
)
# Operator jobs (IPAM jobs, workspace reconcile) run only from these sources.
OPERATOR_PIPELINE_SOURCES: Final = (PipelineSource.WEB, PipelineSource.API)
IPAM_ACTION: Final = "IPAM_ACTION"
# IPAM actions that claim and restore their own temporary smoke pair.
IPAM_SMOKE_ACTIONS: Final = ("smoke", "recover-smoke")
# Operator IPAM actions that keep code validation even with request variables.
IPAM_REQUIRED_VALIDATION_ACTIONS: Final = ("pool", *IPAM_SMOKE_ACTIONS)
IPAM_DEPLOYMENT_OPERATIONS: Final = ("allocate", "retire")
IPAM_MUTATION_OPERATIONS: Final = (
    *IPAM_REQUIRED_VALIDATION_ACTIONS,
    *IPAM_DEPLOYMENT_OPERATIONS,
)


def request_requested(environment: Mapping[str, str]) -> bool:
    """Select request validation when any transport binding is supplied.

    :param environment: Caller-owned CI environment mapping.
    :returns: Whether any request key exists, including an empty value.
    """
    return any(key in environment for key in REQUEST_ENV_KEYS)


def deployment_requested(environment: Mapping[str, str]) -> bool:
    """Select external deployment requests without operator-job prerequisites.

    IPAM mutations and workspace reconciliation keep code validation, including
    workspace.smoke, even when request variables are present.

    :param environment: Native GitLab source, request transport, IPAM and
        workspace actions.
    :returns: Whether this is a deployment request, even if its transport is invalid.
    """
    source = environment.get(PIPELINE_SOURCE)
    ipam_action = environment.get(IPAM_ACTION, "")
    workspace_action = environment.get(WORKSPACE_ACTION, WORKSPACE_VERIFY)
    return (
        (
            source in DEPLOYMENT_PIPELINE_SOURCES
            or source == PipelineSource.PARENT_PIPELINE
            and bool(environment.get(ADMISSION_PARENT_PIPELINE_ID))
        )
        and request_requested(environment)
        and ipam_action not in IPAM_REQUIRED_VALIDATION_ACTIONS
        and workspace_action != WORKSPACE_RECONCILE
    )


def caller_qualification_requested(environment: Mapping[str, str]) -> bool:
    """Identify explicit protected caller qualification without a deployment action."""
    return (
        environment.get(PIPELINE_SOURCE) in (PipelineSource.API, PipelineSource.WEB)
        and environment.get(COMMIT_REF_PROTECTED) == "true"
        and not environment.get("CLUSTER_ACTION")
        and not environment.get("K8S_DEPLOYER_SOURCE_SHA")
        and not environment.get(CALLER_SMOKE_CREATE_PIPELINE)
        and bool(environment.get(CALLER_SMOKE_SPEC))
    )


def promoted_toolbox_requested(environment: Mapping[str, str]) -> bool:
    """Reuse the promoted toolbox for deployment or explicit caller qualification."""
    return deployment_requested(environment) or caller_qualification_requested(
        environment
    )


def runtime_requested(environment: Mapping[str, str]) -> bool:
    """Select own-credential proofs only where protected inputs are available.

    :param environment: Native source, protection and existing action controls.
    :returns: Protected create/delete request or API/web inventory diagnostic.
    """
    return environment.get(COMMIT_REF_PROTECTED) == "true" and (
        (
            request_requested(environment)
            and environment.get("CLUSTER_ACTION") in ("create", "delete")
        )
        or (
            environment.get(IPAM_ACTION) == "inventory"
            and environment.get(PIPELINE_SOURCE) in OPERATOR_PIPELINE_SOURCES
        )
    )


TARGET_GATE_IDS: Final = (
    "target.kubeconfig.available",
    "authenticated",
    "correct.cluster.identity",
    "api.ready",
    "ocp.ready",
    "nodes.ready",
    "ocp.nutanix.match",
)
ACCESS_FILE_GATE_IDS: Final = (
    "cluster.priv_key.in_state",
    "cluster.pub_key.in_state",
    "cluster.kubeconfig.in_state",
)
CALLER_ACCESS_GATE_IDS: Final = (
    "caller.credentials.saved",
    "caller.kubeconfig.usable",
    "caller.ssh.nodes",
)
SSH_KEY_OPERATIONS: Final = "sshKeyOperations"
INSTALLER_GATE_IDS: Final = (
    "installer.started",
    "installer.logs.collected",
    "prism.install.observed",
)
