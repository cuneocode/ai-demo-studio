"""Read and change DHCP server configuration through one locked interface.

DhcpConfigReader and DhcpConfigWriter are the operations k8s-deployer needs
from a DHCP server's configuration: read_lease, read_pool, add_lease,
remove_lease, update_lease, add_pool and delete_pool. DhcpDnsmasqReader and
DhcpDnsmasqWriter implement them for dnsmasq, the server on the current DHCP
host. reader_for() detects the format from the file text. Another DHCP server
adds one reader/writer pair to FORMATS; tests/unit/test_dhcp_config.py pins
the interface every pair must implement.

Readers and writers work on configuration text only; callers read the file
from, and write it to, the DHCP host. check_block() is the pre-flight check:
the VLAN and file we indicate must serve the spec's machine network with DHCP
before an OpenShift install starts.
"""

import ipaddress
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Final

from jsonschema import Draft202012Validator

POOL_SCHEMA: Final = (
    Path(__file__).resolve().parents[3] / "schemas/configuration/dhcp-pool.schema.json"
)
MAC_PATTERN: Final = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}")
HOSTNAME_PATTERN: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# dnsmasq keys this project reads or writes.
DNSMASQ_KEYS: Final = frozenset(("dhcp-range", "dhcp-host", "dhcp-option", "interface"))
# Tag the current host gives each VLAN pool, e.g. set:vlan<N>.
DNSMASQ_VLAN_TAG: Final = "vlan"
DNSMASQ_SET: Final = "set:"
DNSMASQ_TAG: Final = "tag:"
DNSMASQ_ROUTER: Final = "option:router"
DNSMASQ_DNS: Final = "option:dns-server"

IPv4 = ipaddress.IPv4Address


class DhcpConfigError(ValueError):
    """Report an invalid pool spec, lease or configuration conflict."""


@dataclass(frozen=True, slots=True)
class DhcpLease:
    """One static lease: a MAC address bound to one IPv4 address."""

    mac: str
    ip: IPv4
    hostname: str
    tag: str


@dataclass(frozen=True, slots=True)
class DhcpPool:
    """One dynamic address range served on one VLAN."""

    vlan: int
    interface: str
    start: IPv4
    end: IPv4
    netmask: IPv4 | None
    lease_time: str
    gateway: IPv4 | None
    dns_servers: tuple[IPv4, ...]

    @property
    def ranges(self) -> tuple["DhcpPool", ...]:
        """Expose this interval through the shared selected-pool interface."""
        return (self,)

    @property
    def address_count(self) -> int:
        """Return the number of dynamic addresses in this interval."""
        return int(self.end) - int(self.start) + 1

    def contains(self, address: IPv4) -> bool:
        """Return whether DHCP may hand out this address from the range."""
        return self.start <= address <= self.end

    def overlaps(self, first: IPv4, last: IPv4) -> bool:
        """Return whether this interval intersects the indicated address range."""
        return self.start <= last and first <= self.end

    def in_network(self, network: ipaddress.IPv4Network) -> bool:
        """Check both interval endpoints against an independently selected network."""
        return self.start in network and self.end in network

    def to_dict(self) -> dict[str, object]:
        """Return the pool as evidence."""
        return {
            "vlan": self.vlan,
            "interface": self.interface,
            "rangeStart": str(self.start),
            "rangeEnd": str(self.end),
            "netmask": str(self.netmask) if self.netmask else "",
            "leaseTime": self.lease_time,
            "gateway": str(self.gateway) if self.gateway else "",
            "dnsServers": [str(server) for server in self.dns_servers],
        }


@dataclass(frozen=True, slots=True)
class DhcpPoolSet:
    """Disjoint intervals serving one selected VLAN, interface and IPv4 network."""

    ranges: tuple[DhcpPool, ...]

    @property
    def vlan(self) -> int:
        """Return the common selected VLAN."""
        return self.ranges[0].vlan

    @property
    def interface(self) -> str:
        """Return the common serving interface."""
        return self.ranges[0].interface

    @property
    def gateway(self) -> IPv4 | None:
        """Return the common DHCP router option."""
        return self.ranges[0].gateway

    @property
    def address_count(self) -> int:
        """Count only the disjoint dynamic intervals, excluding gaps."""
        return sum(pool.address_count for pool in self.ranges)

    def contains(self, address: IPv4) -> bool:
        """Return whether any interval may supply this address."""
        return any(pool.contains(address) for pool in self.ranges)

    def overlaps(self, first: IPv4, last: IPv4) -> bool:
        """Return whether any dynamic interval intersects the indicated range."""
        return any(pool.overlaps(first, last) for pool in self.ranges)

    def in_network(self, network: ipaddress.IPv4Network) -> bool:
        """Require every interval to lie inside the selected machine network."""
        return all(pool.in_network(network) for pool in self.ranges)

    def to_dict(self) -> dict[str, object]:
        """Preserve the first interval's fields and include every observed interval."""
        return {
            **self.ranges[0].to_dict(),
            "ranges": [pool.to_dict() for pool in self.ranges],
        }


def select_pool(pools: Sequence[DhcpPool], vlan: int) -> DhcpPool | DhcpPoolSet | None:
    """Select one VLAN's coherent disjoint ranges, preserving single-range callers.

    :param pools: All intervals parsed from the selected DHCP configuration.
    :param vlan: Operator-selected VLAN.
    :returns: The original single interval, a validated interval set, or no match.
    :raises DhcpConfigError: Selected intervals overlap or disagree on their
        serving interface, IPv4 network or gateway.
    """
    selected = tuple(
        sorted(
            (pool for pool in pools if pool.vlan == vlan),
            key=lambda pool: (pool.start, pool.end),
        )
    )
    if not selected:
        return None
    if len(selected) == 1:
        return selected[0]
    first = selected[0]
    if not first.interface or first.netmask is None:
        raise DhcpConfigError("selected DHCP ranges need one interface and netmask")
    try:
        network = ipaddress.IPv4Network(f"{first.start}/{first.netmask}", strict=False)
    except ValueError as error:
        raise DhcpConfigError("selected DHCP ranges have an invalid netmask") from error
    previous = None
    for pool in selected:
        if (
            pool.interface != first.interface
            or pool.gateway != first.gateway
            or pool.netmask != first.netmask
            or pool.start > pool.end
            or not pool.in_network(network)
        ):
            raise DhcpConfigError("selected DHCP ranges disagree on their network")
        if previous is not None and pool.start <= previous.end:
            raise DhcpConfigError("selected DHCP ranges overlap")
        previous = pool
    return DhcpPoolSet(selected)


@dataclass(frozen=True, slots=True)
class DhcpPoolSpec:
    """A pool spec after schema and address validation."""

    vlan: int
    cidr: ipaddress.IPv4Network
    gateway: IPv4
    interface: str
    start: IPv4 | None
    end: IPv4 | None
    lease_time: str
    dns_servers: tuple[IPv4, ...]


def validate_pool_spec(spec: Mapping[str, object]) -> DhcpPoolSpec:
    """Validate a pool spec against dhcp-pool.schema.json and its addresses.

    :param spec: Pool spec document.
    :returns: Typed spec.
    :raises DhcpConfigError: The spec breaks the schema, or the gateway or
        range lies outside the block, or the gateway lies inside the range.
    """
    schema = json.loads(POOL_SCHEMA.read_text(encoding="utf-8"))
    validator = Draft202012Validator(
        schema, format_checker=Draft202012Validator.FORMAT_CHECKER
    )
    errors = sorted(
        validator.iter_errors(dict(spec)), key=lambda error: list(error.path)
    )
    if errors:
        raise DhcpConfigError("pool spec is invalid: " + errors[0].message)
    try:
        cidr = ipaddress.IPv4Network(str(spec["cidr"]), strict=True)
    except ValueError as error:
        raise DhcpConfigError("pool cidr has host bits set or is invalid") from error
    gateway = IPv4(str(spec["gateway"]))
    start = IPv4(str(spec["rangeStart"])) if "rangeStart" in spec else None
    end = IPv4(str(spec["rangeEnd"])) if "rangeEnd" in spec else None
    if gateway not in cidr:
        raise DhcpConfigError("pool gateway is outside the block")
    if start is not None and end is not None:
        if start not in cidr or end not in cidr or start > end:
            raise DhcpConfigError("pool range must lie inside the block, start first")
        if start <= gateway <= end:
            raise DhcpConfigError("pool gateway is inside the dynamic range")
    servers = spec.get("dnsServers", [])
    return DhcpPoolSpec(
        vlan=int(str(spec["vlan"])),
        cidr=cidr,
        gateway=gateway,
        interface=str(spec.get("interface", "")),
        start=start,
        end=end,
        lease_time=str(spec.get("leaseTime", "")),
        dns_servers=tuple(
            IPv4(str(item)) for item in (servers if isinstance(servers, list) else [])
        ),
    )


class DhcpConfigReader(ABC):
    """Read leases and pools from one DHCP server's configuration text."""

    format_name: ClassVar[str]
    service: ClassVar[str]

    def __init__(self, text: str) -> None:
        """Hold the configuration text."""
        self.text = text

    @classmethod
    @abstractmethod
    def detect(cls, text: str) -> bool:
        """Return whether the text is this server's configuration format."""

    @abstractmethod
    def read_lease(self) -> tuple[DhcpLease, ...]:
        """Return every static lease in the text."""

    @abstractmethod
    def read_pool(self) -> tuple[DhcpPool, ...]:
        """Return every VLAN pool in the text."""


class DhcpConfigWriter(ABC):
    """Change leases and pools in one DHCP server's configuration text.

    Each method returns the new text and keeps it in self.text. A call that
    finds the requested state already present returns the text unchanged.
    """

    format_name: ClassVar[str]

    def __init__(self, text: str) -> None:
        """Hold the configuration text."""
        self.text = text

    @abstractmethod
    def add_lease(
        self, mac: str, ip: str, hostname: str = "", vlan: int | None = None
    ) -> str:
        """Bind a new MAC address to an unused IPv4 address."""

    @abstractmethod
    def remove_lease(self, mac: str) -> str:
        """Remove the static lease of one MAC address."""

    @abstractmethod
    def update_lease(
        self, mac: str, ip: str, hostname: str = "", vlan: int | None = None
    ) -> str:
        """Change the address or name bound to an existing MAC address."""

    @abstractmethod
    def add_pool(self, spec: Mapping[str, object]) -> str:
        """Add the dynamic range a validated pool spec describes."""

    @abstractmethod
    def delete_pool(self, spec: Mapping[str, object]) -> str:
        """Remove the dynamic range of the pool spec's VLAN."""


def _directives(text: str) -> list[tuple[str, str]]:
    """Return (key, value) for every non-comment `key=value` line."""
    pairs = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition("=")
        if separator:
            pairs.append((key.strip(), value.strip()))
    return pairs


def _ipv4(value: str) -> IPv4 | None:
    """Return the value as an IPv4 address, or None."""
    try:
        return IPv4(value)
    except ValueError:
        return None


def _normalize_mac(mac: str) -> str:
    """Return a lowercase MAC address.

    :raises DhcpConfigError: The value is not a colon-separated MAC address.
    """
    value = mac.strip().lower()
    if MAC_PATTERN.fullmatch(value) is None:
        raise DhcpConfigError("MAC address must look like aa:bb:cc:dd:ee:ff")
    return value


class DhcpDnsmasqReader(DhcpConfigReader):
    """Read dnsmasq `dhcp-range`, `dhcp-option`, `dhcp-host` and `interface`."""

    format_name = "dnsmasq"
    service = "dnsmasq"

    @classmethod
    def detect(cls, text: str) -> bool:
        """Return whether the text has dnsmasq DHCP keys and no ISC blocks."""
        if "{" in text:
            return False
        return any(key in DNSMASQ_KEYS for key, _ in _directives(text))

    def read_lease(self) -> tuple[DhcpLease, ...]:
        """Parse `dhcp-host=<mac>[,set:<tag>],<ip>[,<hostname>]` lines."""
        leases = []
        for key, value in _directives(self.text):
            if key != "dhcp-host":
                continue
            mac, ip, hostname, tag = "", None, "", ""
            for field in (part.strip() for part in value.split(",")):
                if MAC_PATTERN.fullmatch(field.lower()):
                    mac = field.lower()
                elif field.startswith(DNSMASQ_SET):
                    tag = field[len(DNSMASQ_SET) :]
                elif (address := _ipv4(field)) is not None:
                    ip = address
                elif HOSTNAME_PATTERN.fullmatch(field):
                    hostname = field
            if mac and ip is not None:
                leases.append(DhcpLease(mac, ip, hostname, tag))
        return tuple(leases)

    def read_pool(self) -> tuple[DhcpPool, ...]:
        """Parse `dhcp-range=set:vlan<N>,start,end[,netmask][,lease]` lines."""
        directives = _directives(self.text)
        interfaces = [value for key, value in directives if key == "interface"]
        options: dict[str, dict[str, list[str]]] = {}
        for key, value in directives:
            fields = [part.strip() for part in value.split(",")]
            if (
                key == "dhcp-option"
                and len(fields) >= 3
                and fields[0].startswith(DNSMASQ_TAG)
            ):
                tag = fields[0][len(DNSMASQ_TAG) :]
                options.setdefault(tag, {})[fields[1]] = fields[2:]
        pools = []
        for key, value in directives:
            fields = [part.strip() for part in value.split(",")]
            if key != "dhcp-range" or not fields[0].startswith(DNSMASQ_SET):
                continue
            tag = fields[0][len(DNSMASQ_SET) :]
            vlan = tag[len(DNSMASQ_VLAN_TAG) :]
            start = _ipv4(fields[1]) if len(fields) > 1 else None
            end = _ipv4(fields[2]) if len(fields) > 2 else None
            if (
                not tag.startswith(DNSMASQ_VLAN_TAG)
                or not vlan.isdigit()
                or start is None
                or end is None
            ):
                continue
            rest = fields[3:]
            netmask = _ipv4(rest[0]) if rest else None
            if netmask is not None:
                rest = rest[1:]
            router = options.get(tag, {}).get(DNSMASQ_ROUTER, [])
            pools.append(
                DhcpPool(
                    vlan=int(vlan),
                    interface=interfaces[0] if len(interfaces) == 1 else "",
                    start=start,
                    end=end,
                    netmask=netmask,
                    lease_time=rest[0] if rest else "",
                    gateway=_ipv4(router[0]) if router else None,
                    dns_servers=tuple(
                        address
                        for item in options.get(tag, {}).get(DNSMASQ_DNS, [])
                        if (address := _ipv4(item)) is not None
                    ),
                )
            )
        return tuple(pools)


class DhcpDnsmasqWriter(DhcpConfigWriter):
    """Write dnsmasq `dhcp-host` leases and per-VLAN pool lines."""

    format_name = "dnsmasq"

    def _lines(self) -> list[str]:
        """Return the text as lines without trailing newlines."""
        return self.text.splitlines()

    def _set(self, lines: Sequence[str]) -> str:
        """Store lines as the new text with one trailing newline."""
        self.text = "\n".join(lines) + ("\n" if lines else "")
        return self.text

    @staticmethod
    def _lease_line(mac: str, ip: str, hostname: str, vlan: int | None) -> str:
        """Return one validated `dhcp-host` line."""
        address = _ipv4(ip)
        if address is None:
            raise DhcpConfigError("lease address must be IPv4")
        if hostname and HOSTNAME_PATTERN.fullmatch(hostname) is None:
            raise DhcpConfigError("lease hostname must be one DNS label")
        fields = [_normalize_mac(mac)]
        if vlan is not None:
            fields.append(DNSMASQ_SET + DNSMASQ_VLAN_TAG + str(vlan))
        fields.append(str(address))
        if hostname:
            fields.append(hostname)
        return "dhcp-host=" + ",".join(fields)

    def _lease_index(self, mac: str) -> list[int]:
        """Return line numbers of `dhcp-host` lines for one MAC address."""
        target = _normalize_mac(mac)
        found = []
        for number, line in enumerate(self._lines()):
            key, separator, value = line.strip().partition("=")
            fields = (part.strip().lower() for part in value.split(","))
            if separator and key.strip() == "dhcp-host" and target in fields:
                found.append(number)
        return found

    def _leased_elsewhere(self, mac: str, ip: str) -> bool:
        """Return whether another MAC address already holds the address."""
        target = _normalize_mac(mac)
        return any(
            lease.ip == _ipv4(ip) and lease.mac != target
            for lease in DhcpDnsmasqReader(self.text).read_lease()
        )

    def add_lease(
        self, mac: str, ip: str, hostname: str = "", vlan: int | None = None
    ) -> str:
        """Append a lease, or preserve the text when its binding already exists."""
        line = self._lease_line(mac, ip, hostname, vlan)
        if self._leased_elsewhere(mac, ip):
            raise DhcpConfigError("address already leased to another MAC address")
        index = self._lease_index(mac)
        if index:
            if (
                len(index) == 1
                and DhcpDnsmasqReader(self._lines()[index[0]]).read_lease()
                == DhcpDnsmasqReader(line).read_lease()
            ):
                return self.text
            raise DhcpConfigError("MAC address already has a lease; use update_lease")
        return self._set([*self._lines(), line])

    def remove_lease(self, mac: str) -> str:
        """Remove every `dhcp-host` line for the MAC; no line, no change."""
        drop = set(self._lease_index(mac))
        if not drop:
            return self.text
        return self._set(
            [line for number, line in enumerate(self._lines()) if number not in drop]
        )

    def update_lease(
        self, mac: str, ip: str, hostname: str = "", vlan: int | None = None
    ) -> str:
        """Replace the `dhcp-host` line of an existing MAC address."""
        line = self._lease_line(mac, ip, hostname, vlan)
        index = self._lease_index(mac)
        if len(index) != 1:
            raise DhcpConfigError("MAC address must have exactly one lease to update")
        if self._leased_elsewhere(mac, ip):
            raise DhcpConfigError("address already leased to another MAC address")
        lines = self._lines()
        if lines[index[0]].strip() == line:
            return self.text
        lines[index[0]] = line
        return self._set(lines)

    @staticmethod
    def _pool_lines(pool: DhcpPoolSpec) -> list[str]:
        """Return the dnsmasq lines of one pool."""
        if not pool.interface or pool.start is None or not pool.lease_time:
            raise DhcpConfigError(
                "dnsmasq add_pool needs interface, rangeStart, rangeEnd and leaseTime"
            )
        tag = DNSMASQ_VLAN_TAG + str(pool.vlan)
        dhcp_range = (
            DNSMASQ_SET + tag,
            str(pool.start),
            str(pool.end),
            str(pool.cidr.netmask),
            pool.lease_time,
        )
        lines = [
            "interface=" + pool.interface,
            "dhcp-range=" + ",".join(dhcp_range),
            f"dhcp-option={DNSMASQ_TAG}{tag},{DNSMASQ_ROUTER},{pool.gateway}",
        ]
        if pool.dns_servers:
            servers = ",".join(str(server) for server in pool.dns_servers)
            lines.append(f"dhcp-option={DNSMASQ_TAG}{tag},{DNSMASQ_DNS},{servers}")
        return lines

    def add_pool(self, spec: Mapping[str, object]) -> str:
        """Append the pool lines; the same pool already present is no change.

        :raises DhcpConfigError: The spec is invalid, or the VLAN already has
            a pool with other lines.
        """
        pool = validate_pool_spec(spec)
        wanted = self._pool_lines(pool)
        if ("interface", pool.interface) in _directives(self.text):
            wanted = wanted[1:]
        lines = self._lines()
        present = {line.strip() for line in lines}
        reader = DhcpDnsmasqReader(self.text)
        if any(item.vlan == pool.vlan for item in reader.read_pool()):
            if all(line in present for line in wanted):
                return self.text
            raise DhcpConfigError("VLAN already has a different pool")
        return self._set([*lines, *wanted])

    def delete_pool(self, spec: Mapping[str, object]) -> str:
        """Remove an existing VLAN pool while preserving interfaces still in use."""
        pool = validate_pool_spec(spec)
        if not any(
            item.vlan == pool.vlan for item in DhcpDnsmasqReader(self.text).read_pool()
        ):
            return self.text
        tag = DNSMASQ_VLAN_TAG + str(pool.vlan)
        selectors = {
            "dhcp-range": DNSMASQ_SET + tag,
            "dhcp-option": DNSMASQ_TAG + tag,
        }
        lines = self._lines()
        keep = []
        for line in lines:
            directives = _directives(line)
            if directives:
                key, value = directives[0]
                if (
                    key in selectors
                    and value.partition(",")[0].strip() == selectors[key]
                ):
                    continue
            keep.append(line)
        if pool.interface and not any(
            key == "dhcp-range" for key, _ in _directives("\n".join(keep))
        ):
            keep = [
                line
                for line in keep
                if ("interface", pool.interface) not in _directives(line)
            ]
        return self.text if keep == lines else self._set(keep)


# Supported formats: name -> (reader, writer). Add one pair per DHCP server.
FORMATS: Final = {
    DhcpDnsmasqReader.format_name: (DhcpDnsmasqReader, DhcpDnsmasqWriter),
}


def reader_for(text: str) -> DhcpConfigReader:
    """Return the reader whose format matches the configuration text.

    :raises DhcpConfigError: No supported format matches.
    """
    for reader, _writer in FORMATS.values():
        if reader.detect(text):
            return reader(text)
    raise DhcpConfigError(
        "unknown DHCP configuration format; supported: " + ", ".join(FORMATS)
    )


def writer_for(reader: DhcpConfigReader) -> DhcpConfigWriter:
    """Return the writer of the reader's format over the same text."""
    return FORMATS[reader.format_name][1](reader.text)


def vips_outside_pool(
    pool: DhcpPool | DhcpPoolSet | None,
    cidr: ipaddress.IPv4Network,
    vips: Sequence[IPv4],
) -> bool:
    """Prove the exact VIPs belong to the network and cannot be handed out."""
    return (
        pool is not None
        and bool(vips)
        and all(vip in cidr and not pool.contains(vip) for vip in vips)
    )


@dataclass(frozen=True, slots=True)
class BlockCheck:
    """Pre-flight evidence that the spec's block is served by the DHCP host."""

    vlan: int
    cidr: ipaddress.IPv4Network
    config_file: str
    config_read: bool
    config_format: str
    pool: DhcpPool | DhcpPoolSet | None
    interface_addresses: tuple[ipaddress.IPv4Interface, ...]
    service_active: bool
    vips: tuple[IPv4, ...]

    def checks(self) -> dict[str, bool]:
        """Return each named pre-flight check."""
        pool = self.pool
        return {
            "dhcp_config_read": self.config_read,
            "dhcp_config_format": bool(self.config_format),
            "dhcp_pool_present": pool is not None,
            "dhcp_pool_in_block": pool is not None and pool.in_network(self.cidr),
            "dhcp_gateway_in_block": pool is not None
            and pool.gateway is not None
            and pool.gateway in self.cidr,
            "dhcp_interface_in_block": any(
                address.ip in self.cidr for address in self.interface_addresses
            ),
            "dhcp_vips_outside_pool": vips_outside_pool(pool, self.cidr, self.vips),
            "dhcp_service_active": self.service_active,
        }

    def to_dict(self) -> dict[str, object]:
        """Return the pre-flight evidence."""
        return {
            "vlan": self.vlan,
            "cidr": str(self.cidr),
            "configFile": self.config_file,
            "configFormat": self.config_format,
            "pool": self.pool.to_dict() if self.pool else None,
            "interfaceAddresses": [str(item) for item in self.interface_addresses],
            "serviceActive": self.service_active,
            "vips": [str(vip) for vip in self.vips],
            "checks": self.checks(),
        }


def check_block(
    config_text: str | None,
    *,
    vlan: int,
    cidr: str,
    vips: Sequence[str],
    interface_addresses: Sequence[str],
    service_active: bool,
    config_file: str,
) -> BlockCheck:
    """Check that the VLAN's pool in the config file serves the spec's block.

    :param config_text: The file read from the DHCP host, or None if unread.
    :param vlan: VLAN we indicate (K8S_DEPLOYER_VLAN).
    :param cidr: MACHINE_NETWORK_CIDR of the spec.
    :param vips: API_VIP and INGRESS_VIP of the spec.
    :param interface_addresses: IPv4 addresses of the pool's interface, CIDR form.
    :param service_active: Whether the format's service is active on the host.
    :param config_file: File we indicate (K8S_DEPLOYER_DHCP_CONFIG_FILE).
    :returns: Evidence; BlockCheck.checks() is the outcome.
    """
    config_format = ""
    pool = None
    if config_text is not None:
        try:
            reader = reader_for(config_text)
            config_format = reader.format_name
            pool = select_pool(reader.read_pool(), vlan)
        except DhcpConfigError:
            pool = None
    return BlockCheck(
        vlan=vlan,
        cidr=ipaddress.IPv4Network(cidr, strict=True),
        config_file=config_file,
        config_read=config_text is not None,
        config_format=config_format,
        pool=pool,
        interface_addresses=tuple(
            ipaddress.IPv4Interface(item) for item in interface_addresses
        ),
        service_active=service_active,
        vips=tuple(IPv4(vip) for vip in vips),
    )
