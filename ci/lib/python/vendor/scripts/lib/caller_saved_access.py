"""Qualify caller-local OpenShift credentials against the exact native result."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from uuid import uuid4

from scripts.lib.k8s.cluster_observation import (
    NodePool,
    _condition,
    _nodes,
    _operators,
    observation_bundle,
    validate_target_gate,
)
from scripts.lib.k8s.cluster_state import StateError
from scripts.lib.smoke.smoke_contract import TARGET_GATE_IDS
from scripts.lib.toolbox.toolbox_openshift_provider import oc
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import NativeCommandError
from scripts.lib.toolbox.toolbox_signals import defer_recoverable_signals

from .gitlab_api import decode_json

HOST_KEY_PATTERN: Final = re.compile(
    r"^K8SD_HOST_KEY (ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) ([A-Za-z0-9+/=]+)(?: .*)?$"
)
NODE_NAME: Final = re.compile(r"^[a-z0-9][a-z0-9.-]*[a-z0-9]$")
MACHINE_ID: Final = re.compile(r"^[0-9a-f]{32}$")
HOST_KEYS_COMMAND: Final = """
for key in /host/etc/ssh/ssh_host_{ed25519,ecdsa,rsa}_key.pub; do
  if [ -r "$key" ]; then
    printf 'K8SD_HOST_KEY '
    cat "$key" || exit
  fi
done
"""
PROBE_OWNER_ANNOTATION: Final = "k8s-deployer.spyroot.dev/caller-probe"
SSH_NODE_COMMAND: Final = "hostname; cat /etc/machine-id; id -un"


class SavedTarget:
    """Make bounded Kubernetes and SSH calls using the exact caller-local files."""

    def __init__(
        self, kubeconfig: Path, execute: NativeRunner, deadline: float
    ) -> None:
        """Bind the verified local kubeconfig and the caller's shared deadline."""
        self.kubeconfig = kubeconfig
        self.execute = execute
        self.deadline = deadline

    def command(self, arguments: tuple[str, ...], input_text: str | None = None) -> str:
        """Return a successful response under the original qualification deadline."""
        remaining = int(self.deadline - time.monotonic())
        if remaining <= 0:
            raise StateError("saved credential verification deadline was exhausted")
        try:
            return self.execute(
                arguments, input_text=input_text, timeout=remaining
            ).stdout
        except NativeCommandError as error:
            raise StateError(
                "saved credential verification command failed with exit "
                + str(error.returncode)
            ) from None

    def call(self, *arguments: str, stdin: str | None = None) -> str:
        """Execute through the saved kubeconfig with verified TLS."""
        return self.command(
            oc(self.kubeconfig, "--insecure-skip-tls-verify=false", *arguments), stdin
        )

    def document(self, *arguments: str) -> dict[str, object]:
        """Read one strict Kubernetes JSON document."""
        value = decode_json(self.call(*arguments, "-o", "json").encode())
        if not isinstance(value, dict):
            raise StateError("saved kubeconfig response is not an object")
        return value


def _items(document: Mapping[str, object]) -> list[dict[str, object]]:
    """Require a complete list of JSON objects from an authenticated read."""
    items = document.get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise StateError("saved kubeconfig inventory is incomplete")
    return items


def _live_health(
    target: SavedTarget, state: Mapping[str, object]
) -> list[dict[str, object]]:
    """Replay target checks against current API reads and native identity evidence."""
    expected = state["targetProofs"]
    retained = expected["retainedIdentity"]
    expected_observations = {}
    for proof in expected["proofs"]:
        expected_observations.update(proof["observations"])
    baseline_nodes = _nodes(expected_observations["nodes"])
    name, _, base = state["cluster"].partition(".")
    installer = retained["installer"]
    resolved = {
        "cluster": {"name": name, "baseDomain": base},
        "OPENSHIFT_VERSION": installer["version"],
        "OPENSHIFT_RELEASE_IMAGE": installer["releaseImage"],
        "controlPlane": {
            "replicas": sum(x["pool"] == NodePool.CONTROL_PLANE for x in baseline_nodes)
        },
        "workers": {
            "replicas": sum(x["pool"] == NodePool.WORKER for x in baseline_nodes)
        },
    }
    config = target.document("config", "view", "--minify")
    server = config["clusters"][0]["cluster"]["server"]
    observed = {
        "kubeconfig": config,
        # Native evidence already verifies the release-matched client.
        "clientVersion": expected_observations["clientVersion"],
        "administrator": target.call("whoami").strip(),
        "server": server,
        "infrastructure": target.document("get", "infrastructure", "cluster"),
        "readyz": target.call("get", "--raw=/readyz").strip(),
        "clusterVersion": target.document("get", "clusterversion", "version"),
        "nodes": target.document("get", "nodes"),
    }
    for gate in TARGET_GATE_IDS[:-1]:
        validate_target_gate(gate, resolved, retained, observation_bundle(observed))
    if _nodes(observed["nodes"]) != baseline_nodes:
        raise StateError(
            "saved kubeconfig node inventory differs from native read-back"
        )
    operators = target.document("get", "clusteroperators")
    if not _operators(operators) or _operators(operators) != _operators(
        expected["operators"]
    ):
        raise StateError("saved kubeconfig operator set differs from native read-back")
    for operator in _items(operators):
        _condition(operator, "Progressing", "False")
    return _items(observed["nodes"])


def _owned_namespace_uid(document, namespace: str, owner: str) -> str:
    """Confirm the namespace identity and this execution's ownership marker."""
    metadata = document["metadata"]
    uid = metadata.get("uid")
    if (
        metadata.get("name") != namespace
        or metadata.get("annotations", {}).get(PROBE_OWNER_ANNOTATION) != owner
        or not isinstance(uid, str)
        or not uid
    ):
        raise StateError("node probe namespace identity differs")
    return uid


@contextmanager
def _node_probe_namespace(
    target: SavedTarget, cleanup_deadline: float, remaining: list[str]
) -> Iterator[str]:
    """Track a pending namespace before create and reconcile failures by owner."""
    owner = uuid4().hex
    namespace = "k8sd-caller-access-" + owner
    resource = "namespace/" + namespace
    remaining.append(resource)
    manifest = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": namespace,
            "annotations": {PROBE_OWNER_ANNOTATION: owner},
        },
    }
    uid = None
    try:
        with defer_recoverable_signals():
            created = target.call(
                "create", "-f", "-", "-o", "json", stdin=json.dumps(manifest)
            )
            uid = _owned_namespace_uid(decode_json(created.encode()), namespace, owner)
        yield namespace
    finally:
        with defer_recoverable_signals():
            cleanup = SavedTarget(target.kubeconfig, target.execute, cleanup_deadline)
            _remove_node_probe(cleanup, namespace, owner, uid)
            remaining.remove(resource)


def _remove_node_probe(
    cleanup: SavedTarget, namespace: str, owner: str, uid: str | None
) -> None:
    """Read back ownership and verify absence after UID-guarded removal."""
    current = cleanup.call(
        "get", "namespace", namespace, "--ignore-not-found", "-o", "json"
    )
    if not current.strip():
        if uid is None:
            raise StateError("node probe namespace create outcome remains unconfirmed")
        return
    observed_uid = _owned_namespace_uid(decode_json(current.encode()), namespace, owner)
    if uid is not None and uid != observed_uid:
        raise StateError("node probe namespace was replaced")
    cleanup.call(
        "delete",
        "--raw",
        "/api/v1/namespaces/" + namespace,
        "-f",
        "-",
        stdin=json.dumps(
            {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "preconditions": {"uid": observed_uid},
            }
        ),
    )
    remaining = max(1, int(cleanup.deadline - time.monotonic()))
    cleanup.call(
        "wait", "--for=delete", f"--timeout={remaining}s", "namespace/" + namespace
    )
    if cleanup.call("get", "namespace", namespace, "--ignore-not-found").strip():
        raise StateError("caller node probe namespace remained after cleanup")


def _verify_node_ssh(
    target: SavedTarget,
    node: Mapping[str, object],
    private_key: Path,
    private: Path,
    namespace: str,
) -> dict[str, object]:
    """Pin the host identity from the API and verify SSH using the saved private key."""
    metadata = node["metadata"]
    name = metadata["name"]
    uid = metadata["uid"]
    status = node["status"]
    machine = status["nodeInfo"]["machineID"]
    if not NODE_NAME.fullmatch(name) or not MACHINE_ID.fullmatch(machine) or not uid:
        raise StateError("node identities required for SSH are unavailable")
    addresses = {
        ipaddress.ip_address(item["address"])
        for item in status["addresses"]
        if item["type"] == "InternalIP"
    }
    if len(addresses) != 1:
        raise StateError("node does not have exactly one verified InternalIP")
    address = str(addresses.pop())
    transcript = target.call(
        "debug",
        "node/" + name,
        "--to-namespace=" + namespace,
        "--",
        "/bin/bash",
        "-c",
        HOST_KEYS_COMMAND,
    )
    keys = sorted(
        {
            match.groups()
            for line in transcript.splitlines()
            if (match := HOST_KEY_PATTERN.fullmatch(line))
        }
    )
    if not keys:
        raise StateError("node probe did not return an authenticated host public key")
    known_hosts = private / (name + ".known-hosts")
    with known_hosts.open("x", encoding="utf-8") as output:
        for algorithm, key in keys:
            output.write(f"{address} {algorithm} {key}\n")
    answer = target.command(
        (
            "ssh",
            "-F",
            "/dev/null",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "UserKnownHostsFile=" + str(known_hosts),
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-o",
            "PreferredAuthentications=publickey",
            "-i",
            str(private_key),
            "--",
            "core@" + address,
            SSH_NODE_COMMAND,
        )
    ).splitlines()
    if answer != [name, machine, "core"]:
        raise StateError("SSH returned a different node or account")
    return {
        "node": name,
        "uid": uid,
        "hostKeySHA256": [
            hashlib.sha256(base64.b64decode(key, validate=True)).hexdigest()
            for _, key in keys
        ],
    }


def verify_saved_access(
    state: Mapping[str, object],
    destination: Path,
    private: Path,
    *,
    execute: NativeRunner,
    deadline: float,
    cleanup_seconds: int,
    remaining: list[str],
) -> dict[str, object]:
    """Return sanitized health and every-node SSH proof from the exported originals."""
    target = SavedTarget(
        destination / "kubeconfig", execute, deadline - cleanup_seconds
    )
    nodes = _live_health(target, state)
    with _node_probe_namespace(target, deadline, remaining) as namespace:
        checked = [
            _verify_node_ssh(
                target, node, destination / "ssh_private_key", private, namespace
            )
            for node in nodes
        ]
    if not checked or len({node["uid"] for node in checked}) != len(checked):
        raise StateError("SSH proof did not cover the complete unique node set")
    return {
        "observedAt": datetime.now(UTC).isoformat(),
        "stateCommit": state["credentials"]["state_commit"],
        "kubeconfigSHA256": state["storedKubeconfigSHA256"],
        "apiReady": True,
        "operatorsSettled": True,
        "nodes": sorted(checked, key=lambda item: item["node"]),
        "probeCleanup": "passed",
    }
