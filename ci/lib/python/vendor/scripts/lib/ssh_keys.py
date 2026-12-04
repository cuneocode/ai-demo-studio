"""Parse OpenSSH public keys and ssh-keygen fingerprint lines."""

import re
from typing import Final

FINGERPRINT_PREFIX: Final = "SHA256:"
KEY_TYPE_PATTERN: Final = re.compile(r"(?:ssh|ecdsa|sk)-[A-Za-z0-9@.+-]+")
KEY_BODY_PATTERN: Final = re.compile(r"[A-Za-z0-9+/]+={0,3}")


def public_key_identity(text: str) -> tuple[str, str] | None:
    """Return the key type and base64 body of an OpenSSH public key.

    The comment is ignored, so a key file and `ssh-keygen -y` output for the
    same key compare equal.

    :param text: Public key file contents or `ssh-keygen -y` output.
    :returns: (type, body), or None when the text holds no key.
    """
    fields = text.strip().split()
    if (
        len(fields) < 2
        or KEY_TYPE_PATTERN.fullmatch(fields[0]) is None
        or KEY_BODY_PATTERN.fullmatch(fields[1]) is None
    ):
        return None
    return fields[0], fields[1]


def sha256_fingerprint(line: str) -> str | None:
    """Return the SHA256 fingerprint from one `ssh-keygen -l` output line.

    :param line: For example "256 SHA256:AbC... comment (ED25519)".
    :returns: The "SHA256:..." field, or None when the line has none.
    """
    fields = line.split()
    if len(fields) >= 2 and fields[1].startswith(FINGERPRINT_PREFIX):
        return fields[1]
    return None
