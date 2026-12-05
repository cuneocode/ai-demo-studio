#!/usr/bin/env python3
"""Dispatch dev DNS for the address verified by the Studio rollout.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import json
import os
import re
import socket
import sys
from ipaddress import IPv4Address
from pathlib import Path
from typing import Final

from studio_ci.cli import StudioParser, required_env
from studio_ci.cluster import ClusterOperationError, read_load_balancer
from studio_ci.receipts import LoadBalancerReceipt

DNS_NAME: Final = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
)
NAME_ABSENT: Final = {
    socket.EAI_NONAME,
    getattr(socket, "EAI_NODATA", socket.EAI_NONAME),
}


def dns_addresses(host: str) -> set[str]:
    """Read the addresses currently returned for the dev hostname.

    :param host: Fully qualified Studio hostname.
    :returns: Observed IPv4 and IPv6 addresses, or an empty set when absent.
    :raises gaierror: The resolver fails for a reason other than missing data.
    :raises TypeError: The resolver returns a non-IP socket address.
    """
    try:
        records = socket.getaddrinfo(f"{host}.", None, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        if error.errno not in NAME_ABSENT:
            raise
        return set()
    addresses: set[str] = set()
    for record in records:
        address = record[4][0]
        if not isinstance(address, str):
            raise TypeError("DNS returned a non-IP socket address")
        addresses.add(address)
    return addresses


def child_config(host: str, address: IPv4Address) -> str:
    """Prepare the GitLab child configuration for the verified address.

    :param host: Fully qualified Studio hostname.
    :param address: IPv4 allocated to the live LoadBalancer.
    :returns: A GitLab child pipeline as JSON, which GitLab also accepts as YAML.
    :raises OSError: DNS resolution failed.
    :raises ValueError: The name resolves elsewhere or a CI input is missing.
    """
    ip = str(address)
    observed = dns_addresses(host)
    if observed == {ip}:
        return json.dumps(
            {
                "dns:current": {
                    "image": required_env(os.environ, "CI_TOOLBOX_IMAGE"),
                    "tags": [required_env(os.environ, "AI_STUDIO_CI_RUNNER_TAG")],
                    "script": [
                        "echo 'NO_OP: DNS already matches the Studio LoadBalancer.'"
                    ],
                }
            },
            indent=2,
        )
    if observed:
        raise ValueError(f"{host} already resolves to a different address")

    return json.dumps(
        {
            "dns:record": {
                "inherit": {"variables": False},
                "variables": {
                    "DNS_ACTION": "upsert-a",
                    "DNS_HOST": host,
                    "DNS_TARGET_IP": ip,
                    "DNS_TTL": "600",
                },
                "trigger": {
                    "project": required_env(os.environ, "AI_STUDIO_DNS_PROJECT"),
                    "branch": "main",
                    "strategy": "mirror",
                    "forward": {"pipeline_variables": False},
                },
            }
        },
        indent=2,
    )


def main() -> int:
    """Verify the Studio rollout receipt and render the final DNS job.

    :returns: Zero after writing child configuration, or one on failure.
    """
    parser = StudioParser(
        summary="Verify the live Studio LoadBalancer before preparing dev DNS.",
        purpose="Render the DNS child pipeline from the deploy job's receipt.",
        example="python3 ci/bin/prepare_studio_dns.py studio-load-balancer.json",
        options="  ROLLOUT_RECEIPT  JSON receipt from the Studio dev deploy job.",
        output="GitLab child configuration in JSON on stdout.",
        usage="prepare_studio_dns.py ROLLOUT_RECEIPT",
    )
    parser.add_argument("rollout_receipt", type=Path)
    args = parser.parse_args()
    try:
        namespace = required_env(os.environ, "AI_STUDIO_DEV_NAMESPACE")
        commit = required_env(os.environ, "CI_COMMIT_SHA")
        host = required_env(os.environ, "AI_STUDIO_DEV_HOSTNAME")
        if len(host) > 253 or DNS_NAME.fullmatch(host) is None:
            raise ValueError(
                "AI_STUDIO_DEV_HOSTNAME must be a fully qualified DNS name"
            )
        receipt = LoadBalancerReceipt.read(args.rollout_receipt)
        if receipt.namespace != namespace or receipt.commit != commit:
            raise ValueError(
                "the rollout receipt belongs to another namespace or commit"
            )
        service = read_load_balancer(namespace)
        if service != receipt.service:
            raise ValueError(
                "the live Studio LoadBalancer differs from the rollout receipt"
            )
        print(child_config(host, service.address))
    except (ClusterOperationError, OSError, TypeError, ValueError) as error:
        print(f"BLOCKER: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
