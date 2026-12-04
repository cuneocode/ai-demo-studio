"""Plan and apply one dnsmasq configuration change on the DHCP host.

This is the reusable core that PH-001 section 3a
(docs/exec-plans/active/ph-001-development-cluster-lifecycle.md) names
scripts/lib/k8s/cluster_network.py. plan_change() runs the DhcpDnsmasqWriter
method from scripts/lib/dhcp/dhcp_config.py over the configuration text and
returns the new text, both SHA-256 fingerprints and a unified diff; a lease
for a VLAN the text has no pool for is refused. configured_change() builds
the change for the VLAN the caller is configured for. apply_change() reads
the file, plans, and sends the new text in one SSH call that runs
APPLY_SCRIPT as root. The caller names the backup directory and the lock
file (scripts/ci/cluster_network.py reads K8S_DEPLOYER_DHCP_BACKUP_DIR and
K8S_DEPLOYER_DHCP_LOCK_FILE). Under one host-wide flock(1) lock on the lock
file, held until the script exits, the script:

1. refuses when the file's SHA-256 differs from the planned "before";
2. ignores SIGHUP and SIGPIPE and stops treating a failed report write as an
   error, so a lost SSH session cannot stop it between the rename and the
   restart or restore;
3. copies the file to <backup directory>/<name>.bak-<UTC timestamp>;
4. writes the new bytes to a dot-prefixed file next to it, which dnsmasq
   conf-dir skips, and renames that over the file;
5. runs `dnsmasq --test`; on failure restores the backup, no restart;
6. restarts the service, then reads back the file's SHA-256, `systemctl
   is-active` and whether the service entered the active state at or after
   the file's last modification; if any differs it restores the backup,
   validates and restarts the old bytes.

A restore also goes through the dot-prefixed file and a rename. A change
that is already present writes nothing and restarts nothing; a separate
read-back must show the planned bytes, an active service and a start at or
after the file's last modification. A transport failure or timeout during
the apply call is an unknown outcome: the result is "unverified" with a
separate read-back, and the change is not retried. The first read and the
read-back retry one SSH transport failure (scripts/lib/dhcp/dhcp_remote.py
read_only_output). SSH access is the dhcp.access binding.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Final

from scripts.lib.dhcp.dhcp_access import (
    COMMAND_TIMEOUT_SECONDS,
    SERVICE_ACTIVE,
    DhcpAccess,
    remote_report,
    valid_config_path,
)
from scripts.lib.dhcp.dhcp_config import (
    DhcpConfigError,
    DhcpConfigWriter,
    DhcpDnsmasqReader,
    reader_for,
    validate_pool_spec,
    writer_for,
)
from scripts.lib.dhcp.dhcp_remote import (
    ROOT_PREFIX,
    CleanupStatus,
    DhcpRemoteError,
    Pause,
    read_only_output,
    read_root_file,
    remote_output,
    with_identity,
)
from scripts.lib.diagnostics import warning_count
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command

# Shorter than COMMAND_TIMEOUT_SECONDS, so the apply call keeps time for
# validation, restart and rollback after the lock is taken.
LOCK_WAIT_SECONDS: Final = 20
# Read, apply and read-back calls, each bounded by COMMAND_TIMEOUT_SECONDS.
DEFAULT_TIMEOUT_SECONDS: Final = 3 * COMMAND_TIMEOUT_SECONDS
# The new text travels base64-encoded in one SSH argument; Linux limits one
# argument to 128 KiB, and 64 KiB of text encodes to about 87 KiB.
MAX_CONFIG_BYTES: Final = 64 * 1024
# $0 of the remote `sh -c` scripts and the temporary key directory prefix.
SCRIPT_NAME: Final = "cluster-network"
# Names of the KEY=VALUE lines the remote scripts print.
REPORT_RESULT: Final = "result"
REPORT_BACKUP: Final = "backup"
REPORT_RESTARTED: Final = "restarted"
REPORT_OBSERVED: Final = "observed"
REPORT_ACTIVE: Final = "active"
# Epoch second at which the service last entered the active state.
REPORT_ACTIVE_SINCE: Final = "active_since"
# Epoch second of the file's last modification (stat -c %Y).
REPORT_CHANGED_AT: Final = "changed_at"
# REPORT_YES when active_since >= changed_at.
REPORT_STARTED_AFTER_CHANGE: Final = "started_after_change"
REPORT_VALUES: Final = (
    REPORT_RESULT,
    REPORT_BACKUP,
    REPORT_RESTARTED,
    REPORT_OBSERVED,
    REPORT_ACTIVE,
    REPORT_ACTIVE_SINCE,
    REPORT_CHANGED_AT,
    REPORT_STARTED_AFTER_CHANGE,
)
REPORT_YES: Final = "yes"
REPORT_NO: Final = "no"


class ConfigOperation(StrEnum):
    """Name the DhcpConfigWriter method one change runs."""

    ADD_LEASE = "add-lease"
    UPDATE_LEASE = "update-lease"
    REMOVE_LEASE = "remove-lease"
    ADD_POOL = "add-pool"
    DELETE_POOL = "delete-pool"


LEASE_OPERATIONS: Final = frozenset(
    (ConfigOperation.ADD_LEASE, ConfigOperation.UPDATE_LEASE)
)
POOL_OPERATIONS: Final = frozenset(
    (ConfigOperation.ADD_POOL, ConfigOperation.DELETE_POOL)
)


class ApplyOutcome(StrEnum):
    """Name how one apply ended.

    APPLY_SCRIPT prints the values in SCRIPT_OUTCOMES; apply_change() sets
    NO_CHANGE, READBACK_MISMATCH and UNVERIFIED.
    """

    APPLIED = "applied"
    NO_CHANGE = "no_change"
    LOCK_UNAVAILABLE = "lock_unavailable"
    LOCK_TIMEOUT = "lock_timeout"
    FINGERPRINT_CHANGED = "fingerprint_changed"
    BACKUP_EXISTS = "backup_exists"
    STAGING_FAILED = "staging_failed"
    VALIDATION_FAILED = "validation_failed"
    ACTIVATION_FAILED = "activation_failed"
    ROLLBACK_FAILED = "rollback_failed"
    READBACK_MISMATCH = "readback_mismatch"
    UNVERIFIED = "unverified"


SCRIPT_OUTCOMES: Final = frozenset(
    (
        ApplyOutcome.APPLIED,
        ApplyOutcome.LOCK_UNAVAILABLE,
        ApplyOutcome.LOCK_TIMEOUT,
        ApplyOutcome.FINGERPRINT_CHANGED,
        ApplyOutcome.BACKUP_EXISTS,
        ApplyOutcome.STAGING_FAILED,
        ApplyOutcome.VALIDATION_FAILED,
        ApplyOutcome.ACTIVATION_FAILED,
        ApplyOutcome.ROLLBACK_FAILED,
    )
)
# Shell functions of APPLY_SCRIPT and READBACK_SCRIPT; each script sets $file
# and $service first. read_back sets observed (SHA-256 of $file), active
# (`systemctl is-active`), since (epoch second of ActiveEnterTimestamp),
# changed (epoch second of the mtime of $file) and fresh (yes when
# since >= changed). Both are the realtime clock in whole seconds;
# ActiveEnterTimestampMonotonic counts from boot and cannot be compared with a
# file time. ActiveEnterTimestamp is printed with LC_ALL=C and TZ=UTC so
# `date -d` reads an English weekday and a UTC suffix whatever the host's
# locale and zone; an empty or "n/a" value means the unit never became active,
# and
# `date -d ""` would return today's midnight. ">=" because the write and the
# restart after it usually fall in the same second; a change made later in
# the same second as the start also counts as fresh. mtime, not ctime: a
# restore copies the backup with `cp -p`, which keeps the original mtime, so a
# service that was not restarted after a restore still counts as running
# those bytes. A failed sha256sum, systemctl, date or stat gives an empty
# value and fresh=no, never an exit under set -e.
_READBACK_FUNCTIONS: Final = r"""
number() {{
  case $1 in
  '' | *[!0-9]*) return 1 ;;
  esac
}}
read_back() {{
  observed=$(sha256sum -- "$file") || observed=
  observed=${{observed%% *}}
  active=$(systemctl is-active -- "$service") || :
  since=$(LC_ALL=C TZ=UTC systemctl show -p ActiveEnterTimestamp --value \
    -- "$service") || since=
  case $since in
  '' | n/a) since= ;;
  *) since=$(LC_ALL=C date -u -d "$since" +%s) || since= ;;
  esac
  changed=$(stat -c %Y -- "$file") || changed=
  fresh={no}
  if number "$since" && number "$changed" && [ "$since" -ge "$changed" ]; then
    fresh={yes}
  fi
}}
report_read_back() {{
  echo {observed}="$observed" || :
  echo {active}="$active" || :
  echo {active_since}="$since" || :
  echo {changed_at}="$changed" || :
  echo {started_after_change}="$fresh" || :
}}
"""
# Positional arguments: file, lock wait seconds, before SHA-256, after
# SHA-256, base64 text, backup directory, service, lock file. Every report
# line ends in `|| :`: after `trap '' HUP PIPE` a write to a closed SSH channel
# fails with EPIPE or EIO instead of killing the shell, and set -e must not
# stop it there either. lock_usable refuses a lock path that is not a regular
# writable file, or a missing file in a directory that is not writable; the
# script runs as root, for which `[ -w ]` is false only on a read-only
# filesystem.
_APPLY_TEMPLATE: Final = r"""set -eu
file=$1 wait=$2 before=$3 after=$4 content=$5 backups=$6 service=$7 lock=$8
name=$(basename -- "$file")
staged="$(dirname -- "$file")/.$name.new"
lock_directory=$(dirname -- "$lock")
{functions}
restore() {{
  cp -p -- "$backup" "$staged" && mv -f -- "$staged" "$file"
}}
reactivate() {{
  dnsmasq --test >/dev/null 2>&1 &&
    systemctl restart -- "$service" >/dev/null 2>&1 &&
    systemctl is-active --quiet -- "$service"
}}
lock_usable() {{
  if ! command -v flock >/dev/null 2>&1 || ! [ -d "$lock_directory" ]; then
    return 1
  fi
  if [ -e "$lock" ]; then
    [ -f "$lock" ] && [ -w "$lock" ]
  else
    [ -w "$lock_directory" ]
  fi
}}
if ! lock_usable; then
  echo {result}={lock_unavailable} || :
  exit 0
fi
exec 9>>"$lock"
if ! flock -w "$wait" 9; then
  echo {result}={lock_timeout} || :
  exit 0
fi
trap 'rm -f -- "$staged"' EXIT
current=$(sha256sum -- "$file")
current=${{current%% *}}
if [ "$current" != "$before" ]; then
  echo {observed}="$current" || :
  echo {result}={fingerprint_changed} || :
  exit 0
fi
trap '' HUP PIPE
mkdir -p -- "$backups"
backup="$backups/$name.bak-$(date -u +%Y%m%dT%H%M%S%NZ)"
if [ -e "$backup" ]; then
  echo {result}={backup_exists} || :
  exit 0
fi
cp -p -- "$file" "$backup"
echo {backup}="$backup" || :
printf '%s' "$content" | base64 -d >"$staged"
chmod --reference="$file" -- "$staged"
chown --reference="$file" -- "$staged"
written=$(sha256sum -- "$staged")
if [ "${{written%% *}}" != "$after" ]; then
  echo {result}={staging_failed} || :
  exit 0
fi
mv -f -- "$staged" "$file"
if ! dnsmasq --test >/dev/null 2>&1; then
  if restore; then
    echo {result}={validation_failed} || :
  else
    echo {result}={rollback_failed} || :
  fi
  exit 0
fi
echo {restarted}={yes} || :
if systemctl restart -- "$service" >/dev/null 2>&1; then
  read_back
  report_read_back
  if [ "$observed" = "$after" ] && [ "$active" = {service_active} ] &&
    [ "$fresh" = {yes} ]; then
    echo {result}={applied} || :
    exit 0
  fi
fi
if restore && reactivate; then
  echo {result}={activation_failed} || :
else
  echo {result}={rollback_failed} || :
fi
"""
# Positional arguments: file, service.
_READBACK_TEMPLATE: Final = r"""set -eu
file=$1 service=$2
{functions}
read_back
report_read_back
"""
_REPORT_NAMES: Final = {
    "result": REPORT_RESULT,
    "backup": REPORT_BACKUP,
    "restarted": REPORT_RESTARTED,
    "observed": REPORT_OBSERVED,
    "active": REPORT_ACTIVE,
    "active_since": REPORT_ACTIVE_SINCE,
    "changed_at": REPORT_CHANGED_AT,
    "started_after_change": REPORT_STARTED_AFTER_CHANGE,
    "yes": REPORT_YES,
    "no": REPORT_NO,
}
_FUNCTIONS: Final = _READBACK_FUNCTIONS.format(**_REPORT_NAMES)
APPLY_SCRIPT: Final = _APPLY_TEMPLATE.format(
    functions=_FUNCTIONS,
    **_REPORT_NAMES,
    **{outcome.name.lower(): outcome.value for outcome in SCRIPT_OUTCOMES},
    service_active=SERVICE_ACTIVE,
)
READBACK_SCRIPT: Final = _READBACK_TEMPLATE.format(functions=_FUNCTIONS)


@dataclass(frozen=True, slots=True)
class ConfigChange:
    """One writer call: an operation and the arguments it needs.

    Example: ConfigChange(ConfigOperation.ADD_LEASE, mac="aa:bb:cc:dd:ee:01",
    ip="192.0.2.20", vlan=vlan) adds one `dhcp-host` line tagged
    set:vlan<vlan>, where vlan is the caller's VLAN, e.g. K8S_DEPLOYER_VLAN.

    :raises DhcpConfigError: An argument the operation needs is missing, or
        an argument it does not use is set.
    """

    operation: ConfigOperation
    mac: str = ""
    ip: str = ""
    hostname: str = ""
    vlan: int | None = None
    pool: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        """Check the arguments against the operation."""
        lease = self.operation in LEASE_OPERATIONS
        if self.operation in POOL_OPERATIONS:
            if self.pool is None or self.mac or self.ip or self.hostname:
                raise DhcpConfigError(
                    self.operation + " needs a pool spec and no lease arguments"
                )
            if self.vlan is not None:
                raise DhcpConfigError(self.operation + " takes the VLAN from the pool")
            return
        if self.pool is not None or not self.mac:
            raise DhcpConfigError(self.operation + " needs a MAC and no pool spec")
        if lease and not self.ip:
            raise DhcpConfigError(self.operation + " needs an IPv4 address")
        if not lease and (self.ip or self.hostname or self.vlan is not None):
            raise DhcpConfigError(self.operation + " takes only a MAC")

    def run(self, writer: DhcpConfigWriter) -> str:
        """Call the writer method and return the new text.

        :param writer: Writer over the current configuration text.
        :returns: The text after the change; unchanged when already present.
        :raises DhcpConfigError: The writer refuses the change.
        """
        if self.operation is ConfigOperation.ADD_LEASE:
            return writer.add_lease(self.mac, self.ip, self.hostname, self.vlan)
        if self.operation is ConfigOperation.UPDATE_LEASE:
            return writer.update_lease(self.mac, self.ip, self.hostname, self.vlan)
        if self.operation is ConfigOperation.REMOVE_LEASE:
            return writer.remove_lease(self.mac)
        if self.pool is None:
            raise DhcpConfigError(self.operation + " needs a pool spec")
        if self.operation is ConfigOperation.ADD_POOL:
            return writer.add_pool(self.pool)
        return writer.delete_pool(self.pool)

    def to_dict(self) -> dict[str, object]:
        """Return the change as evidence."""
        return {
            "operation": str(self.operation),
            "mac": self.mac,
            "ip": self.ip,
            "hostname": self.hostname,
            "vlan": self.vlan,
            "pool": dict(self.pool) if self.pool is not None else None,
        }


def configured_change(
    operation: ConfigOperation,
    vlan: int,
    *,
    mac: str = "",
    ip: str = "",
    hostname: str = "",
    pool: Mapping[str, object] | None = None,
) -> ConfigChange:
    """Build one change for the VLAN the caller is configured for.

    add-lease and update-lease are tagged with vlan; remove-lease takes only
    the MAC; add-pool and delete-pool need a pool spec whose vlan equals vlan.
    Example: configured_change(ConfigOperation.ADD_POOL, vlan, pool=spec)
    raises when spec["vlan"] differs from vlan.

    :param operation: Writer call.
    :param vlan: Configured VLAN, e.g. K8S_DEPLOYER_VLAN read by
        dhcp_access.vlan_from_environment().
    :param mac: Lease MAC.
    :param ip: Lease IPv4 address.
    :param hostname: Lease host name.
    :param pool: Pool spec document (schemas/configuration/dhcp-pool.schema.json).
    :returns: The change.
    :raises DhcpConfigError: The arguments do not fit the operation, the pool
        spec is invalid, or it names another VLAN.
    """
    if operation in POOL_OPERATIONS and pool is not None:
        named = validate_pool_spec(pool).vlan
        if named != vlan:
            raise DhcpConfigError(
                f"pool spec names VLAN {named}, not the configured VLAN {vlan}"
            )
    return ConfigChange(
        operation,
        mac=mac,
        ip=ip,
        hostname=hostname,
        vlan=vlan if operation in LEASE_OPERATIONS else None,
        pool=pool,
    )


def fingerprint(text: str) -> str:
    """Return the SHA-256 hex digest of the UTF-8 text, as sha256sum prints it."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_paths(
    path: str,
    backup_directory: str | None = None,
    lock_file: str | None = None,
) -> str:
    """Accept the configuration file and, when given, the backup and lock paths.

    :param path: Configuration file named by the caller.
    :param backup_directory: Directory that receives backups; None for a
        preview, which writes nothing.
    :param lock_file: Host lock file; None for a preview.
    :returns: The unchanged configuration file path.
    :raises DhcpConfigError: A path is not one dhcp.access accepts
        (valid_config_path), or the file lies inside the backup directory.
    """
    given = [value for value in (backup_directory, lock_file) if value is not None]
    if not all(map(valid_config_path, (path, *given))):
        raise DhcpConfigError(
            "DHCP configuration, backup and lock paths must be absolute paths"
        )
    if backup_directory is not None and Path(backup_directory) in Path(path).parents:
        raise DhcpConfigError("DHCP configuration file is inside the backup directory")
    return path


@dataclass(frozen=True, slots=True)
class ConfigPlan:
    """The planned text of one change and the evidence a preview prints."""

    config_file: str
    change: ConfigChange
    service: str
    before_sha256: str
    after_sha256: str
    after_text: str
    diff: str

    @property
    def changed(self) -> bool:
        """Return whether the change writes new bytes."""
        return self.before_sha256 != self.after_sha256

    def to_dict(self) -> dict[str, object]:
        """Return the plan as evidence, without the full new text."""
        return {
            "configFile": self.config_file,
            "change": self.change.to_dict(),
            "service": self.service,
            "beforeSha256": self.before_sha256,
            "afterSha256": self.after_sha256,
            "changed": self.changed,
            "diff": self.diff,
        }


def plan_change(config_file: str, text: str, change: ConfigChange) -> ConfigPlan:
    """Run the change over the text without touching the host.

    :param config_file: Absolute path of the file the text came from.
    :param text: Current configuration text.
    :param change: Writer call to plan.
    :returns: Fingerprints, new text and unified diff.
    :raises DhcpConfigError: The format is not dnsmasq, a lease names a VLAN
        the text has no pool for (the file is another VLAN's include), the
        writer refuses the change, or the new text exceeds MAX_CONFIG_BYTES.
    """
    validate_paths(config_file)
    reader = reader_for(text)
    if reader.format_name != DhcpDnsmasqReader.format_name:
        raise DhcpConfigError("only dnsmasq configuration can be applied")
    if (
        change.operation in LEASE_OPERATIONS
        and change.vlan is not None
        and not any(pool.vlan == change.vlan for pool in reader.read_pool())
    ):
        raise DhcpConfigError(
            f"{config_file} has no pool for VLAN {change.vlan}; "
            "the VLAN and the configuration file name different includes"
        )
    after = change.run(writer_for(reader))
    if len(after.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise DhcpConfigError("new configuration exceeds the transfer limit")
    return ConfigPlan(
        config_file=config_file,
        change=change,
        service=reader.service,
        before_sha256=fingerprint(text),
        after_sha256=fingerprint(after),
        after_text=after,
        diff="".join(
            difflib.unified_diff(
                text.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=config_file,
                tofile=config_file,
            )
        ),
    )


def _epoch(value: str | None) -> int | None:
    """Return a whole epoch second printed by read_back, or None."""
    if value is None or not value.isascii() or not value.isdecimal():
        return None
    return int(value)


@dataclass(frozen=True, slots=True)
class ReadBack:
    """What one read_back (_READBACK_FUNCTIONS) observed on the DHCP host.

    started_after_change is True when the service entered the active state at
    or after the file's last modification, in whole seconds.
    """

    observed_sha256: str | None
    service_active: bool
    started_after_change: bool
    active_since: int | None
    changed_at: int | None

    @classmethod
    def parse(cls, values: Mapping[str, str]) -> ReadBack:
        """Build the read-back from the report lines of a remote script."""
        return cls(
            observed_sha256=values.get(REPORT_OBSERVED) or None,
            service_active=values.get(REPORT_ACTIVE) == SERVICE_ACTIVE,
            started_after_change=values.get(REPORT_STARTED_AFTER_CHANGE) == REPORT_YES,
            active_since=_epoch(values.get(REPORT_ACTIVE_SINCE)),
            changed_at=_epoch(values.get(REPORT_CHANGED_AT)),
        )

    def holds(self, sha256: str) -> bool:
        """Return whether the file holds sha256 and the service runs those bytes."""
        return (
            self.observed_sha256 == sha256
            and self.service_active
            and self.started_after_change
        )


def _read_back_evidence(read_back: ReadBack | None) -> dict[str, object]:
    """Return the read-back as evidence; every value is None without one."""
    return {
        "observedSha256": read_back.observed_sha256 if read_back else None,
        "serviceActive": read_back.service_active if read_back else None,
        "serviceStartedAfterChange": (
            read_back.started_after_change if read_back else None
        ),
        "serviceActiveSince": read_back.active_since if read_back else None,
        "configChangedAt": read_back.changed_at if read_back else None,
    }


@dataclass(frozen=True, slots=True)
class PreviewResult:
    """A plan read from the host and whether the key copy was removed."""

    plan: ConfigPlan
    cleanup: CleanupStatus = CleanupStatus.REMOVED

    @property
    def passed(self) -> bool:
        """Return whether the temporary key copy was removed."""
        return self.cleanup is CleanupStatus.REMOVED

    def to_dict(self) -> dict[str, object]:
        """Return the plan, the cleanup status and the warning count.

        A warning line stops the read before a plan exists, so a returned
        preview has no warnings.
        """
        return {
            **self.plan.to_dict(),
            "passed": self.passed,
            "warnings": 0,
            "cleanupStatus": str(self.cleanup),
        }


@dataclass(frozen=True, slots=True)
class ApplyResult:
    """What one apply did and what its read-back observed.

    read_back comes from APPLY_SCRIPT's read-back under the lock for APPLIED
    and from the separate read-back otherwise; it is None when no read-back
    succeeded. warnings counts warning lines in refused remote output.
    """

    plan: ConfigPlan
    outcome: ApplyOutcome
    backup: str | None = None
    restarted: bool = False
    read_back: ReadBack | None = None
    warnings: int = 0
    cleanup: CleanupStatus = CleanupStatus.REMOVED

    @property
    def passed(self) -> bool:
        """Return whether the change holds and the key copy was removed."""
        return (
            self.outcome in (ApplyOutcome.APPLIED, ApplyOutcome.NO_CHANGE)
            and self.cleanup is CleanupStatus.REMOVED
        )

    def to_dict(self) -> dict[str, object]:
        """Return the plan, apply and read-back evidence."""
        return {
            **self.plan.to_dict(),
            "outcome": str(self.outcome),
            "passed": self.passed,
            "backup": self.backup,
            "restarted": self.restarted,
            **_read_back_evidence(self.read_back),
            "warnings": self.warnings,
            "cleanupStatus": str(self.cleanup),
        }


def _report(output: str) -> dict[str, str]:
    """Return the REPORT_VALUES lines of a remote script's output."""
    values, _ = remote_report(output, REPORT_VALUES)
    return values


def _read_back(
    access: DhcpAccess,
    identity: Path,
    plan: ConfigPlan,
    execute: NativeRunner,
    deadline: float,
    pause: Pause,
) -> tuple[ReadBack | None, int]:
    """Run READBACK_SCRIPT in a separate SSH call; retry one transport failure.

    :returns: The read-back, or None when it failed, and the warning lines in
        refused output.
    """
    arguments = (
        *ROOT_PREFIX,
        "sh",
        "-c",
        READBACK_SCRIPT,
        SCRIPT_NAME,
        plan.config_file,
        plan.service,
    )
    try:
        output = read_only_output(access, identity, arguments, execute, deadline, pause)
    except (NativeCommandError, DhcpRemoteError) as error:
        return None, warning_count(error.capture)
    except (OSError, RuntimeError):
        return None, 0
    return ReadBack.parse(_report(output)), 0


def read_plan(
    access: DhcpAccess,
    config_file: str,
    change: ConfigChange,
    *,
    timeout_seconds: int = COMMAND_TIMEOUT_SECONDS,
    execute: NativeRunner = run_command,
    pause: Pause = time.sleep,
) -> PreviewResult:
    """Read the file from the DHCP host and plan the change; nothing is written.

    :param access: dhcp.access SSH settings.
    :param config_file: Absolute configuration file path on the DHCP host.
    :param change: Writer call to plan.
    :param timeout_seconds: Total budget in seconds.
    :param execute: Bounded native runner.
    :param pause: Called before the one retry of the read.
    :returns: The plan a preview prints and the key copy cleanup status.
    :raises DhcpConfigError: The path, format or change is invalid.
    :raises RuntimeError: The SSH read fails or times out.
    :raises OSError: The temporary key copy cannot be written.
    """
    validate_paths(config_file)
    deadline = time.monotonic() + timeout_seconds
    text, cleanup = with_identity(
        access,
        SCRIPT_NAME + "-",
        lambda identity: read_root_file(
            access, identity, config_file, execute, deadline, pause=pause
        ),
    )
    return PreviewResult(plan_change(config_file, text, change), cleanup)


def apply_change(
    access: DhcpAccess,
    config_file: str,
    change: ConfigChange,
    *,
    backup_directory: str,
    lock_file: str,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    lock_seconds: int = LOCK_WAIT_SECONDS,
    execute: NativeRunner = run_command,
    pause: Pause = time.sleep,
) -> ApplyResult:
    """Read, plan and apply one change under the host lock.

    :param access: dhcp.access SSH settings.
    :param config_file: Absolute configuration file path on the DHCP host.
    :param change: Writer call to apply.
    :param backup_directory: Absolute directory on the DHCP host for backups,
        outside every active dnsmasq include.
    :param lock_file: Absolute host lock file every dnsmasq writer takes.
    :param timeout_seconds: Total budget in seconds for all SSH calls.
    :param lock_seconds: Seconds to wait for the lock.
    :param execute: Bounded native runner.
    :param pause: Called before the one retry of the first read or the
        read-back; APPLY_SCRIPT is never retried.
    :returns: The outcome; ApplyResult.passed is True only for APPLIED, or
        NO_CHANGE with a read-back that holds, and a removed key copy.
    :raises DhcpConfigError: A path, the format or the change is invalid.
    :raises RuntimeError: The first SSH read fails; nothing was sent.
    :raises OSError: The temporary key copy cannot be written.
    """
    validate_paths(config_file, backup_directory, lock_file)
    deadline = time.monotonic() + timeout_seconds

    def run(identity: Path) -> ApplyResult:
        """Read, plan, apply and read back with one key copy."""
        text = read_root_file(
            access, identity, config_file, execute, deadline, pause=pause
        )
        plan = plan_change(config_file, text, change)
        if not plan.changed:
            read_back, warnings = _read_back(
                access, identity, plan, execute, deadline, pause
            )
            if read_back is None or read_back.observed_sha256 is None:
                outcome = ApplyOutcome.UNVERIFIED
            elif read_back.holds(plan.after_sha256):
                outcome = ApplyOutcome.NO_CHANGE
            else:
                outcome = ApplyOutcome.READBACK_MISMATCH
            return ApplyResult(plan, outcome, read_back=read_back, warnings=warnings)
        arguments = (
            *ROOT_PREFIX,
            "sh",
            "-c",
            APPLY_SCRIPT,
            SCRIPT_NAME,
            config_file,
            str(lock_seconds),
            plan.before_sha256,
            plan.after_sha256,
            base64.b64encode(plan.after_text.encode("utf-8")).decode("ascii"),
            backup_directory,
            plan.service,
            lock_file,
        )
        warnings = 0
        try:
            values = _report(
                remote_output(access, identity, arguments, execute, deadline)
            )
            reported = values.get(REPORT_RESULT, "")
        except (NativeCommandError, DhcpRemoteError) as error:
            # Keep the backup path and restart flag the script printed before
            # the call failed; the outcome stays unverified.
            values = _report(error.capture)
            warnings = warning_count(error.capture)
            reported = ""
        except (OSError, RuntimeError):
            values, reported = {}, ""
        outcome = (
            ApplyOutcome(reported)
            if reported in SCRIPT_OUTCOMES
            else ApplyOutcome.UNVERIFIED
        )
        if outcome is ApplyOutcome.APPLIED:
            read_back = ReadBack.parse(values)
        else:
            read_back, refused = _read_back(
                access, identity, plan, execute, deadline, pause
            )
            warnings += refused
        return ApplyResult(
            plan,
            outcome,
            backup=values.get(REPORT_BACKUP),
            restarted=values.get(REPORT_RESTARTED) == REPORT_YES,
            read_back=read_back,
            warnings=warnings,
        )

    result, cleanup = with_identity(access, SCRIPT_NAME + "-", run)
    return replace(result, cleanup=cleanup)
