"""Extract validated dependency archives into an owned staging directory.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import os
import posixpath
import shutil
import tarfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath


def archive_entries(names: Sequence[str], strip_components: int) -> tuple[str, ...]:
    """Validate tar paths before extracting into an owned temporary directory.

    :param names: Untrusted archive member names.
    :param strip_components: Declared nonnegative leading component count.
    :returns: Remaining safe member paths in archive order.
    :raises ValueError: A member escapes its destination or duplicates a path.
    """
    if type(strip_components) is not int or strip_components < 0:
        raise ValueError("stripComponents must be a nonnegative integer")
    selected: list[str] = []
    for name in names:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name:
            raise ValueError("archive contains an unsafe member path")
        remainder = path.parts[strip_components:]
        if not remainder:
            continue
        value = str(PurePosixPath(*remainder))
        if value in selected:
            raise ValueError("archive contains duplicate member paths")
        selected.append(value)
    return tuple(selected)


def validated_members(
    members: Sequence[tarfile.TarInfo],
    strip: int,
) -> tuple[dict[str, tarfile.TarInfo], dict[str, str]]:
    """Resolve stripped names and links before writing any archive content.

    :param members: Untrusted archive metadata in source order.
    :param strip: Number of leading components removed from each name.
    :returns: Destination members and validated hard-link targets.
    :raises ValueError: A path, link, duplicate or file type is unsafe.
    """
    archive_entries([member.name for member in members], strip)
    selected: dict[str, tarfile.TarInfo] = {}
    links: dict[str, str] = {}
    for member in members:
        parts = PurePosixPath(member.name).parts[strip:]
        if not parts:
            continue
        name = str(PurePosixPath(*parts))
        if not (member.isdir() or member.isfile() or member.issym() or member.islnk()):
            raise ValueError("archive contains a special file")
        selected[name] = member
    for name, member in selected.items():
        if any(
            str(parent) in selected and not selected[str(parent)].isdir()
            for parent in PurePosixPath(name).parents
            if str(parent) != "."
        ):
            raise ValueError("archive path traverses a non-directory member")
        if member.issym():
            target = member.linkname
            resolved = posixpath.normpath(
                posixpath.join(posixpath.dirname(name), target)
            )
            if (
                not target
                or target.startswith("/")
                or "\\" in target
                or resolved == ".."
                or resolved.startswith("../")
            ):
                raise ValueError("archive contains an escaping symbolic link")
        elif member.islnk():
            targets = archive_entries([member.linkname], strip)
            if len(targets) != 1 or targets[0] not in selected:
                raise ValueError("archive hard link has no contained target")
            links[name] = targets[0]
    for name, target in links.items():
        visited = {name}
        while target in links:
            if target in visited:
                raise ValueError("archive hard links form a cycle")
            visited.add(target)
            target = links[target]
        if not selected[target].isfile():
            raise ValueError("archive hard link must resolve to a regular file")
        links[name] = target
    return selected, links


def extract_archive(archive: Path, destination: Path, strip_components: int) -> None:
    """Extract regular files and contained links without following archive links.

    Regular files are written first, hard links next, and symbolic links last.
    This supports the OpenShift client archive independently of member ordering.

    :param archive: Downloaded archive whose checksum was checked by the caller.
    :param destination: New or empty owned staging directory.
    :param strip_components: Declared leading path components to remove.
    :raises ValueError: Destination or any archive member is unsafe.
    :raises OSError: Extraction cannot finish.
    """
    if destination.is_symlink() or (
        destination.exists() and any(destination.iterdir())
    ):
        raise ValueError("archive destination must be an empty owned directory")
    with tarfile.open(archive) as bundle:
        members, links = validated_members(bundle.getmembers(), strip_components)
        destination.mkdir(parents=True, exist_ok=True)
        for name, member in members.items():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if member.isdir():
                target.mkdir(exist_ok=True)
            elif member.isfile():
                source = bundle.extractfile(member)
                if source is None:
                    raise ValueError("archive regular file has no content")
                with source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(member.mode & 0o777)
        for name, linked_name in links.items():
            os.link(destination / linked_name, destination / name)
        for name, member in members.items():
            if member.issym():
                (destination / name).symlink_to(member.linkname)
        for name, member in members.items():
            if member.issym():
                try:
                    resolved = (destination / name).resolve()
                except (OSError, RuntimeError) as error:
                    raise ValueError(
                        "archive symbolic links cannot be resolved"
                    ) from error
                if not resolved.is_relative_to(destination.resolve()):
                    raise ValueError(
                        "archive symbolic link chain escapes its destination"
                    )
