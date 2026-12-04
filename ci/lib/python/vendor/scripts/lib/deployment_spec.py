"""Validate caller and resolved deployment inputs against their shared schema.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, NoReturn

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from scripts.lib.toolbox.toolbox_process import run_command

from .http_api import HttpApiError, decode_json

MAX_ISSUES: Final = 8


class InputMode(StrEnum):
    """Select the caller contract or the complete deployment contract."""

    CALLER = "caller"
    RESOLVED = "resolved"


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """Retain a schema-known field path and a value-free failure category."""

    path: tuple[str | int, ...]
    rule: str

    def field(self) -> str:
        """Render the controlled path without including input values or keys."""
        return "$" + "".join(
            f"[{part}]" if isinstance(part, int) else f".{part}" for part in self.path
        )


class InputValidationError(ValueError):
    """Expose bounded, sanitized contract failures to an input adapter."""

    def __init__(self, issues: Sequence[ValidationIssue]) -> None:
        """Bind only safe diagnostics; never retain the rejected document."""
        self.issues = tuple(issues[:MAX_ISSUES])
        super().__init__("deployment input does not satisfy its contract")


def load_schema(path: Path) -> dict[str, object]:
    """Read one unambiguous schema without resolving remote documents.

    :param path: Selected local schema document.
    :returns: Strictly decoded and metaschema-checked schema object.
    :raises SchemaError: JSON is ambiguous, malformed or not a valid schema.
    :raises OSError: The selected schema cannot be read.
    """
    try:
        schema = decode_json(path.read_bytes())
    except HttpApiError:
        raise SchemaError("deployment schema JSON is invalid") from None
    if not isinstance(schema, dict):
        raise SchemaError("deployment schema must be an object")
    Draft202012Validator.check_schema(schema)
    return schema


def _section(schema: Mapping[str, object], *path: str) -> Mapping[str, object]:
    """Read one schema object by its fixed, caller-owned path."""
    node: object = schema
    for name in path:
        if not isinstance(node, Mapping) or name not in node:
            raise SchemaError("deployment schema section is absent")
        node = node[name]
    if not isinstance(node, Mapping):
        raise SchemaError("deployment schema section must be an object")
    return node


def _known_fields(node: object) -> frozenset[str]:
    """Collect declared property names for value-free diagnostic paths."""
    names: set[str] = set()
    if isinstance(node, Mapping):
        properties = node.get("properties")
        if isinstance(properties, Mapping):
            names.update(name for name in properties if isinstance(name, str))
        for child in node.values():
            names.update(_known_fields(child))
    elif isinstance(node, list):
        for child in node:
            names.update(_known_fields(child))
    return frozenset(names)


def _safe_path(
    path: Sequence[str | int], known_fields: frozenset[str]
) -> tuple[str | int, ...]:
    """Stop before any input-controlled property name in an error path."""
    safe: list[str | int] = []
    for part in path:
        if not isinstance(part, int) and part not in known_fields:
            break
        safe.append(part)
    return tuple(safe)


def _assert_valid(
    validator: Draft202012Validator,
    instance: object,
    known_fields: frozenset[str],
    *,
    private_field: str | None = None,
) -> None:
    """Apply the full schema while withholding raw validator error messages."""
    issues: list[ValidationIssue] = []
    for error in validator.iter_errors(instance):
        path = _safe_path(tuple(error.absolute_path), known_fields)
        if private_field is not None:
            paths = [(private_field,)]
        elif error.validator == "required" and isinstance(error.instance, Mapping):
            paths = [
                (*path, name)
                for name in error.validator_value
                if name in known_fields and name not in error.instance
            ] or [path]
        else:
            paths = [path]
        for field_path in paths:
            issue = ValidationIssue(field_path, str(error.validator))
            if issue not in issues:
                issues.append(issue)
            if len(issues) >= MAX_ISSUES:
                raise InputValidationError(issues)
    if issues:
        raise InputValidationError(issues)


def _reject(path: tuple[str, ...], rule: str) -> NoReturn:
    """Raise one controlled cross-field validation failure."""
    raise InputValidationError((ValidationIssue(path, rule),))


def _validate_semantics(instance: Mapping[str, object]) -> None:
    """Preserve cross-field checks that JSON Schema cannot express directly."""
    if (
        "API_VIP" in instance
        and "INGRESS_VIP" in instance
        and instance["API_VIP"] == instance["INGRESS_VIP"]
    ):
        _reject(("INGRESS_VIP",), "must differ from API_VIP")
    for name in ("controlPlane", "workers"):
        pool = instance.get(name)
        if isinstance(pool, Mapping):
            cpus, cores = pool.get("cpus"), pool.get("coresPerSocket")
            if (
                isinstance(cpus, (int, float))
                and isinstance(cores, (int, float))
                and cores > cpus
            ):
                _reject((name, "coresPerSocket"), "must not exceed cpus")
    proxy = instance.get("CLUSTER_PROXY_JSON_FILE")
    if isinstance(proxy, Mapping):
        for name in ("httpProxy", "httpsProxy"):
            value = proxy.get(name)
            if isinstance(value, str) and "@" in value:
                _reject(("CLUSTER_PROXY_JSON_FILE", name), "credentials are forbidden")
    cluster = instance.get("cluster")
    if (
        "DOMAIN" in instance
        and isinstance(cluster, Mapping)
        and instance["DOMAIN"] != cluster.get("baseDomain")
    ):
        _reject(("cluster", "baseDomain"), "must match DOMAIN")


def validate_input(
    instance: object,
    schema: Mapping[str, object],
    *,
    mode: InputMode,
    expected_action: str | None = None,
    allow_missing_action: bool = False,
) -> None:
    """Validate an input document, including encoded data and operation identity.

    Caller defaults are materialized by the existing renderer. Only its
    inspection output may omit the action; lifecycle callers must supply it.
    This function does not mutate the document, schema, or external state.
    """
    validator = Draft202012Validator(
        schema, format_checker=Draft202012Validator.FORMAT_CHECKER
    )
    known_fields = _known_fields(schema)
    if mode is InputMode.RESOLVED:
        selected = dict(_section(schema, "$defs", "deploymentSpec"))
        if allow_missing_action and expected_action is None:
            selected["required"] = [
                name for name in selected["required"] if name != "CLUSTER_ACTION"
            ]
        validator = validator.evolve(schema=selected)
    _assert_valid(validator, instance, known_fields)
    if not isinstance(instance, Mapping):
        _reject((), "object required")
    _validate_semantics(instance)
    if mode is InputMode.CALLER:
        return
    if (
        expected_action is not None
        and instance.get("CLUSTER_ACTION") != expected_action
    ):
        _reject(("CLUSTER_ACTION",), "must match the selected operation")
    pull_secret = instance["OPENSHIFT_PULL_SECRET_FILE"]
    if not isinstance(pull_secret, str):
        _reject(("OPENSHIFT_PULL_SECRET_FILE",), "JSON text required")
    try:
        decoded = json.loads(pull_secret)
    except json.JSONDecodeError:
        _reject(("OPENSHIFT_PULL_SECRET_FILE",), "invalid encoded JSON")
    content_schema = _section(
        schema,
        "$defs",
        "runtimeFields",
        "properties",
        "OPENSHIFT_PULL_SECRET_FILE",
        "contentSchema",
    )
    _assert_valid(
        validator.evolve(schema=content_schema),
        decoded,
        known_fields,
        private_field="OPENSHIFT_PULL_SECRET_FILE",
    )
    _assert_valid(
        validator.evolve(schema=_section(schema, "$defs", "dnsResolvers")),
        [instance["DNS_RESOLVER_1"], instance["DNS_RESOLVER_2"]],
        known_fields,
        private_field="DNS_RESOLVER_2",
    )


@dataclass(frozen=True, slots=True)
class SourceLiteralIssue:
    """Identify a source assumption without exposing the deployment value."""

    path: str
    line: int
    field: str
    rule: str


def _string_fields(node: object, path: tuple[str, ...] = ()) -> dict[str, str]:
    """Collect nonempty input strings with their field identities."""
    if isinstance(node, str) and node:
        return {".".join(path): node}
    children: dict[str, str] = {}
    if isinstance(node, Mapping):
        for key, value in node.items():
            children.update(_string_fields(value, (*path, str(key))))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            children.update(_string_fields(value, (*path, str(index))))
    return children


def _contract_constants(node: object) -> set[str]:
    """Separate schema enums/constants from selected deployment values."""
    values: set[str] = set()
    if isinstance(node, Mapping):
        constant = node.get("const")
        if isinstance(constant, str):
            values.add(constant)
        enumeration = node.get("enum")
        if isinstance(enumeration, list):
            values.update(value for value in enumeration if isinstance(value, str))
        for child in node.values():
            values.update(_contract_constants(child))
    elif isinstance(node, list):
        for child in node:
            values.update(_contract_constants(child))
    return values


def _deployment_comparison_pattern(schema: Mapping[str, object]) -> re.Pattern[str]:
    """Recognize direct literal expectations for deployment fields in tests."""
    fields = _known_fields(schema) - {
        "name",
        "type",
        "auth",
        "auths",
        "CLUSTER_ACTION",
        "specVersion",
        "project",
        "uuid",
        "key",
        "value",
    }
    # Native installer result names differ from the caller's input field names.
    fields |= {
        "apiVIPs",
        "ingressVIPs",
        "apiVIP",
        "ingressVIP",
        "clusterName",
        "infraID",
    }
    names = "|".join(re.escape(name) for name in sorted(fields))
    # These generic property names also appear in GitLab and provider fixtures.
    nutanix = r"""(?:\.nutanix|\[['"]nutanix['"]\])"""
    project = r"""(?:\.project|\[['"]project['"]\])"""
    selector = r"""(?:\.(?:name|uuid)|\[['"](?:name|uuid)['"]\])"""
    categories = r"""(?:\.categories|\[['"]categories['"]\])"""
    pair_member = r"""(?:\.(?:key|value)|\[['"](?:key|value)['"]\])"""
    access = (
        rf"(?:\.(?:{names})|\[['\"](?:{names})['\"]\]"
        r"|\.cluster\.name"
        r"|\[['\"]cluster['\"]\]\[['\"]name['\"]\]"
        rf"|{nutanix}{project}(?:{selector})?"
        rf"|{nutanix}{categories}\[\d*\]{pair_member})"
        r"(?:\[\d+\])?"
    )
    literal = r"""(?:["'][^"'\n]*["']|-?\d+(?:\.\d+)?|true|false|null)"""
    return re.compile(
        rf"(?:{access}\s*(?:==|!=)\s*\[?\s*{literal}"
        rf"|{literal}\s*(?:==|!=)\s*{access})"
    )


def find_hardcoded_deployment_values(
    sources: Mapping[str, str],
    specs: Sequence[Mapping[str, object]],
    schema: Mapping[str, object],
) -> tuple[SourceLiteralIssue, ...]:
    """Reject copied input strings and direct literal deployment expectations.

    The caller supplies allowed input origins separately from source text. This
    check complements varied-input behavior tests; it is not a Bash dataflow
    proof. Findings contain field names and locations, never private values.
    """
    if not sources or not specs:
        raise ValueError("source audit requires source files and input specs")
    constants = _contract_constants(schema)
    patterns: dict[tuple[str, str], re.Pattern[str]] = {}
    for spec in specs:
        values = _string_fields(spec)
        cluster = spec.get("cluster")
        if isinstance(cluster, Mapping):
            values["cluster.fqdn"] = f"{cluster['name']}.{cluster['baseDomain']}"
        for field, value in values.items():
            if value in constants or len(value) < 3:
                continue
            escaped = re.escape(value)
            if field == "cluster.name":
                # Match standalone labels and components below a directory.
                # System root paths and unrelated DNS suffixes are not state.
                pattern = (
                    rf"(?:(?<![\w./-]){escaped}(?![\w.-])"
                    rf"|(?<=[\w.-]/){escaped}(?=[/'\"\s]|$))"
                )
            elif field == "cluster.fqdn":
                # A prefix such as api. is valid; a longer DNS label is not.
                pattern = rf"(?<![\w-]){escaped}(?![\w.-])"
            elif re.fullmatch(r"[\w-]+", value):
                pattern = rf"['\"]{escaped}['\"]"
            else:
                pattern = rf"(?<![\w.-]){escaped}(?![\w.-])"
            patterns[(field, value)] = re.compile(pattern)
    comparison = _deployment_comparison_pattern(schema)
    issues: list[SourceLiteralIssue] = []
    for path, source in sorted(sources.items()):
        for number, line in enumerate(source.splitlines(), start=1):
            for (field, _), pattern in patterns.items():
                if pattern.search(line):
                    issues.append(
                        SourceLiteralIssue(path, number, field, "copied-input")
                    )
            if (
                path.startswith("tests/") or path.endswith(".bats")
            ) and comparison.search(line):
                issues.append(
                    SourceLiteralIssue(
                        path, number, "deployment", "literal-expectation"
                    )
                )
    return tuple(issues)


def tracked_deployment_sources(
    root: Path, *, input_origins: Sequence[Path]
) -> dict[str, str]:
    """Read tracked code, CI and test data, excluding explicit input origins."""
    root = root.resolve()
    origins = {
        (path if path.is_absolute() else root / path).resolve()
        for path in input_origins
    }
    listing = run_command(["git", "-C", str(root), "ls-files", "-z"], timeout=30)
    sources: dict[str, str] = {}
    for name in listing.stdout.split("\0"):
        if not name:
            continue
        path = root / name
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or resolved in origins:
            continue
        source_file = path.suffix in {".py", ".sh", ".bash", ".bats"}
        test_data = name.startswith("tests/") and path.suffix in {
            ".json",
            ".yaml",
            ".yml",
        }
        ci_file = name == ".gitlab-ci.yml" or (
            name.startswith((".gitlab/", "automation/", "ci/"))
            and path.suffix in {".yaml", ".yml"}
        )
        if (source_file or test_data or ci_file) and path.is_file():
            sources[name] = path.read_text(encoding="utf-8")
    if not sources:
        raise ValueError("source audit found no tracked executable or test files")
    return sources
