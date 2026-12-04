"""Reconcile and verify the project toolbox with native OpenShift builds."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import socket
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Final

from scripts.lib.container_recipe import copy_sources
from scripts.lib.diagnostics import warning_count
from scripts.lib.image_mirror import (
    prepare_build_base,
    publish_image_tag,
    registry_authentication,
    resolve_image_tag,
    write_report,
)
from scripts.lib.project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    REGISTRY_SECRET,
    TOOLBOX_BASE_IMAGE,
    TOOLBOX_BOOTSTRAP_IMAGE,
    TOOLBOX_IMAGE,
    TOOLBOX_REPOSITORY,
    ci_key,
    find_spec,
    project_name,
    read_yaml,
    required_env,
    required_positive_integer,
)
from scripts.lib.smoke.smoke_contract import (
    COMMIT_BRANCH,
    EVIDENCE_SCAN_TIMEOUT,
    PIPELINE_SOURCE,
    TOOLBOX_BUILD_JOB,
    TOOLBOX_PRESENT_JOB,
    PipelineSource,
    promoted_toolbox_requested,
)
from scripts.lib.smoke.toolbox_smoke import (
    make_smoke_record,
    read_environment_evidence,
    write_smoke,
)

from .toolbox_gates import RunIdentity
from .toolbox_inventory import compare_tool_sets
from .toolbox_manifest import (
    PRISM_DISTRIBUTION,
    WHEEL_DIRECTORY,
    WHEEL_FILE_MODE,
    WHEEL_VOLUME_NAME,
    DistributionPin,
    load_toolbox_spec,
    render_manifest,
    required_commands,
    toolbox_base_image,
    toolbox_build_arguments,
)
from .toolbox_openshift_provider import (
    SOURCE_JOB_TOKEN,
    ProviderError,
    _remaining_timeout,
    create_source_secret,
    delete_build_and_prove_absent,
    delete_source_secret,
    immutable_reference,
    oc,
    prepare_wheel_configmap,
    probe_image,
    result_json,
    retain_build_logs,
    run,
    wait_for_build,
)
from .toolbox_promotion import toolbox_build_config_name, verified_recipe_matches

LOGGER: Final = logging.getLogger(__name__)
IDENTITY_TIMEOUT_SECONDS: Final = 30
IMMUTABLE: Final = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")
FINGERPRINT_ANNOTATION: Final = "toolbox.spyroot.dev/recipe-fingerprint"
COMMIT_ANNOTATION: Final = "toolbox.spyroot.dev/source-commit"
CLEANUP_PASSED: Final = {
    "container_absent": True,
    "auth_directory_absent": True,
    "errors": [],
}
RECIPE_CONTAINERFILE: Final = "platforms/component/toolbox/Containerfile"
RECIPE_BUILD_CONFIG: Final = "ci/openshift/dcloud-toolbox-build.yaml"
RECIPE_SPEC: Final = "platforms/component/toolbox/toolbox.yaml"
RECIPE_INPUTS: Final = (RECIPE_SPEC,)
# The Containerfile COPY list is the only owner of which library files are in
# the image: the import closure of every module the image runs (the
# toolbox_install entrypoint and the workspace probe worker).
# tests/unit/test_toolbox_recipe.py keeps that list equal to the closure.
RECIPE_LIBRARY_PREFIX: Final = "scripts/"
VERIFIED_ENV_KEY: Final = "TOOLBOX_VERIFIED"
CANDIDATE_IMAGE_ENV_KEY: Final = "TOOLBOX_CANDIDATE_IMAGE"
VERIFIED_PROMOTED_RECIPE: Final = "verified_promoted_recipe"
VERIFIED_ROUTED_RECIPE: Final = "verified_routed_recipe"
ROUTED_BUILDER: Final = "routed_builder"
PLAN_FINGERPRINT: Final = "plan_fingerprint"
# Image tag toolbox.present records in lifecycle.json "image"; build.toolbox
# records the source commit instead.
PRESENCE_IMAGE_TAG: Final = "present"


def comparable_toolbox_recipe(environment: Mapping[str, str]) -> bool:
    """Match GitLab sources routed by their current recipe fingerprint."""
    source = environment.get(PIPELINE_SOURCE)
    return source == PipelineSource.MERGE_REQUEST_EVENT or (
        source == PipelineSource.PUSH and bool(environment.get(COMMIT_BRANCH))
    )


def uses_promoted_recipe(
    build_result: Path | None, environment: Mapping[str, str]
) -> bool:
    """Select a comparable pipeline's promoted route only when evidence is absent."""
    return (
        comparable_toolbox_recipe(environment)
        and not promoted_toolbox_requested(environment)
        and (
            build_result is None
            or (not build_result.exists() and not build_result.is_symlink())
        )
    )


def presence_image(
    image: str, build_result: Path | None, environment: Mapping[str, str]
) -> str:
    """Select the existing promoted image or this validation run's build result.

    :param image: Explicit immutable image, including the injected project value.
    :param build_result: Optional verified build dotenv produced by execute().
    :param environment: Native source and existing request transport bindings.
    :returns: Immutable presence candidate without evaluating dotenv as shell code.
    :raises ValueError: Build verification or immutable image identity differs.
    """
    selected = image
    if (
        build_result is not None
        and not promoted_toolbox_requested(environment)
        and not uses_promoted_recipe(build_result, environment)
    ):
        expected = frozenset((VERIFIED_ENV_KEY, TOOLBOX_IMAGE, CANDIDATE_IMAGE_ENV_KEY))
        values = read_environment_evidence(build_result, expected)
        if (
            values.keys() != expected
            or values[VERIFIED_ENV_KEY] != "true"
            or values[TOOLBOX_IMAGE] != values[CANDIDATE_IMAGE_ENV_KEY]
        ):
            raise ValueError("Toolbox build result is not verified")
        selected = values[TOOLBOX_IMAGE]
    if IMMUTABLE.fullmatch(selected) is None:
        raise ValueError("presence verification requires an immutable image")
    return selected


@dataclass(frozen=True, slots=True)
class Result:
    """Retain the final immutable identity and cleanup result."""

    status: str
    digest: str | None
    cleanup_status: str
    reused: bool


def recipe_library_files(root: Path) -> tuple[str, ...]:
    """Return the library files the toolbox Containerfile copies into the image.

    :param root: Checkout that contains RECIPE_CONTAINERFILE.
    :returns: COPY sources under RECIPE_LIBRARY_PREFIX, in Containerfile order.
    :raises ValueError: The Containerfile uses a form copy_sources rejects, or
        copies a source that is neither a recipe input nor a library file.
    """
    sources = copy_sources((root / RECIPE_CONTAINERFILE).read_text(encoding="utf-8"))
    library = tuple(
        source
        for source in sources
        if source.startswith(RECIPE_LIBRARY_PREFIX)
        and (root / source).is_file()
        and not (root / source).is_symlink()
    )
    if set(sources) - set(library) - set(RECIPE_INPUTS):
        raise ValueError("toolbox Containerfile copies an unregistered input")
    return library


def toolbox_fingerprint(root: Path) -> str:
    """Hash the bytes of the single canonical toolbox declaration."""
    path = find_spec(root, "toolbox.yaml")
    if path.is_symlink() or not path.is_file():
        raise ValueError("toolbox specification must be an ordinary file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def resolve_run_identity(
    root: Path,
    environment: Mapping[str, str],
    project: str,
    kubeconfig: Path,
    namespace: str,
    expected_image: str,
    *,
    deadline: float | None = None,
) -> tuple[RunIdentity, str]:
    """Bind current native identity, optionally within an existing deadline."""

    def native_timeout() -> float:
        """Clamp both native identity reads to the caller's unchanged deadline."""
        if deadline is None:
            return IDENTITY_TIMEOUT_SECONDS
        return _remaining_timeout(
            deadline, time.monotonic, maximum=IDENTITY_TIMEOUT_SECONDS
        )

    commit = required_env(environment, "CI_COMMIT_SHA")
    pipeline = required_env(environment, "CI_PIPELINE_ID")
    runner = required_env(environment, "CI_RUNNER_ID")
    binding = read_yaml(root / "standards-binding.yaml")
    if not isinstance(binding, dict):
        raise TypeError("Standards binding is invalid")
    spec = binding.get("spec", {})
    source = spec.get("source", {}) if isinstance(spec, dict) else {}
    revision = source.get("revision", "") if isinstance(source, dict) else ""
    head = run(("git", "-C", str(root), "rev-parse", "HEAD"), timeout=native_timeout())
    if (
        head.returncode
        or head.stdout.strip() != commit
        or not re.fullmatch(r"[0-9a-f]{40}", commit)
        or not isinstance(revision, str)
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
    ):
        raise ValueError("exact source and Standards revisions are required")
    if not runner.isdigit() or not pipeline.isdigit():
        raise ValueError("exact runner and pipeline identity are required")
    hostname = socket.gethostname()
    pod_name = environment.get("POD_NAME") or environment.get("HOSTNAME") or hostname
    if pod_name != hostname:
        raise ValueError("current runner Pod name does not match its hostname")
    pod = result_json(
        run(
            oc(
                kubeconfig,
                "-n",
                namespace,
                "get",
                "pod",
                pod_name,
                "-o",
                "json",
            ),
            timeout=native_timeout(),
        ),
        "runner Pod read-back",
    )
    metadata = pod.get("metadata", {})
    status = pod.get("status", {})
    statuses = status.get("containerStatuses", []) if isinstance(status, dict) else []
    build_statuses = [
        item
        for item in statuses
        if isinstance(item, dict) and item.get("name") == "build"
    ]
    pod_uid = str(metadata.get("uid", "")) if isinstance(metadata, dict) else ""
    if (
        not isinstance(metadata, dict)
        or metadata.get("name") != pod_name
        or metadata.get("namespace") != namespace
        or not pod_uid
        or len(build_statuses) != 1
    ):
        raise ValueError("current runner Pod identity is invalid")
    image_id = str(build_statuses[0].get("imageID", ""))
    digest = image_id.rsplit("@", 1)[-1]
    if (
        DIGEST.fullmatch(digest) is None
        or IMMUTABLE.fullmatch(expected_image) is None
        or expected_image.rsplit("@", 1)[-1] != digest
    ):
        raise ValueError("current CI build-container digest is invalid")
    return RunIdentity(commit, revision, pipeline, runner, digest), pod_uid


def _render_build_config(
    path: Path,
    kubeconfig: Path,
    environment: Mapping[str, str],
    project: str,
    image: str,
    fingerprint: str,
    source_secret: str,
    *,
    base_image: str | None = None,
    wheel_configmap: str | None = None,
    build_arguments: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Render the tracked BuildConfig with current project and CI values."""
    rendered = result_json(
        run(
            oc(
                kubeconfig,
                "create",
                "--dry-run=client",
                "--validate=false",
                "-f",
                str(path),
                "-o",
                "json",
            ),
            timeout=30,
        ),
        "BuildConfig rendering",
    )
    metadata = rendered.setdefault("metadata", {})
    spec = rendered.setdefault("spec", {})
    if not isinstance(metadata, dict) or not isinstance(spec, dict):
        raise TypeError("BuildConfig structure is invalid")
    namespace = required_env(environment, ci_key(project, CI_NAMESPACE))
    repository = required_env(environment, ci_key(project, TOOLBOX_REPOSITORY))
    if not image.startswith(repository + ":") or "@" in image:
        raise ValueError("build image must be a supplied repository tag")
    branch = environment.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME") or required_env(
        environment, "CI_COMMIT_REF_NAME"
    )
    source = spec.get("source")
    output = spec.setdefault("output", {})
    annotations = metadata.setdefault("annotations", {})
    if (
        not isinstance(source, dict)
        or not isinstance(output, dict)
        or not isinstance(annotations, dict)
        or not branch
        or any(character.isspace() for character in branch)
    ):
        raise ValueError("BuildConfig source or output is invalid")
    metadata["namespace"] = namespace
    annotations[FINGERPRINT_ANNOTATION] = fingerprint
    annotations[COMMIT_ANNOTATION] = required_env(environment, "CI_COMMIT_SHA")
    source["git"] = {
        "uri": required_env(environment, "CI_PROJECT_URL").rstrip("/") + ".git",
        "ref": "refs/heads/" + branch,
    }
    source["sourceSecret"] = {"name": source_secret}
    output["to"] = {"kind": "DockerImage", "name": image}
    output["pushSecret"] = {
        "name": required_env(environment, ci_key(project, REGISTRY_SECRET))
    }
    if base_image is not None or wheel_configmap is not None:
        strategy = spec.setdefault("strategy", {})
        if not isinstance(strategy, dict):
            raise ValueError("BuildConfig strategy is invalid")
        docker = strategy.setdefault("dockerStrategy", {})
        if not isinstance(docker, dict):
            raise ValueError("BuildConfig Docker strategy is invalid")
        if base_image is not None:
            docker["from"] = {"kind": "DockerImage", "name": base_image}
            docker["buildArgs"] = [
                {"name": name, "value": value}
                for name, value in {
                    TOOLBOX_BASE_IMAGE: base_image,
                    **(build_arguments or {}),
                }.items()
            ]
            docker["pullSecret"] = {
                "name": required_env(environment, ci_key(project, REGISTRY_SECRET))
            }
        if wheel_configmap is not None:
            volumes = docker.setdefault("volumes", [])
            if not isinstance(volumes, list):
                raise ValueError("BuildConfig Docker volumes must be a list")
            volumes.append(
                {
                    "name": WHEEL_VOLUME_NAME,
                    "mounts": [{"destinationPath": WHEEL_DIRECTORY}],
                    "source": {
                        "type": "ConfigMap",
                        "configMap": {
                            "name": wheel_configmap,
                            "defaultMode": WHEEL_FILE_MODE,
                        },
                    },
                }
            )
    return rendered


def _contains(observed: object, desired: object) -> bool:
    """Return whether observed provider state retains every desired field."""
    if isinstance(desired, dict):
        return isinstance(observed, dict) and all(
            key in observed and _contains(observed[key], value)
            for key, value in desired.items()
        )
    return observed == desired


EVIDENCE_SCANNER: Final = "gitleaks"
EVIDENCE_FINDINGS_FILENAME: Final = "toolbox-evidence-findings.json"


def _scan(output: Path, *, timeout: float) -> tuple[bool, int]:
    """Scan produced evidence with the bootstrap image's installed gitleaks."""
    findings = output / EVIDENCE_FINDINGS_FILENAME
    findings.unlink(missing_ok=True)
    try:
        result = run(
            (
                EVIDENCE_SCANNER,
                "dir",
                str(output),
                "--redact=100",
                "--no-banner",
                "--log-level=warn",
                "--report-format=json",
                "--report-path",
                str(findings),
            ),
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False, 0
    try:
        clean = (
            result.returncode == 0
            and json.loads(findings.read_text(encoding="utf-8")) == []
        )
    except (OSError, ValueError):
        clean = False
    return clean, warning_count(result.stdout + result.stderr)


def _tools_match(
    required: tuple[str, ...],
    pins: Mapping[str, DistributionPin],
    readback: Mapping[str, object],
) -> bool:
    """Check the image's commands and distribution versions against the checkout."""
    try:
        observed = readback.get("observed", [])
        if not isinstance(observed, list) or not compare_tool_sets(required, observed):
            return False
    except (TypeError, ValueError):
        return False
    versions = readback.get("versions")
    return not pins or (
        isinstance(versions, Mapping)
        and all(versions.get(name) == pin.version for name, pin in pins.items())
    )


def _cleanup_passed(cleanup: Mapping[str, object]) -> bool:
    """Use the canonical toolbox cleanup evidence definition."""
    return cleanup == CLEANUP_PASSED


def _build_log_secrets(environment: Mapping[str, str]) -> tuple[str, ...]:
    """Read only configured source credentials for Build-log sanitization."""
    values: list[str] = []
    job_token = environment.get(SOURCE_JOB_TOKEN, "")
    if job_token:
        values.append(job_token)
    auth_file = environment.get("STATE_WRITE_AUTH_FILE", "")
    if auth_file:
        token = Path(auth_file).read_text(encoding="utf-8").strip()
        if token:
            values.append(token)
    return tuple(dict.fromkeys(values))


def execute(
    root: Path,
    operation: str,
    image: str,
    build_config: Path,
    output: Path,
    environment: Mapping[str, str],
    *,
    timeout: int,
    run_id: str,
    build_result: Path | None = None,
    account: str | None = None,
    routed: tuple[str, tuple[int, int] | None] | None = None,
) -> Result:
    """Run build-or-reuse or presence verification and persist current evidence."""
    operation_started = time.monotonic()
    project = project_name(root)
    scan_timeout = required_positive_integer(
        environment, ci_key(project, EVIDENCE_SCAN_TIMEOUT)
    )
    expected_job = TOOLBOX_BUILD_JOB if operation == "build" else TOOLBOX_PRESENT_JOB
    if (
        operation not in ("build", "present")
        or environment.get("CI_JOB_NAME") != expected_job
    ):
        raise ValueError("toolbox operation requires its canonical CI job")
    verify_promoted_recipe = (
        operation == "present"
        and routed is None
        and uses_promoted_recipe(build_result, environment)
    )
    if routed is not None:
        if operation != "present" or not comparable_toolbox_recipe(environment):
            raise ValueError("toolbox route requires ordinary code validation")
        image = presence_image(routed[0], None, environment)
    elif operation == "present":
        image = presence_image(image, build_result, environment)
    elif build_result is not None:
        raise ValueError("build results apply only to presence verification")
    namespace = required_env(environment, ci_key(project, CI_NAMESPACE))
    pull_secret = required_env(environment, ci_key(project, REGISTRY_SECRET))
    kubeconfig = Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG)))
    if not kubeconfig.is_file() or timeout < 1:
        raise ValueError(
            "readable project kubeconfig and positive timeout are required"
        )
    identity, runner_pod_uid = resolve_run_identity(
        root,
        environment,
        project,
        kubeconfig,
        namespace,
        required_env(environment, ci_key(project, TOOLBOX_BOOTSTRAP_IMAGE)),
    )
    if operation == "present":
        timeout -= int(time.monotonic() - operation_started)
        if timeout < 1:
            raise ProviderError(
                "toolbox presence deadline expired during identity read-back"
            )
    probe = partial(
        probe_image,
        kubeconfig,
        namespace,
        pull_secret,
        runner_pod_name=socket.gethostname(),
        runner_pod_uid=runner_pod_uid,
    )
    spec = load_toolbox_spec(root)
    manifest = render_manifest(spec)
    required = required_commands(manifest)
    fingerprint = toolbox_fingerprint(root)
    output.mkdir(parents=True, exist_ok=True)
    output.joinpath("toolbox.env").write_text(
        f"{VERIFIED_ENV_KEY}=false\n", encoding="utf-8"
    )
    source_secret = ""
    cleanup = {"container_absent": True, "auth_directory_absent": True, "errors": []}
    readback: dict[str, object] = {}
    reused = operation == "present"
    selected = image
    operation_warnings = 0
    operation_failed = False
    build_config_name = ""
    build_ref = ""
    build_attempted = False
    verified_promoted_recipe = False
    selected_base = None
    base_started = time.monotonic()
    remaining_resources: list[str] = []
    try:
        if operation == "build":
            template = result_json(
                run(
                    oc(
                        kubeconfig,
                        "create",
                        "--dry-run=client",
                        "--validate=false",
                        "-f",
                        str(build_config),
                        "-o",
                        "json",
                    ),
                    timeout=30,
                ),
                "BuildConfig rendering",
            )
            template_metadata = template.get("metadata", {})
            name = (
                str(template_metadata.get("name", ""))
                if isinstance(template_metadata, dict)
                else ""
            )
            if not name:
                raise ValueError("BuildConfig name is required")
            build_config_name = name
            base_source = toolbox_base_image(spec, environment)
            template_strategy = (
                template.get("spec", {}).get("strategy", {}).get("dockerStrategy", {})
            )
            if template_strategy.get("dockerfilePath") != RECIPE_CONTAINERFILE:
                raise ValueError(
                    "BuildConfig must select the fingerprinted toolbox Containerfile"
                )
            configured_account = required_env(
                environment, ci_key(project, "HARBOR_USERNAME")
            )
            if account is not None and account != configured_account:
                raise ValueError(
                    "account argument differs from the configured Harbor CI username"
                )
            with registry_authentication(kubeconfig, namespace, pull_secret) as auth:
                candidate = resolve_image_tag(
                    required_env(environment, ci_key(project, TOOLBOX_REPOSITORY))
                    + ":"
                    + fingerprint,
                    auth,
                    timeout=min(timeout, 30),
                )
            if candidate is not None:
                if IMMUTABLE.fullmatch(candidate) is None:
                    raise ValueError("previous toolbox candidate is not immutable")
                matched, readback, cleanup = probe(candidate, required, timeout)
                if not _cleanup_passed(cleanup):
                    raise ProviderError("reused toolbox probe cleanup failed")
                if matched and _tools_match(required, spec.pins, readback):
                    selected, reused = candidate, True
                else:
                    reused = False
            if not reused:
                expected_password = required_env(
                    environment, ci_key(project, "HARBOR_PASSWORD")
                )
                with registry_authentication(
                    kubeconfig, namespace, pull_secret
                ) as authentication:
                    selected_base, mirrored = prepare_build_base(
                        base_source,
                        image,
                        authentication,
                        source_commit=identity.commit,
                        timeout=timeout,
                        account=configured_account,
                        expected_password=expected_password,
                    )
                write_report(output / "base-image", mirrored)
                timeout -= int(time.monotonic() - base_started)
                if timeout < 1:
                    raise ValueError("toolbox deadline expired during base publication")
                template_spec = template.get("spec", {})
                template_source = (
                    template_spec.get("source", {})
                    if isinstance(template_spec, dict)
                    else {}
                )
                source_secret_spec = (
                    template_source.get("sourceSecret", {})
                    if isinstance(template_source, dict)
                    else {}
                )
                base_secret = (
                    str(source_secret_spec.get("name", ""))
                    if isinstance(source_secret_spec, dict)
                    else ""
                )
                source_secret = create_source_secret(
                    kubeconfig, namespace, base_secret, environment
                )
                wheel_configmap = None
                pin = spec.pins.get(PRISM_DISTRIBUTION)
                if pin is not None:
                    wheel_started = time.monotonic()
                    wheel_configmap = prepare_wheel_configmap(
                        kubeconfig, namespace, environment, pin, timeout=timeout
                    )
                    timeout -= int(time.monotonic() - wheel_started)
                    if timeout < 1:
                        raise ValueError("toolbox deadline expired preparing the wheel")
                arguments_started = time.monotonic()
                build_arguments = toolbox_build_arguments(
                    spec, environment, deadline=arguments_started + timeout
                )
                timeout -= int(time.monotonic() - arguments_started)
                if timeout < 1:
                    raise ValueError("toolbox deadline expired reading checksum lists")
                rendered = _render_build_config(
                    build_config,
                    kubeconfig,
                    environment,
                    project,
                    image,
                    fingerprint,
                    source_secret,
                    base_image=selected_base,
                    wheel_configmap=wheel_configmap,
                    build_arguments=build_arguments,
                )
                applied = result_json(
                    run(
                        oc(
                            kubeconfig,
                            "-n",
                            namespace,
                            "apply",
                            "-f",
                            "-",
                            "-o",
                            "json",
                        ),
                        timeout=60,
                        input_text=json.dumps(rendered),
                    ),
                    "BuildConfig apply",
                )
                applied_metadata = applied.get("metadata", {})
                build_name = (
                    str(applied_metadata.get("name", ""))
                    if isinstance(applied_metadata, dict)
                    else ""
                )
                observed_config = result_json(
                    run(
                        oc(
                            kubeconfig,
                            "-n",
                            namespace,
                            "get",
                            "buildconfig",
                            build_name,
                            "-o",
                            "json",
                        ),
                        timeout=30,
                    ),
                    "BuildConfig read-back",
                )
                observed_metadata = observed_config.get("metadata", {})
                observed_annotations = (
                    observed_metadata.get("annotations", {})
                    if isinstance(observed_metadata, dict)
                    else {}
                )
                observed_spec = observed_config.get("spec")
                if isinstance(observed_spec, dict):
                    observed_spec.setdefault("triggers", [])
                    # OpenShift omits false noCache and empty triggers on read-back.
                    docker = observed_spec.get("strategy", {}).get("dockerStrategy")
                    if isinstance(docker, dict):
                        docker.setdefault("noCache", False)
                if (
                    not _contains(observed_spec, rendered.get("spec"))
                    or not isinstance(observed_annotations, dict)
                    or observed_annotations.get(FINGERPRINT_ANNOTATION) != fingerprint
                ):
                    raise ProviderError(
                        "BuildConfig read-back differs from desired spec"
                    )
                output.joinpath("buildconfig-before-start.json").write_text(
                    json.dumps(observed_config, sort_keys=True, indent=2) + "\n",
                    encoding="utf-8",
                )
                build_attempted = True
                started = run(
                    oc(
                        kubeconfig,
                        "-n",
                        namespace,
                        "start-build",
                        "bc/" + build_name,
                        "--commit=" + identity.commit,
                        "-o",
                        "name",
                    ),
                    timeout=60,
                )
                if started.returncode or not started.stdout.strip().startswith("build"):
                    raise ProviderError("OpenShift build dispatch failed")
                build_ref = started.stdout.strip()
                build = wait_for_build(
                    kubeconfig,
                    namespace,
                    build_ref,
                    timeout,
                    output / "build.json",
                )
                build_spec = build.get("spec", {})
                build_status = build.get("status", {})
                spec_revision = (
                    build_spec.get("revision", {})
                    if isinstance(build_spec, dict)
                    else {}
                )
                status_revision = (
                    build_status.get("revision", {})
                    if isinstance(build_status, dict)
                    else {}
                )
                spec_git = (
                    spec_revision.get("git", {})
                    if isinstance(spec_revision, dict)
                    else {}
                )
                status_git = (
                    status_revision.get("git", {})
                    if isinstance(status_revision, dict)
                    else {}
                )
                revision = (
                    spec_git.get("commit", "") if isinstance(spec_git, dict) else ""
                ) or (
                    status_git.get("commit", "") if isinstance(status_git, dict) else ""
                )
                build_output = (
                    build_status.get("output", {})
                    if isinstance(build_status, dict)
                    else {}
                )
                output_to = (
                    build_output.get("to", {}) if isinstance(build_output, dict) else {}
                )
                digest = (
                    str(output_to.get("imageDigest", ""))
                    if isinstance(output_to, dict)
                    else ""
                )
                phase = (
                    build_status.get("phase")
                    if isinstance(build_status, dict)
                    else None
                )
                if (
                    phase != "Complete"
                    or revision != identity.commit
                    or DIGEST.fullmatch(digest) is None
                ):
                    raise ProviderError("OpenShift build identity did not verify")
                selected = immutable_reference(image, digest)
                matched, readback, cleanup = probe(selected, required, timeout)
                if not matched:
                    raise ProviderError("built toolbox read-back failed")
        else:
            if IMMUTABLE.fullmatch(image) is None:
                raise ValueError("presence verification requires an immutable image")
            if verify_promoted_recipe:
                if not verified_recipe_matches(
                    kubeconfig,
                    namespace,
                    toolbox_build_config_name(build_config),
                    fingerprint,
                    image,
                ):
                    raise ProviderError("promoted toolbox recipe differs from checkout")
                verified_promoted_recipe = True
            matched, readback, cleanup = probe(image, required, timeout)
            if not matched:
                raise ProviderError("toolbox presence read-back failed")
        if (
            not _tools_match(required, spec.pins, readback)
            or readback.get("spec_sha256") != fingerprint
        ):
            raise ProviderError(
                "toolbox commands, distribution versions or specification differ from checkout"
            )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        operation_failed = True
        LOGGER.error(
            "Toolbox operation failed: %s",
            str(error) if isinstance(error, ProviderError) else type(error).__name__,
        )
    finally:
        if build_attempted and not build_ref:
            cleanup["container_absent"] = False
            cleanup_errors = cleanup.get("errors", [])
            if not isinstance(cleanup_errors, list):
                cleanup_errors = []
            cleanup_errors.append("run-owned-openshift-build-outcome-unknown")
            cleanup["errors"] = cleanup_errors
            try:
                candidates = result_json(
                    run(
                        oc(
                            kubeconfig,
                            "-n",
                            namespace,
                            "get",
                            "builds",
                            "-l",
                            "buildconfig=" + build_config_name,
                            "-o",
                            "json",
                        ),
                        timeout=30,
                    ),
                    "Build dispatch recovery read-back",
                )
                output.joinpath("build-start-candidates.json").write_text(
                    json.dumps(candidates, sort_keys=True, indent=2) + "\n",
                    encoding="utf-8",
                )
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                pass
        if build_ref:
            try:
                logs_retained, build_log = retain_build_logs(
                    kubeconfig,
                    namespace,
                    build_ref,
                    output / "build.log",
                    (required_env(environment, SOURCE_JOB_TOKEN),),
                )
                operation_warnings += warning_count(build_log)
                if not logs_retained:
                    operation_failed = True
            except (
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
                subprocess.SubprocessError,
            ):
                operation_failed = True
                output.joinpath("build.log").write_text(
                    "OpenShift Build logs were unavailable.\n",
                    encoding="utf-8",
                )
            try:
                build_cleanup = delete_build_and_prove_absent(
                    kubeconfig,
                    namespace,
                    build_ref,
                    identity.commit,
                    build_config_name,
                    output / "build-cleanup",
                )
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                build_cleanup = None
            if build_cleanup is None or not build_cleanup.passed:
                cleanup["container_absent"] = False
                cleanup_errors = cleanup.get("errors", [])
                if not isinstance(cleanup_errors, list):
                    cleanup_errors = []
                if build_cleanup is None:
                    cleanup_errors.append("run-owned-openshift-build")
                    remaining_resources.append("build/" + build_ref.rsplit("/", 1)[-1])
                else:
                    cleanup_errors.extend(build_cleanup.errors)
                    remaining_resources.extend(build_cleanup.remaining_resources)
                cleanup["errors"] = cleanup_errors
        try:
            secret_absent = not source_secret or delete_source_secret(
                kubeconfig, namespace, source_secret
            )
        except (OSError, RuntimeError, subprocess.SubprocessError):
            secret_absent = False
        if not secret_absent:
            cleanup["auth_directory_absent"] = False
            cleanup_errors = cleanup.get("errors", [])
            if not isinstance(cleanup_errors, list):
                cleanup_errors = []
            cleanup_errors.append("git-source-secret")
            cleanup["errors"] = cleanup_errors
            if source_secret:
                remaining_resources.append("secret/" + source_secret)
        output.joinpath("readback.json").write_text(
            json.dumps(readback, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        output.joinpath("cleanup.json").write_text(
            json.dumps(cleanup, sort_keys=True) + "\n", encoding="utf-8"
        )
    selected_digest = selected.rsplit("@", 1)[-1] if "@" in selected else None
    clean, scan_warnings = _scan(output, timeout=scan_timeout)
    warnings = operation_warnings + scan_warnings
    checks = {
        "startup": bool(readback),
        "tools": _tools_match(required, spec.pins, readback),
        "entrypoint": readback.get("positive_probe") == "passed",
        "negative_path": readback.get("negative_probe") == "passed",
        "readback": isinstance(selected_digest, str)
        and DIGEST.fullmatch(selected_digest) is not None,
        "cleanup": _cleanup_passed(cleanup),
    }
    if not checks["cleanup"]:
        probe_name = readback.get("pod_name")
        cleanup_errors = cleanup.get("errors", [])
        if (
            isinstance(probe_name, str)
            and isinstance(cleanup_errors, list)
            and "toolbox-readback-pod" in cleanup_errors
        ):
            remaining_resources.append("pod/" + probe_name)
    job = expected_job
    smoke = make_smoke_record(
        job=job,
        smoke_class="protected-live" if operation == "build" else "wiring",
        identity=identity,
        job_id=required_env(environment, "CI_JOB_ID"),
        run_id=run_id,
        candidate_digest=selected_digest,
        checks=checks,
        warnings=warnings,
        skipped_required_tests=0,
        remaining_resources=(
            [] if checks["cleanup"] else list(dict.fromkeys(remaining_resources))
        ),
        evidence_sanitized=clean,
    )
    passed = smoke["status"] == "passed" and not operation_failed
    if passed and operation == "build" and not reused:
        try:
            with registry_authentication(kubeconfig, namespace, pull_secret) as auth:
                publish_image_tag(selected, fingerprint, auth, timeout=120)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            passed = False
            smoke.update(status="failed", checks={**checks, "readback": False})
            LOGGER.error("Toolbox manifest tag publication or read-back failed")
    write_smoke(output.parent / "smoke" / (job.replace(".", "-") + ".json"), smoke)
    lifecycle_image = (
        image
        if operation == "build"
        else selected.rsplit("@", 1)[0] + ":" + PRESENCE_IMAGE_TAG
    )
    lifecycle = {
        "status": "passed" if passed else "failed",
        "digest": selected_digest,
        "cleanup_status": "passed" if checks["cleanup"] else "failed",
        "commit": identity.commit,
        "job_id": required_env(environment, "CI_JOB_ID"),
        "pipeline_id": identity.pipeline_id,
        PLAN_FINGERPRINT: fingerprint,
        "reused": reused,
        VERIFIED_PROMOTED_RECIPE: verified_promoted_recipe,
        VERIFIED_ROUTED_RECIPE: routed is not None,
        ROUTED_BUILDER: routed[1] if routed is not None else None,
        "build_ref": build_ref or None,
        "required": list(required),
        "image": lifecycle_image,
        "pod_uid": runner_pod_uid,
        "runner_id": identity.runner_id,
    }
    output.joinpath("lifecycle.json").write_text(
        json.dumps(lifecycle, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    if not passed or not isinstance(selected_digest, str):
        return Result(
            "failed",
            selected_digest,
            str(lifecycle["cleanup_status"]),
            reused,
        )
    output.joinpath("toolbox.env").write_text(
        f"{VERIFIED_ENV_KEY}=true\n{TOOLBOX_IMAGE}={selected}\n{CANDIDATE_IMAGE_ENV_KEY}={selected}\n",
        encoding="utf-8",
    )
    return Result("passed", selected_digest, "passed", reused)
