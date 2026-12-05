"""Decode CI artifacts into the records consumed by the next Studio stage.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import json
import re
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path
from typing import Final, Self

GIT_COMMIT_ID: Final = re.compile(r"[0-9a-f]{40}")
SHA256: Final = re.compile(r"sha256:[0-9a-f]{64}")
IMMUTABLE_IMAGE: Final = re.compile(rf"[^\s@]+@{SHA256.pattern}")


def _commit(value: object) -> str:
    """Validate the Git identity at an artifact boundary.

    :param value: Raw commit field from a JSON artifact.
    :returns: The full Git commit SHA.
    :raises ValueError: The commit is missing or invalid.
    """
    if not isinstance(value, str) or GIT_COMMIT_ID.fullmatch(value) is None:
        raise ValueError("artifact commit must be a full Git SHA")
    return value


@dataclass(frozen=True, slots=True)
class BuildReceipt:
    """Bind one completed OpenShift build to its output tag and digest."""

    commit: str
    output: str
    digest: str

    @classmethod
    def read(cls, path: Path) -> Self:
        """Read the result produced by the native build command.

        :param path: JSON receipt from OpenShift build read-back.
        :returns: The completed build's commit, output tag and digest.
        :raises OSError: The receipt cannot be read.
        :raises TypeError: The receipt is not a JSON object.
        :raises ValueError: The receipt is malformed or the build is incomplete.
        """
        record: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise TypeError("build receipt must be a JSON object")
        digest = record.get("digest")
        output = record.get("output")
        if (
            record.get("status") != "complete"
            or not isinstance(digest, str)
            or SHA256.fullmatch(digest) is None
            or not isinstance(output, str)
            or not output
        ):
            raise ValueError("build receipt requires completion, output and digest")
        return cls(_commit(record.get("commit")), output, digest)


@dataclass(frozen=True, slots=True)
class PublishedImage:
    """Carry the source commit and its Harbor image reference by digest."""

    commit: str
    image: str

    @classmethod
    def read(cls, path: Path) -> Self:
        """Read the verified registry image from the preceding CI stage.

        :param path: JSON result of the Harbor verification command.
        :returns: Source commit and immutable Harbor image.
        :raises OSError: The receipt cannot be read.
        :raises TypeError: The receipt is not a JSON object.
        :raises ValueError: The receipt is malformed or its image is mutable.
        """
        record: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise TypeError("Harbor receipt must be a JSON object")
        image = record.get("image")
        if not isinstance(image, str) or IMMUTABLE_IMAGE.fullmatch(image) is None:
            raise ValueError("published image must be digest-pinned")
        return cls(_commit(record.get("commit")), image)


@dataclass(frozen=True, slots=True)
class ServiceAddress:
    """Identify one live Service and its assigned IPv4 address."""

    uid: str
    address: IPv4Address


@dataclass(frozen=True, slots=True)
class LoadBalancerReceipt:
    """Associate an observed dev Service address with its rollout commit."""

    namespace: str
    commit: str
    service: ServiceAddress

    @classmethod
    def read(cls, path: Path) -> Self:
        """Read the Service allocation verified by the dev rollout.

        :param path: JSON receipt from the Studio deploy job.
        :returns: Namespace, source commit, Service UID and allocated IPv4.
        :raises OSError: The receipt cannot be read.
        :raises TypeError: The receipt is not a JSON object.
        :raises ValueError: The receipt fields are missing or invalid.
        """
        record: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise TypeError("LoadBalancer receipt must be a JSON object")
        namespace = record.get("namespace")
        uid = record.get("serviceUid")
        ip = record.get("ip")
        if (
            not isinstance(namespace, str)
            or not namespace
            or not isinstance(uid, str)
            or not uid
            or not isinstance(ip, str)
        ):
            raise ValueError("LoadBalancer receipt requires namespace, UID and IPv4")
        return cls(
            namespace,
            _commit(record.get("commit")),
            ServiceAddress(uid, IPv4Address(ip)),
        )

    def as_json(self) -> str:
        """Encode the observed dev LoadBalancer allocation.

        :returns: JSON with the namespace, commit, actual IP and Service UID.
        """
        return json.dumps(
            {
                "namespace": self.namespace,
                "commit": self.commit,
                "ip": str(self.service.address),
                "serviceUid": self.service.uid,
            }
        )
