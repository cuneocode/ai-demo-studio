"""Consume native image evidence and dispatch through existing controller tools.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from scripts.lib.http_api import decode_json
from scripts.lib.image_mirror import ImageMapping, validate_mappings
from scripts.lib.registry_account import validate_account_proofs
from scripts.lib.toolbox.toolbox_output import NativeRunner
from scripts.lib.toolbox.toolbox_process import run_command


def native_mirror_mappings(report: Path, account: str) -> tuple[ImageMapping, ...]:
    """Read completed native publication evidence without performing OCI calls.

    :param report: Explicit JSON report emitted by the native mirror command.
    :param account: Explicit configured account that the native producer must prove.
    :returns: Digest-preserving mappings with successful complete identity evidence.
    :raises ValueError: Native publication or independent read-back did not pass.
    """
    document = decode_json(report.read_bytes())
    if (
        not isinstance(document, Mapping)
        or document.get("status") != "passed"
        or document.get("warnings") != 0
    ):
        raise ValueError(
            "a successful native mirror report without warnings is required"
        )
    images = document.get("images")
    if not isinstance(images, list) or not images:
        raise ValueError("native mirror evidence contains no verified images")
    mappings = []
    for image in images:
        identity = image.get("identity", {})
        mapping = ImageMapping(image["source"], image["destination"])
        if identity.get("digest") != mapping.destination.rsplit("@", 1)[
            -1
        ] or not identity.get("manifests"):
            raise ValueError("native mirror image identity evidence is incomplete")
        mappings.append(mapping)
    selected = validate_mappings(mappings)
    validate_account_proofs(
        tuple(item.destination for item in selected),
        document.get("account_preflight"),
        account,
        document.get("expected_password_checked"),
    )
    return selected


def validate_registry_secret_proof(
    proof: object,
    mappings: Sequence[ImageMapping],
    account: str,
    namespace: str,
    secret: str,
) -> dict[str, str]:
    """Require native proof for the actual operator-selected adoption Secret.

    :param proof: Native credential-object and account evidence.
    :param mappings: Images the selected Secret must authorize.
    :param account: Configured selected Harbor account.
    :param namespace: Actual adoption namespace, supplied by the caller.
    :param secret: Actual adoption registry Secret, supplied by the caller.
    :returns: Proven namespace/name/UID/resource-version identity.
    :raises ValueError: Proof belongs to another selected native object.
    :raises TypeError: A file-only receipt has no native Secret provenance.
    """
    if not isinstance(proof, Mapping) or not isinstance(proof.get("identity"), Mapping):
        raise TypeError(
            "adoption requires native proof of its selected registry Secret"
        )
    identity = proof["identity"]
    keys = ("namespace", "name", "uid", "resource_version")
    if (
        identity.get("namespace") != namespace
        or identity.get("name") != secret
        or any(
            not isinstance(identity.get(key), str) or not identity.get(key)
            for key in keys
        )
    ):
        raise ValueError("native proof belongs to a different adoption registry Secret")
    validate_account_proofs(
        tuple(item.destination for item in mappings),
        proof.get("account_preflight"),
        account,
        proof.get("expected_password_checked"),
    )
    return {key: str(identity[key]) for key in keys}


def native_registry_secret_proof(
    report: Path,
    mappings: Sequence[ImageMapping],
    account: str,
    namespace: str,
    secret: str,
) -> Mapping[str, object]:
    """Read native selected-Secret proof without inspecting credentials locally.

    :param report: Explicit native producer report.
    :param mappings: Previously verified immutable images.
    :param account: Explicit selected account.
    :param namespace: Actual adoption namespace.
    :param secret: Actual adoption registry Secret.
    :returns: Validated native object/account evidence for independent live matching.
    """
    document = decode_json(report.read_bytes())
    if not isinstance(document, Mapping):
        raise TypeError("native registry Secret report must be an object")
    proof = document.get("registry_secret_proof")
    if not isinstance(proof, Mapping):
        raise TypeError("file-only mirror evidence cannot prove an adoption Secret")
    validate_registry_secret_proof(proof, mappings, account, namespace, secret)
    return proof


@dataclass(frozen=True, slots=True)
class ControllerCollections:
    """Reuse the registered Bash/glab API reader with its explicit token file.

    :param root: Source checkout owning the existing provider API helper.
    :param host: Operator-selected GitLab API hostname.
    :param project_id: Existing selected GitLab project ID.
    :param token_file: Indexed controller token, retained at its existing path.
    :param timeout: Maximum duration for each bounded provider read.
    :param bash: Operator-selected Bash executable.
    :param execute: Existing bounded native executor.
    """

    root: Path
    host: str
    project_id: int
    token_file: Path
    timeout: int
    bash: str = "bash"
    execute: NativeRunner = run_command

    def __call__(self, endpoint: str) -> tuple[Mapping[str, object], ...]:
        """Read one complete project collection through token-authenticated glab.

        :param endpoint: Existing project-relative provider collection endpoint.
        :returns: Strictly decoded complete collection, without exposing credentials.
        :raises ValueError: The native reader returns a malformed collection.
        """
        result = self.execute(
            (
                self.bash,
                "-c",
                'source "$1"; ci_api_get gitlab "$2" "$3" true "$4" false',
                "runner-image-controller",
                str(self.root / "scripts/lib/bash/api/api.bash"),
                self.host,
                "projects/" + str(self.project_id) + endpoint,
                str(self.token_file),
            ),
            timeout=self.timeout,
        )
        document = decode_json(result.stdout.encode())
        if not isinstance(document, list) or any(
            not isinstance(item, Mapping) for item in document
        ):
            raise ValueError("controller project API collection is malformed")
        return tuple(document)
