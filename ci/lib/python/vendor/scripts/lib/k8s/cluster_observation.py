"""Validate fresh OpenShift and Prism observations for cluster.created evidence.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final, NoReturn, TypedDict
from urllib.parse import urlsplit
from uuid import UUID

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable

from scripts.lib.deployment_spec import (
    InputMode,
    InputValidationError,
    ValidationIssue,
    load_schema,
    validate_input,
)
from scripts.lib.ocp.installer_categories import INSTALLER_CLUSTER_CATEGORY
from scripts.lib.smoke.smoke_contract import TARGET_GATE_IDS
from scripts.lib.toolbox.toolbox_signals import recoverable_signals

PROVIDER_PREFIX: Final = "nutanix://"
CONTROL_PLANE_LABELS: Final = frozenset(
    ("node-role.kubernetes.io/master", "node-role.kubernetes.io/control-plane")
)
WORKER_LABEL: Final = "node-role.kubernetes.io/worker"
REQUIRED_RECEIPT_FORMATS: Final = frozenset(("date-time", "uri", "uuid"))


class NodePool(StrEnum):
    """Identify the requested pool after control-plane role precedence."""

    CONTROL_PLANE = "controlPlane"
    WORKER = "worker"


class OperatorReceipt(TypedDict):
    """Record one uniquely named, healthy ClusterOperator."""

    name: str
    available: bool
    degraded: bool


class NodeReceipt(TypedDict):
    """Bind one Ready node to its normalized provider VM UUID."""

    name: str
    pool: NodePool
    ready: bool
    providerID: str
    vmUUID: str


class VMReceipt(TypedDict):
    """Retain only the already classified owned VM identity."""

    uuid: str
    name: str


class ExpectedNodes(TypedDict):
    """Carry replica counts validated by the deployment schema."""

    controlPlane: int
    workers: int


class InfrastructureReceipt(TypedDict):
    """Record the observed infrastructure identity and platform."""

    name: str
    platform: str


class APIReceipt(TypedDict):
    """Record the independently observed target API readiness."""

    server: str
    administrator: str
    readyz: str
    clusterVersionAvailable: bool


class CreatedClusterReceipt(TypedDict):
    """Expose the approved private cluster.created receipt contract."""

    schemaVersion: str
    gate: str
    status: str
    sourceCommit: str
    inputFingerprint: str
    runId: str | None
    observedAt: str
    clusterFQDN: str
    infrastructureID: str
    infrastructure: InfrastructureReceipt
    api: APIReceipt
    expectedNodes: ExpectedNodes
    operators: list[OperatorReceipt]
    nodes: list[NodeReceipt]
    ownedVMs: list[VMReceipt]


@dataclass(frozen=True, slots=True)
class ObservationBundle:
    """Carry fresh command results without retaining input credentials."""

    server: object
    administrator: object
    readyz: object
    infrastructure: object
    cluster_version: object
    operators: object
    nodes: object
    owned_vms: object
    kubeconfig: object = None
    client_version: object = None
    boot_storage: object = None


class OwnedVMObservation(TypedDict):
    """Retain the selected VM's actual ownership, disks and NICs."""

    uuid: str
    name: str
    category: str
    disks: list[Mapping[str, object]]
    nics: list[Mapping[str, object]]


class TargetProof(TypedDict):
    """Bind one ordered target read to its sanitized observations."""

    gate: str
    status: str
    order: int
    observedAt: str
    observations: dict[str, object]


def _reject(field: str, rule: str) -> NoReturn:
    """Reject an observation using only caller-controlled diagnostic labels.

    :param field: Fixed contract field, never an observed object name.
    :param rule: Value-free explanation of the failed assertion.
    :raises InputValidationError: Always, without retaining observed values.
    """
    raise InputValidationError((ValidationIssue((field,), rule),))


def _object(value: object, field: str) -> Mapping[str, object]:
    """Narrow a decoded resource to the object interface used by the verifier.

    :param value: Decoded JSON resource or nested record.
    :param field: Fixed diagnostic field.
    :returns: The original object without mutation.
    :raises InputValidationError: The resource is not an object.
    """
    if not isinstance(value, Mapping):
        _reject(field, "object required")
    return value


def _text(value: object, field: str) -> str:
    """Require a nonempty text identity without echoing rejected contents.

    :param value: Decoded identity.
    :param field: Fixed diagnostic field.
    :returns: Nonempty text.
    :raises InputValidationError: The identity is absent or not text.
    """
    if not isinstance(value, str) or not value:
        _reject(field, "nonempty text required")
    return value


def _records(value: object, field: str) -> list[Mapping[str, object]]:
    """Require a JSON array of resource objects.

    :param value: Decoded collection.
    :param field: Fixed diagnostic field.
    :returns: Resource object references in observation order.
    :raises InputValidationError: The collection or a member has the wrong type.
    """
    if not isinstance(value, list):
        _reject(field, "array required")
    return [_object(item, field) for item in value]


def _condition(resource: Mapping[str, object], kind: str, status: str) -> None:
    """Require one unambiguous Kubernetes condition with the expected status.

    :param resource: Observed Kubernetes resource.
    :param kind: Required condition type.
    :param status: Expected Kubernetes string status.
    :raises InputValidationError: The condition is absent, ambiguous or wrong.
    """
    current = _object(resource.get("status"), "conditions")
    matches = [
        item
        for item in _records(current.get("conditions"), "conditions")
        if item.get("type") == kind
    ]
    if len(matches) != 1 or matches[0].get("status") != status:
        _reject("conditions", "required condition is missing or contradictory")


def _uuid(value: object, field: str) -> str:
    """Normalize a UUID for identity comparison across OpenShift and Prism.

    :param value: Observed UUID text.
    :param field: Fixed diagnostic field.
    :returns: Lowercase canonical UUID text.
    :raises InputValidationError: The value is not a UUID.
    """
    text = _text(value, field)
    try:
        return str(UUID(text))
    except ValueError:
        _reject(field, "UUID required")


def _endpoint(server: object, fqdn: str) -> str:
    """Bind an observed HTTPS API URL to the expected cluster endpoint.

    :param server: Observed API URL.
    :param fqdn: Expected cluster DNS identity from the resolved input.
    :returns: The observed URL after endpoint verification.
    :raises InputValidationError: Scheme, host, port or URL components differ.
    """
    text = _text(server, "api")
    try:
        endpoint = urlsplit(text)
        valid = (
            endpoint.scheme == "https"
            and endpoint.hostname == f"api.{fqdn}".lower()
            and endpoint.port == 6443
            and endpoint.path in ("", "/")
            and not endpoint.query
            and not endpoint.fragment
            and endpoint.username is None
            and endpoint.password is None
            and not any(character.isspace() for character in text)
        )
    except ValueError:
        valid = False
    if not valid:
        _reject("api", "server does not identify the expected cluster endpoint")
    return text


def _unique(values: Sequence[str], field: str) -> None:
    """Reject ambiguous resource identities after normalization.

    :param values: Observed identity strings.
    :param field: Fixed diagnostic field.
    :raises InputValidationError: At least one identity is repeated.
    """
    if len(set(values)) != len(values):
        _reject(field, "identities must be unique")


def validate_receipt(
    receipt: object,
    spec_schema: Mapping[str, object],
    receipt_schema: Mapping[str, object],
) -> None:
    """Validate receipt structure, local references, formats and identity bijection.

    :param receipt: Candidate private cluster.created receipt.
    :param spec_schema: Existing deployment schema providing replica constraints.
    :param receipt_schema: Approved cluster-created schema.
    :raises InputValidationError: Required format checkers are unavailable or
        structure, formats or semantic assertions fail.
    :raises SchemaError: A supplied schema is invalid.
    :raises Unresolvable: A reference is absent from the offline registry.
    """
    format_checker = Draft202012Validator.FORMAT_CHECKER
    if not REQUIRED_RECEIPT_FORMATS.issubset(format_checker.checkers):
        _reject("receipt", "required schema format checkers are unavailable")
    Draft202012Validator.check_schema(receipt_schema)
    registry = Registry().with_resource(
        _text(spec_schema.get("$id"), "schema"),
        Resource.from_contents(spec_schema),
    )
    validator = Draft202012Validator(
        receipt_schema,
        registry=registry,
        format_checker=format_checker,
    )
    if next(validator.iter_errors(receipt), None) is not None:
        _reject("receipt", "cluster-created schema validation failed")
    document = _object(receipt, "receipt")
    fqdn = _text(document.get("clusterFQDN"), "clusterFQDN")
    api = _object(document.get("api"), "api")
    _endpoint(api.get("server"), fqdn)
    infrastructure = _object(document.get("infrastructure"), "infrastructure")
    if infrastructure.get("name") != document.get("infrastructureID"):
        _reject("infrastructure", "infrastructure identity differs")
    operators = _records(document.get("operators"), "operators")
    nodes = _records(document.get("nodes"), "nodes")
    owned = _records(document.get("ownedVMs"), "ownedVMs")
    for field, records in (
        ("operators", operators),
        ("nodes", nodes),
        ("ownedVMs", owned),
    ):
        _unique([_text(item.get("name"), field) for item in records], field)
    expected = _object(document.get("expectedNodes"), "expectedNodes")
    for pool, key in (
        (NodePool.CONTROL_PLANE, "controlPlane"),
        (NodePool.WORKER, "workers"),
    ):
        if sum(node.get("pool") == pool for node in nodes) != expected.get(key):
            _reject("nodes", "Ready node pools differ from requested replicas")
    node_uuids = [_uuid(node.get("vmUUID"), "nodes") for node in nodes]
    vm_uuids = [_uuid(vm.get("uuid"), "ownedVMs") for vm in owned]
    _unique(node_uuids, "nodes")
    _unique(vm_uuids, "ownedVMs")
    for node, vm_uuid in zip(nodes, node_uuids, strict=True):
        provider = _text(node.get("providerID"), "nodes")
        if _uuid(provider.removeprefix(PROVIDER_PREFIX), "nodes") != vm_uuid:
            _reject("nodes", "provider identity differs from the correlated VM")
    if set(node_uuids) != set(vm_uuids):
        _reject("ownedVMs", "nodes must match the complete owned VM set")


def _operators(value: object) -> list[OperatorReceipt]:
    """Reduce fresh operator resources to condition-verified identities.

    :param value: ClusterOperatorList JSON from the target API.
    :returns: Sanitized operators sorted by name.
    :raises InputValidationError: Collection or required conditions are invalid.
    """
    result: list[OperatorReceipt] = []
    for operator in _records(_object(value, "operators").get("items"), "operators"):
        name = _text(
            _object(operator.get("metadata"), "operators").get("name"), "operators"
        )
        _condition(operator, "Available", "True")
        _condition(operator, "Degraded", "False")
        result.append({"name": name, "available": True, "degraded": False})
    return sorted(result, key=lambda item: item["name"])


def _nodes(value: object) -> list[NodeReceipt]:
    """Classify Ready nodes with control-plane precedence and provider identities.

    :param value: NodeList JSON from the target API.
    :returns: Sanitized nodes sorted by name.
    :raises InputValidationError: Readiness, role or provider identity is invalid.
    """
    result: list[NodeReceipt] = []
    for node in _records(_object(value, "nodes").get("items"), "nodes"):
        metadata = _object(node.get("metadata"), "nodes")
        name = _text(metadata.get("name"), "nodes")
        labels = _object(metadata.get("labels"), "nodes")
        if CONTROL_PLANE_LABELS.intersection(labels):
            pool = NodePool.CONTROL_PLANE
        elif WORKER_LABEL in labels:
            pool = NodePool.WORKER
        else:
            _reject("nodes", "node has no requested pool role")
        _condition(node, "Ready", "True")
        provider = _text(_object(node.get("spec"), "nodes").get("providerID"), "nodes")
        if not provider.startswith(PROVIDER_PREFIX):
            _reject("nodes", "Nutanix provider identity required")
        result.append(
            {
                "name": name,
                "pool": pool,
                "ready": True,
                "providerID": provider,
                "vmUUID": _uuid(provider.removeprefix(PROVIDER_PREFIX), "nodes"),
            }
        )
    return sorted(result, key=lambda item: item["name"])


def _timestamp(value: object, field: str) -> datetime:
    """Parse an observation time with an explicit UTC offset.

    :param value: RFC3339 timestamp.
    :param field: Value-free diagnostic label.
    :returns: Timezone-aware timestamp.
    :raises InputValidationError: The timestamp is invalid or lacks an offset.
    """
    try:
        result = datetime.fromisoformat(_text(value, field).replace("Z", "+00:00"))
    except ValueError:
        _reject(field, "timezone-aware observation time required")
    if result.tzinfo is None:
        _reject(field, "timezone-aware observation time required")
    return result


def _owned_identity(vm: Mapping[str, object], infrastructure_id: str) -> VMReceipt:
    """Validate both existing Prism ownership signals for one selected VM.

    :param vm: Classified Prism VM observation.
    :param infrastructure_id: Original installer infrastructure identity.
    :returns: Normalized VM identity.
    :raises InputValidationError: Name, category or UUID contradict ownership.
    """
    name = _text(vm.get("name"), "ownedVMs")
    category = vm.get("category", "")
    if not name.startswith(infrastructure_id + "-") or category not in (
        "",
        infrastructure_id,
    ):
        _reject("ownedVMs", "VM ownership differs from original infrastructure")
    return {"uuid": _uuid(vm.get("uuid"), "ownedVMs"), "name": name}


def classify_owned_vms(
    response: object, infrastructure_id: str
) -> list[OwnedVMObservation]:
    """Select the complete original-owned VM set from an already complete list.

    :param response: Complete Prism v3 list response from the existing API owner.
    :param infrastructure_id: Original installer infrastructure identity.
    :returns: Owned VM records, including raw observed disk and NIC fields.
    :raises InputValidationError: Ownership is contradictory or identities repeat.
    """
    result: list[OwnedVMObservation] = []
    for entity in _records(_object(response, "prism").get("entities"), "prism"):
        metadata = _object(entity.get("metadata"), "prism")
        status = _object(entity.get("status") or {}, "prism")
        spec = _object(entity.get("spec") or {}, "prism")
        name = status.get("name") or spec.get("name") or metadata.get("name") or ""
        category = (
            _object(metadata.get("categories") or {}, "prism").get(
                INSTALLER_CLUSTER_CATEGORY
            )
            or ""
        )
        if (
            not (isinstance(name, str) and name.startswith(infrastructure_id + "-"))
            and category != infrastructure_id
        ):
            continue
        identity = _owned_identity(
            {"uuid": metadata.get("uuid"), "name": name, "category": category},
            infrastructure_id,
        )
        resources = _object(status.get("resources") or {}, "prism")
        result.append(
            {
                **identity,
                "category": category,
                "disks": _records(resources.get("disk_list", []), "disks"),
                "nics": _records(resources.get("nic_list", []), "nics"),
            }
        )
    _unique([vm["uuid"] for vm in result], "ownedVMs")
    _unique([vm["name"] for vm in result], "ownedVMs")
    return sorted(result, key=lambda vm: vm["uuid"])


def _boot_container(vm: Mapping[str, object]) -> str:
    """Read the unambiguous observed system disk container without placement policy.

    :param vm: Owned Prism VM with observed disk records.
    :returns: Actual boot-container UUID, whether selected or installer-chosen.
    :raises InputValidationError: Boot attachment is absent or ambiguous.
    """
    candidates = []
    for disk in _records(vm.get("disks"), "disks"):
        device = _object(disk.get("device_properties"), "disks")
        if device.get("device_type") != "DISK":
            continue
        address = _object(device.get("disk_address"), "disks")
        if address.get("device_index") == 0:
            storage = _object(disk.get("storage_config"), "disks")
            container = _object(storage.get("storage_container_reference"), "disks")
            candidates.append(_uuid(container.get("uuid"), "disks"))
    if len(candidates) != 1:
        _reject("disks", "one observed boot disk container required")
    return candidates[0]


def validate_owned_vm_observations(
    observations: object, retained_identity: object
) -> list[OwnedVMObservation]:
    """Verify selected VM ownership, actual NIC attachment and observed boot storage.

    :param observations: Classified VM array; empty is valid for a pre-create read.
    :param retained_identity: Original infrastructure and requested subnet identity.
    :returns: Normalized selected VM observations, including bootstrap when present.
    :raises InputValidationError: Ownership, NIC/subnet or boot evidence is invalid.
    """
    retained = _object(retained_identity, "retainedIdentity")
    infrastructure_id = _text(retained.get("infrastructureID"), "infrastructureID")
    subnet = _uuid(retained.get("subnetUUID"), "subnetUUID")
    result: list[OwnedVMObservation] = []
    for vm in _records(observations, "ownedVMs"):
        identity = _owned_identity(vm, infrastructure_id)
        nics = _records(vm.get("nics"), "nics")
        nic_ids = []
        attachments = []
        for nic in nics:
            nic_ids.append(_text(nic.get("uuid") or nic.get("mac_address"), "nics"))
            reference = _object(nic.get("subnet_reference"), "nics")
            attachments.append(_uuid(reference.get("uuid"), "nics"))
        _unique(nic_ids, "nics")
        if attachments.count(subnet) != 1:
            _reject(
                "nics", "one unambiguous attachment to the selected subnet required"
            )
        _boot_container(vm)
        result.append(
            {
                **identity,
                "category": str(vm.get("category", "")),
                "disks": _records(vm.get("disks"), "disks"),
                "nics": nics,
            }
        )
    _unique([vm["uuid"] for vm in result], "ownedVMs")
    _unique([vm["name"] for vm in result], "ownedVMs")
    return sorted(result, key=lambda vm: vm["uuid"])


def _requested_nodes(
    deployment: Mapping[str, object], observations: object
) -> list[NodeReceipt]:
    """Require exact requested Ready pools before consulting Prism.

    :param deployment: Validated resolved deployment input.
    :param observations: Current NodeList response.
    :returns: Normalized nodes with control-plane role precedence.
    :raises InputValidationError: Counts or unique identities differ.
    """
    nodes = _nodes(observations)
    for pool, key in (
        (NodePool.CONTROL_PLANE, "controlPlane"),
        (NodePool.WORKER, "workers"),
    ):
        expected = _object(deployment.get(key), "expectedNodes").get("replicas")
        if sum(node["pool"] == pool for node in nodes) != expected:
            _reject("nodes", "Ready node pools differ from requested replicas")
    _unique([node["name"] for node in nodes], "nodes")
    _unique([node["vmUUID"] for node in nodes], "nodes")
    return nodes


def _completed_release(
    deployment: Mapping[str, object], retained: Mapping[str, object], value: object
) -> None:
    """Require the current completed installed release to match the retained request.

    :param deployment: Resolved requested version and release image.
    :param retained: Original installer tool identity.
    :param value: Fresh ClusterVersion response.
    :raises InputValidationError: Availability, completion or requested identity differs.
    """
    resource = _object(value, "clusterVersion")
    _condition(resource, "Available", "True")
    status = _object(resource.get("status"), "clusterVersion")
    desired = _object(status.get("desired"), "clusterVersion")
    history = _records(status.get("history"), "clusterVersion")
    installer = _object(retained.get("installer"), "retainedIdentity")
    if not history or history[0].get("state") != "Completed":
        _reject("clusterVersion", "current completed release required")
    _timestamp(history[0].get("completionTime"), "clusterVersion")
    for key, request, retained_key in (
        ("version", "OPENSHIFT_VERSION", "version"),
        ("image", "OPENSHIFT_RELEASE_IMAGE", "releaseImage"),
    ):
        expected = _text(deployment.get(request), "clusterVersion")
        if (
            desired.get(key) != expected
            or history[0].get(key) != expected
            or installer.get(retained_key) != expected
        ):
            _reject("clusterVersion", "current release differs from retained request")
    if any(
        condition.get("type") == "Progressing" and condition.get("status") != "False"
        for condition in _records(status.get("conditions"), "clusterVersion")
    ):
        _reject("clusterVersion", "in-progress release cannot prove completion")


def validate_target_gate(
    gate: str,
    resolved_input: object,
    retained_identity: object,
    observations: ObservationBundle,
) -> None:
    """Validate one target qualification using the canonical shared semantics.

    :param gate: One of the seven ordered target gate identifiers.
    :param resolved_input: Resolved request, retained only in memory.
    :param retained_identity: Original installer infrastructure/tool identity.
    :param observations: Command results available through this qualification.
    :raises InputValidationError: The named qualification has missing or invalid evidence.
    """
    deployment = _object(resolved_input, "input")
    cluster = _object(deployment.get("cluster"), "clusterFQDN")
    fqdn = f"{cluster.get('name')}.{cluster.get('baseDomain')}"
    retained = _object(retained_identity, "retainedIdentity")
    if retained.get("clusterFQDN") != fqdn:
        _reject("clusterFQDN", "retained target differs from the resolved input")
    if gate == TARGET_GATE_IDS[0]:
        config = _object(observations.kubeconfig, "kubeconfig")
        clusters = _records(config.get("clusters"), "kubeconfig")
        if len(clusters) != 1:
            _reject("kubeconfig", "one effective target cluster required")
        effective = _object(clusters[0].get("cluster"), "kubeconfig")
        if effective.get("insecure-skip-tls-verify", False) is not False:
            _reject("kubeconfig", "effective TLS verification must remain enabled")
        _endpoint(effective.get("server"), fqdn)
        client = _object(observations.client_version, "clientVersion")
        if client.get("releaseClientVersion") != deployment.get("OPENSHIFT_VERSION"):
            _reject("clientVersion", "retained oc does not match requested release")
    elif gate == TARGET_GATE_IDS[1]:
        if observations.administrator != "system:admin":
            _reject("api", "administrator identity verification failed")
    elif gate == TARGET_GATE_IDS[2]:
        _endpoint(observations.server, fqdn)
        infrastructure = _object(observations.infrastructure, "infrastructure")
        status = _object(infrastructure.get("status"), "infrastructure")
        platform = _object(status.get("platformStatus"), "infrastructure").get("type")
        if (
            status.get("infrastructureName") != retained.get("infrastructureID")
            or platform != "Nutanix"
        ):
            _reject(
                "infrastructure", "target infrastructure identity or platform differs"
            )
        _endpoint(status.get("apiServerURL"), fqdn)
    elif gate == TARGET_GATE_IDS[3]:
        if observations.readyz != "ok":
            _reject("api", "readyz verification failed")
    elif gate == TARGET_GATE_IDS[4]:
        _completed_release(deployment, retained, observations.cluster_version)
    elif gate == TARGET_GATE_IDS[5]:
        _requested_nodes(deployment, observations.nodes)
    elif gate == TARGET_GATE_IDS[6]:
        if retained.get("subnetUUID") != deployment.get("PRISM_SUBNET_UUID"):
            _reject("subnetUUID", "retained subnet differs from requested subnet")
        owned = validate_owned_vm_observations(observations.owned_vms, retained)
        nodes = _requested_nodes(deployment, observations.nodes)
        if {node["vmUUID"] for node in nodes} != {vm["uuid"] for vm in owned}:
            _reject("ownedVMs", "nodes must match the complete owned VM set")
        boot = _object(observations.boot_storage, "bootStorage")
        if (
            boot.get("gate") != "prism.vm-system-disks.selected"
            or boot.get("status") != "passed"
            or boot.get("amendment") != "A1"
            or boot.get("infrastructureID") != retained.get("infrastructureID")
            or boot.get("selectedContainerIsBootPlacementRequirement") is not False
            or boot.get("selectedInfrastructureContainerUUID")
            != deployment.get("PRISM_STORAGE_CONTAINER_UUID")
        ):
            _reject("bootStorage", "same-target Amendment A1 storage evidence required")
        actual = {vm["uuid"]: (vm["name"], _boot_container(vm)) for vm in owned}
        reported = _records(boot.get("vms"), "bootStorage")
        _unique(
            [_uuid(vm.get("uuid"), "bootStorage") for vm in reported], "bootStorage"
        )
        observed = {
            _uuid(vm.get("uuid"), "bootStorage"): (
                _text(vm.get("name"), "bootStorage"),
                _uuid(vm.get("bootContainerUUID"), "bootStorage"),
            )
            for vm in reported
        }
        if observed != actual:
            _reject("bootStorage", "boot receipt differs from current owned VM disks")
    else:
        _reject("gate", "unknown target qualification")


def build_receipt(
    resolved_input: object,
    retained_identity: object,
    observations: ObservationBundle,
    *,
    spec_schema: Mapping[str, object],
    receipt_schema: Mapping[str, object],
    run_id: str | None,
    observed_at: str,
) -> CreatedClusterReceipt:
    """Build passing evidence only from matching, healthy target observations.

    :param resolved_input: Complete deployment input, including replica requests.
    :param retained_identity: Identity already checked by the retained-state verifier.
    :param observations: Fresh target reads and the complete classified owned VM set.
    :param spec_schema: Existing deployment schema used for input validation.
    :param receipt_schema: Approved receipt schema with local replica references.
    :param run_id: Existing caller run identity, or None when absent.
    :param observed_at: Caller-supplied RFC3339 observation timestamp.
    :returns: A schema-valid, sanitized receipt without mutating external state.
    :raises InputValidationError: Any input, observation or receipt assertion fails.
    :raises SchemaError: A supplied schema is invalid.
    :raises Unresolvable: A schema reference is absent from the offline registry.
    """
    validate_input(resolved_input, spec_schema, mode=InputMode.RESOLVED)
    for gate in TARGET_GATE_IDS:
        validate_target_gate(gate, resolved_input, retained_identity, observations)
    deployment = _object(resolved_input, "input")
    cluster = _object(deployment.get("cluster"), "clusterFQDN")
    fqdn = f"{cluster['name']}.{cluster['baseDomain']}"
    retained = _object(retained_identity, "retainedIdentity")
    infrastructure_id = _text(retained.get("infrastructureID"), "infrastructureID")
    infrastructure = _object(observations.infrastructure, "infrastructure")
    status = _object(infrastructure.get("status"), "infrastructure")
    name = _text(status.get("infrastructureName"), "infrastructure")
    server = _endpoint(observations.server, fqdn)
    counts: dict[str, int] = {}
    for key in ("controlPlane", "workers"):
        replicas = _object(deployment.get(key), "expectedNodes").get("replicas")
        if not isinstance(replicas, (int, float)):
            _reject("expectedNodes", "validated replica count required")
        counts[key] = int(replicas)
    owned: list[VMReceipt] = [
        {
            "uuid": _uuid(vm.get("uuid"), "ownedVMs"),
            "name": _text(vm.get("name"), "ownedVMs"),
        }
        for vm in _records(observations.owned_vms, "ownedVMs")
    ]
    receipt: CreatedClusterReceipt = {
        "schemaVersion": "1.0.0",
        "gate": "cluster.created",
        "status": "passed",
        "sourceCommit": _text(retained.get("sourceCommit"), "sourceCommit"),
        "inputFingerprint": _text(retained.get("inputFingerprint"), "inputFingerprint"),
        "runId": run_id,
        "observedAt": observed_at,
        "clusterFQDN": fqdn,
        "infrastructureID": infrastructure_id,
        "infrastructure": {"name": name, "platform": "Nutanix"},
        "api": {
            "server": server,
            "administrator": "system:admin",
            "readyz": "ok",
            "clusterVersionAvailable": True,
        },
        "expectedNodes": {
            "controlPlane": counts["controlPlane"],
            "workers": counts["workers"],
        },
        "operators": _operators(observations.operators),
        "nodes": _nodes(observations.nodes),
        "ownedVMs": sorted(owned, key=lambda item: item["uuid"]),
    }
    validate_receipt(receipt, spec_schema, receipt_schema)
    return receipt


OBSERVATION_FIELDS: Final = MappingProxyType(
    {
        "server": "server",
        "administrator": "administrator",
        "readyz": "readyz",
        "infrastructure": "infrastructure",
        "clusterVersion": "cluster_version",
        "operators": "operators",
        "nodes": "nodes",
        "ownedVMs": "owned_vms",
        "kubeconfig": "kubeconfig",
        "clientVersion": "client_version",
        "bootStorage": "boot_storage",
    }
)
GATE_OBSERVATION_KEYS: Final = (
    ("kubeconfig", "clientVersion"),
    ("administrator",),
    ("server", "infrastructure"),
    ("readyz",),
    ("clusterVersion",),
    ("nodes",),
    ("ownedVMs", "bootStorage"),
)


def observation_bundle(observations: Mapping[str, object]) -> ObservationBundle:
    """Adapt decoded command fields to the canonical observation record.

    :param observations: Raw or sanitized observation field mapping.
    :returns: A bundle; absent fields remain None and cannot pass their gate.
    """
    return ObservationBundle(
        **{
            attribute: observations.get(key)
            for key, attribute in OBSERVATION_FIELDS.items()
        }
    )


def _condition_evidence(value: object) -> list[dict[str, object]]:
    """Retain condition values without free-text messages or reasons.

    :param value: Observed condition array.
    :returns: Type and status pairs only.
    :raises InputValidationError: A condition is malformed.
    """
    return [
        {"type": item.get("type"), "status": item.get("status")}
        for item in _records(value, "conditions")
    ]


def _sanitized_observations(bundle: ObservationBundle) -> dict[str, object]:
    """Project known command observations to fields used by the verifier.

    :param bundle: Validated command results through the requested gate.
    :returns: Whitelisted observations with no credentials or certificate bytes.
    :raises InputValidationError: An available observation has an invalid shape.
    """
    result = {
        key: getattr(bundle, attribute) for key, attribute in OBSERVATION_FIELDS.items()
    }
    if bundle.kubeconfig is not None:
        clusters = _records(
            _object(bundle.kubeconfig, "kubeconfig").get("clusters"), "kubeconfig"
        )
        result["kubeconfig"] = {
            "clusters": [
                {
                    "name": item.get("name"),
                    "cluster": {
                        key: _object(item.get("cluster"), "kubeconfig").get(
                            key, default
                        )
                        for key, default in (
                            ("server", None),
                            ("insecure-skip-tls-verify", False),
                        )
                    },
                }
                for item in clusters
            ]
        }
    if bundle.client_version is not None:
        result["clientVersion"] = {
            "releaseClientVersion": _object(bundle.client_version, "clientVersion").get(
                "releaseClientVersion"
            )
        }
    if bundle.infrastructure is not None:
        status = _object(
            _object(bundle.infrastructure, "infrastructure").get("status"),
            "infrastructure",
        )
        result["infrastructure"] = {
            "status": {
                "infrastructureName": status.get("infrastructureName"),
                "apiServerURL": status.get("apiServerURL"),
                "platformStatus": {
                    "type": _object(status.get("platformStatus"), "infrastructure").get(
                        "type"
                    )
                },
            }
        }
    if bundle.cluster_version is not None:
        status = _object(
            _object(bundle.cluster_version, "clusterVersion").get("status"),
            "clusterVersion",
        )
        desired = _object(status.get("desired"), "clusterVersion")
        history = _records(status.get("history"), "clusterVersion")
        result["clusterVersion"] = {
            "status": {
                "conditions": _condition_evidence(status.get("conditions")),
                "desired": {key: desired.get(key) for key in ("version", "image")},
                "history": [
                    {
                        key: item.get(key)
                        for key in ("state", "version", "image", "completionTime")
                    }
                    for item in history[:1]
                ],
            }
        }
    for field, value, node in (
        ("nodes", bundle.nodes, True),
        ("operators", bundle.operators, False),
    ):
        if value is None:
            continue
        items = []
        for item in _records(_object(value, field).get("items"), field):
            metadata = _object(item.get("metadata"), field)
            record = {
                "metadata": {"name": metadata.get("name")},
                "status": {
                    "conditions": _condition_evidence(
                        _object(item.get("status"), field).get("conditions")
                    )
                },
            }
            if node:
                labels = _object(metadata.get("labels"), field)
                record["metadata"]["labels"] = {
                    key: ""
                    for key in labels
                    if key in CONTROL_PLANE_LABELS or key == WORKER_LABEL
                }
                record["spec"] = {
                    "providerID": _object(item.get("spec"), field).get("providerID")
                }
            items.append(record)
        result[field] = {"items": items}
    if bundle.owned_vms is not None:
        owned = []
        for vm in _records(bundle.owned_vms, "ownedVMs"):
            disks = []
            for disk in _records(vm.get("disks"), "disks"):
                device = _object(disk.get("device_properties"), "disks")
                record = {
                    "device_properties": {"device_type": device.get("device_type")}
                }
                if device.get("device_type") == "DISK":
                    index = _object(device.get("disk_address"), "disks").get(
                        "device_index"
                    )
                    record["device_properties"]["disk_address"] = {
                        "device_index": index
                    }
                    if index == 0:
                        storage = _object(disk.get("storage_config"), "disks")
                        record["storage_config"] = {
                            "storage_container_reference": {
                                "uuid": _object(
                                    storage.get("storage_container_reference"), "disks"
                                ).get("uuid")
                            }
                        }
                disks.append(record)
            nics = [
                {key: nic[key] for key in ("uuid", "mac_address") if key in nic}
                | {
                    "subnet_reference": {
                        "uuid": _object(nic.get("subnet_reference"), "nics").get("uuid")
                    }
                }
                for nic in _records(vm.get("nics"), "nics")
            ]
            owned.append(
                {
                    "uuid": vm.get("uuid"),
                    "name": vm.get("name"),
                    "category": vm.get("category", ""),
                    "disks": disks,
                    "nics": nics,
                }
            )
        result["ownedVMs"] = owned
    if bundle.boot_storage is not None:
        boot = _object(bundle.boot_storage, "bootStorage")
        result["bootStorage"] = {
            key: boot.get(key)
            for key in (
                "gate",
                "status",
                "amendment",
                "policy",
                "infrastructureID",
                "selectedInfrastructureContainerUUID",
                "selectedContainerIsBootPlacementRequirement",
                "actualBootContainerUUIDs",
                "matchesSelectedInfrastructureContainer",
                "placementDisposition",
                "expectedPersistentVMCount",
                "observedVMCount",
            )
        } | {
            "vms": [
                {key: vm.get(key) for key in ("uuid", "name", "bootContainerUUID")}
                for vm in _records(boot.get("vms"), "bootStorage")
            ]
        }
    return result


def target_proof(
    gate: str,
    resolved_input: object,
    retained_identity: object,
    observations: ObservationBundle,
    observed_at: str,
) -> TargetProof:
    """Validate one actual read and retain only its sanitized supporting fields.

    :param gate: Ordered target qualification identifier.
    :param resolved_input: Original resolved deployment request, kept in memory.
    :param retained_identity: Original retained installer identity.
    :param observations: Actual command results through this gate.
    :param observed_at: Time at which the command results were collected.
    :returns: Passing proof with observations sufficient for independent replay.
    :raises InputValidationError: Qualification or observation time is invalid.
    """
    validate_target_gate(gate, resolved_input, retained_identity, observations)
    timestamp = _timestamp(observed_at, "observedAt")
    if gate == TARGET_GATE_IDS[4]:
        status = _object(
            _object(observations.cluster_version, "clusterVersion").get("status"),
            "clusterVersion",
        )
        history = _records(status.get("history"), "clusterVersion")
        if _timestamp(history[0].get("completionTime"), "clusterVersion") > timestamp:
            _reject("clusterVersion", "completion cannot follow the observation")
    index = TARGET_GATE_IDS.index(gate)
    sanitized = _sanitized_observations(observations)
    return {
        "gate": gate,
        "status": "passed",
        "order": index + 1,
        "observedAt": observed_at,
        "observations": {key: sanitized[key] for key in GATE_OBSERVATION_KEYS[index]},
    }


def validate_target_proofs(
    payload: object,
    *,
    resolved_input: object,
    retained_identity: object,
    spec_schema: Mapping[str, object],
    receipt_schema: Mapping[str, object],
    run_id: str | None,
) -> CreatedClusterReceipt:
    """Replay ordered observations through the same target verifier used live.

    :param payload: Sanitized target-observations document.
    :param resolved_input: Expected resolved request, never serialized here.
    :param retained_identity: Expected original installer identity.
    :param spec_schema: Deployment input schema.
    :param receipt_schema: Existing created-cluster receipt schema.
    :param run_id: Expected caller run identity.
    :returns: Validated created-cluster health receipt.
    :raises InputValidationError: Order, time, identity or target proof differs.
    """
    document = _object(payload, "targetProofs")
    if (
        document.get("runID") != run_id
        or document.get("retainedIdentity") != retained_identity
    ):
        _reject("targetProofs", "run or retained identity differs")
    proofs = _records(document.get("proofs"), "targetProofs")
    if len(proofs) != len(TARGET_GATE_IDS):
        _reject("targetProofs", "all seven ordered qualifications required")
    finished = _timestamp(document.get("observedAt"), "observedAt")
    previous = None
    observed: dict[str, object] = {}
    for index, (gate, proof) in enumerate(zip(TARGET_GATE_IDS, proofs, strict=True)):
        if (
            proof.get("gate") != gate
            or proof.get("status") != "passed"
            or type(proof.get("order")) is not int
            or proof.get("order") != index + 1
        ):
            _reject("targetProofs", "qualifications must pass in the required order")
        timestamp = _timestamp(proof.get("observedAt"), "observedAt")
        if timestamp > finished or (previous is not None and timestamp < previous):
            _reject("targetProofs", "observation chronology differs")
        previous = timestamp
        evidence = _object(proof.get("observations"), "targetProofs")
        if set(evidence) != set(GATE_OBSERVATION_KEYS[index]):
            _reject("targetProofs", "qualification observations differ")
        observed.update(evidence)
        checked = target_proof(
            gate,
            resolved_input,
            retained_identity,
            observation_bundle(observed),
            str(proof["observedAt"]),
        )
        if checked["observations"] != evidence:
            _reject(
                "targetProofs", "observations contain unapproved or unsanitized fields"
            )
    observed["operators"] = document.get("operators")
    return build_receipt(
        resolved_input,
        retained_identity,
        observation_bundle(observed),
        spec_schema=spec_schema,
        receipt_schema=receipt_schema,
        run_id=run_id,
        observed_at=str(document["observedAt"]),
    )


def _write_receipt(path: Path, receipt: Mapping[str, object]) -> None:
    """Atomically publish one validated receipt with private file permissions.

    :param path: Caller-owned evidence destination in the retained state directory.
    :param receipt: Validated receipt or sanitized target observation bundle.
    :raises OSError: Publication or temporary-file cleanup fails.
    """
    with (
        recoverable_signals(),
        tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=".cluster-created.",
            dir=path.parent,
            delete_on_close=False,
        ) as stream,
    ):
        os.fchmod(stream.fileno(), 0o600)
        json.dump(receipt, stream, sort_keys=True)
        stream.write("\n")
        stream.close()
        os.replace(stream.name, path)


def main() -> int:
    """Adapt the installer's private stdin observations to atomic receipt output.

    :returns: Zero on publication; existing data/input exit classes on failure.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec-schema", type=Path)
    parser.add_argument("--receipt-schema", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--observed-at")
    parser.add_argument("--run-id")
    parser.add_argument(
        "--gate",
        choices=TARGET_GATE_IDS,
        help="Validate one ordered target read and print its proof.",
    )
    parser.add_argument(
        "--list-gates",
        action="store_true",
        help="Print canonical target gate names in order.",
    )
    parser.add_argument(
        "--validate-owned",
        action="store_true",
        help="Validate classified Prism observations against the retained identity from stdin.",
    )
    parser.add_argument(
        "--classify-owned",
        metavar="INFRASTRUCTURE_ID",
        help="Classify the complete Prism list from stdin without target access.",
    )
    parser.add_argument(
        "--proof-output",
        type=Path,
        help="Write sanitized ordered target observations beside the health receipt.",
    )
    arguments = parser.parse_args()
    if arguments.list_gates:
        print("\n".join(TARGET_GATE_IDS))
        return os.EX_OK
    try:
        if arguments.validate_owned:
            payload = _object(json.load(sys.stdin), "ownedVMs")
            json.dump(
                validate_owned_vm_observations(
                    payload.get("ownedVMs"), payload.get("retainedIdentity")
                ),
                sys.stdout,
            )
            print()
            return os.EX_OK
        if arguments.classify_owned is not None:
            json.dump(
                classify_owned_vms(json.load(sys.stdin), arguments.classify_owned),
                sys.stdout,
            )
            print()
            return os.EX_OK
        if arguments.spec_schema is None or arguments.observed_at is None:
            parser.error(
                "--spec-schema and --observed-at are required for target verification"
            )
        if arguments.gate is None and (
            arguments.output is None or arguments.receipt_schema is None
        ):
            parser.error(
                "--output and --receipt-schema are required for the complete receipt"
            )
        if arguments.output is not None:
            arguments.output.unlink(missing_ok=True)
        payload = _object(json.load(sys.stdin), "observations")
        observed = _object(payload.get("observations"), "observations")
        bundle = observation_bundle(observed)
        spec_schema = load_schema(arguments.spec_schema)
        validate_input(
            payload.get("resolvedInput"), spec_schema, mode=InputMode.RESOLVED
        )
        if arguments.gate is not None:
            proof = target_proof(
                arguments.gate,
                payload.get("resolvedInput"),
                payload.get("retainedIdentity"),
                bundle,
                arguments.observed_at,
            )
            json.dump(proof, sys.stdout)
            print()
            return os.EX_OK
        receipt_schema = load_schema(arguments.receipt_schema)
        receipt = build_receipt(
            payload.get("resolvedInput"),
            payload.get("retainedIdentity"),
            bundle,
            spec_schema=spec_schema,
            receipt_schema=receipt_schema,
            run_id=arguments.run_id,
            observed_at=arguments.observed_at,
        )
        if arguments.proof_output is not None:
            target_document = {
                "runID": arguments.run_id,
                "observedAt": arguments.observed_at,
                "retainedIdentity": payload.get("retainedIdentity"),
                "proofs": payload.get("proofs"),
                "operators": _sanitized_observations(bundle)["operators"],
            }
            validate_target_proofs(
                target_document,
                resolved_input=payload.get("resolvedInput"),
                retained_identity=payload.get("retainedIdentity"),
                spec_schema=spec_schema,
                receipt_schema=receipt_schema,
                run_id=arguments.run_id,
            )
            _write_receipt(arguments.proof_output, target_document)
        _write_receipt(arguments.output, receipt)
    except InputValidationError as error:
        for issue in error.issues:
            print(f"BLOCKER: {issue.field()}: {issue.rule}", file=sys.stderr)
        print(
            "SAFE_NEXT_STEP: Inspect retained state and fresh target read-back.",
            file=sys.stderr,
        )
        return os.EX_DATAERR
    except OSError:
        print(
            "BLOCKER: cluster.created schema or receipt file is unavailable.",
            file=sys.stderr,
        )
        print(
            "SAFE_NEXT_STEP: Restore the required schema and evidence directory.",
            file=sys.stderr,
        )
        return os.EX_NOINPUT
    except (json.JSONDecodeError, UnicodeError, SchemaError, Unresolvable):
        print("BLOCKER: cluster.created input or schema is invalid.", file=sys.stderr)
        print(
            "SAFE_NEXT_STEP: Inspect the private input and approved schemas.",
            file=sys.stderr,
        )
        return os.EX_DATAERR
    return os.EX_OK


if __name__ == "__main__":
    raise SystemExit(main())
