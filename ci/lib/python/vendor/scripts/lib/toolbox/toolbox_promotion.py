"""Promote an accepted toolbox identity across project and provider state."""

from __future__ import annotations

import json
import re
import subprocess
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from scripts.lib.gitlab_api import GitLabApiError, GitLabProjectApi
from scripts.lib.image_mirror import (
    publish_image_tag,
    registry_authentication,
    remove_image_tag,
    resolve_image_tag,
)
from scripts.lib.project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    IMMUTABLE_IMAGE,
    REGISTRY_SECRET,
    TOOLBOX_IMAGE,
    ci_key,
    project_name,
    read_yaml,
    required_env,
)
from scripts.lib.smoke.smoke_contract import (
    API_URL,
    COMMIT_BRANCH,
    COMMIT_REF_PROTECTED,
    DEFAULT_BRANCH,
    MERGE_REQUEST_IID,
    PIPELINE_SOURCE,
    PROJECT_ID,
    PipelineSource,
    promoted_toolbox_requested,
)

from .toolbox_gates import GateBlocked
from .toolbox_manifest import load_toolbox_spec, validate_toolbox_checksums
from .toolbox_openshift_provider import ProviderError, oc, result_json, run
from .toolbox_signals import recoverable_signals

STATE_AUTH: Final = "STATE_WRITE_AUTH_FILE"
# Every variable project_api reads, so a caller can name a missing one first.
PROJECT_API_INPUTS: Final = (API_URL, PROJECT_ID, STATE_AUTH)
TOOLBOX_SPEC_SHA256: Final = "TOOLBOX_SPEC_SHA256"
TOOLBOX_CHECKSUMS: Final = "TOOLBOX_CHECKSUMS"
PROMOTED_TAG: Final = "promoted"
VERIFIED_FINGERPRINT_ANNOTATION: Final = (
    "toolbox.spyroot.dev/verified-recipe-fingerprint"
)
VERIFIED_IMAGE_ANNOTATION: Final = "toolbox.spyroot.dev/verified-image"
FINGERPRINT: Final = re.compile(r"[0-9a-f]{64}")
Request = Callable[[str, str, Mapping[str, str] | None], dict[str, object]]
ReadState = Callable[[], dict[str, object]]
WriteVariable = Callable[[str], None]
WriteRecipe = Callable[[str | None, str | None], None]


class PromotionRefused(GateBlocked):
    """Refuse promotion before any promotion authority is written.

    Raised only by promote_verified_image's guards, which run before it enters
    registry_authentication; every promotion write runs inside that block, so
    a PromotionRefused leaves all promotion state unchanged.
    """


class PromotionStatus(StrEnum):
    """Final outcome words of a toolbox promotion."""

    PASSED = "passed"
    FAILED = "failed"


# Failures a promotion step reports and compensates instead of propagating; the
# provider's subprocess timeouts are SubprocessError, not OSError.
PROMOTION_STEP_ERRORS: Final = (
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    subprocess.SubprocessError,
)


@dataclass(frozen=True, slots=True)
class PromotionResult:
    """Describe final promotion, compensation and partial-state outcomes."""

    status: PromotionStatus
    changed: bool
    compensated: bool
    partial: bool
    blocking_reasons: tuple[str, ...] = ()


def project_api(environment: Mapping[str, str]) -> GitLabProjectApi:
    """Bind the shared GitLab transport to this job's project File credential."""
    origin = required_env(environment, API_URL).rstrip("/")
    project_id = required_env(environment, PROJECT_ID)
    if urllib.parse.urlsplit(origin).scheme != "https" or not project_id.isdigit():
        raise GateBlocked("A verified HTTPS GitLab project is required")
    token = Path(required_env(environment, STATE_AUTH)).read_text().strip()
    if not token or "\n" in token or "\r" in token:
        raise GateBlocked("The existing project File credential is invalid")
    try:
        return GitLabProjectApi(origin, int(project_id), token)
    except GitLabApiError as error:
        raise GateBlocked("A verified HTTPS GitLab project is required") from error


def project_request(environment: Mapping[str, str]) -> Request:
    """Bind promotion requests to the selected GitLab project.

    :param environment: Job environment containing the API URL, project ID and File credential path.
    :returns: A callable for project reads and promotion writes.
    """
    api = project_api(environment)

    def request(
        method: str, endpoint: str, payload: Mapping[str, str] | None
    ) -> dict[str, object]:
        """Read or update the selected project's bounded JSON response."""
        try:
            result = api.request(method, endpoint, payload).data
        except GitLabApiError as error:
            if (
                error.status_code == 404
                and method == "GET"
                and endpoint.startswith("/variables/")
            ):
                return {}
            raise GateBlocked("Toolbox project-state request failed") from error
        if method == "DELETE" and result is None:
            return {}
        if not isinstance(result, dict):
            raise GateBlocked("Toolbox project-state request failed")
        return {str(key): value for key, value in result.items()}

    return request


def _variable_value(document: Mapping[str, object]) -> str:
    """Validate and return the existing project toolbox variable value."""
    value = document.get("value")
    if (
        document.get("key") != TOOLBOX_IMAGE
        or document.get("variable_type") != "env_var"
        or document.get("environment_scope") != "*"
        or not isinstance(value, str)
        or IMMUTABLE_IMAGE.fullmatch(value) is None
    ):
        raise GateBlocked("Existing project toolbox variable is required")
    return value


def _recipe_identity(document: Mapping[str, object]) -> tuple[str | None, str | None]:
    """Read the two verified recipe annotations from one native BuildConfig."""
    metadata = document.get("metadata")
    annotations = metadata.get("annotations") if isinstance(metadata, Mapping) else None
    values = annotations if isinstance(annotations, Mapping) else {}
    fingerprint = values.get(VERIFIED_FINGERPRINT_ANNOTATION)
    image = values.get(VERIFIED_IMAGE_ANNOTATION)
    return (
        fingerprint if isinstance(fingerprint, str) else None,
        image if isinstance(image, str) else None,
    )


def _write_native(path: Path, document: Mapping[str, object]) -> None:
    """Persist one native read-back object without surrounding custom fields."""
    path.write_text(
        json.dumps(document, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


@dataclass(frozen=True, slots=True)
class PromotionUpdate:
    """Bind one promotion authority to its read-back and compensation."""

    name: str
    expected: object
    read: ReadState
    identity: Callable[[Mapping[str, object]], object]
    write: Callable[[object], None]


def _reconcile_updates(
    updates: tuple[PromotionUpdate, ...], output: Path
) -> PromotionResult:
    """Apply declared state updates and compensate only values this run owns."""
    output.mkdir(parents=True, exist_ok=True)
    before = [json.loads(json.dumps(item.read())) for item in updates]
    originals = [
        item.identity(value) for item, value in zip(updates, before, strict=True)
    ]
    expected = [item.expected for item in updates]
    changed = [old != new for old, new in zip(originals, expected, strict=True)]
    observed = list(before)
    identities = list(originals)
    unknown = object()

    def read_back() -> None:
        """Retain each authority's current identity without hiding failed reads."""
        for index, update in enumerate(updates):
            try:
                document = update.read()
                identity = update.identity(document)
            except PROMOTION_STEP_ERRORS:
                document, identity = {}, unknown
            observed[index], identities[index] = document, identity

    for item, document in zip(updates, before, strict=True):
        _write_native(output / ("before-" + item.name + ".json"), document)
    reasons: list[str] = []
    interruption: BaseException | None = None
    compensated = False
    partial = False
    with recoverable_signals():
        try:
            for index, update in enumerate(updates):
                if not changed[index]:
                    continue
                try:
                    update.write(update.expected)
                except PROMOTION_STEP_ERRORS:
                    reasons.append(update.name + " update failed")
                read_back()
                if identities[index] != update.expected:
                    reasons.append(update.name + " read-back differs")
                if reasons:
                    break
            if not reasons:
                read_back()
                for update, identity in zip(updates, identities, strict=True):
                    if identity != update.expected:
                        reasons.append(update.name + " changed after promotion")
        except (KeyboardInterrupt, SystemExit) as error:
            interruption = error
            reasons.append("toolbox promotion interrupted")
            read_back()
        if reasons:
            for index in reversed(range(len(updates))):
                if not changed[index]:
                    continue
                update = updates[index]
                if identities[index] == update.expected:
                    try:
                        update.write(originals[index])
                    except PROMOTION_STEP_ERRORS:
                        pass
                    read_back()
                    restored = identities[index] == originals[index]
                    compensated = compensated or restored
                    partial = partial or not restored
                elif identities[index] != originals[index]:
                    partial = True
        for item, document in zip(updates, observed, strict=True):
            _write_native(output / ("after-" + item.name + ".json"), document)
    if interruption is not None:
        raise interruption
    if reasons:
        return PromotionResult(
            PromotionStatus.FAILED, any(changed), compensated, partial, tuple(reasons)
        )
    return PromotionResult(PromotionStatus.PASSED, any(changed), False, False)


def reconcile_promotion(
    image: str,
    fingerprint: str,
    output: Path,
    *,
    read_variable: ReadState,
    write_variable: WriteVariable,
    read_recipe: ReadState,
    write_recipe: WriteRecipe,
    additional_updates: tuple[PromotionUpdate, ...] = (),
) -> PromotionResult:
    """Reconcile the accepted image, provider identity and optional CI metadata."""
    if (
        IMMUTABLE_IMAGE.fullmatch(image) is None
        or FINGERPRINT.fullmatch(fingerprint) is None
    ):
        raise GateBlocked("Toolbox promotion identity is invalid")
    before_variable = read_variable()
    _variable_value(before_variable)
    expected_variable = {**before_variable, "value": image}

    def variable_identity(document: Mapping[str, object]) -> object:
        """Keep provider metadata in the variable's observed identity."""
        _variable_value(document)
        return dict(document)

    def write_variable_state(document: object) -> None:
        """Restore or advance one validated native variable object."""
        if not isinstance(document, dict):
            raise GateBlocked("Toolbox variable state is invalid")
        write_variable(_variable_value(document))

    def write_recipe_state(identity: object) -> None:
        """Restore or advance the two provider annotations together.
        :param identity: Recipe fingerprint and image reference to write together.
        """
        if not isinstance(identity, tuple) or len(identity) != 2:
            raise GateBlocked("Toolbox recipe state is invalid")
        fingerprint, selected = identity
        if any(value is not None and not isinstance(value, str) for value in identity):
            raise GateBlocked("Toolbox recipe state is invalid")
        write_recipe(fingerprint, selected)

    updates = (
        PromotionUpdate(
            "variable",
            expected_variable,
            read_variable,
            variable_identity,
            write_variable_state,
        ),
        PromotionUpdate(
            "recipe",
            (fingerprint, image),
            read_recipe,
            _recipe_identity,
            write_recipe_state,
        ),
        *additional_updates,
    )
    return _reconcile_updates(updates, output)


def toolbox_build_config_name(build_config: Path) -> str:
    """Read the tracked provider identity used for reuse and promotion."""
    document = read_yaml(build_config)
    metadata = document.get("metadata") if isinstance(document, dict) else None
    name = metadata.get("name") if isinstance(metadata, dict) else None
    if not isinstance(name, str) or not name:
        raise GateBlocked("Tracked toolbox BuildConfig identity is invalid")
    return name


def verified_recipe_matches(
    kubeconfig: Path,
    namespace: str,
    build_config_name: str,
    fingerprint: str,
    image: str,
    *,
    execute: Callable[..., subprocess.CompletedProcess[str]] = run,
) -> bool:
    """Return whether persisted provider evidence permits probing for reuse."""
    result = execute(
        oc(
            kubeconfig,
            "-n",
            namespace,
            "get",
            "buildconfig/" + build_config_name,
            "-o",
            "json",
            "--ignore-not-found",
        ),
        timeout=30,
    )
    if result.returncode:
        raise ProviderError("verified toolbox recipe read-back failed")
    if not result.stdout.strip():
        return False
    observed = result_json(result, "verified toolbox recipe read-back")
    return _recipe_identity(observed) == (fingerprint, image)


def record_verified_recipe(
    kubeconfig: Path,
    namespace: str,
    build_config_name: str,
    fingerprint: str | None,
    image: str | None,
    *,
    execute: Callable[..., subprocess.CompletedProcess[str]] = run,
) -> None:
    """Write or restore verified recipe annotations and read them back."""
    annotations = (
        VERIFIED_FINGERPRINT_ANNOTATION
        + ("-" if fingerprint is None else "=" + fingerprint),
        VERIFIED_IMAGE_ANNOTATION + ("-" if image is None else "=" + image),
    )
    result = execute(
        oc(
            kubeconfig,
            "-n",
            namespace,
            "annotate",
            "buildconfig/" + build_config_name,
            *annotations,
            "--overwrite",
        ),
        timeout=30,
    )
    if result.returncode:
        raise ProviderError("verified toolbox recipe annotation failed")
    if (
        fingerprint is not None
        and image is not None
        and not verified_recipe_matches(
            kubeconfig,
            namespace,
            build_config_name,
            fingerprint,
            image,
            execute=execute,
        )
    ):
        raise ProviderError("verified toolbox recipe annotation did not persist")


def _metadata_update(
    send: Request, key: str, value: str, *, variable_type: str = "env_var"
) -> PromotionUpdate:
    """Bind an optional project metadata variable with presence-aware rollback."""
    endpoint = "/variables/" + key + "?filter%5Benvironment_scope%5D=%2A"

    def read() -> dict[str, object]:
        """Read the existing record or confirmed provider absence."""
        return send("GET", endpoint, None)

    def identity(document: Mapping[str, object]) -> object:
        """Compare only declared value and scope, preserving unrelated metadata."""
        if not document:
            return None
        if (
            document.get("key") != key
            or document.get("variable_type") != variable_type
            or document.get("environment_scope") != "*"
            or not isinstance(document.get("value"), str)
        ):
            raise GateBlocked("Toolbox metadata variable identity differs")
        return document["value"]

    def write(selected: object) -> None:
        """Create, update or remove this exact environment-scoped record."""
        current = read()
        if selected is None:
            if current:
                send("DELETE", endpoint, None)
            return
        if not isinstance(selected, str):
            raise GateBlocked("Toolbox metadata variable value is invalid")
        if current:
            send("PUT", endpoint, {"value": selected})
        else:
            send(
                "POST",
                "/variables",
                {
                    "key": key,
                    "value": selected,
                    "variable_type": variable_type,
                    "environment_scope": "*",
                    "protected": "false",
                    "masked": "false",
                    "raw": "true",
                },
            )

    return PromotionUpdate(key.lower(), value, read, identity, write)


def promote_verified_image(
    root: Path,
    environment: Mapping[str, str],
    image: str,
    fingerprint: str,
    build_config: Path,
    output: Path,
    *,
    checksums: Mapping[str, str] | None = None,
    request: Request | None = None,
    execute: Callable[..., subprocess.CompletedProcess[str]] = run,
) -> PromotionResult:
    """Promote only current protected main after aggregate acceptance."""
    source = environment.get(PIPELINE_SOURCE)
    # mr.validation runs the code route as a child of the MR pipeline.
    merge_request = source == PipelineSource.MERGE_REQUEST_EVENT or (
        source == PipelineSource.PARENT_PIPELINE
        and bool(environment.get(MERGE_REQUEST_IID))
    )
    if merge_request or promoted_toolbox_requested(environment):
        output.mkdir(parents=True, exist_ok=True)
        return PromotionResult(PromotionStatus.PASSED, False, False, False)

    if environment.get(COMMIT_REF_PROTECTED) != "true":
        output.mkdir(parents=True, exist_ok=True)
        return PromotionResult(PromotionStatus.PASSED, False, False, False)
    branch = required_env(environment, COMMIT_BRANCH)
    default_branch = required_env(environment, DEFAULT_BRANCH)
    if branch != default_branch:
        output.mkdir(parents=True, exist_ok=True)
        return PromotionResult(PromotionStatus.PASSED, False, False, False)
    send = request if request is not None else project_request(environment)
    project_state = send("GET", "", None)
    if str(project_state.get("id")) != required_env(
        environment, PROJECT_ID
    ) or project_state.get("path_with_namespace") != required_env(
        environment, "CI_PROJECT_PATH"
    ):
        raise PromotionRefused("Toolbox promotion project identity mismatch")
    branch_state = send(
        "GET",
        "/repository/branches/" + urllib.parse.quote(default_branch, safe=""),
        None,
    )
    commit = branch_state.get("commit")
    if (
        branch_state.get("protected") is not True
        or not isinstance(commit, Mapping)
        or commit.get("id") != required_env(environment, "CI_COMMIT_SHA")
    ):
        raise PromotionRefused("Current protected main differs from this pipeline")
    name = toolbox_build_config_name(build_config)
    selected_project = project_name(root)
    namespace = required_env(environment, ci_key(selected_project, CI_NAMESPACE))
    kubeconfig = Path(
        required_env(environment, ci_key(selected_project, BOOTSTRAP_KUBECONFIG))
    )
    if not kubeconfig.is_file():
        raise PromotionRefused("Project toolbox kubeconfig is unavailable")
    endpoint = "/variables/" + TOOLBOX_IMAGE + "?filter%5Benvironment_scope%5D=%2A"

    def read_variable() -> dict[str, object]:
        return send("GET", endpoint, None)

    def write_variable(value: str) -> None:
        send("PUT", endpoint, {"value": value})

    def read_recipe() -> dict[str, object]:
        return result_json(
            execute(
                oc(
                    kubeconfig,
                    "-n",
                    namespace,
                    "get",
                    "buildconfig/" + name,
                    "-o",
                    "json",
                ),
                timeout=30,
            ),
            "verified toolbox recipe read-back",
        )

    def write_recipe(
        selected_fingerprint: str | None, selected_image: str | None
    ) -> None:
        record_verified_recipe(
            kubeconfig,
            namespace,
            name,
            selected_fingerprint,
            selected_image,
            execute=execute,
        )

    observed_checksums = validate_toolbox_checksums(load_toolbox_spec(root), checksums)
    encoded_checksums = json.dumps(
        observed_checksums, sort_keys=True, separators=(",", ":")
    )
    additional_updates = (
        _metadata_update(
            send, ci_key(selected_project, TOOLBOX_SPEC_SHA256), fingerprint
        ),
        _metadata_update(
            send,
            ci_key(selected_project, TOOLBOX_CHECKSUMS),
            encoded_checksums,
            variable_type="file",
        ),
    )
    secret = required_env(environment, ci_key(selected_project, REGISTRY_SECRET))
    with registry_authentication(
        kubeconfig, namespace, secret, execute=execute
    ) as authentication:
        repository = image.rsplit("@", 1)[0]
        tagged = repository + ":" + PROMOTED_TAG

        def read_tag() -> dict[str, object]:
            """Observe the complete promoted image identity or explicit absence."""
            return {
                "image": resolve_image_tag(
                    tagged, authentication, timeout=30, execute=execute
                )
            }

        def write_tag(selected: object) -> None:
            """Restore the previous tag or remove only this run's new tag."""
            if selected is None:
                remove_image_tag(
                    image, PROMOTED_TAG, authentication, timeout=60, execute=execute
                )
            elif isinstance(selected, str):
                publish_image_tag(
                    selected,
                    PROMOTED_TAG,
                    authentication,
                    timeout=60,
                    execute=execute,
                )
            else:
                raise GateBlocked("Promoted image tag identity is invalid")

        tag_update = PromotionUpdate(
            "tag", image, read_tag, lambda value: value.get("image"), write_tag
        )
        return reconcile_promotion(
            image,
            fingerprint,
            output,
            read_variable=read_variable,
            write_variable=write_variable,
            read_recipe=read_recipe,
            write_recipe=write_recipe,
            additional_updates=(*additional_updates, tag_update),
        )
