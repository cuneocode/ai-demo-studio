"""Run one private IPAM worker role inside its parent-owned qualification Pod.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import argparse
import os
import sys
from pathlib import Path

from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command

from .models import IpamError
from .pod_recovery import run_worker


def main(argv: list[str] | None = None) -> int:
    """Parse explicit private control paths and report a sanitized worker outcome."""
    parser = argparse.ArgumentParser(
        description="Internal parent-owned IPAM recovery worker"
    )
    parser.add_argument("--role", choices=("writer", "reader"), required=True)
    parser.add_argument("--control", type=Path, required=True)
    parser.add_argument("--credential-file", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        run_worker(
            args.role,
            args.control,
            args.credential_file,
            pod_uid=os.environ.get("PROBE_POD_UID", ""),
        )
    except (IpamError, OSError, ValueError, KeyError, TypeError):
        print(
            "RECOVERY_REQUIRED: inspect parent-owned recovery evidence", file=sys.stderr
        )
        return 1
    return 0


def entrypoint(argv: list[str] | None = None) -> int:
    """Keep the writer outside PID 1 and preserve its observed native status.

    :param argv: Explicit worker arguments, or the process argument vector.
    :returns: The worker exit status, including 128 plus an observed signal.
    """
    arguments = sys.argv[1:] if argv is None else argv
    if os.getpid() != 1:
        return main(arguments)
    try:
        return run_command(
            [sys.executable, "-m", "scripts.lib.ipam.pod_worker", *arguments],
            on_output=lambda text: print(text, end="", file=sys.stderr, flush=True),
        ).returncode
    except NativeCommandError as error:
        return 128 - error.returncode if error.returncode < 0 else error.returncode


if __name__ == "__main__":
    raise SystemExit(entrypoint())
