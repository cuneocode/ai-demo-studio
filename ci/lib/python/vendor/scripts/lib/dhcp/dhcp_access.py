"""Create and prove this project's own SSH access to the DHCP host.

This project owns two keys and keeps them apart. The DHCP key
(K8S_DEPLOYER_DHCP_SSH_*) opens the DHCP login user, which has sudo. The
cluster key (K8S_DEPLOYER_SSH_PRIVATE_KEY_FILE, public half
SSH_PUBLIC_KEY_FILE) connects to clusters; it must differ from the DHCP key.

After a cluster is created, its VIP addresses are excluded from DHCP and its
leases are updated on the DHCP host (docs/network-access.md, "SSH access" and
"DHCP exclusion"). Those updates run as one non-root login user with sudo,
reached only with this project's key stored in CI variables, so a deployment
never depends on a person's key or SSH alias.

enroll_key() runs once at onboarding through scripts/dhcp_key.py: it logs in
with the DHCP owner's one-time initial key and, through sudo, creates the login
user, adds our public key to its authorized_keys and installs its sudoers
rule. The dhcp.access gate runs verify_access() in every pipeline: it logs in
with nothing but the stored key and known_hosts, proves the login user is the
dedicated non-root account with sudo, that our key opens only that account and
that account accepts only our key, that the cluster key differs from our key,
and that a second enrollment would change nothing.
"""

import json
import os
import re
import shlex
import shutil as _shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Final, Protocol

from scripts.lib import native_job
from scripts.lib.diagnostics import classify_warnings
from scripts.lib.k8s.cluster_state.contracts import SSH_PUBLIC_KEY_VARIABLE
from scripts.lib.native_job import registered_job
from scripts.lib.project_config import (
    WORKSPACE_STORAGE_CLASS,
    ci_key,
    project_name,
    required_env,
    required_file,
    required_positive_integer,
)
from scripts.lib.provider_timing import (
    ACTIVE_PHASE,
    CALL_SECONDS,
    CallTiming,
    provider_phase,
)
from scripts.lib.smoke.smoke_contract import DHCP_ACCESS_JOB, EVIDENCE_SCAN_TIMEOUT
from scripts.lib.ssh_keys import public_key_identity, sha256_fingerprint
from scripts.lib.toolbox.toolbox_gates import RunIdentity
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

from .dhcp_config import (
    BlockCheck,
    DhcpConfigError,
    check_block,
    reader_for,
    select_pool,
)

# Preserve the existing fixture binding to the same module the shared writer uses.
shutil = _shutil

# CI variable suffixes; ci_key() adds the project prefix, e.g. K8S_DEPLOYER_.
DHCP_SSH_HOST: Final = "DHCP_SSH_HOST"
DHCP_SSH_USER: Final = "DHCP_SSH_USER"
DHCP_SSH_PRIVATE_KEY_FILE: Final = "DHCP_SSH_PRIVATE_KEY_FILE"
DHCP_SSH_PUBLIC_KEY_FILE: Final = "DHCP_SSH_PUBLIC_KEY_FILE"
DHCP_SSH_KNOWN_HOSTS_FILE: Final = "DHCP_SSH_KNOWN_HOSTS_FILE"
# Pre-flight inputs: the DHCP config file and VLAN we indicate.
DHCP_CONFIG_FILE: Final = "DHCP_CONFIG_FILE"
DHCP_VLAN: Final = "VLAN"
# Lease cleanup input: the active dnsmasq lease file on the DHCP host.
DHCP_LEASE_FILE: Final = "DHCP_LEASE_FILE"
# scripts/ci/cluster_network.py inputs: the backup directory and the host
# lock file every dnsmasq writer shares, both on the DHCP host.
DHCP_BACKUP_DIR: Final = "DHCP_BACKUP_DIR"
DHCP_LOCK_FILE: Final = "DHCP_LOCK_FILE"
# Spec fields the pre-flight checks against the DHCP pool.
SPEC_NETWORK: Final = "MACHINE_NETWORK_CIDR"
SPEC_VIPS: Final = ("API_VIP", "INGRESS_VIP")
CONFIG_FILE_PATTERN: Final = re.compile(r"/[A-Za-z0-9._/-]{1,255}")
INTERFACE_PATTERN: Final = re.compile(r"[A-Za-z0-9._-]{1,15}")
# IEEE 802.1Q usable VLAN ids; schemas/configuration/dhcp-pool.schema.json uses
# the same bounds for a pool spec.
VLAN_IDS: Final = range(1, 4095)
SERVICE_ACTIVE: Final = "active"

EXIT_PASSED: Final = 0
EXIT_CHECK_FAILED: Final = native_job.EXIT_CHECK_FAILED
EXIT_BLOCKED: Final = 69
EXIT_INVALID: Final = native_job.EXIT_INVALID

SSH_CONNECT_TIMEOUT_SECONDS: Final = 10
COMMAND_TIMEOUT_SECONDS: Final = 60
COMMAND_OUTPUT_MAX_BYTES: Final = 4 * 1024 * 1024
# No config file, no agent, no other identity, no other trusted host key.
SSH_OPTIONS: Final = (
    "-F",
    "/dev/null",
    "-o",
    "BatchMode=yes",
    "-o",
    "IdentitiesOnly=yes",
    "-o",
    "IdentityAgent=none",
    "-o",
    "PasswordAuthentication=no",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "GlobalKnownHostsFile=/dev/null",
    "-o",
    "ConnectTimeout=" + str(SSH_CONNECT_TIMEOUT_SECONDS),
)
# Prefix that runs one script as root through the login user's sudo.
SUDO_SHELL: Final = "sudo -n sh -c "
# Printed first by REMOTE_COMMAND; its presence proves the remote shell ran,
# whatever the exit status of the later commands.
LOGIN_SENTINEL: Final = "ok"
# Runs on the DHCP host; the checks in docs/network-access.md "SSH access".
REMOTE_COMMAND: Final = (
    "printf 'login=%s\\n' " + LOGIN_SENTINEL + "; "
    "printf 'hostname=%s\\n' \"$(hostname)\"; "
    "printf 'hostname_f=%s\\n' \"$(hostname -f 2>/dev/null)\"; "
    "printf 'user=%s\\n' \"$(id -un)\"; "
    "printf 'uid=%s\\n' \"$(id -u)\"; "
    'printf \'gecos=%s\\n\' "$(getent passwd "$(id -un)" | cut -d: -f5)"; '
    "printf 'sudo_uid=%s\\n' \"$(sudo -n id -u 2>/dev/null)\"; "
    'ssh-keygen -lf "$HOME/.ssh/authorized_keys"'
)
REMOTE_VALUES: Final = (
    "login",
    "hostname",
    "hostname_f",
    "user",
    "uid",
    "gecos",
    "sudo_uid",
)
# Read-only, as root: evaluate each account's effective key sources for the
# actual SSH connection, including Match overrides. Emit "key=<account>
# <fingerprint>" from covered files and "unreadable=<source>" when the existing
# inventory cannot establish coverage. Empty key files are skipped.
ALL_KEYS_SCRIPT: Final = """set -eu
connection=$1
allowed_key_files=$2
no_command=$3
IFS=' ' read -r client_ip client_port server_ip server_port extra <<EOF
$connection
EOF
if [ -z "$client_ip" ] || [ -z "$client_port" ] ||
   [ -z "$server_ip" ] || [ -z "$server_port" ] || [ -n "$extra" ]; then
  printf 'unreadable=%s\\n' ssh-connection
  exit 1
fi
if ! global=$(sshd -T); then
  printf 'unreadable=%s\\n' sshd-global
  exit 1
fi
printf '%s\\n' "$global" |
  grep -i -E '^(authorizedkeysfile|authorizedkeyscommand) ' | sed 's/^/sshd=/'
peer_host=$client_ip
usedns=$(printf '%s\\n' "$global" | awk '$1 == "usedns" {print $2}')
case "$usedns" in
  no) ;;
  yes)
    if ! reverse=$(getent hosts "$client_ip"); then
      printf 'unreadable=%s\\n' ssh-peer-host
      exit 1
    fi
    peer_host=$(printf '%s\\n' "$reverse" | awk 'NR == 1 {print tolower($2)}')
    if [ -z "$peer_host" ] || ! forward=$(getent ahosts "$peer_host") ||
       ! printf '%s\\n' "$forward" |
         awk -v address="$client_ip" '$1 == address {found = 1} END {exit !found}'; then
      printf 'unreadable=%s\\n' ssh-peer-host
      exit 1
    fi
    ;;
  *)
    printf 'unreadable=%s\\n' ssh-peer-host-context
    exit 1
    ;;
esac
if ! accounts=$(getent passwd); then
  printf 'unreadable=%s\\n' account-list
  exit 1
fi
printf '%s\\n' "$accounts" | while IFS=: read -r user _ _ _ _ home _; do
  context="user=$user,host=$peer_host,addr=$client_ip,laddr=$server_ip,lport=$server_port"
  if ! effective=$(sshd -T -C "$context"); then
    printf 'unreadable=sshd-context:%s\\n' "$user"
    continue
  fi
  key_files=$(printf '%s\\n' "$effective" | awk '$1 == "authorizedkeysfile" {$1 = ""; print}')
  key_command=$(printf '%s\\n' "$effective" | awk '$1 == "authorizedkeyscommand" {$1 = ""; sub(/^ +/, ""); print}')
  if [ -z "$key_files" ] || [ "$key_command" != "$no_command" ]; then
    printf 'unreadable=key-source:%s\\n' "$user"
    continue
  fi
  for source in $key_files; do
    [ "$source" = "$no_command" ] && continue
    case " $allowed_key_files " in
      *" $source "*) ;;
      *)
        printf 'unreadable=key-source:%s\\n' "$user"
        continue
        ;;
    esac
    case "$source" in
      %h/*) file="$home/${source#%h/}" ;;
      *) file="$home/$source" ;;
    esac
    [ -f "$file" ] || continue
    if grep -q -v -E '^[[:space:]]*(#|$)' "$file"; then
      :
    else
      status=$?
      [ "$status" -eq 1 ] || printf 'unreadable=%s\\n' "$file"
      continue
    fi
    if ! listing=$(ssh-keygen -lf "$file"); then
      printf 'unreadable=%s\\n' "$file"
      continue
    fi
    printf '%s\\n' "$listing" | while read -r _ fingerprint _; do
      printf 'key=%s %s\\n' "$user" "$fingerprint"
    done
  done
done
"""
ALL_KEYS_MAX_LINES: Final = 2000
# sshd settings under which ALL_KEYS_SCRIPT sees every key sshd accepts.
SSHD_KEY_FILES: Final = frozenset(
    (
        ".ssh/authorized_keys",
        ".ssh/authorized_keys2",
        "%h/.ssh/authorized_keys",
        "%h/.ssh/authorized_keys2",
    )
)
SSHD_NO_KEY_COMMAND: Final = "none"
ALL_KEYS_COMMAND: Final = (
    SUDO_SHELL
    + shlex.quote(ALL_KEYS_SCRIPT)
    + ' sh "$SSH_CONNECTION" '
    + shlex.quote(" ".join(sorted(SSHD_KEY_FILES)))
    + " "
    + shlex.quote(SSHD_NO_KEY_COMMAND)
)
REMOTE_OUTPUT_MAX_LINES: Final = 200
ERROR_TEXT_MAX_CHARS: Final = native_job.ERROR_TEXT_MAX_CHARS
SSH_AUTH_FAILURE_EXIT: Final = 255
SSH_AUTH_FAILURE_TEXT: Final = "Permission denied"
HOST_PATTERN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
USER_PATTERN: Final = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
ROOT_UID: Final = "0"

KEY_TYPE: Final = "ed25519"
PRIVATE_KEY_NAME: Final = "id_" + KEY_TYPE
# The sudoers rule enroll_key() installs as /etc/sudoers.d/<login user>.
SUDO_RULE: Final = "ALL=(ALL) NOPASSWD:ALL"
SUDOERS_DIR: Final = "/etc/sudoers.d"
ENROLL_APPLY: Final = "apply"
ENROLL_CHECK: Final = "check"
ENROLL_FLAGS: Final = ("created_user", "added_key", "wrote_sudoers")
ENROLL_CHANGED: Final = "yes"
ENROLL_UNCHANGED: Final = "no"
ENROLL_REFUSED: Final = "refused"
ENROLL_REFUSED_EXIT: Final = 3
SUDO_ACCESS_ERROR: Final = (
    "Error: k8s-deployer requires sudo access for the existing account "
    "{user} on {host}: {error}"
)
# Runs as root on the DHCP host through SUDO_SHELL. Check mode only reads and
# reports what apply mode would change. Before any write it refuses root and
# an existing account it did not create.
ENROLL_SCRIPT: Final = """set -eu
mode={mode}
user={user}
key={key}
key_type={key_type}
key_body={key_body}
comment={comment}
created={no}; added={no}; wrote={no}
if id "$user" >/dev/null 2>&1; then
  if [ "$(id -u "$user")" = 0 ]; then
    printf '{refused}=%s\\n' root; exit {refused_exit}
  fi
  if [ "$(getent passwd "$user" | cut -d: -f5)" != "$comment" ]; then
    printf '{refused}=%s\\n' foreign-account; exit {refused_exit}
  fi
else
  created={yes}
  if [ "$mode" = {apply} ]; then
    useradd --create-home --shell /bin/bash --comment "$comment" "$user"
  fi
fi
if [ "$created" = {yes} ] && [ "$mode" = {check} ]; then
  added={yes}; wrote={yes}
else
  home=$(getent passwd "$user" | cut -d: -f6)
  [ -n "$home" ] || {{ printf '{refused}=%s\\n' no-home; exit {refused_exit}; }}
  group=$(id -gn "$user")
  keys="$home/.ssh/authorized_keys"
  if [ "$mode" = {apply} ]; then
    install -d -m 700 -o "$user" -g "$group" "$home/.ssh"
    touch "$keys"
  fi
  if ! awk -v t="$key_type" -v b="$key_body" \\
      '{{for (i = 1; i < NF; i++) if ($i == t && $(i + 1) == b) found = 1}} END {{exit !found}}' \\
      "$keys" 2>/dev/null; then
    added={yes}
    if [ "$mode" = {apply} ]; then printf '%s\\n' "$key" >> "$keys"; fi
  fi
  if [ "$mode" = {apply} ]; then
    chown "$user:$group" "$keys"
    chmod 600 "$keys"
  fi
  rule="$user {rule}"
  file={sudoers_dir}/"$user"
  if [ "$(cat "$file" 2>/dev/null)" != "$rule" ]; then
    wrote={yes}
    if [ "$mode" = {apply} ]; then
      trap 'rm -f "$file.new"' EXIT HUP INT TERM
      printf '%s\\n' "$rule" > "$file.new"
      chmod 440 "$file.new"
      visudo -cf "$file.new" >/dev/null
      mv "$file.new" "$file"
    fi
  fi
fi
visudo -c >/dev/null
printf '{flag_created}=%s\\n{flag_added}=%s\\n{flag_wrote}=%s\\n' "$created" "$added" "$wrote"
"""


class DhcpAccessError(ValueError):
    """Report a missing or invalid DHCP access input without its value."""

    def __init__(self, message: str, *, native_warnings: int = 0) -> None:
        """Retain only a warning count when bounded command output is rejected."""
        super().__init__(message)
        self.native_warnings = native_warnings


class Runner(Protocol):
    """Run one native command and return its exit status and text output."""

    def __call__(
        self, arguments: Sequence[str], *, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        """Run arguments without a shell."""


class _WarningRunner:
    """Count owned warning diagnostics; other programs' lines are masked.

    Team rule (21 Nov 2026): no other program's warning is counted, so only
    lines our own loggers wrote increment the gate count.
    """

    def __init__(self, runner: Runner) -> None:
        """Wrap the existing native or supplied command runner."""
        self.runner = runner
        self.warnings = 0

    def _record(self, *streams: str | bytes | None) -> None:
        """Count complete captured streams through the shared diagnostics owner."""
        for stream in streams:
            if isinstance(stream, bytes):
                stream = stream.decode("utf-8", errors="replace")
            if stream:
                self.warnings += classify_warnings(stream)[0]

    def __call__(
        self, arguments: Sequence[str], *, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        """Record warnings before a returned result or captured failure is lost."""
        try:
            result = self.runner(arguments, timeout=timeout)
        except DhcpAccessError as error:
            self.warnings += error.native_warnings
            raise
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            self._record(error.stdout, error.stderr)
            raise
        self._record(result.stdout, result.stderr)
        return result


def run_native(
    arguments: Sequence[str], *, timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run one command with no stdin and no SSH agent in its environment.

    :raises DhcpAccessError: Output exceeded COMMAND_OUTPUT_MAX_BYTES.
    """
    environment = {
        key: value for key, value in os.environ.items() if key != "SSH_AUTH_SOCK"
    }
    result = subprocess.run(
        list(arguments),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=environment,
    )
    if len(result.stdout) + len(result.stderr) > COMMAND_OUTPUT_MAX_BYTES:
        raise DhcpAccessError(
            arguments[0] + " output exceeded its evidence bound",
            native_warnings=classify_warnings(result.stdout)[0]
            + classify_warnings(result.stderr)[0],
        )
    return result


@dataclass(frozen=True, slots=True)
class DhcpAccess:
    """Hold the five DHCP access CI variables; file fields are paths."""

    host: str
    user: str
    private_key: Path
    public_key: Path
    known_hosts: Path


@dataclass(frozen=True, slots=True)
class DhcpKeyPair:
    """Name the two files generate_key() created."""

    private_key: Path
    public_key: Path


@dataclass(frozen=True, slots=True)
class EnrollResult:
    """Record what the enrollment script did or would do on the DHCP host."""

    mode: str
    exit_code: int
    flags: dict[str, str]
    refused: str
    error: str

    def complete(self) -> bool:
        """Return whether the script ran to its report line."""
        return (
            self.exit_code == 0
            and not self.refused
            and all(
                self.flags.get(name) in (ENROLL_CHANGED, ENROLL_UNCHANGED)
                for name in ENROLL_FLAGS
            )
        )

    def unchanged(self) -> bool:
        """Return whether the account, key and sudoers rule needed no change."""
        return self.complete() and all(
            self.flags[name] == ENROLL_UNCHANGED for name in ENROLL_FLAGS
        )

    def to_dict(self) -> dict[str, object]:
        """Return the mode, exit code, change flags, refusal and first error."""
        return {
            "mode": self.mode,
            "exitCode": self.exit_code,
            **{name: self.flags.get(name, "") for name in ENROLL_FLAGS},
            "refused": self.refused,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class HostKeys:
    """Hold every (account, fingerprint) sshd accepts and how complete it is."""

    pairs: tuple[tuple[str, str], ...]
    sshd: dict[str, str]
    unreadable: tuple[str, ...]
    truncated: bool
    exit_code: int

    def complete(self) -> bool:
        """Return whether the listing covers every key sshd can accept."""
        files = set(self.sshd.get("authorizedkeysfile", "").split())
        return (
            self.exit_code == 0
            and not self.truncated
            and not self.unreadable
            and bool(files)
            and files <= SSHD_KEY_FILES
            and self.sshd.get("authorizedkeyscommand") == SSHD_NO_KEY_COMMAND
        )

    def accounts_with(self, fingerprints: Sequence[str]) -> tuple[str, ...]:
        """Return "<account> <fingerprint>" for each listed match."""
        return tuple(
            user + " " + fingerprint
            for user, fingerprint in self.pairs
            if fingerprint in fingerprints
        )


@dataclass(frozen=True, slots=True)
class DhcpPreflight:
    """The VLAN and config file we indicate, and the spec's block and VIPs."""

    vlan: int
    config_file: str
    cidr: str
    vips: tuple[str, ...]


def hostname_matches(expected: str, hostname: str, fqdn: str) -> bool:
    """Match the configured SSH host against either native hostname form.

    :param expected: Configured host name accepted by the existing SSH gate.
    :param hostname: Native short hostname observation.
    :param fqdn: Native fully qualified hostname observation.
    :returns: Whether either observation exactly equals the configured host.
    """
    return expected in (hostname, fqdn)


@dataclass(frozen=True, slots=True)
class DhcpAccessResult:
    """Record what the DHCP host and the local key files reported."""

    host: str
    user: str
    key_fingerprint: str
    stored_key_pair: bool
    login_exit: int
    login_reported: bool
    login_error: str
    observed_hostname: str
    observed_hostname_f: str
    observed_user: str
    observed_gecos: str
    account: str
    login_uid: str
    sudo_uid: str
    authorized_fingerprints: tuple[str, ...]
    enrollment: EnrollResult
    host_keys: HostKeys
    forbidden_fingerprints: tuple[str, ...]
    other_key_exit: int
    other_key_rejected: bool
    workdir_removed: bool
    block: BlockCheck | None = None
    native_warnings: int = 0

    def _our_key_elsewhere(self) -> tuple[str, ...]:
        """Return accounts other than the login user that accept our key."""
        return tuple(
            entry
            for entry in self.host_keys.accounts_with((self.key_fingerprint,))
            if entry.split(" ", 1)[0] != self.user
        )

    def checks(self) -> dict[str, bool]:
        """Return each named check of the gate."""
        return {
            "stored_key_pair": self.stored_key_pair,
            "login": self.login_reported,
            "hostname": hostname_matches(
                self.host, self.observed_hostname, self.observed_hostname_f
            ),
            "login_user": self.observed_user == self.user,
            "dedicated_account": self.observed_gecos == self.account,
            "non_root_login": self.login_uid not in ("", ROOT_UID),
            "sudo": self.sudo_uid == ROOT_UID,
            "key_enrolled": self.key_fingerprint in self.authorized_fingerprints,
            "login_user_only_our_key": self.authorized_fingerprints
            == (self.key_fingerprint,)
            and all(
                fingerprint == self.key_fingerprint
                for user, fingerprint in self.host_keys.pairs
                if user == self.observed_user
            ),
            "key_only_on_login_user": self.host_keys.complete()
            and (self.user, self.key_fingerprint) in self.host_keys.pairs
            and not self._our_key_elsewhere(),
            "enrollment_noop": self.enrollment.unchanged(),
            "cluster_key_refused": self.key_fingerprint
            not in self.forbidden_fingerprints,
            "other_key_rejected": self.other_key_rejected,
            "cleanup": self.workdir_removed,
            **(self.block.checks() if self.block else {}),
        }

    def passed(self) -> bool:
        """Return whether every check passed."""
        return self.native_warnings == 0 and all(self.checks().values())

    def to_dict(self) -> dict[str, object]:
        """Return evidence with fingerprints and exit codes only, no key bytes."""
        return {
            "host": self.host,
            "user": self.user,
            "keyFingerprint": self.key_fingerprint,
            "loginExit": self.login_exit,
            "loginError": self.login_error,
            "observedHostname": self.observed_hostname,
            "observedHostnameDashF": self.observed_hostname_f,
            "observedUser": self.observed_user,
            "observedAccountComment": self.observed_gecos,
            "expectedAccountComment": self.account,
            "loginUid": self.login_uid,
            "sudoUid": self.sudo_uid,
            "authorizedFingerprints": list(self.authorized_fingerprints),
            "ourKeyOnOtherAccounts": list(self._our_key_elsewhere()),
            "enrollmentCheck": self.enrollment.to_dict(),
            "sshdKeySources": dict(self.host_keys.sshd),
            "unreadableKeyFiles": list(self.host_keys.unreadable),
            "keyListingTruncated": self.host_keys.truncated,
            "forbiddenFingerprints": list(self.forbidden_fingerprints),
            "otherKeyExit": self.other_key_exit,
            "dhcpBlock": self.block.to_dict() if self.block else None,
            "warnings": self.native_warnings,
            "checks": self.checks(),
            "status": "passed" if self.passed() else "failed",
        }


def _required_value(environment: Mapping[str, str], key: str) -> str:
    """Return one nonempty CI variable value."""
    try:
        return required_env(environment, key)
    except ValueError as error:
        raise DhcpAccessError(key + " is missing or empty") from error


def _required_file(environment: Mapping[str, str], key: str) -> Path:
    """Reuse shared file checks while preserving the DHCP exception interface."""
    value = _required_value(environment, key)
    try:
        return required_file({key: value}, key)
    except ValueError as error:
        raise DhcpAccessError(str(error)) from error


def valid_vlan(value: str) -> bool:
    """Return whether the text is a decimal VLAN id in VLAN_IDS.

    :param value: Caller text from a CI variable or a command argument.
    """
    return value.isascii() and value.isdecimal() and int(value) in VLAN_IDS


def valid_config_path(value: str) -> bool:
    """Return whether the text is an absolute path ssh and sudo take as one word.

    Example: "/etc/dnsmasq.d/<include>.conf" passes; "../x" and "/a b" fail.

    :param value: Caller-selected path on the DHCP host.
    """
    return CONFIG_FILE_PATTERN.fullmatch(value) is not None and ".." not in value


def vlan_from_environment(environment: Mapping[str, str], project: str) -> int:
    """Return the VLAN we indicate in K8S_DEPLOYER_VLAN (ci_key(project, DHCP_VLAN)).

    preflight_from() and scripts/ci/cluster_network.py both read it here.

    :param environment: CI job environment.
    :param project: Canonical project name.
    :returns: The VLAN id as an integer.
    :raises DhcpAccessError: The variable is missing, empty or not in VLAN_IDS.
    """
    key = ci_key(project, DHCP_VLAN)
    value = _required_value(environment, key)
    if not valid_vlan(value):
        raise DhcpAccessError(
            f"{key} must be a VLAN id from {VLAN_IDS.start} to {VLAN_IDS.stop - 1}"
        )
    return int(value)


def path_from_environment(
    environment: Mapping[str, str], project: str, suffix: str
) -> str:
    """Return the DHCP host path in ci_key(project, suffix).

    Example: suffix DHCP_CONFIG_FILE reads K8S_DEPLOYER_DHCP_CONFIG_FILE.
    preflight_from() and scripts/ci/cluster_network.py both read paths here.

    :param environment: CI job environment.
    :param project: Canonical project name.
    :param suffix: DHCP_CONFIG_FILE, DHCP_BACKUP_DIR or DHCP_LOCK_FILE.
    :returns: The path, accepted by valid_config_path().
    :raises DhcpAccessError: The variable is missing, empty or not a plain
        absolute path.
    """
    key = ci_key(project, suffix)
    value = _required_value(environment, key)
    if not valid_config_path(value):
        raise DhcpAccessError(key + " must be an absolute path")
    return value


def preflight_from(
    environment: Mapping[str, str], project: str, spec_path: Path | Mapping[str, object]
) -> DhcpPreflight:
    """Read the VLAN and config file we indicate and the spec's block and VIPs.

    :param environment: CI job environment with K8S_DEPLOYER_VLAN and
        K8S_DEPLOYER_DHCP_CONFIG_FILE.
    :param project: Canonical project name.
    :param spec_path: Explicit local spec path or verified completed caller mapping.
    :raises DhcpAccessError: A value is missing or malformed.
    """
    vlan = vlan_from_environment(environment, project)
    config_file = path_from_environment(environment, project, DHCP_CONFIG_FILE)
    if isinstance(spec_path, Mapping):
        spec = spec_path
    else:
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise DhcpAccessError(
                "spec " + spec_path.name + " is unreadable"
            ) from error
    cidr = spec.get(SPEC_NETWORK) if isinstance(spec, Mapping) else None
    if not isinstance(cidr, str) or not cidr:
        raise DhcpAccessError("spec has no " + SPEC_NETWORK)
    vips = tuple(str(spec[key]) for key in SPEC_VIPS if spec.get(key))
    return DhcpPreflight(vlan, config_file, cidr, vips)


def cluster_key_files(environment: Mapping[str, str]) -> tuple[Path, ...]:
    """Return the cluster public key file, or none when it is empty.

    docs/phase1_contract.md allows SSH_PUBLIC_KEY_FILE with empty contents to
    omit SSH access to cluster nodes; then no cluster key exists to refuse.

    :raises DhcpAccessError: The variable is unset or names no readable file.
    """
    key = SSH_PUBLIC_KEY_VARIABLE
    if key not in environment:
        raise DhcpAccessError(key + " is missing")
    path = Path(environment[key])
    try:
        if not path.is_file():
            raise DhcpAccessError(key + " must name a file")
        empty = not path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise DhcpAccessError(key + " file is unreadable") from error
    return () if empty else (path,)


def validate_host(host: str, name: str) -> str:
    """Return a host name ssh cannot read as an option.

    :raises DhcpAccessError: The host is not a plain host name.
    """
    if HOST_PATTERN.fullmatch(host) is None:
        raise DhcpAccessError(name + " is not a host name")
    return host


def validate_user(user: str, name: str) -> str:
    """Return a user name ssh, useradd and sudoers accept as one word.

    :raises DhcpAccessError: The user is not a plain account name.
    """
    if USER_PATTERN.fullmatch(user) is None:
        raise DhcpAccessError(name + " is not a user name")
    return user


def access_from_environment(environment: Mapping[str, str], project: str) -> DhcpAccess:
    """Read the five DHCP access CI variables for one project.

    :param environment: CI job environment.
    :param project: Canonical project name from standards-binding.yaml.
    :returns: Validated host, user and file paths.
    :raises DhcpAccessError: A variable is missing, empty or malformed.
    """
    host_key = ci_key(project, DHCP_SSH_HOST)
    user_key = ci_key(project, DHCP_SSH_USER)
    return DhcpAccess(
        host=validate_host(_required_value(environment, host_key), host_key),
        user=validate_user(_required_value(environment, user_key), user_key),
        private_key=_required_file(
            environment, ci_key(project, DHCP_SSH_PRIVATE_KEY_FILE)
        ),
        public_key=_required_file(
            environment, ci_key(project, DHCP_SSH_PUBLIC_KEY_FILE)
        ),
        known_hosts=_required_file(
            environment, ci_key(project, DHCP_SSH_KNOWN_HOSTS_FILE)
        ),
    )


def account_comment(project: str) -> str:
    """Return the GECOS comment of the login user enroll_key() creates."""
    return project + " CI DHCP access"


def key_comment(project: str) -> str:
    """Return the comment generate_key() writes into the new public key."""
    return project + " DHCP access (" + ci_key(project, DHCP_SSH_PRIVATE_KEY_FILE) + ")"


def _keygen_command(private_key: Path, comment: str) -> tuple[str, ...]:
    """Return the ssh-keygen command that creates one ed25519 key pair."""
    return (
        "ssh-keygen",
        "-q",
        "-t",
        KEY_TYPE,
        "-N",
        "",
        "-C",
        comment,
        "-f",
        str(private_key),
    )


def _fingerprint(runner: Runner, public_key: Path, label: str) -> str:
    """Return the SHA256 fingerprint of one public key file."""
    result = runner(
        ("ssh-keygen", "-lf", str(public_key)), timeout=COMMAND_TIMEOUT_SECONDS
    )
    lines = result.stdout.splitlines()
    fingerprint = sha256_fingerprint(lines[0]) if lines else None
    if result.returncode != 0 or fingerprint is None:
        raise DhcpAccessError(label + " has no SHA256 fingerprint")
    return fingerprint


def _public_key_line(public_key: Path) -> str:
    """Return the first line of a public key file after checking it holds a key."""
    lines = public_key.read_text(encoding="utf-8").strip().splitlines()
    if not lines or public_key_identity(lines[0]) is None:
        raise DhcpAccessError("public key file holds no OpenSSH public key")
    return lines[0].strip()


def private_copy(source: Path, directory: Path, name: str) -> Path:
    """Copy one private key to a new mode 0600 file that ssh accepts."""
    destination = directory / name
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(source.read_bytes())
    return destination


def run_ssh(
    runner: Runner,
    access: DhcpAccess,
    identity: Path,
    command: str = REMOTE_COMMAND,
) -> subprocess.CompletedProcess[str]:
    """Log in to the DHCP host with exactly one identity and run one command."""
    phase = ACTIVE_PHASE.get()
    timer = (
        phase.call("dhcp.ssh", time.monotonic() + CALL_SECONDS)
        if phase is not None
        else nullcontext(CallTiming(COMMAND_TIMEOUT_SECONDS))
    )
    with timer as call:
        result = runner(
            (
                "ssh",
                *SSH_OPTIONS,
                "-o",
                "UserKnownHostsFile=" + str(access.known_hosts),
                "-i",
                str(identity),
                access.user + "@" + access.host,
                command,
            ),
            timeout=call.seconds,
        )
        call.outcome = f"exit_{result.returncode}"
        return result


def remote_report(
    stdout: str, names: Sequence[str] = REMOTE_VALUES
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Split remote output into named values and listed fingerprints."""
    values: dict[str, str] = {}
    fingerprints: list[str] = []
    for line in stdout.splitlines()[:REMOTE_OUTPUT_MAX_LINES]:
        name, separator, value = line.partition("=")
        if separator and name in names:
            values.setdefault(name, value.strip())
            continue
        fingerprint = sha256_fingerprint(line)
        if fingerprint is not None:
            fingerprints.append(fingerprint)
    return values, tuple(fingerprints)


def _host_keys(result: subprocess.CompletedProcess[str]) -> HostKeys:
    """Parse ALL_KEYS_COMMAND output."""
    lines = result.stdout.splitlines()
    pairs: list[tuple[str, str]] = []
    sshd: dict[str, str] = {}
    unreadable: list[str] = []
    for line in lines[:ALL_KEYS_MAX_LINES]:
        name, _, value = line.partition("=")
        if name == "sshd":
            setting, _, setting_value = value.strip().partition(" ")
            sshd[setting.lower()] = setting_value.strip()
        elif name == "unreadable":
            unreadable.append(value.strip())
        elif name == "key":
            fields = value.split()
            fingerprint = (
                sha256_fingerprint("0 " + fields[1]) if len(fields) == 2 else None
            )
            if fingerprint is not None:
                pairs.append((fields[0], fingerprint))
    return HostKeys(
        pairs=tuple(pairs),
        sshd=sshd,
        unreadable=tuple(unreadable),
        truncated=len(lines) > ALL_KEYS_MAX_LINES,
        exit_code=result.returncode,
    )


def _interface_addresses(stdout: str, interface: str) -> tuple[str, ...]:
    """Select the requested interface's CIDRs from `ip -o -4 addr show`."""
    addresses = []
    for line in stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[1].split("@", 1)[0].rstrip(":") != interface:
            continue
        if "inet" in fields and fields.index("inet") + 1 < len(fields):
            addresses.append(fields[fields.index("inet") + 1])
    return tuple(addresses)


def _read_block(
    runner: Runner, access: DhcpAccess, identity: Path, preflight: DhcpPreflight
) -> BlockCheck:
    """Read the config file, pool interface and service, then check the block."""
    read = run_ssh(
        runner,
        access,
        identity,
        SUDO_SHELL + shlex.quote("cat -- " + shlex.quote(preflight.config_file)),
    )
    text = read.stdout if read.returncode == 0 else None
    addresses: tuple[str, ...] = ()
    active = False
    try:
        reader = reader_for(text) if text is not None else None
        pool = select_pool(reader.read_pool(), preflight.vlan) if reader else None
    except DhcpConfigError:
        reader = None
        pool = None
    if reader and pool and INTERFACE_PATTERN.fullmatch(pool.interface):
        probe = run_ssh(
            runner,
            access,
            identity,
            "ip -o -4 addr show; printf 'service=%s\\n' \"$(systemctl is-active "
            + shlex.quote(reader.service)
            + ')"',
        )
        addresses = _interface_addresses(probe.stdout, pool.interface)
        values, _ = remote_report(probe.stdout, ("service",))
        active = values.get("service") == SERVICE_ACTIVE
    try:
        return check_block(
            text,
            vlan=preflight.vlan,
            cidr=preflight.cidr,
            vips=preflight.vips,
            interface_addresses=addresses,
            service_active=active,
            config_file=preflight.config_file,
        )
    except ValueError as error:
        raise DhcpAccessError("spec block or VIPs are not IPv4") from error


def _first_line(text: str) -> str:
    """Return the first nonblank line of command diagnostics, bounded."""
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:ERROR_TEXT_MAX_CHARS]
    return ""


def enrollment_command(
    login_user: str,
    public_key_line: str,
    comment: str,
    *,
    mode: str,
    sudoers_dir: str = SUDOERS_DIR,
) -> str:
    """Return the remote command that runs ENROLL_SCRIPT as root through sudo.

    :param login_user: Account to create or check on the DHCP host.
    :param public_key_line: Our OpenSSH public key line for its authorized_keys.
    :param comment: GECOS comment of the account enrollment creates.
    :param mode: ENROLL_APPLY writes changes; ENROLL_CHECK only reports them.
    :param sudoers_dir: Directory sudo reads drop-in rules from.
    :raises DhcpAccessError: The mode, user or key line is invalid.
    """
    if mode not in (ENROLL_APPLY, ENROLL_CHECK):
        raise DhcpAccessError("enrollment mode must be apply or check")
    validate_user(login_user, "login user")
    identity = public_key_identity(public_key_line)
    if "\n" in public_key_line or identity is None:
        raise DhcpAccessError("public key must be one OpenSSH public key line")
    script = ENROLL_SCRIPT.format(
        mode=shlex.quote(mode),
        user=shlex.quote(login_user),
        key=shlex.quote(public_key_line),
        key_type=shlex.quote(identity[0]),
        key_body=shlex.quote(identity[1]),
        comment=shlex.quote(comment),
        rule=SUDO_RULE,
        sudoers_dir=shlex.quote(sudoers_dir),
        apply=ENROLL_APPLY,
        check=ENROLL_CHECK,
        yes=ENROLL_CHANGED,
        no=ENROLL_UNCHANGED,
        refused=ENROLL_REFUSED,
        refused_exit=ENROLL_REFUSED_EXIT,
        flag_created=ENROLL_FLAGS[0],
        flag_added=ENROLL_FLAGS[1],
        flag_wrote=ENROLL_FLAGS[2],
    )
    return SUDO_SHELL + shlex.quote(script)


def _run_enrollment(
    runner: Runner,
    access: DhcpAccess,
    identity: Path,
    login_user: str,
    public_key_line: str,
    comment: str,
    mode: str,
) -> EnrollResult:
    """Run the enrollment command over one login and parse its report."""
    result = run_ssh(
        runner,
        access,
        identity,
        enrollment_command(login_user, public_key_line, comment, mode=mode),
    )
    values, _ = remote_report(result.stdout, (*ENROLL_FLAGS, ENROLL_REFUSED))
    refused = values.pop(ENROLL_REFUSED, "")
    return EnrollResult(
        mode, result.returncode, values, refused, _first_line(result.stderr)
    )


def generate_key(
    directory: Path, comment: str, *, runner: Runner = run_native
) -> DhcpKeyPair:
    """Create a new ed25519 key pair in an existing private directory.

    :param directory: Caller-chosen directory; it must exist, be mode 0700
        or stricter and not already hold PRIVATE_KEY_NAME.
    :param comment: Public key comment, from key_comment().
    :param runner: Command runner; tests replace it.
    :returns: Paths of the private and public key files.
    :raises DhcpAccessError: The directory is unsuitable or ssh-keygen failed.
    """
    private_key = directory / PRIVATE_KEY_NAME
    public_key = directory / (PRIVATE_KEY_NAME + ".pub")
    if not directory.is_dir():
        raise DhcpAccessError("key directory does not exist")
    if directory.stat().st_mode & 0o077:
        raise DhcpAccessError("key directory must not be readable by others (0700)")
    if private_key.exists() or public_key.exists():
        raise DhcpAccessError("key directory already holds " + PRIVATE_KEY_NAME)
    result = runner(
        _keygen_command(private_key, comment), timeout=COMMAND_TIMEOUT_SECONDS
    )
    if result.returncode != 0 or not private_key.is_file() or not public_key.is_file():
        raise DhcpAccessError("ssh-keygen did not create the key pair")
    return DhcpKeyPair(private_key, public_key)


def enroll_key(
    access: DhcpAccess,
    initial_key: Path,
    initial_user: str,
    comment: str,
    *,
    mode: str,
    public_key_line: str | None = None,
    runner: Runner = run_native,
    temporary_root: Path | None = None,
) -> EnrollResult:
    """Log in once with the owner's initial key and enroll our key for access.user.

    Through `sudo -n`, the enrollment script refuses root and an existing
    account whose comment is not `comment`, then creates access.user if it
    does not exist, adds our public key line to its authorized_keys and
    installs `/etc/sudoers.d/<user>` with SUDO_RULE, checked by visudo. A
    second run reports no changes. In ENROLL_CHECK mode it writes nothing.
    The initial key is copied to a private temporary file and never stored.

    :param access: Host, login user, our public key and the stored known_hosts;
        access.private_key is not used.
    :param initial_key: The DHCP owner's one-time private key.
    :param initial_user: Account the initial key logs in as; it needs sudo.
    :param comment: GECOS comment of the account, from account_comment().
    :param mode: ENROLL_APPLY or ENROLL_CHECK.
    :param public_key_line: Key line to enroll; read from access.public_key
        when omitted.
    :param runner: Command runner; tests replace it.
    :param temporary_root: Parent of the private working directory.
    :returns: Exit code, change flags, refusal and the first error line.
    :raises DhcpAccessError: An input is invalid.
    :raises subprocess.TimeoutExpired: The login exceeded its timeout.
    """
    validate_user(initial_user, "initial user")
    line = public_key_line or _public_key_line(access.public_key)
    initial = DhcpAccess(
        access.host, initial_user, initial_key, access.public_key, access.known_hosts
    )
    with (
        recoverable_signals(),
        tempfile.TemporaryDirectory(
            prefix="dhcp-enroll-", dir=temporary_root
        ) as temporary,
    ):
        identity = private_copy(initial_key, Path(temporary), "initial")
        return _run_enrollment(
            runner, initial, identity, access.user, line, comment, mode
        )


def verify_access(
    access: DhcpAccess,
    *,
    account: str,
    forbidden_keys: Sequence[Path],
    preflight: DhcpPreflight | None = None,
    runner: Runner = run_native,
    temporary_root: Path | None = None,
) -> DhcpAccessResult:
    """Log in with only the stored key and record what the DHCP host reports.

    The stored private key must derive the stored public key. The login
    offers no other identity, so a successful login used the stored key.
    The enrollment script then runs in check mode as root through the login
    user's sudo and must report no changes. Through the same sudo, every
    account's authorized_keys is listed: our key may open only the login
    user. A forbidden key must differ from our key. A last login with a newly
    generated key that is not enrolled must be refused.

    :param access: Values from access_from_environment().
    :param account: Comment enrollment gave the login account, from
        account_comment(); a personal or shared account does not carry it.
    :param forbidden_keys: Public key files of this project's other keys, such
        as the cluster key in SSH_PUBLIC_KEY_FILE; each must differ from the
        DHCP key; empty when no cluster key exists.
    :param preflight: VLAN, config file and spec block to check with
        check_block(); omitted, no dhcp_* checks run.
    :param runner: Command runner; tests replace it.
    :param temporary_root: Parent of the private working directory.
    :returns: Observations; DhcpAccessResult.passed() is the gate outcome.
    :raises DhcpAccessError: A public key cannot be fingerprinted.
    :raises OSError: A key file cannot be copied.
    :raises subprocess.TimeoutExpired: A command exceeded its timeout.
    """
    observed = runner if isinstance(runner, _WarningRunner) else _WarningRunner(runner)
    runner = observed
    key_fingerprint = _fingerprint(runner, access.public_key, "DHCP public key")
    line = _public_key_line(access.public_key)
    forbidden = tuple(
        _fingerprint(runner, path, "cluster public key " + path.name)
        for path in forbidden_keys
    )
    with (
        recoverable_signals(),
        tempfile.TemporaryDirectory(
            prefix="dhcp-access-", dir=temporary_root
        ) as temporary,
    ):
        workdir = Path(temporary)
        identity = private_copy(access.private_key, workdir, "id")
        derived = runner(
            ("ssh-keygen", "-y", "-f", str(identity)), timeout=COMMAND_TIMEOUT_SECONDS
        )
        stored_key_pair = derived.returncode == 0 and public_key_identity(
            derived.stdout
        ) == public_key_identity(line)
        login = run_ssh(runner, access, identity)
        values, authorized = remote_report(login.stdout)
        enrollment = _run_enrollment(
            runner, access, identity, access.user, line, account, ENROLL_CHECK
        )
        host_keys = _host_keys(run_ssh(runner, access, identity, ALL_KEYS_COMMAND))
        block = _read_block(runner, access, identity, preflight) if preflight else None
        other = workdir / "not-enrolled"
        generated = runner(
            _keygen_command(other, "not enrolled"), timeout=COMMAND_TIMEOUT_SECONDS
        )
        other_login = run_ssh(runner, access, other)
        other_key_rejected = (
            generated.returncode == 0
            and other_login.returncode == SSH_AUTH_FAILURE_EXIT
            and SSH_AUTH_FAILURE_TEXT in other_login.stderr
        )
    return DhcpAccessResult(
        host=access.host,
        user=access.user,
        key_fingerprint=key_fingerprint,
        stored_key_pair=stored_key_pair,
        login_exit=login.returncode,
        login_reported=values.get("login") == LOGIN_SENTINEL,
        login_error=_first_line(login.stderr),
        observed_hostname=values.get("hostname", ""),
        observed_hostname_f=values.get("hostname_f", ""),
        observed_user=values.get("user", ""),
        observed_gecos=values.get("gecos", ""),
        account=account,
        login_uid=values.get("uid", ""),
        sudo_uid=values.get("sudo_uid", ""),
        authorized_fingerprints=authorized,
        enrollment=enrollment,
        host_keys=host_keys,
        forbidden_fingerprints=forbidden,
        other_key_exit=other_login.returncode,
        other_key_rejected=other_key_rejected,
        workdir_removed=not workdir.exists(),
        block=block,
        native_warnings=observed.warnings,
    )


def _retained_caller_directory(root, environment, workspace_path, output, job, fqdn):
    """Read the existing native workspace before resolving an already-retired delete."""
    from scripts.lib.k8s.cluster_workspace import (
        WorkspaceConfig,
        WorkspaceSession,
        read_documents,
        storage_matches,
    )
    from scripts.lib.k8s.kubernetes_jobs import CLEANUP_RESERVE_SECONDS
    from scripts.lib.toolbox.toolbox_promotion import project_api

    if workspace_path is None:
        raise DhcpAccessError("delete caller preflight requires the existing workspace")
    documents = read_documents(
        workspace_path,
        workspace_path.with_name("runner-values.yaml"),
        workspace_path.with_name("workspace-probe.yaml"),
        storage_class=required_env(
            environment, ci_key(project_name(root), WORKSPACE_STORAGE_CLASS)
        ),
    )
    session = WorkspaceSession(
        WorkspaceConfig(
            root,
            Path(required_env(environment, "K8S_DEPLOYER_BOOTSTRAP_KUBECONFIG")),
            required_env(environment, "K8S_DEPLOYER_CI_NAMESPACE"),
            "",
            required_env(environment, "TOOLBOX_CANDIDATE_IMAGE"),
            required_env(environment, "K8S_DEPLOYER_REGISTRY_SECRET"),
            required_env(environment, "CI_PROJECT_PATH"),
            required_env(environment, "CI_COMMIT_REF_NAME"),
            environment.get("POD_NAME") or required_env(environment, "HOSTNAME"),
            job.pod_uid,
            required_env(environment, "CI_RUNNER_ID"),
            required_env(environment, "CI_PIPELINE_ID"),
            output / "workspace",
            time.time() + COMMAND_TIMEOUT_SECONDS + CLEANUP_RESERVE_SECONDS,
        ),
        documents,
        job.identity,
        project_api(environment),
    )
    _namespace, storage_class, pvc, pv = session.storage()
    storage_matches(
        pvc, pv, storage_class, documents.workspace, session.config.namespace
    )
    _pod, mount = session.verify_job_mount()
    return Path(mount) / "clusters" / fqdn


def _caller_preflight(root, environment, inventory, allocation, workspace, output, job):
    """Reuse the lifecycle's verified caller completion without preparing state."""
    from scripts.lib.k8s.cluster_delete_replay import verified_deleted_request
    from scripts.lib.k8s.cluster_lifecycle import caller, complete_caller_input
    from scripts.lib.k8s.cluster_state.contracts import StateError

    try:
        request, submitted = caller(root, environment)
        directory = None
        if request.action == "delete":
            fqdn = (
                submitted["cluster"]["name"] + "." + submitted["cluster"]["baseDomain"]
            )
            directory = _retained_caller_directory(
                root, environment, workspace, output, job, fqdn
            )
            try:
                replay = verified_deleted_request(
                    root,
                    environment,
                    request,
                    submitted,
                    directory,
                    inventory_path=inventory,
                )
            except StateError as error:
                raise DhcpAccessError(
                    f"repeat delete evidence rejected: {error}"
                ) from None
            if replay is not None:
                return replay
        scope = (
            provider_phase(DHCP_ACCESS_JOB + ".netbox")
            if request.action == "create"
            else nullcontext()
        )
        with scope:
            return complete_caller_input(
                request,
                submitted,
                inventory,
                allocation,
                environment,
                directory=directory,
            )
    except DhcpAccessError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        raise DhcpAccessError(
            "caller network preflight is invalid: " + type(error).__name__
        ) from None


def publish_dhcp_access(
    root: Path,
    environment: Mapping[str, str],
    output: Path,
    *,
    spec: Path | None,
    inventory: Path | None = None,
    allocation: Path | None = None,
    workspace: Path | None = None,
    runner: Runner = run_native,
    resolve_identity: Callable[..., tuple[RunIdentity, str]] | None = None,
    scan: Callable[[Path], tuple[bool, int]] | None = None,
) -> dict[str, object]:
    """Run the dhcp.access gate and write its observation and smoke record.

    :param root: Project checkout.
    :param environment: CI job environment.
    :param output: Directory for observation.json.
    :param spec: Deployment spec whose MACHINE_NETWORK_CIDR and VIPs the
        DHCP pre-flight checks.
    :param inventory: Explicit trusted pool inventory for caller input.
    :param allocation: Existing create receipt; no additional allocation is performed.
    :param workspace: Existing workspace manifest for retired-delete read-back.
    :param runner: Command runner; tests replace it.
    :param resolve_identity: Native run identity resolver; tests replace it.
    :param scan: Evidence secret scanner; tests replace it.
    :returns: The written smoke record.
    :raises ValueError: The job name, inventory entry or runner binding is invalid.
    """
    from scripts.lib.toolbox.toolbox_openshift import _scan

    job = registered_job(
        root, environment, DHCP_ACCESS_JOB, resolve_identity=resolve_identity
    )
    scan_timeout = required_positive_integer(
        environment, ci_key(job.project, EVIDENCE_SCAN_TIMEOUT)
    )
    scan_evidence = scan or partial(_scan, timeout=scan_timeout)
    observed = _WarningRunner(runner)
    result: DhcpAccessResult | None = None
    reason = ""
    try:
        preflight = preflight_from(
            environment,
            job.project,
            spec
            if spec is not None
            else _caller_preflight(
                root, environment, inventory, allocation, workspace, output, job
            ),
        )
        scope = (
            provider_phase(DHCP_ACCESS_JOB)
            if environment.get("CLUSTER_ACTION") == "create"
            else nullcontext()
        )
        with scope:
            result = verify_access(
                access_from_environment(environment, job.project),
                account=account_comment(job.project),
                forbidden_keys=cluster_key_files(environment),
                preflight=preflight,
                runner=observed,
            )
    except (DhcpAccessError, OSError, subprocess.SubprocessError) as error:
        reason = native_job.error_reason(error)
    observation: dict[str, object] = (
        result.to_dict() if result else {"status": "failed", "reason": reason}
    )
    checks = result.checks() if result else {}
    probe_checks = dict.fromkeys(native_job.PROBE_CHECKS, False)
    if result is not None:
        probe_checks.update(
            entrypoint=checks.get("login", False),
            negative_path=checks.get("other_key_rejected", False),
            readback=all(
                value
                for name, value in checks.items()
                if name not in ("login", "other_key_rejected", "cleanup")
            ),
            cleanup=checks.get("cleanup", False),
        )

    def scan_with_native_warnings(directory: Path) -> tuple[bool, int]:
        """Include captured probe warnings without duplicating the shared writer."""
        sanitized, warnings = scan_evidence(directory)
        return sanitized, warnings + observed.warnings

    return native_job.publish_registered_record(
        root,
        environment,
        job,
        output,
        observation,
        probe_checks,
        remaining_resources=(
            ["directory/dhcp-access"] if result and not result.workdir_removed else []
        ),
        scan=scan_with_native_warnings,
    )
