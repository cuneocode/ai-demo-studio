"""Run the harbor.access and ocp.pull-secret gates with this project's own keys.

harbor.access reads the Kubernetes registry Secret named by
K8S_DEPLOYER_REGISTRY_SECRET, the Secret that pulls the toolbox image. It
requires that Secret to hold K8S_DEPLOYER_HARBOR_USERNAME with
K8S_DEPLOYER_HARBOR_PASSWORD, and requires Harbor to issue that account a token
with pull and push on K8S_DEPLOYER_TOOLBOX_REPOSITORY. It writes nothing; a real
upload is exercised by build.toolbox.

ocp.pull-secret reads OPENSHIFT_PULL_SECRET_FILE, the pull secret the installer
writes into install-config.yaml, and proves that the registry of
OPENSHIFT_RELEASE_IMAGE accepts its entry and serves the release manifest by
digest. It writes nothing.

Both gates also request a token without credentials. Harbor answers a wrong
password and quay.io answers anonymous requests with a 200 token for another
principal, so the token principal is what each check compares.
"""

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final

from scripts.lib.smoke.smoke_contract import HARBOR_ACCESS_JOB, PULL_SECRET_ACCESS_JOB
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

from .http_api import HttpApiError
from .image_mirror import registry_authentication
from .native_job import (
    PROBE_CHECKS,
    error_reason,
    publish_registered_record,
    registered_job,
)
from .project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    HARBOR_PASSWORD,
    HARBOR_USERNAME,
    OPENSHIFT_PULL_SECRET,
    OPENSHIFT_RELEASE_IMAGE,
    REGISTRY_SECRET,
    TOOLBOX_REPOSITORY,
    ci_key,
    required_env,
    required_file,
)
from .registry_account import (
    TOKEN_REFUSED,
    anonymous_token_subject,
    registry_credential,
    registry_repository,
    verify_registry_account,
    verify_registry_pull,
)

ACCESS_TIMEOUT_SECONDS: Final = 120
HARBOR_GRANTS: Final = (
    "pull_granted",
    "push_granted",
    "pull_authenticated",
    "expected_password_checked",
)
AUTH_FILE_RESOURCE: Final = "file/registry-auth"
PROBE_ERRORS: Final = (
    HttpApiError,
    NativeCommandError,
    OSError,
    TypeError,
    ValueError,
)

# Observation, PROBE_CHECKS results, resources left behind.
Probe = tuple[dict[str, object], dict[str, bool], list[str]]


def anonymous_refused(status: int, subject: object, principal: str) -> bool:
    """Return whether a token request without credentials stayed anonymous.

    :param status: Token request status.
    :param subject: Token principal, None unless the status is 200.
    :param principal: Configured account or pull-secret user.
    :returns: True for 401/403, or 200 with another principal; False for
        rate limits, server errors and a token that carries principal.
    """
    return status in TOKEN_REFUSED or (status == 200 and subject != principal)


def harbor_access(
    environment: Mapping[str, str],
    project: str,
    *,
    execute: Callable[..., object] = run_command,
    verify: Callable[..., Mapping[str, object]] = verify_registry_account,
    anonymous: Callable[..., tuple[int, object]] = anonymous_token_subject,
    timeout: int = ACCESS_TIMEOUT_SECONDS,
) -> Probe:
    """Prove the registry Secret is this project's Harbor account with pull and push.

    :param environment: CI job environment.
    :param project: Project name that prefixes the CI keys.
    :param execute: Native command runner for the Secret read; tests replace it.
    :param verify: Account proof; tests replace it.
    :param anonymous: Anonymous token probe; tests replace it.
    :param timeout: Budget in seconds for each registry exchange.
    :returns: Sanitized observation, PROBE_CHECKS results and leftovers.
    :raises ValueError: A required CI input is missing, or a proof differs.
    """
    account = required_env(environment, ci_key(project, HARBOR_USERNAME))
    password = required_env(environment, ci_key(project, HARBOR_PASSWORD))
    image = (
        required_env(environment, ci_key(project, TOOLBOX_REPOSITORY))
        + ":"
        + required_env(environment, "CI_COMMIT_SHA")
    )
    kubeconfig = Path(required_env(environment, ci_key(project, BOOTSTRAP_KUBECONFIG)))
    namespace = required_env(environment, ci_key(project, CI_NAMESPACE))
    secret_name = required_env(environment, ci_key(project, REGISTRY_SECRET))
    secret: dict[str, str] = {}
    with registry_authentication(
        kubeconfig, namespace, secret_name, execute=execute, identity=secret
    ) as config:
        proof = verify(
            config,
            image,
            account,
            timeout=timeout,
            expected_password=password,
            probe_upload=False,
        )
    auth_file_removed = not config.exists()
    status, subject = anonymous(image, ("pull", "push"), timeout=timeout)
    observation: dict[str, object] = {
        "registrySecret": secret,
        "account": dict(proof),
        "anonymousToken": {"status": status, "subjectDiffers": subject != account},
    }
    return (
        observation,
        {
            "entrypoint": proof.get("token_subject_matches") is True,
            "negative_path": anonymous_refused(status, subject, account),
            "readback": all(proof.get(name) is True for name in HARBOR_GRANTS),
            "cleanup": auth_file_removed,
        },
        [] if auth_file_removed else [AUTH_FILE_RESOURCE],
    )


def pull_secret_access(
    environment: Mapping[str, str],
    *,
    verify: Callable[..., Mapping[str, object]] = verify_registry_pull,
    anonymous: Callable[..., tuple[int, object]] = anonymous_token_subject,
    timeout: int = ACCESS_TIMEOUT_SECONDS,
) -> Probe:
    """Prove the OpenShift pull secret authenticates to the release image registry.

    :param environment: CI job environment; OPENSHIFT_PULL_SECRET_FILE is the
        path GitLab gives a File variable.
    :param verify: Pull proof; tests replace it.
    :param anonymous: Anonymous token probe; tests replace it.
    :param timeout: Budget in seconds for each registry exchange.
    :returns: Sanitized observation, PROBE_CHECKS results and leftovers.
    :raises ValueError: A required CI input is missing, or a proof differs.
    """
    pull_secret = required_file(environment, OPENSHIFT_PULL_SECRET)
    image = required_env(environment, OPENSHIFT_RELEASE_IMAGE)
    username = registry_credential(pull_secret, registry_repository(image)[0])[0]
    proof = verify(pull_secret, image, timeout=timeout)
    status, subject = anonymous(image, ("pull",), timeout=timeout)
    observation: dict[str, object] = {
        "release": dict(proof),
        "anonymousToken": {"status": status, "subjectDiffers": subject != username},
    }
    return (
        observation,
        {
            "entrypoint": proof.get("token_subject_matches") is True,
            "negative_path": anonymous_refused(status, subject, username),
            "readback": proof.get("manifest_digest_matches") is True,
            # Reads only; the File variable stays where GitLab put it.
            "cleanup": True,
        },
        [],
    )


def publish_registry_access(
    root: Path,
    environment: Mapping[str, str],
    output: Path,
    name: str,
    *,
    probe: Callable[[str], Probe] | None = None,
    resolve_identity: Callable[..., tuple[RunIdentity, str]] | None = None,
    scan: Callable[[Path], tuple[bool, int]] | None = None,
) -> dict[str, object]:
    """Run one registry gate and write its observation and smoke record.

    SIGINT, SIGTERM and SIGHUP raise inside the probe, so the temporary Harbor
    credential file is removed when a pipeline is cancelled.

    :param root: Project checkout.
    :param environment: CI job environment.
    :param output: Directory for observation.json.
    :param name: harbor.access or ocp.pull-secret; CI_JOB_NAME must equal it.
    :param probe: Gate probe taking the project name; tests replace it.
    :param resolve_identity: Native run identity resolver; tests replace it.
    :param scan: Evidence secret scanner; tests replace it.
    :returns: The written smoke record.
    :raises ValueError: The name is not a registry gate, or the job name,
        inventory entry or runner binding is invalid.
    """
    if name not in (HARBOR_ACCESS_JOB, PULL_SECRET_ACCESS_JOB):
        raise ValueError("unknown registry gate: " + name)
    job = registered_job(root, environment, name, resolve_identity=resolve_identity)
    if probe is None:
        probe = (
            (lambda project: harbor_access(environment, project))
            if name == HARBOR_ACCESS_JOB
            else (lambda _project: pull_secret_access(environment))
        )
    try:
        with recoverable_signals():
            observation, checks, remaining = probe(job.project)
    except PROBE_ERRORS as error:
        observation = {"reason": error_reason(error)}
        checks, remaining = dict.fromkeys(PROBE_CHECKS, False), []
    return publish_registered_record(
        root,
        environment,
        job,
        output,
        observation,
        checks,
        remaining_resources=remaining,
        scan=scan,
    )
