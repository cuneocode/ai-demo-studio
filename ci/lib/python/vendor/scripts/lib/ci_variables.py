"""Verify active CI inputs against this project's native variable reservations.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import hmac
import math
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from scripts.lib.k8s.cluster_state.contracts import SSH_PUBLIC_KEY_VARIABLE

from .gitlab_api import RESPONSE_LIMIT, GitLabApiError, GitLabProjectApi
from .project_config import (
    BOOTSTRAP_KUBECONFIG,
    CI_NAMESPACE,
    HARBOR_PASSWORD,
    HARBOR_USERNAME,
    REGISTRY_SECRET,
    STATE_REF_VARIABLE,
    TOOLBOX_BOOTSTRAP_IMAGE,
    TOOLBOX_REPOSITORY,
    ci_key,
    project_name,
    required_env,
    required_positive_integer,
)

CREATION_LIMIT_SUFFIXES: Final = (
    "MAX_NODE_VCPUS",
    "MAX_NODE_MEMORY_MIB",
    "MAX_NODE_OS_DISK_GIB",
)
GPAT_SUFFIX: Final = "GPAT"
NETBOX_URL: Final = "NETBOX_API_URL"
NETBOX_TOKEN: Final = "NETBOX_API_TOKEN_FILE"
MINIMUM_BINDINGS: Final = (
    (BOOTSTRAP_KUBECONFIG, "file"),
    (GPAT_SUFFIX, "env_var"),
    (HARBOR_USERNAME, "env_var"),
    (HARBOR_PASSWORD, "env_var"),
)


class Outcome(StrEnum):
    """Expose stable failures without retaining provider text or private values."""

    VERIFIED = "verified"
    OMITTED = "omitted"
    AUTHENTICATION = "authentication"
    AUTHORIZATION = "authorization"
    TIMEOUT = "timeout"
    TRANSPORT = "transport"
    SERVICE = "service"
    CONTRACT = "contract"


def failure_outcome(error: BaseException) -> Outcome:
    """Classify a failure using only native status and exception type.

    :param error: Provider or controlled local failure, never serialized.
    :returns: Safe outcome suitable for a key or system report.
    """
    if isinstance(error, CiVariableError):
        return error.outcome
    outcome = getattr(error, "outcome", None)
    if isinstance(outcome, Outcome):
        return outcome
    status = getattr(error, "status_code", getattr(error, "status", None))
    if status == 401:
        return Outcome.AUTHENTICATION
    if status == 403:
        return Outcome.AUTHORIZATION
    if status == 429 or isinstance(status, int) and status >= 500:
        return Outcome.SERVICE
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return Outcome.TIMEOUT
    if (
        isinstance(error, OSError)
        or getattr(error, "transport", False)
        or getattr(error, "retryable", False)
    ):
        return Outcome.TRANSPORT
    return Outcome.CONTRACT


class CiVariableError(ValueError):
    """Keep only selected key names and a classified outcome in diagnostics."""

    def __init__(
        self, keys: Sequence[str], outcome: Outcome = Outcome.CONTRACT
    ) -> None:
        """Bind one safe verification failure.

        :param keys: Configuration key names, without values or paths.
        :param outcome: Classified failure from the verification boundary.
        """
        self.keys = tuple(keys)
        self.outcome = outcome
        super().__init__("CI variable verification failed: " + ", ".join(self.keys))


@dataclass(frozen=True, slots=True)
class VariableRule:
    """Describe the storage and content policy owned by the variable registry."""

    storage_type: str
    required: bool = True
    allow_empty: bool = False
    masked: bool | None = None


@dataclass(frozen=True, slots=True)
class NativeTimeout:
    """Expose only the registered key and independently compared public durations."""

    variable: str
    selected_seconds: int
    maximum_seconds: int
    native_seconds: int


def creation_limit_keys(project: str) -> tuple[str, ...]:
    """Resolve the creation-maxima keys shared by admission and runtime checks.

    :param project: Canonical project name from its Standards binding.
    :returns: CPU, memory-MiB and OS-disk-GiB reservation names in order.
    """
    return tuple(ci_key(project, suffix) for suffix in CREATION_LIMIT_SUFFIXES)


def _bootstrap_registry(
    root: Path,
) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, VariableRule]]:
    """Read the canonical Bash map without executing or duplicating its registry.

    :param root: Checkout containing the shared Bash CI variable registry.
    :returns: Both key groups and registry rules in their declared array order.
    :raises CiVariableError: The registry is unreadable or internally inconsistent.
    """
    try:
        project = project_name(root)
        text = (root / "scripts/lib/bash/core/constants.bash").read_text()
        arrays = []
        for flags, suffix in (
            ("gra", "DEPLOYMENT_VARIABLE_KEYS"),
            ("gra", "OPERATIONAL_VARIABLE_KEYS"),
            ("gAr", "CI_VARIABLES"),
        ):
            match = re.search(
                r"declare -"
                + flags
                + " "
                + ci_key(project, suffix)
                + r"=\((.*?)\n\s*\)",
                text,
                re.DOTALL,
            )
            if match is None:
                raise CiVariableError(("CI_VARIABLES",))
            arrays.append(match.group(1))
        keys = (*arrays[0].split(), *arrays[1].split())
        combined = re.search(
            r"declare -gra " + ci_key(project, "CI_VARIABLE_KEYS") + r"=\((.*?)\n\s*\)",
            text,
            re.DOTALL,
        )
        expected_groups = tuple(
            '"${' + ci_key(project, suffix) + '[@]}"'
            for suffix in ("DEPLOYMENT_VARIABLE_KEYS", "OPERATIONAL_VARIABLE_KEYS")
        )
        if combined is None or tuple(combined.group(1).split()) != expected_groups:
            raise CiVariableError(("CI_VARIABLES",))
        rows = re.findall(
            r"^\s*\[([A-Z][A-Z0-9_]*)\]="
            r"(env_var|file):(true|false):(true|false):(required|optional)\s*$",
            arrays[2],
            re.MULTILINE,
        )
        if (
            not keys
            or keys != tuple(row[0] for row in rows)
            or len(set(keys)) != len(keys)
        ):
            raise CiVariableError(("CI_VARIABLES",))
        rules = {
            key: VariableRule(
                storage,
                required == "required",
                required == "optional" or key == SSH_PUBLIC_KEY_VARIABLE,
                masked == "true",
            )
            for key, storage, masked, _secret, required in rows
        }
        return tuple(arrays[0].split()), tuple(arrays[1].split()), rules
    except (OSError, TypeError, ValueError):
        raise CiVariableError(("CI_VARIABLES",)) from None


def bootstrap_rules(root: Path) -> dict[str, VariableRule]:
    """Read every declared rule from the single deployment/operational registry.

    :param root: Checkout containing the canonical Bash registry.
    :returns: Combined registry rules in their declared order.
    :raises CiVariableError: The registry is unreadable or inconsistent.
    """
    return _bootstrap_registry(root)[2]


def operational_keys(root: Path) -> tuple[str, ...]:
    """Select operational settings for explicit cross-process transport.

    :param root: Checkout containing the canonical Bash registry.
    :returns: Only the declared operational key group, without copied names.
    :raises CiVariableError: The registry is unreadable or inconsistent.
    """
    return _bootstrap_registry(root)[1]


def configured_timeout(
    root: Path, environment: Mapping[str, str], entry: Mapping[str, object]
) -> tuple[str, int, int]:
    """Select a registered public timeout without changing its inventory maximum.

    :param root: Checkout containing the canonical CI-variable registry.
    :param environment: Explicit injected values; no provider lookup runs here.
    :param entry: Exact selected job entry from the smoke inventory.
    :returns: Variable name, configured seconds and unchanged maximum seconds.
    :raises CiVariableError: The binding is unregistered, masked, invalid or excessive.
    """
    variable = entry.get("timeoutVariable")
    if not isinstance(variable, str):
        raise CiVariableError(("timeoutVariable",))
    rule = bootstrap_rules(root).get(variable)
    maximum = entry.get("timeoutSeconds")
    if (
        rule is None
        or rule.storage_type != "env_var"
        or rule.masked is not False
        or not rule.required
        or type(maximum) is not int
        or maximum <= 0
    ):
        raise CiVariableError((variable,))
    try:
        selected = required_positive_integer(environment, variable)
    except ValueError:
        raise CiVariableError((variable,)) from None
    if selected > maximum:
        raise CiVariableError((variable,))
    return variable, selected, maximum


def verify_registered_timeout(
    root: Path,
    environment: Mapping[str, str],
    entry: Mapping[str, object],
    *,
    deadline: float | None = None,
) -> NativeTimeout:
    """Compare selected timeout, native reservation and actual GitLab job duration.

    :param root: Checkout supplying the registry and selected inventory entry.
    :param environment: Actual running job inputs including CI_JOB_TIMEOUT.
    :param entry: Exact inventory job with timeoutVariable and timeoutSeconds.
    :param deadline: Existing absolute monotonic verification deadline when supplied.
    :returns: Sanitized selected, native and unchanged maximum durations.
    :raises CiVariableError: Registration, reservation or native timeout differs.
    """
    variable, selected, maximum = configured_timeout(root, environment, entry)
    verify_project_environment(
        root,
        environment,
        keys=(variable,),
        unmasked_keys=(variable,),
        deadline=deadline,
    )
    try:
        native = required_positive_integer(environment, "CI_JOB_TIMEOUT")
    except ValueError:
        raise CiVariableError(("CI_JOB_TIMEOUT",)) from None
    if native != selected:
        raise CiVariableError((variable, "CI_JOB_TIMEOUT"))
    return NativeTimeout(variable, selected, maximum, native)


def variable_rules(
    root: Path, environment: Mapping[str, str]
) -> dict[str, VariableRule]:
    """Select the bootstrap, minimum and actual system bindings for this action.

    :param root: Checkout supplying the authoritative project and bootstrap registry.
    :param environment: Active job inputs; creation alone selects the maxima.
    :returns: One rule per selected CI key, without changing protection settings.
    """
    from scripts.lib.dhcp.dhcp_access import (
        DHCP_CONFIG_FILE,
        DHCP_SSH_HOST,
        DHCP_SSH_KNOWN_HOSTS_FILE,
        DHCP_SSH_PRIVATE_KEY_FILE,
        DHCP_SSH_PUBLIC_KEY_FILE,
        DHCP_SSH_USER,
        DHCP_VLAN,
    )

    from .network_presence import NetworkVariable

    project = project_name(root)
    rules = bootstrap_rules(root)
    bindings = (
        *MINIMUM_BINDINGS,
        (CI_NAMESPACE, "env_var"),
        (REGISTRY_SECRET, "env_var"),
        (TOOLBOX_REPOSITORY, "env_var"),
        (TOOLBOX_BOOTSTRAP_IMAGE, "env_var"),
        (DHCP_SSH_HOST, "env_var"),
        (DHCP_SSH_USER, "env_var"),
        (DHCP_SSH_PRIVATE_KEY_FILE, "file"),
        (DHCP_SSH_PUBLIC_KEY_FILE, "file"),
        (DHCP_SSH_KNOWN_HOSTS_FILE, "file"),
        (DHCP_CONFIG_FILE, "env_var"),
        (NetworkVariable.VIP_FIRST_ADDRESS, "env_var"),
        (NetworkVariable.VIP_ADDRESS_COUNT, "env_var"),
        (NetworkVariable.INSTALL_LEASE_HEADROOM, "env_var"),
        (DHCP_VLAN, "env_var"),
    )
    rules.update(
        {ci_key(project, suffix): VariableRule(storage) for suffix, storage in bindings}
    )
    rules.update(
        {NETBOX_URL: VariableRule("env_var"), NETBOX_TOKEN: VariableRule("file")}
    )
    if environment.get("CLUSTER_ACTION") == "create":
        rules.update(
            dict.fromkeys(creation_limit_keys(project), VariableRule("env_var"))
        )
    return rules


def remaining_seconds(deadline: float) -> float:
    """Require a finite, unspent absolute monotonic budget.

    :param deadline: Existing operation deadline, never reset for a new read.
    :returns: Remaining seconds.
    :raises CiVariableError: The deadline is invalid or expired.
    """
    if (
        isinstance(deadline, bool)
        or not isinstance(deadline, (int, float))
        or not math.isfinite(deadline)
    ):
        raise CiVariableError((), Outcome.CONTRACT)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CiVariableError((), Outcome.TIMEOUT)
    return remaining


def owned_project_api(
    environment: Mapping[str, str], project: str, *, project_id: int | None = None
) -> GitLabProjectApi:
    """Bind the existing GitLab client using only this project's own GPAT.

    :param environment: Active native CI API origin, project ID and GPAT input.
    :param project: Canonical project name used to select its GPAT key.
    :param project_id: Explicit target for a configured dependent project read.
    :returns: Existing project-scoped API client; no request runs here.
    :raises CiVariableError: A binding or the own GPAT input is invalid.
    """
    key = ci_key(project, GPAT_SUFFIX)
    try:
        selected = required_positive_integer(environment, "CI_PROJECT_ID")
        return GitLabProjectApi(
            required_env(environment, "CI_API_V4_URL"),
            selected if project_id is None else project_id,
            required_env(environment, key),
        )
    except (GitLabApiError, OSError, TypeError, ValueError) as error:
        raise CiVariableError((key,), failure_outcome(error)) from None


def _verify_value(
    key: str, rule: VariableRule, active: str | None, reservation: Mapping[str, object]
) -> None:
    """Compare one native reservation with the actual injected input.

    :param key: Selected safe CI key name.
    :param rule: Registry storage and content policy.
    :param active: Actual environment text, or injected File path kept private.
    :param reservation: Own-project native metadata including private reserved value.
    :raises CiVariableError: Metadata, readability, content or equality differs.
    """
    value = reservation.get("value")
    if (
        reservation.get("key") != key
        or reservation.get("environment_scope") != "*"
        or reservation.get("variable_type") != rule.storage_type
        or not isinstance(value, str)
        or not isinstance(active, str)
    ):
        raise CiVariableError((key,))
    try:
        if rule.storage_type == "file":
            if active == "" and rule.allow_empty and value == "":
                content = b""
            else:
                path = Path(active)
                if not path.is_file():
                    raise CiVariableError((key,))
                with path.open("rb") as source:
                    content = source.read(RESPONSE_LIMIT + 1)
                if len(content) > RESPONSE_LIMIT:
                    raise CiVariableError((key,))
        else:
            content = active.encode("utf-8")
        if (not content.strip() and not rule.allow_empty) or not hmac.compare_digest(
            content, value.encode("utf-8")
        ):
            raise CiVariableError((key,))
    except (OSError, TypeError, ValueError):
        raise CiVariableError((key,)) from None


def verify_project_environment(
    root: Path,
    environment: Mapping[str, str],
    *,
    keys: Sequence[str] | None = None,
    unmasked_keys: Sequence[str] = (),
    deadline: float | None = None,
    state_ref_override: Callable[[GitLabProjectApi, str, str, float], None]
    | None = None,
) -> dict[str, object]:
    """Verify a selected active subset against live own-project reservations.

    The own GPAT reservation is always verified, including subset requests.
    Each verified key also rejects an intentionally wrong native storage type
    through the same receiving validator. Values and File paths never leave here.

    :param root: Checkout supplying the canonical registry and project identity.
    :param environment: Explicit active CI mapping; never mutated or persisted.
    :param keys: Caller-selected subset, or the complete action-specific set.
    :param unmasked_keys: Selected public inputs whose native masked flag must be false.
    :param deadline: Existing deadline; absent uses the configured verification duration.
    :param state_ref_override: Optional native proof of an isolated state selector.
    :returns: Key names with storage, equality and rejection-control outcomes only.
    :raises CiVariableError: Required input, native reservation or active delivery differs.
    """
    project = project_name(root)
    if deadline is None:
        deadline = time.monotonic() + required_positive_integer(
            environment, ci_key(project, "CI_VARIABLE_TIMEOUT_SECONDS")
        )
    remaining_seconds(deadline)
    rules = variable_rules(root, environment)
    gpat = ci_key(project, GPAT_SUFFIX)
    if isinstance(keys, (str, bytes)):
        raise CiVariableError(())
    selected = tuple(rules if keys is None else dict.fromkeys((*keys, gpat)))
    if isinstance(unmasked_keys, (str, bytes)) or any(
        key not in selected or key not in rules or rules[key].masked is not False
        for key in unmasked_keys
    ):
        raise CiVariableError(())
    if any(key not in rules for key in selected):
        raise CiVariableError(tuple(key for key in selected if key in rules))
    missing = tuple(
        key
        for key in selected
        if rules[key].required
        and (key not in environment or not isinstance(environment[key], str))
    )
    if missing:
        raise CiVariableError(missing)
    api = owned_project_api(environment, project)
    try:
        native = api.request("GET", "", deadline=deadline, max_attempts=3).data
        if not isinstance(native, Mapping) or native.get("id") != int(
            environment["CI_PROJECT_ID"]
        ):
            raise CiVariableError((gpat,))
        rows = api.collection("/variables", deadline=deadline, max_attempts=3)
    except GitLabApiError as error:
        raise CiVariableError((gpat,), failure_outcome(error)) from None
    proof: dict[str, object] = {}
    for key in selected:
        remaining_seconds(deadline)
        rule = rules[key]
        active = environment.get(key)
        if not rule.required and active is None:
            proof[key] = {"outcome": Outcome.OMITTED}
            continue
        reserved = [
            row
            for row in rows
            if row.get("key") == key and row.get("environment_scope") == "*"
        ]
        if len(reserved) != 1:
            raise CiVariableError((key,))
        if key in unmasked_keys and reserved[0].get("masked") is not False:
            raise CiVariableError((key,))
        default = reserved[0].get("value")
        if (
            key == STATE_REF_VARIABLE
            and state_ref_override is not None
            and isinstance(active, str)
            and isinstance(default, str)
            and active != default
        ):
            _verify_value(key, rule, default, reserved[0])
            state_ref_override(api, active, default, deadline)
            active = default
        _verify_value(key, rule, active, reserved[0])
        controls = (
            {
                **reserved[0],
                "variable_type": "file"
                if rule.storage_type == "env_var"
                else "env_var",
            },
            {**reserved[0], "value": str(reserved[0]["value"]) + "\0"},
        )
        for wrong in controls:
            try:
                _verify_value(key, rule, active, wrong)
            except CiVariableError:
                continue
            raise CiVariableError((key,))
        proof[key] = {
            "outcome": Outcome.VERIFIED,
            "storage_type": rule.storage_type,
            "denial_control": True,
        }
    return {"keys": proof}
