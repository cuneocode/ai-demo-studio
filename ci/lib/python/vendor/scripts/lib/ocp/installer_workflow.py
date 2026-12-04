"""Verify observed official-installer workflows and dispatch registered gates.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import argparse
import functools
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from scripts.lib.project_config import KUBERNETES_HOST, read_yaml, read_yaml_alias
from scripts.lib.smoke.toolbox_smoke import _static_inventory

PROFILE: Final = "installer.ocp-workflow"
REGISTRY: Final = "gates/manifest.yaml"
REGISTRY_TARGET: Final = "../inventory/ci/smoke-tests.yaml"
ADAPTER: Final = "/bin/bash scripts/ci/installer_workflow.sh"
NATIVE_ACTIONS: Final = {
    "prepare": (("create", "install-config"), ("create", "manifests")),
    "create": (("create", "cluster"),),
    "destroy": (("destroy", "cluster"),),
}
# Journal command name of one request the project's Prism client sends; the
# Bats fixture (tests/fixtures/openshift-nutanix/fake_tool.py) records it.
PRISM_CLIENT_COMMAND: Final = "prism-http"
OBSERVED_TOOLS: Final = frozenset(
    (
        "curl",
        PRISM_CLIENT_COMMAND,
        "dig",
        "oc",
        "openshift-install",
        "ccoctl",
        "sleep",
        "yq",
        "nutanixctl",
    )
)
# Read-only installer calls that name no installation directory.
NATIVE_READS: Final = (("version",), ("coreos", "print-stream-json"))
# The one Prism operation a create may run: the RHCOS image ensure of a
# caller-named preload (DEC-09 in
# docs/exec-plans/active/os-image-preload-cache.md). Its read-only preview
# carries none of these flags; its confirmed apply carries all of them.
IMAGE_ENSURE_COMMAND: Final = ("create", "image")
IMAGE_ENSURE_FLAGS: Final = ("--apply", "--ensure", "--confirm-import")
# nutanixctl's parser accepts unique abbreviations (argparse allow_abbrev), so
# a shortened ensure flag would hide a mutating apply from the flag check.
IMAGE_ENSURE_ABBREVIATED: Final = "Workflow abbreviates an OS image ensure flag"
# Actions whose trace may hold the one Prism write the project's Prism client
# sends: the library's checked cancel of our own stuck image upload
# (scripts/lib/nutanix/prism_stuck_upload.py), on the route _task_cancel_route reads.
TASK_CANCEL_ACTIONS: Final = frozenset(("create", "destroy"))
FORBIDDEN_COMMAND: Final = re.compile(
    r"(?:^|[;&|()]|\b(?:then|do|exec|command|timeout)\s+)\s*"
    r"(?:[^\s;|&]*/)?(?:terraform|tofu|govc|acli|ncli|virt-install|"
    r"qemu-system-\w+|qemu-img|mkisofs|genisoimage|xorriso)(?:\s|$)"
)


def _journal_records(journal: Path) -> list[dict[str, object]]:
    """Read a bounded, nonempty observation journal with typed command records."""
    if (
        journal.is_symlink()
        or not journal.is_file()
        or journal.stat().st_size > 8 * 1024 * 1024
    ):
        raise ValueError("Workflow observations require a bounded ordinary journal")
    records = []
    for line in journal.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if not isinstance(record, dict):
            raise TypeError("Workflow observation must be an object")
        args = record.get("args")
        if (
            not isinstance(record.get("command"), str)
            or record["command"] not in OBSERVED_TOOLS
            or not isinstance(args, list)
            or any(not isinstance(arg, str) for arg in args)
            or record.get("policyViolation", False) is not False
        ):
            raise ValueError("Workflow contains an unexpected external operation")
        records.append(record)
    if not records:
        raise ValueError("Workflow observations are empty")
    return records


def _verify_request(record: Mapping[str, object], action: str) -> None:
    """Allow reads, Prism's POST list/search, and the stuck-upload cancel.

    :param record: One curl or project Prism client observation.
    :param action: Lifecycle action under verification.
    :raises TypeError: The observation carries no request.
    :raises ValueError: The path is not absolute, or the request is any other
        write, including the cancel outside create and destroy or from curl.
    """
    request = record.get("request")
    if not isinstance(request, dict):
        raise TypeError("HTTP observation lacks method and path")
    method, path = request.get("method"), request.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("HTTP observation has no absolute endpoint path")
    if method == "GET" or (method == "POST" and path.endswith(("/list", "/search"))):
        return
    if (
        method == "POST"
        and record.get("command") == PRISM_CLIENT_COMMAND
        and action in TASK_CANCEL_ACTIONS
    ):
        route = _task_cancel_route()
        if route is not None and route.fullmatch(path):
            return
    raise ValueError("Workflow contains a direct HTTP mutation")


@functools.cache
def _task_cancel_route() -> re.Pattern[str] | None:
    """Return the Prism library's v4.1 task cancel route as a full path pattern.

    The route is the library's own TASK_CANCEL_ROUTE, read by name rather than
    from its write table, so a later library release cannot widen what the gate
    accepts. It sits in a module the library does not export at top level.

    :returns: The compiled route, or None when the library is unavailable, so
        a cancel is then rejected.
    """
    try:
        from nutanix_prism_common import ApiRoot
        from nutanix_prism_common.core.api.requests import TASK_CANCEL_ROUTE
    except ImportError:
        return None
    return re.compile(re.escape(ApiRoot.PRISM_V4.value) + TASK_CANCEL_ROUTE.pattern)


def _native_action(
    record: Mapping[str, object], state_dir: Path
) -> tuple[str, str] | None:
    """Bind each native operation to the original retained executable and directory."""
    installer = state_dir / "tools/openshift-install"
    if installer.is_symlink() or not installer.is_file():
        raise ValueError("The original retained installer is unavailable")
    observed_path = record.get("executable")
    if not isinstance(observed_path, str) or observed_path != str(installer):
        raise ValueError("Workflow substituted the retained installer executable")
    with installer.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if record.get("executableSha256") != digest:
        raise ValueError("Workflow installer bytes do not match retained evidence")
    args = record["args"]
    if isinstance(args, list) and tuple(args) in NATIVE_READS:
        return None
    if not isinstance(args, list) or len(args) < 4:
        raise ValueError("Native installer operation is incomplete")
    operation = (args[0], args[1])
    accepted = {item for actions in NATIVE_ACTIONS.values() for item in actions}
    if operation not in accepted or args[2:4] != ["--dir", str(state_dir)]:
        raise ValueError("Native installer action or directory was substituted")
    expected_tail = (
        [] if operation in NATIVE_ACTIONS["prepare"] else ["--log-level=info"]
    )
    if args[4:] != expected_tail:
        raise ValueError("Native installer arguments differ from the official workflow")
    return operation


def _verify_image_ensure(record: Mapping[str, object], action: str) -> None:
    """Allow only the create path's OS image preview and its confirmed apply."""
    args = record["args"]
    # A flag's name is the token before any "=value".
    names = {
        argument.split("=", 1)[0]
        for argument in (args if isinstance(args, list) else ())
        if isinstance(argument, str) and argument.startswith("--")
    }
    if any(
        flag != name and flag.startswith(name)
        for name in names
        for flag in IMAGE_ENSURE_FLAGS
    ):
        raise ValueError(IMAGE_ENSURE_ABBREVIATED)
    present = names.intersection(IMAGE_ENSURE_FLAGS)
    if (
        action != "create"
        or not isinstance(args, list)
        or tuple(args[: len(IMAGE_ENSURE_COMMAND)]) != IMAGE_ENSURE_COMMAND
        or present not in (set(), set(IMAGE_ENSURE_FLAGS))
    ):
        raise ValueError(
            "Workflow contains a Prism operation other than the OS image ensure"
        )


def verify_workflow_trace(journal: Path, state_dir: Path, action: str) -> None:
    """Verify observed native calls independently of the wrapper's success output.

    :param journal: Sanitized observations from one production lifecycle invocation.
    :param state_dir: Original retained installation directory.
    :param action: Expected prepare, create, or destroy operation.
    :raises ValueError: A required call is absent or a forbidden call was observed.
    :raises TypeError: An observation is not a structured command record.
    :raises OSError: Original executable or observations are unavailable.
    """
    if action not in NATIVE_ACTIONS:
        raise ValueError("An explicit supported lifecycle action is required")
    state_dir = state_dir.resolve(strict=True)
    operations = []
    for record in _journal_records(journal):
        if record["command"] in ("curl", PRISM_CLIENT_COMMAND):
            _verify_request(record, action)
        if record["command"] == "nutanixctl":
            _verify_image_ensure(record, action)
        if record["command"] == "openshift-install":
            operation = _native_action(record, state_dir)
            if operation is not None:
                operations.append(operation)
    expected = list(NATIVE_ACTIONS[action])
    accepted = [expected]
    if action == "create":
        accepted.append([*NATIVE_ACTIONS["prepare"], *expected])
    if operations not in accepted:
        raise ValueError(
            "Required official installer calls are missing, repeated, or reordered"
        )


def verify_workflow_source(root: Path) -> None:
    """Reject known alternative provisioners in the lifecycle entry point and owner.

    This bounded callsite check supplements executed hostile-fixture tests; it
    cannot establish the behavior of arbitrary dynamically constructed Bash.

    :param root: Candidate checkout whose lifecycle source is under test.
    :raises ValueError: A known alternative VM/ISO provisioning call is present.
    :raises OSError: A required lifecycle source is unavailable.
    """
    for relative in ("install_cluster.sh", "scripts/lib/openshift_nutanix.sh"):
        path = root / relative
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError("Workflow source must be an ordinary bounded file")
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.lstrip().startswith("#") and FORBIDDEN_COMMAND.search(line):
                raise ValueError(
                    "Workflow source contains an alternative provisioner call"
                )


def job_timeout(seconds: object) -> str | None:
    """Render a registered gate timeout as the GitLab job timeout that must match it.

    :param seconds: The gate's ``timeoutSeconds`` from the smoke inventory.
    :returns: Whole minutes as GitLab job timeout text, such as ``15m``, or None
        when the value is not a positive whole number of minutes.
    """
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, int)
        or seconds <= 0
        or seconds % 60
    ):
        return None
    return f"{seconds // 60}m"


def registered_command(root: Path, profile: str) -> tuple[list[str], int]:
    """Resolve the approved registry alias and require a real blocking CI job.

    :param root: Candidate Git checkout.
    :param profile: Explicit registered workflow profile.
    :returns: Approved command arguments and bounded timeout in seconds.
    :raises ValueError: Registry, ownership, or required CI wiring differs.
    :raises TypeError: The registry document does not have the required shape.
    :raises OSError: Required configuration is unavailable.
    """
    if profile != PROFILE:
        raise ValueError("The requested gate profile is not registered")
    document = read_yaml_alias(root, root / REGISTRY, REGISTRY_TARGET)
    _static_inventory(document, profile)
    if not isinstance(document, dict):
        raise TypeError("Workflow registry must be an object")
    entry = next(
        item
        for item in document["spec"]["tests"]
        if isinstance(item, dict) and item.get("name") == profile
    )
    if (
        entry.get("command") != ADAPTER
        or entry.get("releaseBlocking") is not True
        or entry.get("mutation") is not False
        or entry.get("live-read-back") is not False
        or entry.get("cleanup") is not True
        or job_timeout(entry.get("timeoutSeconds")) is None
        or not entry.get("proves")
    ):
        raise ValueError(
            "Workflow inventory does not define the approved required gate"
        )
    jobs = read_yaml(root / ".gitlab/ci/static.yml")
    job = jobs.get(profile) if isinstance(jobs, dict) else None
    base_job_command = "/bin/bash scripts/check.sh --profile " + profile
    accepted_job_scripts = ([base_job_command], [base_job_command + " --debug"])
    if (
        not isinstance(job, dict)
        or job.get("allow_failure", False) is not False
        or job.get("when") in ("manual", "never")
        or job.get("script") not in accepted_job_scripts
        or job.get("timeout") != job_timeout(entry["timeoutSeconds"])
        or {"job": "toolbox.present", "artifacts": True} not in job.get("needs", [])
    ):
        raise ValueError("Workflow profile requires its nonoptional executable CI job")
    command = shlex.split(entry["command"])
    adapter = root / command[1]
    if adapter.is_symlink() or not adapter.is_file():
        raise ValueError("Workflow gate adapter is unavailable")
    return command, entry["timeoutSeconds"]


def main(arguments: Sequence[str] | None = None) -> int:
    """Parse gate selection, enforce CI execution, and invoke its thin adapter."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--help", action="store_true")
    parser.add_argument("--profile")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(arguments)
    if args.help:
        print(
            json.dumps(
                {
                    "tool": "scripts/check.sh",
                    "profiles": [PROFILE],
                    "debug": "nonsecret CI diagnostics",
                }
            )
        )
        return 0
    root = Path(__file__).resolve().parents[3]
    if (
        os.environ.get("CI") != "true"
        or os.environ.get("GITLAB_CI") != "true"
        or not os.environ.get(KUBERNETES_HOST)
        or Path(os.environ.get("CI_PROJECT_DIR", "/")).resolve() != root
        or os.environ.get("CI_JOB_NAME") != args.profile
    ):
        print(
            f"BLOCKER: {PROFILE} cannot run outside its Kubernetes CI job.",
            file=sys.stderr,
        )
        return os.EX_UNAVAILABLE
    try:
        command, timeout = registered_command(root, args.profile)
        verify_workflow_source(root)
        if args.debug:
            command.append("--debug")
        return subprocess.run(
            command, cwd=root, timeout=timeout, check=False
        ).returncode
    except (OSError, TypeError, ValueError, subprocess.TimeoutExpired):
        print(
            f"BLOCKER: {PROFILE} registry, source, or execution validation failed.",
            file=sys.stderr,
        )
        return os.EX_DATAERR


if __name__ == "__main__":
    raise SystemExit(main())
