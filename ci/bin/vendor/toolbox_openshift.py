#!/usr/bin/env python3
"""Expose the native OpenShift toolbox lifecycle."""

import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.lib.toolbox.toolbox_openshift import (
    execute,
    presence_image,
    toolbox_fingerprint,
)
from scripts.lib.toolbox.toolbox_output import configure_logging
from scripts.lib.toolbox.toolbox_route import routed_image
from scripts.lib.toolbox.toolbox_signals import recoverable_signals


def main() -> int:
    """Plan by default and mutate only with exact commit confirmation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation", choices=("build", "present"), required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument(
        "--account",
        help="Existing configured Harbor account for native publication preflight.",
    )
    parser.add_argument(
        "--build-result",
        type=Path,
        help="Presence input: verified build dotenv; API requests use --image",
    )
    parser.add_argument("--route-required", choices=("true", "false"), default="false")
    parser.add_argument("--build-config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-commit")
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--log-format", choices=("text", "json"), default="text")
    parser.add_argument(
        "--log-level",
        choices=("debug", "info", "warning", "error"),
        default="info",
    )
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("--run-id", default=uuid.uuid4().hex)
    args = parser.parse_args()
    if args.build_result is not None and args.operation != "present":
        parser.error("--build-result applies only to --operation present")
    if args.route_required == "true" and args.operation != "present":
        parser.error("--route-required applies only to --operation present")
    root = Path(__file__).resolve().parents[2]
    build_config = (
        args.build_config
        if args.build_config.is_absolute()
        else root / args.build_config
    )
    fingerprint = toolbox_fingerprint(root)
    if args.apply and (
        args.confirm_commit != os.environ.get("CI_COMMIT_SHA")
        or not args.confirm_commit
    ):
        parser.error("--apply requires --confirm-commit matching CI_COMMIT_SHA")
    configure_logging(args.log_format, args.log_level, args.run_id, args.log_file)
    try:
        routed = (
            routed_image(root, os.environ) if args.route_required == "true" else None
        )
        if not args.apply:
            image = args.image
            if args.operation == "present":
                image = (
                    routed[0]
                    if routed is not None
                    else presence_image(image, args.build_result, os.environ)
                )
            print(
                json.dumps(
                    {
                        "status": "planned",
                        "operation": args.operation,
                        "image": image,
                        "fingerprint": fingerprint,
                    },
                    sort_keys=True,
                )
            )
            return 0
        with recoverable_signals():
            result = execute(
                root,
                args.operation,
                args.image,
                build_config,
                args.output,
                os.environ,
                timeout=args.timeout,
                run_id=args.run_id,
                build_result=args.build_result,
                **({"routed": routed} if routed is not None else {}),
                **({"account": args.account} if args.account is not None else {}),
            )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(
            "Toolbox OpenShift lifecycle failed: " + type(error).__name__,
            file=sys.stderr,
        )
        return 78
    print(
        json.dumps(
            {
                "status": result.status,
                "digest": result.digest,
                "cleanup_status": result.cleanup_status,
                "reused": result.reused,
            },
            sort_keys=True,
        )
    )
    return 0 if result.status == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
