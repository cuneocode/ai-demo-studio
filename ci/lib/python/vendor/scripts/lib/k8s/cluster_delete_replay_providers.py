"""Fresh provider and DHCP reads for an authenticated completed delete.

The lifecycle authenticates the prior native receipt and historical manifest.
This adapter reuses their original identity without recreating retained state,
invoking the installer, releasing a lease, or changing the cluster book.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Final

from scripts.lib.dhcp.dhcp_access import (
    DHCP_LEASE_FILE,
    access_from_environment,
    preflight_from,
)
from scripts.lib.dhcp.dhcp_cleanup import (
    LeaseCapture,
    LeaseCleanup,
    OwnedNic,
    capture_leases,
)
from scripts.lib.k8s.cluster_state.contracts import StateError
from scripts.lib.k8s.cluster_state.workspace import INSTALLER_INFRA_ID_KEYS
from scripts.lib.nutanix.prism_connection import PrismEnvironment
from scripts.lib.project_config import (
    ci_key,
    project_name,
    required_env,
    required_positive_integer,
)
from scripts.lib.provider_timing import CALL_SECONDS, provider_phase
from scripts.lib.smoke.cluster_smoke import read_provider_absence

DHCP_CLEANUP: Final = "dhcpCleanup"
PRISM_CENTRAL: Final = "prismCentral"
PRISM_ELEMENT: Final = "prismElement"
PRISM_PHASE: Final = "cluster.destroy.replay.prism"
DHCP_PHASE: Final = "cluster.destroy.replay.dhcp"
PRISM_READ: Final = "prism.provider-absence-shell"


def _original_capture(observation: Mapping[str, object]) -> LeaseCapture:
    """Restore exact NIC and tuple evidence from the authenticated native receipt."""
    cleanup = observation.get(DHCP_CLEANUP)
    if not isinstance(cleanup, Mapping) or (
        cleanup.get("status") != "passed" or cleanup.get("issues") != []
    ):
        raise StateError("completed deletion DHCP proof is unavailable")
    before = cleanup.get("before")
    if not isinstance(before, Mapping) or not isinstance(before.get("nics"), list):
        raise StateError("completed deletion DHCP ownership is unavailable")
    try:
        nics = tuple(
            OwnedNic(nic["vm_uuid"], nic["mac"], tuple(nic["observed_addresses"]))
            for nic in before["nics"]
        )
        original = LeaseCapture.from_dict(before, nics=nics)
        after = LeaseCapture.from_dict(cleanup.get("after"), nics=nics)
    except (KeyError, TypeError, ValueError, RuntimeError):
        raise StateError("completed deletion DHCP ownership is invalid") from None
    if (
        original.issues
        or after.issues
        or after.leases
        or (original.host, original.user, original.config_file, original.lease_file)
        != (after.host, after.user, after.config_file, after.lease_file)
        or original.pool != after.pool
    ):
        raise StateError("completed deletion DHCP final absence is invalid")
    return original


def replay_provider_absence(
    arguments, environment, resolved, prior_observation, deadline, *, execute
):
    """Verify the same completed generation using fresh, read-only provider calls.

    :param arguments: Current native lifecycle arguments and diagnostic owner.
    :param environment: Existing selected provider and dedicated DHCP bindings.
    :param resolved: Current caller input bound to the original target.
    :param prior_observation: Authenticated native deletion observation, enriched
        with the historical manifest's verified Prism target by the lifecycle.
    :param deadline: Existing absolute monotonic deletion deadline.
    :param execute: Caller-owned command runner that records native diagnostics.
    :returns: Fresh complete provider absence and zero-write DHCP NO_OP evidence.
    :raises StateError: Original target differs or any owned resource remains.
    """
    central = {
        "address": resolved["PRISM_CENTRAL_ADDRESS"],
        "port": resolved["PRISM_CENTRAL_PORT"],
    }
    element = {
        "address": resolved["PRISM_ELEMENT_ADDRESS"],
        "port": resolved["PRISM_ELEMENT_PORT"],
        "uuid": resolved["PRISM_ELEMENT_UUID"],
    }
    infrastructure = prior_observation.get("infrastructureID")
    if (
        not isinstance(infrastructure, str)
        or not infrastructure
        or prior_observation.get(PRISM_CENTRAL) != central
        or prior_observation.get(PRISM_ELEMENT) != element
    ):
        raise StateError(
            "completed deletion requires its verified original Prism target"
        )
    original = _original_capture(prior_observation)
    project = project_name(arguments.root)
    access = access_from_environment(environment, project)
    preflight = preflight_from(environment, project, resolved)
    lease_file = required_env(environment, ci_key(project, DHCP_LEASE_FILE))
    if (access.host, access.user, preflight.config_file, lease_file) != (
        original.host,
        original.user,
        original.config_file,
        original.lease_file,
    ) or preflight.vlan != original.pool.vlan:
        raise StateError("completed deletion requires its original DHCP target")
    with provider_phase(PRISM_PHASE, deadline=deadline) as phase:
        # The unchanged native verifier can read multiple pages and endpoints.
        # Its existing private read CLI caps every request through a scoped
        # environment override. The shell timing is not per-HTTP timing.
        timeout_key = ci_key(project, PrismEnvironment.TIMEOUT)
        call_timeout = min(
            required_positive_integer(environment, timeout_key), CALL_SECONDS
        )
        with phase.call(PRISM_READ, phase.deadline) as call:
            proof = read_provider_absence(
                arguments.root,
                resolved,
                {INSTALLER_INFRA_ID_KEYS[0]: infrastructure},
                infrastructure,
                timeout=call.seconds,
                execute=execute,
                temporary_paths=getattr(arguments, "smoke_temporary", None),
                call_timeout=call_timeout,
            )
    with provider_phase(DHCP_PHASE, deadline=deadline) as phase:
        current = capture_leases(
            access,
            config_file=preflight.config_file,
            lease_file=lease_file,
            vlan=preflight.vlan,
            nics=original.nics,
            timeout=int(phase.deadline - time.monotonic()),
            execute=execute,
        )
    if current.pool != original.pool or current.leases or current.issues:
        raise StateError("completed deletion DHCP absence is incomplete or changed")
    cleanup = LeaseCleanup(current, current, (), ())
    return {
        **proof,
        PRISM_CENTRAL: central,
        PRISM_ELEMENT: element,
        "originalSourceCommit": prior_observation["originalSourceCommit"],
        DHCP_CLEANUP: cleanup.to_dict(),
    }
