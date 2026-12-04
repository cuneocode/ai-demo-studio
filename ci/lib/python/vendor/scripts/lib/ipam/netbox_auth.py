"""Own complete NetBox v2 credentials and their immutable Bearer headers.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Final, Self

from .models import IpamError

CREDENTIAL_LIMIT: Final = 4096
V2_CREDENTIAL: Final = re.compile(r"nbt_[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


@dataclass(frozen=True, slots=True)
class NetBoxAuth:
    """Validate one complete v2 credential without performing I/O.

    :param credential: Full ``nbt_<key>.<token>`` value, without a header prefix.
    :raises IpamError: The value is incomplete, malformed, or a legacy token.
    """

    credential: str = field(repr=False)

    def __post_init__(self) -> None:
        """Reject invalid authentication before any client can use its headers."""
        if (
            not isinstance(self.credential, str)
            or len(self.credential) > CREDENTIAL_LIMIT
            or V2_CREDENTIAL.fullmatch(self.credential) is None
        ):
            raise IpamError("NetBox authentication requires a complete v2 credential")

    @classmethod
    def from_file(cls, path: Path) -> Self:
        """Read one bounded UTF-8 credential from a protected File input.

        :param path: Caller-selected credential file; never included in errors.
        :returns: Validated authentication, removing one terminal file newline.
        :raises IpamError: The file is unavailable, oversized, or invalid.
        """
        try:
            with path.open("rb") as source:
                raw = source.read(CREDENTIAL_LIMIT + 1)
            if len(raw) > CREDENTIAL_LIMIT:
                raise IpamError("NetBox credential file exceeds the size limit")
            value = raw.decode("utf-8")
        except (OSError, UnicodeError):
            raise IpamError("NetBox credential file cannot be read") from None
        if value.endswith("\r\n"):
            value = value[:-2]
        elif value.endswith("\n"):
            value = value[:-1]
        return cls(value)

    @property
    def headers(self) -> Mapping[str, str]:
        """Return immutable v2 Bearer authentication without scheme fallback."""
        return MappingProxyType({"Authorization": "Bearer " + self.credential})
