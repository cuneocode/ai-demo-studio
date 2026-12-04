"""Render and observe the Studio dev workload through the CI toolbox.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import json
from ipaddress import IPv4Address
from pathlib import Path
from string import Template
from typing import Final

from scripts.lib.toolbox.toolbox_process import NativeCommandError, run_command

from .receipts import PublishedImage, ServiceAddress

WORKLOAD_NAME: Final = "ai-demo-studio"
DEPLOYMENT: Final = f"deployment/{WORKLOAD_NAME}"
SERVICE: Final = f"service/{WORKLOAD_NAME}"


class ClusterOperationError(RuntimeError):
    """An OpenShift operation failed for the selected dev namespace."""


def oc(
    namespace: str,
    operation: str,
    *arguments: str,
    timeout: int = 45,
    payload: str | None = None,
) -> str:
    """Run one toolbox operation against the caller's dev namespace.

    :param namespace: Namespace for the OpenShift command.
    :param operation: Native OpenShift subcommand.
    :param arguments: Arguments for the subcommand.
    :param timeout: Maximum elapsed seconds.
    :param payload: Optional manifest passed through standard input.
    :returns: Captured standard output of the successful command.
    :raises ClusterOperationError: The command fails or times out.
    """
    try:
        result = run_command(
            ("oc", "-n", namespace, operation, *arguments),
            timeout=timeout,
            input_text=payload,
        )
    except NativeCommandError as error:
        raise ClusterOperationError(f"oc {operation} in {namespace} failed") from error
    if result.returncode:
        raise ClusterOperationError(
            f"oc {operation} in {namespace} exited {result.returncode}"
        )
    return result.stdout


def read_load_balancer(namespace: str) -> ServiceAddress:
    """Read the current UID and assigned address of the Studio Service.

    :param namespace: Dev namespace expected to own the Service.
    :returns: Observed Service UID and MetalLB IPv4 address.
    :raises ClusterOperationError: OpenShift does not return the Service.
    :raises TypeError: The Service response is not a JSON object.
    :raises ValueError: The Service identity, type or allocation differs.
    """
    service: object = json.loads(oc(namespace, "get", SERVICE, "-o", "json"))
    if not isinstance(service, dict):
        raise TypeError("OpenShift Service response must be an object")
    metadata = service.get("metadata")
    spec = service.get("spec")
    status = service.get("status")
    if (
        not isinstance(metadata, dict)
        or metadata.get("name") != WORKLOAD_NAME
        or metadata.get("namespace") != namespace
        or not isinstance(spec, dict)
        or spec.get("type") != "LoadBalancer"
        or not isinstance(status, dict)
    ):
        raise ValueError("Studio LoadBalancer identity differs")
    uid = metadata.get("uid")
    load_balancer = status.get("loadBalancer")
    ingress = load_balancer.get("ingress") if isinstance(load_balancer, dict) else None
    if not isinstance(ingress, list) or len(ingress) != 1:
        raise ValueError("expected one MetalLB ingress address")
    allocation = ingress[0]
    ip = allocation.get("ip") if isinstance(allocation, dict) else None
    if not isinstance(uid, str) or not uid or not isinstance(ip, str):
        raise ValueError("the Service does not report a UID and IPv4 address")
    return ServiceAddress(uid, IPv4Address(ip))


def rollout_manifest(path: Path, image: PublishedImage, pull_secret: str) -> str:
    """Render the tracked Deployment and Service with known release inputs.

    :param path: Studio dev YAML template.
    :param image: Verified Harbor image receipt.
    :param pull_secret: Name of the namespace's Kubernetes pull Secret.
    :returns: Deployment and Service YAML for OpenShift apply.
    :raises OSError: The manifest cannot be read.
    :raises KeyError: The template requests an unknown substitution.
    :raises ValueError: The template contains a malformed substitution.
    """
    template = Template(path.read_text(encoding="utf-8"))
    return template.substitute(
        studio_image=json.dumps(image.image), pull_secret=json.dumps(pull_secret)
    )
