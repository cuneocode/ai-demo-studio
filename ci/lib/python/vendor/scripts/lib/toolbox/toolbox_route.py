"""Resolve a native GitLab toolbox route before entering the shared build lock."""

import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from scripts.lib.image_mirror import registry_authentication, resolve_image_tag
from scripts.lib.k8s.cluster_journey import native_job, read_artifact
from scripts.lib.project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    IMMUTABLE_IMAGE,
    REGISTRY_SECRET,
    TOOLBOX_IMAGE,
    TOOLBOX_REPOSITORY,
    ci_key,
    project_name,
    read_yaml,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.smoke_contract import TOOLBOX_BUILD_JOB

from .toolbox_child import (
    TOOLBOX_CHILD_FILE,
    TOOLBOX_PLAN_ARTIFACT,
    TOOLBOX_PLAN_FILE,
    TOOLBOX_PLAN_JOB,
    TOOLBOX_PROOF_SECONDS,
    TOOLBOX_REUSE_JOB,
    child_configuration,
    verified_child_job,
)
from .toolbox_mr_cache import native_toolbox_evidence
from .toolbox_openshift import (
    comparable_toolbox_recipe,
    toolbox_fingerprint,
)
from .toolbox_promotion import (
    TOOLBOX_SPEC_SHA256,
    project_api,
)

TOOLBOX_CI: Final = ".gitlab/ci/toolbox.yml"


def write_plan(
    root: Path,
    project: str,
    environment: Mapping[str, str],
    output: Path,
) -> None:
    """Bind the chosen image and child configuration to this native checkout.

    :param root: Exact code-validation checkout.
    :param project: Checkout's configured project identity.
    :param environment: Native planner identity and provider access.
    :param output: Directory for the bridge configuration and bound plan.
    :raises TypeError: The tracked GitLab toolbox configuration is invalid.
    :raises ValueError: Native planner identity or configuration differs.
    """
    if environment.get(
        "CI_JOB_NAME"
    ) != TOOLBOX_PLAN_JOB or not comparable_toolbox_recipe(environment):
        raise ValueError("toolbox routing requires its native code-validation job")
    commit = required_env(environment, "CI_COMMIT_SHA")
    fingerprint = toolbox_fingerprint(root)
    repository = required_env(environment, ci_key(project, TOOLBOX_REPOSITORY))
    image = environment.get(TOOLBOX_IMAGE, "")
    if not (
        environment.get(ci_key(project, TOOLBOX_SPEC_SHA256)) == fingerprint
        and IMMUTABLE_IMAGE.fullmatch(image)
        and image.startswith(repository + "@")
    ):
        kubeconfig = Path(
            required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG))
        )
        namespace = required_env(environment, ci_key(project, CI_NAMESPACE))
        secret = required_env(environment, ci_key(project, REGISTRY_SECRET))
        with registry_authentication(kubeconfig, namespace, secret) as authentication:
            image = resolve_image_tag(
                repository + ":" + fingerprint,
                authentication,
                timeout=TOOLBOX_PROOF_SECONDS,
            )
    definitions = read_yaml(root / TOOLBOX_CI)
    if not isinstance(definitions, dict):
        raise TypeError("tracked toolbox CI definitions are invalid")
    child = child_configuration(
        definitions, commit=commit, fingerprint=fingerprint, image=image
    )
    output.mkdir(parents=True, exist_ok=True)
    plan = {
        "commit": commit,
        "pipeline_id": required_positive_integer(environment, "CI_PIPELINE_ID"),
        "job_id": required_positive_integer(environment, "CI_JOB_ID"),
        "fingerprint": fingerprint,
        "image": image,
    }
    (output / TOOLBOX_PLAN_FILE).write_text(json.dumps(plan) + "\n", encoding="utf-8")
    (output / TOOLBOX_CHILD_FILE).write_text(json.dumps(child) + "\n", encoding="utf-8")


def routed_image(
    root: Path,
    environment: Mapping[str, str],
) -> tuple[str, tuple[int, int] | None]:
    """Resolve the exact current native plan and its completed toolbox child.

    :param root: Checkout whose recipe and repository are verified.
    :param environment: Native parent pipeline identity and GitLab access.
    :returns: Immutable image and optional child pipeline and writer job IDs.
    :raises ValueError: Plan, child identity or image provenance differs.
    """
    if not comparable_toolbox_recipe(environment):
        raise ValueError("toolbox routing requires code validation")
    commit = required_env(environment, "CI_COMMIT_SHA")
    pipeline_id = required_positive_integer(environment, "CI_PIPELINE_ID")
    fingerprint = toolbox_fingerprint(root)
    repository = required_env(
        environment, ci_key(project_name(root), TOOLBOX_REPOSITORY)
    )
    deadline = time.monotonic() + TOOLBOX_PROOF_SECONDS
    api = project_api(environment)
    planner = native_job(api, pipeline_id, TOOLBOX_PLAN_JOB, commit, deadline)
    plan = read_artifact(api, planner["id"], TOOLBOX_PLAN_ARTIFACT, deadline)
    expected = {
        "commit": commit,
        "pipeline_id": pipeline_id,
        "job_id": planner["id"],
        "fingerprint": fingerprint,
    }
    if set(plan) != {*expected, "image"} or any(
        plan[key] != value for key, value in expected.items()
    ):
        raise ValueError("toolbox plan differs from the current pipeline")
    child_id, name, builder_id = verified_child_job(api, pipeline_id, commit, deadline)
    image = plan["image"]
    if image is None:
        if name != TOOLBOX_BUILD_JOB:
            raise ValueError("toolbox build child has unexpected jobs")
        evidence = native_toolbox_evidence(
            api, child_id, commit, repository, fingerprint, TOOLBOX_BUILD_JOB, deadline
        )
        if evidence is None or evidence[0] != builder_id:
            raise ValueError("toolbox build child failed verification")
        job_id, digest = evidence
        return f"{repository}@{digest}", (child_id, job_id)
    if (
        not isinstance(image, str)
        or IMMUTABLE_IMAGE.fullmatch(image) is None
        or not image.startswith(repository + "@")
        or name != TOOLBOX_REUSE_JOB
    ):
        raise ValueError("toolbox reuse child does not match the planned image")
    return image, None
