"""Translate resolved installer inputs into the independent Prism client.

The installer's reads and its one write, the release of its own stuck image
uploads, open their connection here. Resolved credentials are passed as values
and never included in diagnostics.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from enum import StrEnum

from nutanix_prism_common import (
    COLLECTION_BY_KIND,
    DEFAULT_OPERATION_SECONDS,
    V3_METADATA,
    V3_UUID,
    V4_PAGE_LIMIT,
    ApiRoot,
    ConnectionOptions,
    JsonObject,
    JsonValue,
    PrismClient,
    ResourceKind,
    decode_object,
    decode_vm_associations,
    group_inventory,
    options_with_ca_text,
    read_vm_associations,
    require_unique_category_pairs,
    resolve_project_uuid,
    verify_admin_role,
    verify_element_placement,
)

from scripts.lib.nutanix import prism_stuck_upload
from scripts.lib.ocp.installer_categories import uses_installer_category
from scripts.lib.project_config import PRISM_SUBNET_VARIABLE


class InstallerReadMode(StrEnum):
    """Operations available through the installer's existing private read command."""

    REQUEST = "request"
    LIST = "list"
    STORAGE_INVENTORY = "storage-inventory"
    MACHINE_OPTIONS = "machine-options"
    ADMIN_ROLE = "admin-role"
    PLACEMENT = "placement"
    COLLECTION = "collection"
    VM_OPTIONS = "vm-options"
    BOOT_DISKS = "boot-disks"


def _object(value: JsonValue) -> JsonObject:
    """Validate one wire object before reading native fields.

    :param value: A resolved option or a native response.
    :returns: The validated object.
    :raises TypeError: The value is missing or is not an object.
    """
    if not isinstance(value, dict):
        raise TypeError("Prism machine option must be an object")
    return value


def _project_uuid(client: PrismClient, project: JsonObject) -> str:
    """Translate the installer's project selector into a shared library lookup.

    :param client: Authenticated Prism Central client.
    :param project: Installer selector with a UUID or an exact name.
    :returns: The verified project UUID.
    """
    if project.get("type") == "uuid":
        return resolve_project_uuid(client, uuid=_text(project, "uuid"))
    return resolve_project_uuid(client, name=_text(project, "name"))


def _category_pairs(values: JsonValue) -> list[tuple[str, str]]:
    """Read key/value pairs from the installer's machine-options document.

    :param values: The installer's category array.
    :returns: Requested pairs in their original order.
    :raises TypeError: The array or a member has the wrong shape.
    """
    if not isinstance(values, list):
        raise TypeError("Prism category pairs must be an array")
    return [(_text(item, "key"), _text(item, "value")) for item in map(_object, values)]


def _machine_options(client: PrismClient, requested: JsonObject) -> JsonObject:
    """Resolve caller metadata without creating Prism projects or categories.

    :param client: The authenticated read-only Prism Central client.
    :param requested: Validated caller Nutanix options.
    :returns: Native installer project and existing exact category pairs.
    :raises ValueError: A category does not exist uniquely or claims installer identity.
    """
    result: JsonObject = {}
    if "project" in requested:
        project_uuid = _project_uuid(client, _object(requested["project"]))
        result["project"] = {"type": "uuid", "uuid": project_uuid}
    if "categories" in requested:
        values = requested["categories"]
        pairs = _category_pairs(values)
        if uses_installer_category(pairs):
            raise ValueError("The installer ownership category is reserved")
        require_unique_category_pairs(client, pairs)
        result["categories"] = values
    return result


def _storage_inventory(client: PrismClient) -> JsonObject:
    """Project the shared cluster groups to the fields used by the installer."""
    containers = client.list_storage_containers(page_size=V4_PAGE_LIMIT)
    groups = group_inventory(storage_containers=containers)
    clusters: list[JsonValue] = []
    for group in groups.clusters:
        storage: list[JsonValue] = [
            {
                "uuid": item.container_ext_id,
                "name": item.name or "",
                "storagePool": item.storage_pool_ext_id or "",
            }
            for item in group.storage_containers
        ]
        clusters.append({"uuid": group.cluster_id, "storage": storage})
    return {"clusters": clusters}


def _text(document: JsonObject, key: str) -> str:
    """Read one resolved string without putting its contents into diagnostics.

    :param document: The resolved installer snapshot.
    :param key: Required connection field name.
    :returns: The explicit string value.
    :raises TypeError: The resolved field is absent or has the wrong type.
    """
    value = document.get(key)
    if not isinstance(value, str):
        raise TypeError("Resolved Prism connection field is not a string")
    return value


def _vm_options(client: PrismClient, uuid: str, expected: JsonObject) -> JsonObject:
    """Match installed project and category selections on a freshly read VM.

    :param client: Shared read client.
    :param uuid: Installer-owned VM identity.
    :param expected: Installer machine-options receipt.
    :returns: The observed UUID, project and verified requested category pairs.
    :raises ValueError: An expected association is missing.
    """
    vm = read_vm_associations(client, uuid)
    project = expected.get("project")
    if project is not None and (
        vm.project_uuid is None
        or vm.project_uuid.lower() != _text(_object(project), "uuid")
    ):
        raise ValueError("VM project differs from the selected placement")
    categories = expected.get("categories", [])
    if not all(
        vm.has_category(key, value) for key, value in _category_pairs(categories)
    ):
        raise ValueError("VM categories differ from the selected placement")
    return {"uuid": uuid, "projectUUID": vm.project_uuid, "categories": categories}


def _boot_disks(snapshot: JsonObject) -> JsonObject:
    """Project boot disk candidates from the installer's already observed disks.

    :param snapshot: Classified VM records retaining the native disk entries.
    :returns: VM identities with their observed boot-container candidates.
    :raises TypeError: A classified VM or its identity is malformed.
    """
    owned = snapshot.get("vms")
    if not isinstance(owned, list):
        raise TypeError("Expected the classified VM observations")
    vms: list[JsonValue] = []
    for vm in map(_object, owned):
        uuid = _text(vm, "uuid")
        # The ownership classifier retains the native disk_list under "disks".
        associations = decode_vm_associations(
            {
                V3_METADATA: {V3_UUID: uuid},
                "status": {"resources": {"disk_list": vm.get("disks")}},
            }
        )
        vms.append(
            {
                "uuid": uuid,
                "name": _text(vm, "name"),
                "bootDiskCandidates": list(associations.boot_disk_containers()),
            }
        )
    return {"vms": vms}


def resolved_connection(
    deployment: JsonObject,
    target: str,
    *,
    timeout_seconds: int,
    max_attempts: int,
) -> AbstractContextManager[ConnectionOptions]:
    """Read the resolved connection fields of one Prism target.

    The fields are read and checked now; the private CA file exists only
    inside the returned ``with`` block.

    :param deployment: Existing resolved deployment values, including credentials.
    :param target: Central or Element API target.
    :param timeout_seconds: Validated configured Prism request timeout.
    :param max_attempts: Validated configured maximum read attempts.
    :returns: The library's connection context for that target.
    :raises TypeError: A resolved connection field is absent or not a string.
    :raises ValueError: The resolved port is invalid.
    """
    prefix = "PRISM_CENTRAL" if target == "central" else "PRISM_ELEMENT"
    address = _text(deployment, prefix + "_ADDRESS")
    port = deployment.get(prefix + "_PORT")
    if type(port) not in (str, int):
        raise ValueError("Resolved Prism port is invalid")
    return options_with_ca_text(
        address,
        port,
        _text(deployment, "PRISM_CENTRAL_USERNAME"),
        _text(deployment, "PRISM_CENTRAL_PASSWORD_FILE"),
        _text(deployment, "PRISM_CA_BUNDLE_FILE"),
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
    )


def read_resolved(
    deployment: JsonObject,
    target: str,
    method: str,
    path: str,
    payload: str,
    *,
    timeout_seconds: int,
    max_attempts: int,
    mode: InstallerReadMode = InstallerReadMode.REQUEST,
) -> JsonObject:
    """Adapt a resolved connection and delegate every request and list traversal.

    :param deployment: Existing resolved deployment values, including credentials.
    :param target: Central or Element API target.
    :param method: GET or POST to a read-only route.
    :param path: Native API path passed to the shared route validator.
    :param payload: Request JSON, or the collection kind for a complete list.
    :param timeout_seconds: Validated configured Prism request timeout.
    :param max_attempts: Validated configured maximum read attempts.
    :param mode: Native request, complete list, or typed storage inventory.
    :returns: Native response, normalized collection, or grouped inventory.
    :raises PrismError: Shared input, request or completeness validation fails.
    :raises ValueError: Resolved fields are invalid.
    :raises OSError: Private trust material cannot be created or removed.
    """
    if target not in ("central", "element") or method not in ("GET", "POST"):
        raise ValueError("Unsupported Prism target or method")
    if mode not in (InstallerReadMode.REQUEST, InstallerReadMode.LIST):
        if target != "central" or method != "GET":
            raise ValueError("Typed installer reads require a central GET")
        if mode is InstallerReadMode.VM_OPTIONS:
            if not path or not payload:
                raise ValueError("VM options require a UUID and selected options")
        elif path or (payload and mode is not InstallerReadMode.COLLECTION):
            raise ValueError("Prism inventory requires a central GET without a path")
    if mode is InstallerReadMode.BOOT_DISKS:
        return _boot_disks(deployment)
    if method == "POST" and not path.endswith(("/list", "/search")):
        raise ValueError("Prism POST requires a read-only route")
    connection = resolved_connection(
        deployment,
        target,
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
    )
    kind = ResourceKind(payload) if mode is InstallerReadMode.LIST else None
    if kind is not None and (
        kind not in COLLECTION_BY_KIND
        or path != f"{ApiRoot.V3.value}/{COLLECTION_BY_KIND[kind]}/list"
    ):
        raise ValueError("Prism list path and kind do not match")
    body = (
        decode_object(payload.encode()) if method == "POST" and kind is None else None
    )
    with connection as options:
        client = PrismClient(options)
        if mode is InstallerReadMode.ADMIN_ROLE:
            assignment = verify_admin_role(client)
            return {
                "accountType": assignment.account_type,
                "assignmentSource": assignment.source.value,
                "assignmentCount": assignment.count,
            }
        if mode is InstallerReadMode.PLACEMENT:
            placement = verify_element_placement(
                client,
                cluster_uuid=_text(deployment, "PRISM_ELEMENT_UUID"),
                subnet_uuid=_text(deployment, PRISM_SUBNET_VARIABLE),
                storage_container_uuid=_text(
                    deployment, "PRISM_STORAGE_CONTAINER_UUID"
                ),
            )
            storage = placement.storage_container
            return {
                "elementUUID": placement.cluster_uuid,
                "subnetUUID": placement.subnet_uuid,
                "storageContainerUUID": storage.container_ext_id,
                "storageContainerName": storage.name or "",
                "storagePoolUUID": storage.storage_pool_ext_id or "",
                "storageClusterUUID": storage.cluster_ext_id,
            }
        if mode is InstallerReadMode.COLLECTION:
            return client.list_entities(ResourceKind(payload))
        if mode is InstallerReadMode.VM_OPTIONS:
            return _vm_options(client, path, decode_object(payload.encode()))
        if mode is InstallerReadMode.MACHINE_OPTIONS:
            return _machine_options(client, _object(deployment.get("nutanix")))
        if mode is InstallerReadMode.STORAGE_INVENTORY:
            return _storage_inventory(client)
        if kind is not None:
            return client.list_entities(kind)
        return client.request_read(method, path, body=body)


def release_resolved(
    deployment: JsonObject,
    infrastructure_id: str,
    scope: prism_stuck_upload.ReleaseScope,
    *,
    timeout_seconds: int,
    max_attempts: int,
) -> list[dict[str, object]]:
    """Cancel this infrastructure's stuck image uploads on Prism Central.

    The cancels share the library's own operation budget; the configured
    request timeout and attempts apply to each request.

    :param deployment: Existing resolved deployment values, including credentials.
    :param infrastructure_id: Installer infrastructure ID that names the images.
    :param scope: Which stuck uploads this installer step may cancel.
    :param timeout_seconds: Validated configured Prism request timeout.
    :param max_attempts: Validated configured maximum read attempts.
    :returns: One record per selected upload, as cancel_stuck_uploads returns.
    :raises PrismError: The task query, an image read or a sent cancel fails.
    :raises ValueError: Resolved fields or the infrastructure ID are invalid.
    :raises OSError: Private trust material cannot be created or removed.
    """
    with resolved_connection(
        deployment,
        "central",
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
    ) as options:
        released = prism_stuck_upload.cancel_stuck_uploads(
            options,
            infrastructure_id,
            behind_delete=scope is prism_stuck_upload.ReleaseScope.BEHIND_DELETE,
            timeout_seconds=DEFAULT_OPERATION_SECONDS,
        )
    return [dict(record) for record in released]
