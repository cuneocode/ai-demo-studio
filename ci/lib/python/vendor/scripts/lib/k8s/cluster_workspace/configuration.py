"""Parse native workspace inputs and verify their independent invariants.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from string import Template
from typing import Final

from scripts.lib.http_api import reject_constant, unique_object

from .contracts import (
    NATIVE_LIMIT,
    QUANTITY,
    STRATEGIC_REMOVAL_DIRECTIVES,
    WorkerRole,
    WorkspaceDocuments,
    WorkspaceError,
)

ADVANCED_POD_SPEC_FLAG: Final = "FF_USE_ADVANCED_POD_SPEC_CONFIGURATION"
MODE_POLICY_NAME: Final = "preserve-retained-workspace-modes"
MODE_POLICY_VALUE: Final = "OnRootMismatch"
MODE_POLICY_PATCH_TYPE: Final = "strategic"
LEGACY_MODE_POLICY_PATCH_TYPE: Final = "merge"
BUILD_CONTAINER_NAME: Final = "build"
TOML_SECTION: Final = re.compile(
    r"(?m)^[ \t]*(\[\[?[^\]\r\n]+\]\]?)[ \t]*(?:\#[^\r\n]*)?(?:\r?\n|$)"
)
HOSTNAME_LABEL: Final = "kubernetes.io/hostname"
PROBE_HOSTNAME_PARAMETER: Final = "PROBE_NODE_HOSTNAME"


def _object(value: object, label: str) -> dict[str, object]:
    """Require a string-keyed native object without changing its contents.

    :param value: Decoded provider or configuration boundary value.
    :param label: Safe field description used in failures.
    :returns: A shallow object copy.
    :raises WorkspaceError: The value is not a native mapping.
    """
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise WorkspaceError(label + " must be an object")
    return dict(value)


def _text(value: object, label: str) -> str:
    """Require one nonempty identity or configuration string.

    :param value: External field under validation.
    :param label: Safe field description.
    :returns: The original string.
    :raises WorkspaceError: The field is absent or invalid.
    """
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceError(label + " is missing")
    return value


def _json(text: str) -> dict[str, object]:
    """Reuse strict JSON parsing for bounded native API objects.

    :param text: Captured native JSON, never written before validation.
    :returns: A decoded native object.
    :raises WorkspaceError: JSON is oversized, ambiguous or malformed.
    """
    try:
        if len(text) > 8 * NATIVE_LIMIT:
            raise ValueError("oversized")
        return _object(
            json.loads(
                text, object_pairs_hook=unique_object, parse_constant=reject_constant
            ),
            "native response",
        )
    except (ValueError, TypeError) as error:
        raise WorkspaceError("native response is not strict JSON") from error


def _yaml(text: str) -> dict[str, object]:
    """Load one native YAML document with unique keys and no aliases or tags.

    :param text: Bounded YAML supplied by the existing configuration owner.
    :returns: A native JSON-compatible mapping.
    :raises WorkspaceError: YAML contains unsupported or ambiguous syntax.
    """
    import yaml

    class NativeLoader(yaml.SafeLoader):
        """Reject duplicate and merge keys before constructing a mapping."""

        def construct_mapping(
            self, node: object, deep: bool = False
        ) -> dict[str, object]:
            """Decode unique string keys from the parser's mapping node.

            :param node: Mapping node produced by the safe parser.
            :param deep: SafeLoader recursion selection.
            :returns: Unique-keyed mapping.
            :raises WorkspaceError: A duplicate, merge or nonstring key occurs.
            """
            if not isinstance(node, yaml.MappingNode):
                raise WorkspaceError("native YAML requires mapping nodes")
            result: dict[str, object] = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str) or key == "<<" or key in result:
                    raise WorkspaceError("native YAML contains an ambiguous key")
                result[key] = self.construct_object(value_node, deep=deep)
            return result

    try:
        if len(text) > NATIVE_LIMIT:
            raise WorkspaceError("native YAML exceeds the input bound")
        for event in yaml.parse(text):
            if (
                isinstance(event, yaml.AliasEvent)
                or getattr(event, "anchor", None) is not None
                or getattr(event, "tag", None) is not None
            ):
                raise WorkspaceError(
                    "native YAML aliases, anchors and tags are unsupported"
                )
        value = yaml.load(text, Loader=NativeLoader)
        return _json(json.dumps(_object(value, "native YAML"), allow_nan=False))
    except (yaml.YAMLError, TypeError, ValueError) as error:
        raise WorkspaceError("native YAML is malformed or unsupported") from error


def read_documents(
    workspace: Path, runner_values: Path, probe_template: Path, *, storage_class: str
) -> WorkspaceDocuments:
    """Read only the three approved native inputs without rewriting them.

    :param workspace: Ordinary retained PVC manifest path.
    :param runner_values: Ordinary job-scoped runner fragment path.
    :param probe_template: Ordinary native probe Job template path.
    :param storage_class: StorageClass selected by the project CI variable.
    :returns: Parsed workspace documents.
    :raises WorkspaceError: A path or native document is unsafe or malformed.
    """
    values: list[dict[str, object]] = []
    for path in (workspace, runner_values, probe_template):
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size > NATIVE_LIMIT
        ):
            raise WorkspaceError("native input must be a bounded ordinary file")
        values.append(_yaml(path.read_text(encoding="utf-8")))
    desired, fragment, probe = values
    if desired.get("kind") != "PersistentVolumeClaim" or probe.get("kind") != "Job":
        raise WorkspaceError("approved PVC and native Job documents are required")
    metadata = _object(desired.get("metadata"), "desired claim metadata")
    spec = _object(desired.get("spec"), "desired claim spec")
    if "ownerReferences" in metadata or "ttlSecondsAfterFinished" in spec:
        raise WorkspaceError("retained workspace cannot have temporary ownership")
    spec["storageClassName"] = _text(storage_class, "workspace StorageClass")
    desired["spec"] = spec
    _fragment(
        _text(
            _object(fragment.get("runners"), "runner fragment").get("config"),
            "runner fragment config",
        )
    )
    return WorkspaceDocuments(desired, fragment, probe)


def _runner_policy(fragment: str) -> dict[str, object]:
    """Decode the closed, job-enabled PodSpec and retained PVC policy.

    :param fragment: Source-owned standalone TOML policy fragment.
    :returns: The validated patch and its canonical mount record.
    :raises WorkspaceError: The fragment changes another setting or is invalid.
    """
    import tomllib

    try:
        document = tomllib.loads(fragment)
        runners = _object(document.get("runners"), "mount fragment runners")
        kubernetes = _object(runners.get("kubernetes"), "mount fragment executor")
        patches = kubernetes.get("pod_spec")
        if (
            set(document) != {"runners"}
            or set(runners) != {"kubernetes"}
            or set(kubernetes) != {"pod_spec"}
            or not isinstance(patches, list)
            or len(patches) != 1
        ):
            raise WorkspaceError("runner fragment must contain one closed mount policy")
        patch = _object(patches[0], "mount policy patch")
        if (
            set(patch) != {"name", "patch", "patch_type"}
            or patch.get("name") != MODE_POLICY_NAME
            or patch.get("patch_type") != MODE_POLICY_PATCH_TYPE
        ):
            raise WorkspaceError("runner mount policy patch differs")
        body = _yaml(_text(patch.get("patch"), "mount policy body"))
        volumes = body.get("volumes")
        containers = body.get("containers")
        if (
            not isinstance(volumes, list)
            or len(volumes) != 1
            or not isinstance(containers, list)
            or len(containers) != 1
        ):
            raise WorkspaceError("runner patch requires one build-only PVC mount")
        volume = _object(volumes[0], "mount policy volume")
        claim = _text(
            _object(volume.get("persistentVolumeClaim"), "mount policy claim").get(
                "claimName"
            ),
            "mount claim",
        )
        container = _object(containers[0], "mount policy build container")
        mounts = container.get("volumeMounts")
        if not isinstance(mounts, list) or len(mounts) != 1:
            raise WorkspaceError("runner patch requires one build-only PVC mount")
        mounted = _object(mounts[0], "mount policy container mount")
        path = _text(mounted.get("mountPath"), "mount path")
        mount = {"name": claim, "mount_path": path, "read_only": False}
        if (
            mounted.get("readOnly") is not False
            or not path.startswith("/")
            or body
            != {
                "securityContext": {"fsGroupChangePolicy": MODE_POLICY_VALUE},
                "volumes": [
                    {"name": claim, "persistentVolumeClaim": {"claimName": claim}}
                ],
                "containers": [
                    {
                        "name": BUILD_CONTAINER_NAME,
                        "volumeMounts": [
                            {"name": claim, "mountPath": path, "readOnly": False}
                        ],
                    }
                ],
            }
        ):
            raise WorkspaceError("runner patch requires the exact writable build mount")
        return {"patch": patch, "mount": mount}
    except (tomllib.TOMLDecodeError, TypeError, ValueError) as error:
        raise WorkspaceError("runner mount policy is not valid TOML") from error


def _fragment(fragment: str) -> dict[str, object]:
    """Return the mount from the validated closed runner policy.

    :param fragment: Source-owned standalone TOML policy fragment.
    :returns: The sole approved writable PVC mount.
    """
    return _object(_runner_policy(fragment)["mount"], "mount policy PVC")


def _patch_section(fragment: str) -> str:
    """Retain the validated standalone patch's original source bytes."""
    marker = "[[runners.kubernetes.pod_spec]]"
    if not fragment.lstrip().startswith(marker) or fragment.count(marker) != 1:
        raise WorkspaceError("runner mount policy sections differ")
    return fragment.strip() + "\n"


def _toml_sections(text: str) -> list[tuple[str, int, int]]:
    """Locate real table boundaries, ignoring headers inside multiline values."""
    import tomllib

    headers: list[tuple[str, int]] = []
    for match in TOML_SECTION.finditer(text):
        try:
            tomllib.loads(text[: match.start()])
        except tomllib.TOMLDecodeError:
            continue
        headers.append((re.sub(r"\s+", "", match[1]), match.start()))
    return [
        (
            header,
            start,
            headers[index + 1][1] if index + 1 < len(headers) else len(text),
        )
        for index, (header, start) in enumerate(headers)
    ]


def _section_edit(
    text: str, section: tuple[str, int, int], replacement: str = ""
) -> tuple[int, int, str]:
    """Replace an owned table while retaining trailing comments and whitespace."""
    _header, start, end = section
    lines = text[start:end].splitlines(keepends=True)
    while lines and (not lines[-1].strip() or lines[-1].lstrip().startswith("#")):
        end -= len(lines.pop())
    return start, end, replacement


def _changes_mode_policy(patch: Mapping[str, object]) -> bool:
    """Detect a later PodSpec patch that can change the selected scalar policy."""
    if patch.get("patch_path"):
        return True
    body = patch.get("patch")
    patch_type = patch.get("patch_type", "strategic")
    if not isinstance(body, str) or patch_type not in ("merge", "strategic", "json"):
        raise WorkspaceError("observed runner PodSpec patch is malformed")
    if patch_type in ("merge", "strategic"):
        document = _yaml(body)
        if (
            patch_type == "strategic"
            and document.get("$patch") in STRATEGIC_REMOVAL_DIRECTIVES
        ):
            return True
        if "securityContext" not in document:
            return False
        context = document.get("securityContext")
        return (
            not isinstance(context, Mapping)
            or "fsGroupChangePolicy" in context
            or (
                patch_type == "strategic"
                and context.get("$patch") in STRATEGIC_REMOVAL_DIRECTIVES
            )
        )
    try:
        operations = json.loads(
            body, object_pairs_hook=unique_object, parse_constant=reject_constant
        )
    except (TypeError, ValueError) as error:
        raise WorkspaceError("observed runner JSON patch is malformed") from error
    if not isinstance(operations, list):
        raise WorkspaceError("observed runner JSON patch is malformed")
    protected_paths = (
        "",
        "/securityContext",
        "/securityContext/fsGroupChangePolicy",
    )
    for operation in operations:
        item = _object(operation, "observed runner JSON patch operation")
        path = item.get("path")
        if path in protected_paths or (
            item.get("op") == "move" and item.get("from") in protected_paths
        ):
            return True
    return False


def _require_mount_policy(pod: Mapping[str, object], label: str) -> dict[str, object]:
    """Require the shared retained-volume policy while allowing admission fields.

    :param pod: Rendered or observed native Pod specification.
    :param label: Safe source label for validation failures.
    :returns: The independently copied Pod security context.
    :raises WorkspaceError: The preservation policy is missing or differs.
    """
    context = _object(pod.get("securityContext"), label + " security context")
    if context.get("fsGroupChangePolicy") != MODE_POLICY_VALUE:
        raise WorkspaceError(label + " mount preservation policy differs")
    return context


def merge_runner_config(
    current_values: Mapping[str, object], fragment: str
) -> dict[str, object]:
    """Install the job-enabled patch and migrate only the exact legacy policy.

    :param current_values: Observed Helm values, retained privately in memory.
    :param fragment: Approved standalone runner policy fragment.
    :returns: An independent values copy, preserving unrelated TOML bytes.
    :raises WorkspaceError: TOML is malformed, ambiguous or conflicts with policy.
    """
    import tomllib

    policy = _runner_policy(fragment)
    expected = _object(policy["mount"], "mount policy PVC")
    expected_patch = _object(policy["patch"], "mount policy patch")
    patch_text = _patch_section(fragment)
    values = copy.deepcopy(_object(current_values, "Helm values"))
    runners = _object(values.get("runners"), "Helm runners")
    original = _text(runners.get("config"), "observed runner config")
    try:
        parsed = tomllib.loads(original)
        entries = parsed.get("runners")
        if not isinstance(entries, list) or len(entries) != 1:
            raise WorkspaceError("exactly one existing Kubernetes runner is required")
        runner = _object(entries[0], "runner")
        expected_config = copy.deepcopy(parsed)
        expected_runner = expected_config["runners"][0]
        sections_by_name: dict[str, list[tuple[str, int, int]]] = {}
        for section in _toml_sections(original):
            sections_by_name.setdefault(section[0], []).append(section)
        edits: list[tuple[int, int, str]] = []
        environment = runner.get("environment", [])
        if not isinstance(environment, list) or any(
            not isinstance(item, str) for item in environment
        ):
            raise WorkspaceError("observed runner environment is malformed")
        if any(item.startswith(ADVANCED_POD_SPEC_FLAG + "=") for item in environment):
            raise WorkspaceError("runner mount policy has a competing environment flag")
        flags = _object(runner.get("feature_flags", {}), "observed feature flags")
        flag_present = ADVANCED_POD_SPEC_FLAG in flags
        if flag_present and flags.get(ADVANCED_POD_SPEC_FLAG) is not True:
            raise WorkspaceError("existing runner mount policy flag conflicts")
        if flag_present:
            flag_sections = sections_by_name.get("[runners.feature_flags]", [])
            if len(flag_sections) != 1:
                raise WorkspaceError("legacy runner flag table cannot be isolated")
            _header, start, end = flag_sections[0]
            key = re.escape(ADVANCED_POD_SPEC_FLAG)
            assignments = list(
                re.finditer(
                    rf"(?m)^[ \t]*(?:{key}|\"{key}\"|'{key}')[ \t]*="
                    r"[^\r\n]*(?:\r?\n|$)",
                    original[start:end],
                )
            )
            if len(assignments) != 1:
                raise WorkspaceError("legacy runner flag cannot be isolated")
            assignment = assignments[0]
            edits.append((start + assignment.start(), start + assignment.end(), ""))
            del expected_runner["feature_flags"][ADVANCED_POD_SPEC_FLAG]
        executor = _object(runner.get("kubernetes"), "Kubernetes executor")
        expected_executor = expected_runner["kubernetes"]
        observed_patches = executor.get("pod_spec", [])
        if not isinstance(observed_patches, list):
            raise WorkspaceError("observed runner PodSpec patches are malformed")
        for record in observed_patches:
            observed = _object(record, "observed runner PodSpec patch")
            if flag_present and observed.get("name") != MODE_POLICY_NAME:
                raise WorkspaceError(
                    "removing the global flag would disable another runner PodSpec patch"
                )
            if observed.get("name") != MODE_POLICY_NAME and _changes_mode_policy(
                observed
            ):
                raise WorkspaceError(
                    "another runner PodSpec patch changes mount policy"
                )
        patch_matches = tuple(
            index
            for index, record in enumerate(observed_patches)
            if _object(record, "observed runner PodSpec patch").get("name")
            == MODE_POLICY_NAME
        )
        if len(patch_matches) > 1:
            raise WorkspaceError("existing runner mount policy patch is duplicated")
        patch_present = bool(patch_matches)
        if patch_present:
            index = patch_matches[0]
            observed_patch = _object(
                observed_patches[index], "observed runner mount policy patch"
            )
            if observed_patch != expected_patch:
                legacy = {
                    "name": MODE_POLICY_NAME,
                    "patch_type": LEGACY_MODE_POLICY_PATCH_TYPE,
                    "patch": observed_patch.get("patch"),
                }
                if observed_patch != legacy or _yaml(
                    _text(legacy["patch"], "legacy mount policy body")
                ) != {"securityContext": {"fsGroupChangePolicy": MODE_POLICY_VALUE}}:
                    raise WorkspaceError("existing runner mount policy patch conflicts")
                patch_sections = sections_by_name.get(
                    "[[runners.kubernetes.pod_spec]]", []
                )
                if len(patch_sections) != len(observed_patches):
                    raise WorkspaceError("legacy runner patch cannot be isolated")
                edits.append(_section_edit(original, patch_sections[index], patch_text))
                expected_executor["pod_spec"][index] = expected_patch
        volumes = _object(executor.get("volumes", {}), "runner volumes")
        present = volumes.get("pvc", [])
        if not isinstance(present, list):
            raise WorkspaceError("observed PVC mounts are malformed")
        matches: list[int] = []
        for index, record in enumerate(present):
            mount = _object(record, "observed PVC mount")
            if (
                mount.get("name") == expected["name"]
                or mount.get("mount_path") == expected["mount_path"]
            ):
                if mount != expected:
                    raise WorkspaceError("existing runner workspace mount conflicts")
                matches.append(index)
        if len(matches) > 1:
            raise WorkspaceError("existing runner mount is duplicated")
        if matches:
            mount_sections = sections_by_name.get(
                "[[runners.kubernetes.volumes.pvc]]", []
            )
            if len(mount_sections) != len(present):
                raise WorkspaceError("legacy runner volume cannot be isolated")
            index = matches[0]
            edits.append(_section_edit(original, mount_sections[index]))
            expected_volumes = expected_executor["volumes"]
            del expected_volumes["pvc"][index]
            if not expected_volumes["pvc"]:
                del expected_volumes["pvc"]
            if (
                not expected_volumes
                and "[runners.kubernetes.volumes]" not in sections_by_name
            ):
                del expected_executor["volumes"]
        if not patch_present:
            separator = "" if original.endswith("\n") else "\n"
            edits.append((len(original), len(original), separator + patch_text))
            expected_executor.setdefault("pod_spec", []).append(expected_patch)
        if not edits:
            return values
        updated = original
        for start, end, replacement in sorted(edits, reverse=True):
            updated = updated[:start] + replacement + updated[end:]
        if tomllib.loads(updated) != expected_config:
            raise WorkspaceError("runner policy migration changed unrelated settings")
        runners["config"] = updated
        values["runners"] = runners
        return values
    except (tomllib.TOMLDecodeError, TypeError, ValueError) as error:
        raise WorkspaceError("observed runner config is not valid TOML") from error


def _capacity(value: object) -> Decimal:
    """Normalize a nonnegative Kubernetes storage quantity for comparison.

    :param value: Native storage quantity string.
    :returns: Capacity in bytes using exact decimal arithmetic.
    :raises WorkspaceError: The quantity is invalid or unsupported.
    """
    match = QUANTITY.fullmatch(_text(value, "storage capacity"))
    if match is None:
        raise WorkspaceError("storage capacity is invalid")
    number, suffix = match.groups()
    try:
        amount = Decimal(number)
        if suffix and suffix.endswith("i"):
            return amount * (Decimal(1024) ** ("KMGTPE".index(suffix[0]) + 1))
        if suffix and suffix[0] in "eE" and len(suffix) > 1:
            return amount * Decimal(10) ** int(suffix[1:])
        factors = {
            "": 0,
            "m": -3,
            "k": 3,
            "K": 3,
            "M": 6,
            "G": 9,
            "T": 12,
            "P": 15,
            "E": 18,
        }
        return amount * Decimal(10) ** factors[suffix or ""]
    except (InvalidOperation, KeyError, ValueError) as error:
        raise WorkspaceError("storage quantity cannot be compared") from error


def storage_matches(
    pvc: Mapping[str, object],
    pv: Mapping[str, object],
    storage_class: Mapping[str, object],
    desired: Mapping[str, object],
    namespace: str,
) -> bool:
    """Require exact bound ownership and sufficient retained RWX filesystem storage.

    :param pvc: Observed claim.
    :param pv: Observed bound volume.
    :param storage_class: Observed selected expandable class.
    :param desired: Approved native PVC definition.
    :param namespace: Explicit project namespace.
    :returns: True when every required invariant matches, without mutating inputs.
    :raises WorkspaceError: Any required ownership or storage invariant differs.
    """
    dm = _object(desired.get("metadata"), "desired metadata")
    ds = _object(desired.get("spec"), "desired spec")
    pm = _object(pvc.get("metadata"), "claim metadata")
    ps = _object(pvc.get("spec"), "claim spec")
    status = _object(pvc.get("status"), "claim status")
    vm = _object(pv.get("metadata"), "volume metadata")
    vs = _object(pv.get("spec"), "volume spec")
    bound = _object(vs.get("claimRef"), "volume claim reference")
    scm = _object(storage_class.get("metadata"), "storage class metadata")
    csi = _object(vs.get("csi"), "volume CSI source")
    provisioner = _text(storage_class.get("provisioner"), "storage provisioner")
    expected_labels = _object(dm.get("labels"), "desired ownership labels")
    labels = _object(pm.get("labels"), "claim ownership labels")
    uid = _text(pm.get("uid"), "claim UID")
    _text(vm.get("uid"), "volume UID")
    desired_size = _capacity(
        _object(
            _object(ds.get("resources"), "desired resources").get("requests"),
            "desired request",
        ).get("storage")
    )
    checks = (
        (pm.get("name") == dm.get("name"), "claim name"),
        (pm.get("namespace") == namespace, "claim namespace"),
        (
            all(labels.get(key) == value for key, value in expected_labels.items()),
            "claim ownership",
        ),
        (bool(expected_labels), "desired ownership"),
        (status.get("phase") == "Bound", "claim binding phase"),
        (ps.get("volumeName") == vm.get("name"), "bound volume name"),
        (bound.get("uid") == uid, "bound claim UID"),
        (
            bound.get("name") == dm.get("name") and bound.get("namespace") == namespace,
            "bound claim reference",
        ),
        (storage_class.get("allowVolumeExpansion") is True, "storage expansion"),
        (scm.get("name") == ds.get("storageClassName"), "storage class identity"),
        (csi.get("driver") == provisioner, "volume CSI driver"),
        (vs.get("persistentVolumeReclaimPolicy") == "Retain", "retained volume policy"),
        (
            _object(pv.get("status"), "volume status").get("phase") == "Bound",
            "volume binding phase",
        ),
    )
    for passed, label in checks:
        if not passed:
            raise WorkspaceError(label + " differs from the approved workspace")
    for label, spec in (("desired", ds), ("claim", ps), ("volume", vs)):
        if (
            spec.get("accessModes") != ["ReadWriteMany"]
            or spec.get("volumeMode") != "Filesystem"
            or spec.get("storageClassName") != ds.get("storageClassName")
        ):
            raise WorkspaceError(label + " class, access or filesystem mode differs")
    capacities = (
        status.get("capacity"),
        vs.get("capacity"),
        _object(ps.get("resources"), "claim resources").get("requests"),
    )
    if any(
        _capacity(_object(value, "observed capacity").get("storage")) < desired_size
        for value in capacities
    ):
        raise WorkspaceError("observed storage is smaller than the approved request")
    if status.get("accessModes", ["ReadWriteMany"]) != ["ReadWriteMany"]:
        raise WorkspaceError("observed claim access mode differs")
    return True


def render_probe(
    template: Mapping[str, object], parameters: Mapping[str, str]
) -> dict[str, object]:
    """Resolve the approved native Job without modifying inputs or its lifecycle.

    :param template: Parsed native Job template.
    :param parameters: Template values and an optional hostname for cross-node proof.
    :returns: Fully resolved native Job.
    :raises WorkspaceError: A value is missing or the Job lifecycle is unsafe.
    """

    def replace(value: object) -> object:
        """Resolve scalar placeholders while preserving native YAML types.

        :param value: Native template subtree.
        :returns: Independently resolved subtree.
        :raises WorkspaceError: A placeholder is unresolved or malformed.
        """
        if isinstance(value, str):
            try:
                result = Template(value).substitute(parameters)
            except (KeyError, ValueError) as error:
                raise WorkspaceError("probe parameter is missing or invalid") from error
            if "${" in result:
                raise WorkspaceError("probe placeholder remains unresolved")
            return result
        if isinstance(value, Mapping):
            return {key: replace(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace(item) for item in value]
        return value

    if any(not isinstance(value, str) or not value for value in parameters.values()):
        raise WorkspaceError("probe parameters must be nonempty strings")
    rendered = _object(replace(template), "probe Job")
    spec = _object(rendered.get("spec"), "probe Job spec")
    if (
        rendered.get("kind") != "Job"
        or spec.get("ttlSecondsAfterFinished") != 600
        or spec.get("activeDeadlineSeconds") != 600
        or spec.get("backoffLimit") != 0
    ):
        raise WorkspaceError("probe Job lifecycle differs from the approved template")
    pod = _object(
        _object(spec.get("template"), "probe Job template").get("spec"),
        "probe Pod spec",
    )
    if set(_require_mount_policy(pod, "probe Pod")) != {"fsGroupChangePolicy"}:
        raise WorkspaceError("probe Pod security context is not closed")
    if hostname := parameters.get(PROBE_HOSTNAME_PARAMETER):
        selector = _object(pod.get("nodeSelector", {}), "probe node selector")
        selector[HOSTNAME_LABEL] = hostname
        rendered["spec"]["template"]["spec"]["nodeSelector"] = selector
    return rendered


def verify_probe_placement(pods: Mapping[str, Mapping[str, object]]) -> bool:
    """Verify the original two-node flow against actual observed Pod placement.

    :param pods: Native Pods keyed by writer, reader, holder, excluded and contender.
    :returns: True when writer/holder occupy one node and all readers the other.
    :raises WorkspaceError: A node is missing or the observed A/B flow differs.
    """
    roles = (
        WorkerRole.WRITER,
        WorkerRole.READER,
        WorkerRole.HOLDER,
        WorkerRole.EXCLUDED,
        WorkerRole.CONTENDER,
    )
    nodes = {
        role: _text(
            _object(
                _object(pods.get(role.value), "observed probe Pod").get("spec"),
                "observed probe Pod spec",
            ).get("nodeName"),
            "observed probe node",
        )
        for role in roles
    }
    if (
        nodes[WorkerRole.WRITER] == nodes[WorkerRole.READER]
        or nodes[WorkerRole.HOLDER] != nodes[WorkerRole.WRITER]
        or nodes[WorkerRole.EXCLUDED] != nodes[WorkerRole.READER]
        or nodes[WorkerRole.CONTENDER] != nodes[WorkerRole.READER]
    ):
        raise WorkspaceError("observed probe placement differs from the two-node flow")
    return True
