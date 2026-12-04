"""Resolve and verify immutable original cluster access-file receipts.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Final
from urllib.parse import quote, urlencode, urlsplit

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from scripts.lib.k8s.cluster_state import (
    CredentialReceipt,
    StateError,
    StateRepository,
    cluster_access_paths,
)
from scripts.lib.k8s.cluster_state.contracts import CREDENTIAL_FIELDS
from scripts.lib.k8s.cluster_state.credentials import KeyTools, validate_credential_pair

ACCESS_SCHEMA_PATH: Final = Path("schemas/cluster-access-result-v1.schema.json")
ACCESS_VERSION: Final = 1
ACCESS_COMMIT: Final = re.compile(r"[0-9a-f]{40}")


def document_from_receipt(receipt: CredentialReceipt) -> dict[str, object]:
    """Project one complete native receipt into the approved location-only shape.

    :param receipt: Backend read-back of one atomic original-file publication.
    :returns: The versioned safe receipt, never any original file bytes.
    :raises StateError: The backend result is incomplete or internally inconsistent.
    """
    if (
        not isinstance(receipt, CredentialReceipt)
        or type(receipt.state_project_id) is not int
        or receipt.state_project_id <= 0
        or not isinstance(receipt.state_ref, str)
        or not receipt.state_ref
        or not isinstance(receipt.state_commit, str)
        or ACCESS_COMMIT.fullmatch(receipt.state_commit) is None
        or len(receipt.files) != len(CREDENTIAL_FIELDS)
        or {item.name for item in receipt.files} != set(CREDENTIAL_FIELDS)
    ):
        raise StateError("original access-file publication is incomplete")
    files = {}
    for item in receipt.files:
        original = getattr(receipt.credentials, item.name)
        if (
            not isinstance(original, bytes)
            or not original
            or hashlib.sha256(original).hexdigest() != item.sha256
        ):
            raise StateError("original access-file receipt differs from its bytes")
        files[item.name] = {
            "path": item.path,
            "sha256": item.sha256,
            "url": item.url,
        }
    return {
        "version": ACCESS_VERSION,
        "state_project_id": receipt.state_project_id,
        "state_ref": receipt.state_ref,
        "state_commit": receipt.state_commit,
        "files": files,
    }


def verify_access_result(
    document: object,
    *,
    repository: StateRepository,
    fqdn: str,
    schema: Mapping[str, object],
    key_tools: KeyTools,
) -> CredentialReceipt:
    """Independently read and bind every original at its publication commit.

    :param document: Untrusted location-only lifecycle result member.
    :param repository: Existing configured private state project and branch owner.
    :param fqdn: Original caller identity, including its complete base domain.
    :param schema: Approved version-one schema from the selected source revision.
    :param key_tools: Existing bounded public-key derivation for original pair proof.
    :returns: Complete originals and their independently verified native references.
    :raises StateError: Schema, owner, original-byte or SSH identity proof fails.
    """
    try:
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(document)
    except (SchemaError, ValidationError, TypeError, ValueError):
        raise StateError("cluster access result does not satisfy its schema") from None
    if not isinstance(document, Mapping) or not isinstance(fqdn, str):
        raise StateError("cluster access result identity is invalid")
    name, separator, base_domain = fqdn.partition(".")
    if not separator:
        raise StateError("cluster access identity requires a complete base domain")
    paths = cluster_access_paths(name, base_domain)
    project_url = repository.api.project_url
    parsed = urlsplit(project_url)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or type(document["version"]) is not int
        or type(document["state_project_id"]) is not int
        or document["state_project_id"] != repository.api.project_id
        or document["state_ref"] != repository.ref
    ):
        raise StateError(
            "cluster access result differs from configured state authority"
        )
    publication = document["state_commit"]
    files = document["files"]
    for field, path in paths.items():
        expected_url = (
            project_url
            + "/repository/files/"
            + quote(path, safe="")
            + "/raw?"
            + urlencode({"ref": publication})
        )
        if files[field]["path"] != path or files[field]["url"] != expected_url:
            raise StateError("cluster access original path or immutable URL differs")
    observed = repository.read_credential_receipt(
        fqdn, commit=publication, for_delivery=True
    )
    if document_from_receipt(observed) != document:
        raise StateError("cluster access originals differ from the published receipt")
    validate_credential_pair(observed.credentials, key_tools=key_tools)
    return observed
