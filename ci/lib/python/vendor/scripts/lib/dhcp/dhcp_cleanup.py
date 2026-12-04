"""Capture and release ordinary DHCP leases for independently owned VM NICs.

The lifecycle owns VM selection and verified destruction. This module captures
the DHCP server's exact MAC/address/client-ID tuples before destruction and
releases only those tuples afterwards. The scheduled dangling-object pass in
scripts/lib/dangling_objects.py reads every pool lease with its hostname
through read_pool_leases, so it can attribute a lease to a cluster by the
installer's node names. It never writes configuration or the lease database;
an unexpected static binding remains a cleanup failure.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from ipaddress import IPv4Address, ip_address
from pathlib import Path
from typing import Final, Self, TypeVar
from uuid import UUID

from scripts.lib.k8s.cluster_network import fingerprint
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command

from .dhcp_access import COMMAND_TIMEOUT_SECONDS, DhcpAccess
from .dhcp_config import (
    DhcpConfigError,
    DhcpDnsmasqReader,
    DhcpPool,
    DhcpPoolSet,
    _normalize_mac,
    reader_for,
    select_pool,
)
from .dhcp_remote import ROOT_PREFIX, dhcp_identity, read_root_file, remote_output

RELEASE_TOOL: Final = "dhcp_release"
POOL_FIELDS: Final = (
    "vlan",
    "interface",
    "rangeStart",
    "rangeEnd",
    "netmask",
    "leaseTime",
    "gateway",
    "dnsServers",
)
LEASE_FIELD_COUNT: Final = 5
DUID_MARKER: Final = "duid"
# dnsmasq writes "*" for a client ID or hostname the client did not send.
MISSING_CLIENT_ID: Final = "*"
READBACK_POLL_SECONDS: Final = 1
READBACK_WAIT_SECONDS: Final = 10
GLOBAL_COMMAND_FAILURES: Final = frozenset((127, 255))
# The nil UUID names no VM. It binds a dangling cluster's lease whose VM Prism
# no longer shows, so capture_leases and release_leases can select it.
DELETED_VM_UUID: Final = str(UUID(int=0))


class DhcpCleanupError(RuntimeError):
    """Reject incomplete or ambiguous DHCP evidence without provider output."""


class LeaseProblem(StrEnum):
    """Identify a target whose cleanup cannot be accepted."""

    STATIC_BINDING = "static_binding_present"
    MULTIPLE_LEASES = "multiple_leases_for_owned_mac"
    ADDRESS_MISMATCH = "lease_address_differs_from_observed_vm"
    OUTSIDE_POOL = "lease_outside_selected_pool"
    LEASE_CHANGED = "lease_identity_changed"
    RELEASE_FAILED = "lease_release_failed"
    READBACK_FAILED = "lease_readback_failed"
    LEASE_REMAINS = "lease_remains"
    POOL_CHANGED = "selected_pool_changed"
    PREREQUISITE_FAILED = "release_prerequisite_failed"


@dataclass(frozen=True, slots=True)
class OwnedNic:
    """Identify a NIC selected by the existing Prism ownership verifier.

    :param vm_uuid: Original owning VM UUID.
    :param mac: MAC observed on that VM's selected-subnet NIC.
    :param observed_addresses: All IPv4 endpoints observed on that NIC, including
        any VIP. An empty tuple permits capture before Prism learns its address.
    """

    vm_uuid: str
    mac: str
    observed_addresses: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PoolLease:
    """One ordinary lease inside the selected pool, as the lease file shows it.

    :ivar mac: Lowercase client MAC.
    :ivar address: Leased IPv4 address.
    :ivar hostname: Hostname the client sent; None when dnsmasq wrote "*".
    """

    mac: str
    address: str
    hostname: str | None


@dataclass(frozen=True, slots=True)
class LeaseTarget:
    """Bind one ordinary lease to its independently selected VM NIC.

    :param vm_uuid: Original owning VM UUID.
    :param mac: Original NIC MAC.
    :param address: Actual IPv4 address from the DHCP lease file.
    :param client_id: Original DHCP client identifier; None means absent.
    """

    vm_uuid: str
    mac: str
    address: str
    client_id: str | None


@dataclass(frozen=True, slots=True)
class CleanupIssue:
    """Retain one bounded failure without raw command diagnostics.

    :param mac: Affected original MAC, or empty for a shared observation failure.
    :param code: Declared cleanup failure.
    """

    mac: str
    code: LeaseProblem


@dataclass(frozen=True, slots=True)
class LeaseCapture:
    """Retain observed lease identities as evidence, not allocation authority.

    :param host: Selected DHCP host.
    :param user: Selected DHCP login user.
    :param config_file: Explicit selected configuration path.
    :param lease_file: Explicit active DHCP lease path.
    :param pool: Independently read selected VLAN pool.
    :param nics: Original owned NIC identities.
    :param leases: Exact observed ordinary leases, excluding VIP-only endpoints.
    :param issues: Unsafe or unsupported selected bindings.
    :param config_sha256: Fingerprint of the captured configuration.
    :param lease_sha256: Fingerprint of the captured lease file.
    """

    host: str
    user: str
    config_file: str
    lease_file: str
    pool: DhcpPool | DhcpPoolSet
    nics: tuple[OwnedNic, ...]
    leases: tuple[LeaseTarget, ...]
    issues: tuple[CleanupIssue, ...]
    config_sha256: str
    lease_sha256: str

    def to_dict(self) -> dict[str, object]:
        """Return the allowlisted nonsecret capture for lifecycle evidence."""
        return {
            "host": self.host,
            "user": self.user,
            "configFile": self.config_file,
            "leaseFile": self.lease_file,
            "pool": self.pool.to_dict(),
            "nics": [asdict(nic) for nic in self.nics],
            "leases": [asdict(lease) for lease in self.leases],
            "issues": [asdict(issue) for issue in self.issues],
            "configSha256": self.config_sha256,
            "leaseSha256": self.lease_sha256,
        }

    @classmethod
    def from_dict(cls, document: object, *, nics: Sequence[OwnedNic]) -> Self:
        """Restore original evidence against separately verified NIC ownership.

        :param document: Original capture from retained, verified lifecycle state.
        :param nics: Original NICs from the lifecycle's verified Prism observation.
        :returns: Strictly restored capture with exactly the expected ownership.
        :raises DhcpCleanupError: Shape, identity or original ownership differs.
        """
        try:
            return _restore_capture(cls, document, _owned_nics(nics))
        except (KeyError, TypeError, ValueError):
            raise DhcpCleanupError("retained DHCP capture is invalid") from None


@dataclass(frozen=True, slots=True)
class LeaseCleanup:
    """Report independent release results without replacing the create result.

    :param before: Original capture.
    :param after: Fresh final capture, absent when final read-back failed.
    :param released: Exact leases whose release command succeeded.
    :param issues: Every observed failure, including final leftovers.
    """

    before: LeaseCapture
    after: LeaseCapture | None
    released: tuple[LeaseTarget, ...]
    issues: tuple[CleanupIssue, ...]

    @property
    def passed(self) -> bool:
        """Require a fresh empty selected lease set and zero cleanup issues."""
        return self.after is not None and not self.after.leases and not self.issues

    def to_dict(self) -> dict[str, object]:
        """Return lifecycle observations with honest failure and no-op status."""
        return {
            "status": "passed" if self.passed else "failed",
            "outcome": ("RELEASED" if self.released else "NO_OP")
            if self.passed
            else "INCOMPLETE",
            "before": self.before.to_dict(),
            "after": self.after.to_dict() if self.after is not None else None,
            "released": [asdict(lease) for lease in self.released],
            "issues": [asdict(issue) for issue in self.issues],
        }


Capture = TypeVar("Capture", bound=LeaseCapture)


def _record(value: object, names: Sequence[str]) -> Mapping[str, object]:
    """Require exactly the named fields in one retained evidence record.

    :param value: Decoded evidence object.
    :param names: Complete existing record field names.
    :returns: The original mapping after closed-field validation.
    :raises DhcpCleanupError: The object or its fields differ.
    """
    if not isinstance(value, Mapping) or set(value) != set(names):
        raise DhcpCleanupError("retained DHCP record fields differ")
    return value


def _text(value: object, *, empty: bool = False) -> str:
    """Require one evidence string without coercing another value type.

    :param value: Decoded evidence field.
    :param empty: Whether this existing field permits an empty string.
    :returns: The validated string.
    :raises DhcpCleanupError: The field is not a permitted string.
    """
    if not isinstance(value, str) or (not empty and not value):
        raise DhcpCleanupError("retained DHCP text field is invalid")
    return value


def _sequence(value: object) -> Sequence[object]:
    """Require an evidence array without accepting strings as sequences.

    :param value: Decoded evidence field.
    :returns: Original list or tuple.
    :raises DhcpCleanupError: The field is not an array.
    """
    if not isinstance(value, (list, tuple)):
        raise DhcpCleanupError("retained DHCP array field is invalid")
    return value


def _optional_address(value: object) -> IPv4Address | None:
    """Restore the existing pool's optional IPv4 fields.

    :param value: Pool address, with an empty string denoting absence.
    :returns: Parsed IPv4 address or None.
    :raises ValueError: A nonempty address is invalid.
    :raises DhcpCleanupError: The field is not a string.
    """
    text = _text(value, empty=True)
    return IPv4Address(text) if text else None


def _digest(value: object) -> str:
    """Require an exact lowercase SHA256 fingerprint.

    :param value: Captured fingerprint.
    :returns: Original canonical hexadecimal digest.
    :raises ValueError: Hexadecimal text is invalid.
    :raises DhcpCleanupError: Digest encoding or length differs.
    """
    text = _text(value)
    raw = bytes.fromhex(text)
    if len(raw) != hashlib.sha256().digest_size or raw.hex() != text:
        raise DhcpCleanupError("retained DHCP fingerprint is invalid")
    return text


def _restore_interval(document: object) -> DhcpPool:
    """Restore one interval from the original single-range evidence format."""
    raw = _record(document, POOL_FIELDS)
    vlan = raw["vlan"]
    if type(vlan) is not int:
        raise DhcpCleanupError("retained DHCP VLAN is invalid")
    return DhcpPool(
        vlan,
        _text(raw["interface"]),
        IPv4Address(_text(raw["rangeStart"])),
        IPv4Address(_text(raw["rangeEnd"])),
        _optional_address(raw["netmask"]),
        _text(raw["leaseTime"], empty=True),
        _optional_address(raw["gateway"]),
        tuple(IPv4Address(_text(item)) for item in _sequence(raw["dnsServers"])),
    )


def _restore_pool(document: object) -> DhcpPool | DhcpPoolSet:
    """Restore retained evidence and verify all intervals before a release."""
    if not isinstance(document, Mapping) or "ranges" not in document:
        return _restore_interval(document)
    raw = _record(document, (*POOL_FIELDS, "ranges"))
    primary = _restore_interval({key: raw[key] for key in POOL_FIELDS})
    ranges = tuple(_restore_interval(item) for item in _sequence(raw["ranges"]))
    try:
        pool = select_pool(ranges, primary.vlan)
    except DhcpConfigError as error:
        raise DhcpCleanupError("retained DHCP ranges are inconsistent") from error
    if (
        not isinstance(pool, DhcpPoolSet)
        or pool.ranges != ranges
        or pool.ranges[0] != primary
    ):
        raise DhcpCleanupError("retained DHCP ranges do not match their pool")
    return pool


def _restore_capture(
    capture_type: type[Capture], document: object, nics: tuple[OwnedNic, ...]
) -> Capture:
    """Restore the capture's closed fields and independently bound NIC set.

    :param capture_type: Capture class returned by the public class method.
    :param document: Original retained evidence, verified by the lifecycle owner.
    :param nics: Separately verified canonical NIC ownership.
    :returns: A complete capture whose leases belong to those exact NICs.
    :raises DhcpCleanupError: Evidence shape or NIC ownership differs.
    :raises ValueError: A retained address, enum or identifier is invalid.
    """
    record = _record(
        document,
        (
            "host",
            "user",
            "configFile",
            "leaseFile",
            "pool",
            "nics",
            "leases",
            "issues",
            "configSha256",
            "leaseSha256",
        ),
    )
    observed = []
    for value in _sequence(record["nics"]):
        nic = _record(value, ("vm_uuid", "mac", "observed_addresses"))
        observed.append(
            OwnedNic(
                _text(nic["vm_uuid"]),
                _text(nic["mac"]),
                tuple(_text(item) for item in _sequence(nic["observed_addresses"])),
            )
        )
    expected = {nic.mac: nic for nic in nics}
    if {nic.mac: nic for nic in _owned_nics(observed)} != expected:
        raise DhcpCleanupError("retained DHCP NIC ownership differs")
    pool = _restore_pool(record["pool"])
    leases = []
    for value in _sequence(record["leases"]):
        lease = _record(value, ("vm_uuid", "mac", "address", "client_id"))
        mac = _normalize_mac(_text(lease["mac"]))
        vm_uuid = str(UUID(_text(lease["vm_uuid"])))
        address = str(IPv4Address(_text(lease["address"])))
        client = lease["client_id"]
        client_id = None if client is None else _text(client)
        if (
            mac not in expected
            or expected[mac].vm_uuid != vm_uuid
            or client_id == MISSING_CLIENT_ID
        ):
            raise DhcpCleanupError("retained DHCP lease ownership differs")
        leases.append(LeaseTarget(vm_uuid, mac, address, client_id))
    issues = []
    for value in _sequence(record["issues"]):
        issue = _record(value, ("mac", "code"))
        mac = _normalize_mac(_text(issue["mac"]))
        if mac not in expected:
            raise DhcpCleanupError("retained DHCP issue ownership differs")
        issues.append(CleanupIssue(mac, LeaseProblem(_text(issue["code"]))))
    return capture_type(
        _text(record["host"]),
        _text(record["user"]),
        _text(record["configFile"]),
        _text(record["leaseFile"]),
        pool,
        nics,
        tuple(leases),
        tuple(issues),
        _digest(record["configSha256"]),
        _digest(record["leaseSha256"]),
    )


def _owned_nics(nics: Sequence[OwnedNic]) -> tuple[OwnedNic, ...]:
    """Normalize explicit NIC observations and reject ambiguous ownership.

    :param nics: NICs supplied by the existing Prism ownership verifier.
    :returns: Canonical UUID, MAC and IPv4 observations.
    :raises DhcpCleanupError: NIC ownership is duplicated.
    :raises ValueError: A supplied identifier is invalid.
    """
    selected = tuple(
        OwnedNic(
            str(UUID(nic.vm_uuid)),
            _normalize_mac(nic.mac),
            tuple(sorted({str(IPv4Address(item)) for item in nic.observed_addresses})),
        )
        for nic in nics
    )
    if len({nic.mac for nic in selected}) != len(selected):
        raise DhcpCleanupError("owned NIC MAC identities are duplicated")
    return selected


def _lease_records(
    text: str,
) -> tuple[tuple[str, IPv4Address, str | None, str | None], ...]:
    """Parse every ordinary IPv4 record of a dnsmasq lease file.

    :param text: Fresh dnsmasq lease-file contents.
    :returns: Lowercase MAC, address, hostname and client ID per record; an
        absent hostname or client ID is None.
    :raises DhcpCleanupError: Lease-file evidence is malformed or invalid.
    """
    records = []
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0] == DUID_MARKER:
            continue
        if len(fields) != LEASE_FIELD_COUNT:
            raise DhcpCleanupError("DHCP lease file contains a malformed record")
        try:
            expiry = int(fields[0])
            address = ip_address(fields[2])
        except ValueError:
            raise DhcpCleanupError(
                "DHCP lease file contains an invalid record"
            ) from None
        if expiry < 0:
            raise DhcpCleanupError("DHCP lease file contains a negative expiry")
        if isinstance(address, IPv4Address):
            records.append(
                (
                    fields[1].lower(),
                    address,
                    None if fields[3] == MISSING_CLIENT_ID else fields[3],
                    None if fields[4] == MISSING_CLIENT_ID else fields[4],
                )
            )
    return tuple(records)


def _selected_leases(text: str, nics: Sequence[OwnedNic]) -> tuple[LeaseTarget, ...]:
    """Parse IPv4 records while preserving each selected client's identifier.

    :param text: Fresh dnsmasq lease-file contents.
    :param nics: Normalized independently selected NICs.
    :returns: Only matching ordinary IPv4 leases, with their actual client IDs.
    :raises DhcpCleanupError: Lease-file evidence is malformed or invalid.
    """
    owners = {nic.mac: nic.vm_uuid for nic in nics}
    return tuple(
        LeaseTarget(owners[mac], mac, str(address), client_id)
        for mac, address, _hostname, client_id in _lease_records(text)
        if mac in owners
    )


def _selected_pool(
    config: str, vlan: int
) -> tuple[DhcpDnsmasqReader, DhcpPool | DhcpPoolSet]:
    """Read the disjoint DHCP intervals served on the selected VLAN.

    :param config: Fresh DHCP configuration text.
    :param vlan: Existing selected VLAN.
    :returns: The configuration reader and the selected pool.
    :raises DhcpCleanupError: The adapter is not dnsmasq or the pool is ambiguous.
    :raises ValueError: The selected configuration is invalid.
    """
    reader = reader_for(config)
    if not isinstance(reader, DhcpDnsmasqReader):
        raise DhcpCleanupError("ordinary lease cleanup requires the dnsmasq adapter")
    try:
        pool = select_pool(reader.read_pool(), vlan)
    except DhcpConfigError as error:
        raise DhcpCleanupError(
            "selected DHCP pool or interface is ambiguous"
        ) from error
    if pool is None or not pool.interface:
        raise DhcpCleanupError("selected DHCP pool or interface is ambiguous")
    return reader, pool


def read_pool_leases(
    access: DhcpAccess,
    *,
    config_file: str,
    lease_file: str,
    vlan: int,
    timeout: int = COMMAND_TIMEOUT_SECONDS,
    execute: NativeRunner = run_command,
) -> tuple[PoolLease, ...]:
    """Read every ordinary lease inside the selected pool, without writes.

    :param access: Existing dedicated DHCP SSH access settings.
    :param config_file: Caller-selected active configuration path.
    :param lease_file: Caller-selected active lease-file path.
    :param vlan: Existing selected VLAN value.
    :param timeout: Total read budget in seconds.
    :param execute: Existing bounded native runner or supplied verification runner.
    :returns: The pool's leases in lease-file order.
    :raises DhcpCleanupError: Pool or lease evidence is incomplete.
    :raises OSError: Dedicated temporary key materialization fails.
    :raises RuntimeError: A native read fails.
    :raises ValueError: The selected configuration is invalid.
    """
    return read_pool_usage(
        access,
        config_file=config_file,
        lease_file=lease_file,
        vlan=vlan,
        timeout=timeout,
        execute=execute,
    )[1]


def read_pool_usage(
    access: DhcpAccess,
    *,
    config_file: str,
    lease_file: str,
    vlan: int,
    timeout: int = COMMAND_TIMEOUT_SECONDS,
    execute: NativeRunner = run_command,
) -> tuple[DhcpPool | DhcpPoolSet, tuple[PoolLease, ...]]:
    """Return the native pool and its leases from the same bounded DHCP read."""
    deadline = time.monotonic() + timeout
    with dhcp_identity(access, "dhcp-pool-") as identity:
        config = read_root_file(access, identity, config_file, execute, deadline)
        text = read_root_file(access, identity, lease_file, execute, deadline)
    _reader, pool = _selected_pool(config, vlan)
    return pool, tuple(
        PoolLease(mac, str(address), hostname)
        for mac, address, hostname, _client_id in _lease_records(text)
        if pool.contains(address)
    )


def _release_tool(
    access: DhcpAccess, identity: Path, execute: NativeRunner, deadline: float
) -> str:
    """Resolve the installed release command without sending a release packet.

    :param access: Existing dedicated server access.
    :param identity: Invocation-owned dedicated key copy.
    :param execute: Existing bounded native runner.
    :param deadline: Absolute monotonic operation deadline.
    :returns: Actual executable path resolved on the DHCP host's sudo PATH.
    :raises DhcpCleanupError: The tool path is incomplete.
    :raises RuntimeError: Tool discovery or server access fails.
    """
    result = remote_output(
        access,
        identity,
        (*ROOT_PREFIX, "sh", "-c", "command -v " + RELEASE_TOOL),
        execute,
        deadline,
    ).splitlines()
    if len(result) != 1 or not result[0].startswith("/"):
        raise DhcpCleanupError("DHCP release tool discovery is incomplete")
    return result[0]


def check_release_tool(
    access: DhcpAccess,
    *,
    lease_file: str | None = None,
    timeout: int = COMMAND_TIMEOUT_SECONDS,
    execute: NativeRunner = run_command,
) -> str:
    """Check the host release tool and optional explicit lease-file readiness.

    :param access: Existing dedicated DHCP SSH access settings.
    :param lease_file: Explicit active lease-file binding to read before allocation.
    :param timeout: Total read-only preflight budget in seconds.
    :param execute: Existing bounded native runner or verification runner.
    :returns: Installed executable path; this sends no DHCP packets.
    :raises DhcpCleanupError: Tool read-back is incomplete.
    :raises OSError: Dedicated temporary key materialization fails.
    :raises RuntimeError: Tool discovery or server access fails.
    """
    if lease_file is not None:
        _text(lease_file)
    deadline = time.monotonic() + timeout
    with dhcp_identity(access, "dhcp-preflight-") as identity:
        tool = _release_tool(access, identity, execute, deadline)
        if lease_file is not None:
            read_root_file(access, identity, lease_file, execute, deadline)
        return tool


def _capture(
    access: DhcpAccess,
    identity: Path,
    config_file: str,
    lease_file: str,
    vlan: int,
    nics: tuple[OwnedNic, ...],
    execute: NativeRunner,
    deadline: float,
) -> LeaseCapture:
    """Read selected pool, static bindings and ordinary leases without writes.

    :param access: Existing dedicated DHCP server access.
    :param identity: Invocation-owned dedicated key copy.
    :param config_file: Explicit selected configuration path.
    :param lease_file: Explicit active lease-file path.
    :param vlan: Existing selected VLAN.
    :param nics: Normalized independently selected NICs.
    :param execute: Existing bounded native runner.
    :param deadline: Absolute monotonic deadline for all reads.
    :returns: Exact lease tuples, pool identity and per-NIC conflicts.
    :raises DhcpCleanupError: The server or pool observations are incomplete.
    :raises RuntimeError: A native read fails.
    :raises ValueError: The selected configuration is invalid.
    """
    config = read_root_file(access, identity, config_file, execute, deadline)
    text = read_root_file(access, identity, lease_file, execute, deadline)
    reader, pool = _selected_pool(config, vlan)
    leases = _selected_leases(text, nics)
    issues = []
    static = reader.read_lease()
    for nic in nics:
        if any(binding.mac == nic.mac for binding in static):
            issues.append(CleanupIssue(nic.mac, LeaseProblem.STATIC_BINDING))
        present = tuple(lease for lease in leases if lease.mac == nic.mac)
        if len(present) > 1:
            issues.append(CleanupIssue(nic.mac, LeaseProblem.MULTIPLE_LEASES))
        for lease in present:
            if nic.observed_addresses and lease.address not in nic.observed_addresses:
                issues.append(CleanupIssue(nic.mac, LeaseProblem.ADDRESS_MISMATCH))
            if not pool.contains(IPv4Address(lease.address)):
                issues.append(CleanupIssue(nic.mac, LeaseProblem.OUTSIDE_POOL))
    return LeaseCapture(
        access.host,
        access.user,
        config_file,
        lease_file,
        pool,
        nics,
        leases,
        tuple(issues),
        fingerprint(config),
        fingerprint(text),
    )


def capture_leases(
    access: DhcpAccess,
    *,
    config_file: str,
    lease_file: str,
    vlan: int,
    nics: Sequence[OwnedNic],
    timeout: int = COMMAND_TIMEOUT_SECONDS,
    execute: NativeRunner = run_command,
) -> LeaseCapture:
    """Capture exact ordinary leases before the lifecycle destroys owned VMs.

    :param access: Existing dedicated DHCP SSH access settings.
    :param config_file: Caller-selected active configuration path.
    :param lease_file: Caller-selected active lease-file path, never a guessed default.
    :param vlan: Existing selected VLAN value.
    :param nics: NIC identities independently selected from Prism ownership.
    :param timeout: Total capture budget in seconds.
    :param execute: Existing bounded native runner or supplied verification runner.
    :returns: Exact ordinary leases and every selected binding conflict.
    :raises DhcpCleanupError: Pool or server evidence is incomplete.
    :raises OSError: Dedicated temporary key materialization fails.
    :raises RuntimeError: A native read fails.
    :raises ValueError: Caller NIC identities are invalid.
    """
    selected = _owned_nics(nics)
    deadline = time.monotonic() + timeout
    with dhcp_identity(access, "dhcp-capture-") as identity:
        return _capture(
            access, identity, config_file, lease_file, vlan, selected, execute, deadline
        )


def release_leases(
    access: DhcpAccess,
    before: LeaseCapture,
    *,
    timeout: int = COMMAND_TIMEOUT_SECONDS,
    execute: NativeRunner = run_command,
) -> LeaseCleanup:
    """Release captured leases after the lifecycle verifies owned VM absence.

    The caller must first prove that the original VMs and provisioning activity
    are absent. This DHCP adapter does not select or destroy VMs. A changed lease
    identity is preserved; failures do not prevent other safe targets' release.

    :param access: The same dedicated server access used for the original capture.
    :param before: Exact lease capture taken before verified VM destruction.
    :param timeout: Independent cleanup budget in seconds.
    :param execute: Existing bounded native runner or supplied verification runner.
    :returns: Fresh final lease observation, release results and all failures.
    :raises DhcpCleanupError: The selected server differs from the capture.
    :raises OSError: Dedicated temporary key materialization fails.
    """
    if (access.host, access.user) != (before.host, before.user):
        raise DhcpCleanupError("DHCP release server differs from original capture")
    deadline = time.monotonic() + timeout
    issues = list(before.issues)
    released = []
    attempted_macs: set[str] = set()
    after = None
    with dhcp_identity(access, "dhcp-release-") as identity:
        if before.leases:
            try:
                release_tool = _release_tool(access, identity, execute, deadline)
            except (OSError, RuntimeError, ValueError):
                issues.append(CleanupIssue("", LeaseProblem.PREREQUISITE_FAILED))
                return LeaseCleanup(before, None, (), tuple(dict.fromkeys(issues)))
        else:
            release_tool = RELEASE_TOOL
        for target in before.leases:
            if target.mac in attempted_macs:
                continue
            if any(issue.mac == target.mac for issue in before.issues):
                continue
            try:
                current = _capture(
                    access,
                    identity,
                    before.config_file,
                    before.lease_file,
                    before.pool.vlan,
                    before.nics,
                    execute,
                    deadline,
                )
            except (OSError, RuntimeError, ValueError):
                issues.append(CleanupIssue("", LeaseProblem.READBACK_FAILED))
                return LeaseCleanup(
                    before, None, tuple(released), tuple(dict.fromkeys(issues))
                )
            try:
                drift = tuple(
                    issue for issue in current.issues if issue.mac == target.mac
                )
                if drift:
                    issues.extend(drift)
                    continue
                same_mac = tuple(
                    lease for lease in current.leases if lease.mac == target.mac
                )
                if not same_mac:
                    continue
                if same_mac != (target,) or current.pool != before.pool:
                    issues.append(CleanupIssue(target.mac, LeaseProblem.LEASE_CHANGED))
                    continue
                arguments = [
                    *ROOT_PREFIX,
                    release_tool,
                    before.pool.interface,
                    target.address,
                    target.mac,
                ]
                if target.client_id is not None:
                    arguments.append(target.client_id)
                attempted_macs.add(target.mac)
                remote_output(access, identity, arguments, execute, deadline)
                released.append(target)
            except NativeCommandError as error:
                issues.append(CleanupIssue(target.mac, LeaseProblem.RELEASE_FAILED))
                if error.returncode in GLOBAL_COMMAND_FAILURES:
                    return LeaseCleanup(
                        before, None, tuple(released), tuple(dict.fromkeys(issues))
                    )
            except (OSError, RuntimeError, ValueError):
                issues.append(CleanupIssue(target.mac, LeaseProblem.RELEASE_FAILED))
        try:
            poll_deadline = min(deadline, time.monotonic() + READBACK_WAIT_SECONDS)
            released_macs = {target.mac for target in released}
            while True:
                after = _capture(
                    access,
                    identity,
                    before.config_file,
                    before.lease_file,
                    before.pool.vlan,
                    before.nics,
                    execute,
                    deadline,
                )
                waiting = {lease.mac for lease in after.leases} & released_macs
                remaining = poll_deadline - time.monotonic()
                if (
                    not waiting
                    or remaining <= 0
                    or after.issues
                    or after.pool != before.pool
                ):
                    break
                time.sleep(min(READBACK_POLL_SECONDS, remaining))
            issues.extend(after.issues)
            if after.pool != before.pool:
                issues.append(CleanupIssue("", LeaseProblem.POOL_CHANGED))
            issues.extend(
                CleanupIssue(lease.mac, LeaseProblem.LEASE_REMAINS)
                for lease in after.leases
            )
        except (OSError, RuntimeError, ValueError):
            issues.append(CleanupIssue("", LeaseProblem.READBACK_FAILED))
    return LeaseCleanup(before, after, tuple(released), tuple(dict.fromkeys(issues)))
