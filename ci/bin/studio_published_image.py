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

from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command
from studio_ci.cli import StudioParser, required_env, required_file
from studio_ci.receipts import SHA256, BuildReceipt, PublishedImage


def verify_registry_digest(tag: str, auth: Path, expected: str) -> None:
    """Read Harbor's manifest and verify the digest reported by OpenShift.

    :param tag: Commit tag on the destination repository.
    :param auth: CI file containing registry read credentials.
    :param expected: Build output digest from the completed OpenShift build.
    :raises OSError: The OpenShift client cannot be started.
    :raises NativeCommandError: Registry lookup fails or times out.
    :raises TypeError: The client returns a malformed manifest record.
    :raises ValueError: The manifest digest or membership does not match.
    """
    result = run_command(
        (
            "oc",
            "image",
            "info",
            "--show-multiarch",
            "--output=json",
            f"--registry-config={auth}",
            tag,
        ),
        timeout=60,
    )
    if result.returncode:
        raise NativeCommandError("Harbor image lookup failed", result.returncode)

    document: object = json.loads(result.stdout)
    records: list[object] = document if isinstance(document, list) else [document]
    observed: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            raise TypeError("Harbor returned a malformed image manifest")
        digest = record.get("digest")
        index = record.get("listDigest", "")
        config = record.get("config")
        if (
            not isinstance(digest, str)
            or SHA256.fullmatch(digest) is None
            or digest in observed
            or index not in ("", expected)
            or (index or digest) != expected
            or record.get("contentDigest") != digest
            or not isinstance(config, dict)
            or not isinstance(config.get("os"), str)
            or not isinstance(config.get("architecture"), str)
        ):
            raise ValueError(
                "Harbor manifest does not match the OpenShift build digest"
            )
        observed.add(digest)
    if not observed:
        raise ValueError("Harbor returned no image manifest")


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
        verify_registry_digest(tag, auth, result.digest)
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
