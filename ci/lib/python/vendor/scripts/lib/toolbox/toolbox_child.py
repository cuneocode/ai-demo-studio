"""Compile the existing GitLab toolbox writer or a read-only reuse check."""

from collections.abc import Mapping
from pathlib import Path
from typing import Final

from scripts.lib.dns.dns_pipeline import NON_RETRIED_JOBS_QUERY, PipelineStatus
from scripts.lib.gitlab_api import GITLAB_READ_ATTEMPTS, GitLabProjectApi
from scripts.lib.project_config import (
    IMMUTABLE_IMAGE,
    TOOLBOX_REPOSITORY,
    ci_key,
    required_env,
)
from scripts.lib.smoke.smoke_contract import (
    PARENT_PIPELINE_RULE,
    PIPELINE_SOURCE,
    TOOLBOX_BUILD_JOB,
    PipelineSource,
)

from .toolbox_openshift import toolbox_fingerprint
from .toolbox_promotion import FINGERPRINT

TOOLBOX_REUSE_JOB: Final = "toolbox.reuse"
TOOLBOX_SOURCE_COMMIT: Final = "TOOLBOX_SOURCE_COMMIT"
TOOLBOX_RECIPE_FINGERPRINT: Final = "TOOLBOX_RECIPE_FINGERPRINT"
TOOLBOX_REUSE_IMAGE: Final = "TOOLBOX_REUSE_IMAGE"
TOOLBOX_BOOTSTRAP: Final = ".toolbox-bootstrap"
TOOLBOX_PLAN_JOB: Final = "toolbox.plan"
TOOLBOX_BRIDGE_JOB: Final = "toolbox.route"
# toolbox.plan in .gitlab/ci/toolbox.yml passes this directory as --plan;
# toolbox_route.write_plan writes both files there and toolbox.route triggers
# the child file.
TOOLBOX_ROUTE_DIRECTORY: Final = "reports/toolbox-route"
TOOLBOX_PLAN_FILE: Final = "plan.json"
TOOLBOX_CHILD_FILE: Final = "child.yml"
TOOLBOX_PLAN_ARTIFACT: Final = TOOLBOX_ROUTE_DIRECTORY + "/" + TOOLBOX_PLAN_FILE
TOOLBOX_PROOF_SECONDS: Final = 30
# Stage and writer resource group of build.toolbox in .gitlab/ci/toolbox.yml.
TOOLBOX_STAGE: Final = "toolbox"
TOOLBOX_WRITER_LOCK: Final = "toolbox"


def child_configuration(
    definitions: Mapping[str, object],
    *,
    commit: str,
    fingerprint: str,
    image: str | None,
) -> dict[str, object]:
    """Select exactly one native child job without copying the writer command.

    :param definitions: The tracked GitLab toolbox job definitions.
    :param commit: Exact source checkout inherited by the child.
    :param fingerprint: Current checkout's recipe fingerprint.
    :param image: Verified prior image, or None to select the actual builder.
    :returns: A GitLab child configuration with one toolbox job.
    :raises TypeError: A required tracked CI definition is absent or invalid.
    :raises ValueError: The writer or selected immutable candidate is invalid.
    """
    stage = TOOLBOX_STAGE
    config: dict[str, object] = {"stages": [stage]}
    for key in ("default", "variables", TOOLBOX_BOOTSTRAP):
        definition = definitions.get(key)
        if not isinstance(definition, Mapping):
            raise TypeError(f"tracked toolbox configuration is missing {key}")
        config[key] = dict(definition)
    if image is None:
        writer = definitions.get(TOOLBOX_BUILD_JOB)
        if (
            not isinstance(writer, Mapping)
            or writer.get("resource_group") != TOOLBOX_WRITER_LOCK
            or writer.get("stage") != stage
        ):
            raise ValueError("tracked toolbox writer is missing its resource group")
        job_name = TOOLBOX_BUILD_JOB
        job = {**writer, "extends": TOOLBOX_BOOTSTRAP}
    else:
        if (
            IMMUTABLE_IMAGE.fullmatch(image) is None
            or FINGERPRINT.fullmatch(fingerprint) is None
        ):
            raise ValueError("toolbox reuse plan is invalid")
        job_name = TOOLBOX_REUSE_JOB
        job = {
            "extends": TOOLBOX_BOOTSTRAP,
            "stage": stage,
            "script": ["python3 scripts/ci/toolbox_route.py --verify-reuse"],
            "variables": {
                TOOLBOX_SOURCE_COMMIT: commit,
                TOOLBOX_RECIPE_FINGERPRINT: fingerprint,
                TOOLBOX_REUSE_IMAGE: image,
            },
        }
    # A child of an MR pipeline uses a detached ref. Admit the job explicitly
    # because GitLab's default branch/tag selection would omit it.
    job["rules"] = [{"if": PARENT_PIPELINE_RULE}]
    config[job_name] = job
    return config


def verify_reuse(root: Path, project: str, environment: Mapping[str, str]) -> str:
    """Check a child reuse plan against its actual checkout and repository.

    :param root: The exact child checkout.
    :param project: Configured image repository authority.
    :param environment: Native job identity and immutable plan variables.
    :returns: The verified digest-pinned image.
    :raises ValueError: The native source, recipe or repository differs.
    """
    image = required_env(environment, TOOLBOX_REUSE_IMAGE)
    repository = required_env(environment, ci_key(project, TOOLBOX_REPOSITORY))
    if (
        environment.get("CI_JOB_NAME") != TOOLBOX_REUSE_JOB
        or environment.get(PIPELINE_SOURCE) != PipelineSource.PARENT_PIPELINE
        or required_env(environment, TOOLBOX_SOURCE_COMMIT)
        != required_env(environment, "CI_COMMIT_SHA")
        or required_env(environment, TOOLBOX_RECIPE_FINGERPRINT)
        != toolbox_fingerprint(root)
        or IMMUTABLE_IMAGE.fullmatch(image) is None
        or not image.startswith(repository + "@")
    ):
        raise ValueError("toolbox reuse differs from its native child source")
    return image


def verified_child_job(
    api: GitLabProjectApi,
    parent_id: int,
    commit: str,
    deadline: float,
) -> tuple[int, str, int]:
    """Bind one successful writer or reuse job to this project's toolbox bridge.

    :param api: Authenticated GitLab client for the current project.
    :param parent_id: Native merge request pipeline running the toolbox bridge.
    :param commit: Exact source commit shared by the parent and child.
    :param deadline: One monotonic deadline for all native reads.
    :returns: The child pipeline ID, selected job name and selected job ID.
    :raises ValueError: Native identity, job count or successful status differs.
    """
    bridges = api.collection(
        f"/pipelines/{parent_id}/bridges",
        deadline=deadline,
        max_attempts=GITLAB_READ_ATTEMPTS,
    )
    matches = [
        job
        for job in bridges
        if job.get("name") == TOOLBOX_BRIDGE_JOB and job.get("retried") is not True
    ]
    if len(matches) != 1:
        raise ValueError("native toolbox bridge is missing or ambiguous")
    bridge = matches[0]
    downstream = bridge.get("downstream_pipeline")
    if (
        bridge.get("status") != PipelineStatus.SUCCESS
        or bridge.get("allow_failure") is not False
        or not isinstance(downstream, Mapping)
        or downstream.get("sha") != commit
        or type(downstream.get("id")) is not int
        or downstream["id"] <= 0
    ):
        raise ValueError("native toolbox bridge differs from current source")
    child_id = downstream["id"]
    child = api.request(
        "GET",
        f"/pipelines/{child_id}",
        deadline=deadline,
        max_attempts=GITLAB_READ_ATTEMPTS,
    ).data
    if not isinstance(child, Mapping) or any(
        child.get(key) != value
        for key, value in {
            "id": child_id,
            "project_id": api.project_id,
            "source": PipelineSource.PARENT_PIPELINE,
            "sha": commit,
            "status": PipelineStatus.SUCCESS,
        }.items()
    ):
        raise ValueError("native toolbox child differs from current source")
    jobs = api.collection(
        f"/pipelines/{child_id}{NON_RETRIED_JOBS_QUERY}",
        deadline=deadline,
        max_attempts=GITLAB_READ_ATTEMPTS,
    )
    if len(jobs) != 1:
        raise ValueError("native toolbox child requires exactly one job")
    job = jobs[0]
    name, job_id = job.get("name"), job.get("id")
    pipeline, source = job.get("pipeline"), job.get("commit")
    if (
        name not in (TOOLBOX_BUILD_JOB, TOOLBOX_REUSE_JOB)
        or type(job_id) is not int
        or job_id <= 0
        or job.get("status") != PipelineStatus.SUCCESS
        or job.get("allow_failure") is not False
        or not isinstance(pipeline, Mapping)
        or pipeline.get("id") != child_id
        or not isinstance(source, Mapping)
        or source.get("id") != commit
    ):
        raise ValueError("native toolbox child job differs from current source")
    return child_id, name, job_id
