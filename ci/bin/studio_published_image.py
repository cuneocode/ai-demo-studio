#!/usr/bin/env python3
"""Read the published Harbor tag and emit its verified image pin.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import json
import os
import sys
from pathlib import Path

from scripts.lib.image_mirror import resolve_image_tag
from scripts.lib.project_config import required_env, required_file
from scripts.lib.toolbox.toolbox_process import NativeCommandError
from studio_ci.cli import StudioParser
from studio_ci.receipts import BuildReceipt, PublishedImage


def main() -> int:
    """Confirm the Harbor tag matches the digest OpenShift reported.

    :returns: Zero after emitting the release JSON, or one on blocked read-back.
    """
    parser = StudioParser(
        summary="Verify the Harbor image published for this CI commit.",
        purpose="Read the commit tag declared by the completed native build.",
        example="python3 ci/bin/studio_published_image.py studio-build.json",
        options="  BUILD_RESULT  JSON receipt from the native OpenShift build.",
        output="One JSON image receipt on stdout. Failures go to stderr.",
        usage="studio_published_image.py BUILD_RESULT",
    )
    parser.add_argument("build_result", type=Path)
    args = parser.parse_args()
    try:
        commit = required_env(os.environ, "CI_COMMIT_SHA")
        repository = required_env(os.environ, "AI_STUDIO_HARBOR_REPOSITORY")
        auth = required_file(os.environ, "AI_STUDIO_HARBOR_AUTH_FILE")
        result = BuildReceipt.read(args.build_result)
        tag = f"{repository}:{commit}"
        release = PublishedImage(commit, f"{repository}@{result.digest}")
        if result.commit != commit or result.output != tag:
            raise ValueError(
                "the native build receipt has the wrong source or destination"
            )
        if resolve_image_tag(tag, auth, timeout=60) != release.image:
            raise ValueError("Harbor returned a different digest for the commit tag")
    except NativeCommandError:
        print("BLOCKER: the toolbox could not read the Harbor tag.", file=sys.stderr)
        return 1
    except (OSError, TypeError, ValueError) as error:
        print(f"BLOCKER: {error}", file=sys.stderr)
        return 1

    print(json.dumps({"commit": release.commit, "image": release.image}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
