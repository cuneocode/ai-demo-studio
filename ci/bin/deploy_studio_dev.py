#!/usr/bin/env python3
"""Deploy the verified Harbor image and probe Studio by its MetalLB IP.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import json
import os
import sys
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address
from pathlib import Path

from scripts.lib.project_config import required_env
from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command
from studio_ci.cli import StudioParser
from studio_ci.cluster import (
    DEPLOYMENT,
    SERVICE,
    ClusterOperationError,
    oc,
    read_load_balancer,
    rollout_manifest,
)
from studio_ci.receipts import LoadBalancerReceipt, PublishedImage


def probe_studio(address: IPv4Address) -> None:
    """Verify Studio responds directly at the allocated LoadBalancer address.

    :param address: IPv4 address observed on the Studio Service.
    :raises ValueError: The response is not the Studio HTTP page.
    :raises OSError: The address could not be reached within the timeout.
    :raises HTTPException: The peer did not return a usable HTTP response.
    """
    with closing(HTTPConnection(str(address), timeout=20)) as connection:
        connection.request("GET", "/")
        response = connection.getresponse()
        sample = response.read(128 * 1024)
        if response.status != 200 or b"AI Demo Studio" not in sample:
            raise ValueError(
                f"Studio IP probe did not return its page (HTTP {response.status})"
            )


def main() -> int:
    """Deploy a verified image for the protected release commit.

    :returns: Zero with a plan or an observed rollout receipt, one on failure.
    """
    parser = StudioParser(
        summary="Deploy the Studio preview and verify its LoadBalancer IP.",
        purpose="Plan a deployment using the verified image artifact.",
        example="python3 ci/bin/deploy_studio_dev.py studio-image.json",
        options=(
            "  IMAGE_RECEIPT         JSON result from Harbor read-back.\n"
            "  --apply               Apply the selected image in OpenShift.\n"
            "  --confirm-commit SHA  Required with --apply."
        ),
        output="A JSON plan or observed rollout receipt on stdout.",
        usage="deploy_studio_dev.py IMAGE_RECEIPT [--apply --confirm-commit SHA]",
    )
    parser.add_argument("image_receipt", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-commit")
    args = parser.parse_args()
    try:
        namespace = required_env(os.environ, "AI_STUDIO_DEV_NAMESPACE")
        commit = required_env(os.environ, "CI_COMMIT_SHA")
        repository = required_env(os.environ, "AI_STUDIO_HARBOR_REPOSITORY")
        image = PublishedImage.read(args.image_receipt)
        if image.commit != commit or image.image.rsplit("@", 1)[0] != repository:
            raise ValueError(
                "the Harbor receipt does not match this commit and repository"
            )
        if not args.apply:
            print(
                json.dumps(
                    {"status": "planned", "namespace": namespace, "image": image.image}
                )
            )
            return 0
        branch = required_env(os.environ, "CI_DEFAULT_BRANCH")
        pull_secret = required_env(os.environ, "AI_STUDIO_IMAGE_PULL_SECRET")
        if (
            commit != args.confirm_commit
            or os.environ.get("CI_COMMIT_REF_PROTECTED") != "true"
            or os.environ.get("CI_COMMIT_BRANCH") != branch
        ):
            raise ValueError(
                "apply requires confirmation of the protected default-branch commit"
            )
        source = f"refs/heads/{branch}"
        head = run_command(
            ("git", "ls-remote", "--exit-code", "origin", source), timeout=30
        )
        if head.returncode or head.stdout.split() != [commit, source]:
            raise ValueError("the mirror head could not be verified for this commit")

        template = Path(__file__).resolve().parents[1] / "inventory/k8s/studio-dev.yaml"
        manifest = rollout_manifest(template, image, pull_secret)
        oc(namespace, "get", "namespace", namespace, "-o", "name")
        oc(namespace, "apply", "-f", "-", payload=manifest)
        oc(namespace, "rollout", "status", DEPLOYMENT, "--timeout=5m", timeout=315)
        deployed = oc(
            namespace,
            "get",
            DEPLOYMENT,
            "-o",
            "jsonpath={.spec.template.spec.containers[?(@.name=='studio')].image}",
        )
        if deployed != image.image:
            raise ValueError("the Deployment does not use the verified Harbor digest")
        oc(
            namespace,
            "wait",
            "--for=jsonpath={.status.loadBalancer.ingress}",
            "--timeout=5m",
            SERVICE,
            timeout=315,
        )
        service = read_load_balancer(namespace)
        probe_studio(service.address)
        print(LoadBalancerReceipt(namespace, commit, service).as_json())
    except NativeCommandError:
        print(
            "BLOCKER: the toolbox could not read the GitLab mirror ref.",
            file=sys.stderr,
        )
        return 1
    except (
        ClusterOperationError,
        HTTPException,
        KeyError,
        OSError,
        TypeError,
        ValueError,
    ) as error:
        print(f"BLOCKER: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
