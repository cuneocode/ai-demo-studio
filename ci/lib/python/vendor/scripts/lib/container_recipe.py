"""Read the files a Containerfile copies into an image.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import re
from typing import Final

# A Containerfile line continuation: backslash at end of line.
_CONTINUATION: Final = re.compile(r"\\\n")
_COPY: Final = "COPY"
# Instructions that also place build-context files in the image; this reader
# does not resolve them, so their presence is rejected.
_UNSUPPORTED_SOURCES: Final = frozenset({"ADD"})
_FLAG_PREFIX: Final = "--"
# COPY --from takes files from another image or stage, not the build context.
_FROM_FLAG: Final = "--from="
_JSON_FORM_PREFIX: Final = "["
_COMMENT_PREFIX: Final = "#"
_WORKDIR: Final = "WORKDIR"
_RUN: Final = "RUN"
# RUN --mount reads the build context without COPY unless it is a cache or
# secret mount; the default mount type is bind.
_MOUNT_FLAG: Final = "--mount="
_MOUNT_TYPE: Final = "type="


def _instructions(containerfile: str) -> list[list[str]]:
    """Split Containerfile text into instruction words.

    Comment lines are removed before line continuations are joined, as the
    Dockerfile format does, so a comment cannot hide or extend an instruction.
    """
    lines = [
        line
        for line in containerfile.splitlines()
        if not line.lstrip().startswith(_COMMENT_PREFIX)
    ]
    joined = _CONTINUATION.sub(" ", "\n".join(lines) + "\n")
    return [line.split() for line in joined.splitlines() if line.split()]


def containerfile_workdir(containerfile: str) -> str:
    """Return the working directory the image runs in: the last WORKDIR value.

    :param containerfile: Containerfile text.
    :returns: Absolute WORKDIR path.
    :raises ValueError: No WORKDIR, or a WORKDIR that is not one absolute path.
    """
    workdirs = [
        words[1:]
        for words in _instructions(containerfile)
        if words[0].upper() == _WORKDIR
    ]
    if not workdirs or len(workdirs[-1]) != 1 or not workdirs[-1][0].startswith("/"):
        raise ValueError("Containerfile needs one absolute WORKDIR")
    return workdirs[-1][0]


def copy_instructions(containerfile: str) -> tuple[tuple[tuple[str, ...], str], ...]:
    """Return each COPY instruction's build-context sources and destination.

    :param containerfile: Containerfile text; line continuations are joined.
    :returns: (sources, destination) per COPY instruction, in order, flags removed.
    :raises ValueError: ADD, COPY --from, RUN --mount=type=bind or the JSON-array
        COPY form is present; those forms place files this reader would not report.
    """
    instructions: list[tuple[tuple[str, ...], str]] = []
    for words in _instructions(containerfile):
        instruction = words[0].upper()
        if instruction in _UNSUPPORTED_SOURCES:
            raise ValueError("Containerfile " + instruction + " is not supported")
        if instruction == _RUN and any(
            word.startswith(_MOUNT_FLAG)
            and (_MOUNT_TYPE not in word or _MOUNT_TYPE + "bind" in word)
            for word in words
        ):
            raise ValueError("Containerfile RUN bind mount is not supported")
        if instruction != _COPY:
            continue
        operands = words[1:]
        if any(word.startswith(_FROM_FLAG) for word in operands):
            raise ValueError("Containerfile COPY --from is not supported")
        operands = [word for word in operands if not word.startswith(_FLAG_PREFIX)]
        if not operands or operands[0].startswith(_JSON_FORM_PREFIX):
            raise ValueError("Containerfile COPY form is not supported")
        if any(word.startswith(_COMMENT_PREFIX) for word in operands):
            raise ValueError("Containerfile COPY contains a comment")
        if len(operands) < 2:
            raise ValueError("Containerfile COPY has no destination")
        instructions.append((tuple(operands[:-1]), operands[-1]))
    return tuple(instructions)


def copy_sources(containerfile: str) -> tuple[str, ...]:
    """Return every build-context path that COPY places in the image, in order.

    :param containerfile: Containerfile text; line continuations are joined.
    :returns: Source operands of every COPY instruction.
    :raises ValueError: As copy_instructions.
    """
    return tuple(
        source
        for sources, _destination in copy_instructions(containerfile)
        for source in sources
    )
