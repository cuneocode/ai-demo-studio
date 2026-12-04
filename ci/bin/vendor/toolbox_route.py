#!/usr/bin/env python3
"""Plan the native GitLab toolbox child before entering the shared build lock."""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.lib.native_job import EXIT_INVALID
from scripts.lib.project_config import project_name
from scripts.lib.toolbox.toolbox_child import verify_reuse
from scripts.lib.toolbox.toolbox_route import write_plan


def main() -> int:
    """Write one child plan or verify the immutable image in the reuse child."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", type=Path, metavar="OUTPUT")
    mode.add_argument("--verify-reuse", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    project = project_name(root)
    try:
        if args.verify_reuse:
            verify_reuse(root, project, os.environ)
        else:
            write_plan(root, project, os.environ, args.plan)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        print(f"Toolbox route failed: {type(error).__name__}", file=sys.stderr)
        return EXIT_INVALID
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
