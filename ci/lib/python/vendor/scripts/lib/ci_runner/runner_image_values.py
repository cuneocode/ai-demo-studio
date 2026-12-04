"""Preserve runner settings while replacing verified image transport only.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import copy
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

import tomllib

from scripts.lib.image_mirror import ImageMapping


def _image_parts(reference: str) -> tuple[str, str, str]:
    """Split a native immutable reference without confusing a registry port.

    :param reference: Verified native repository, optional tag and digest.
    :returns: Repository, immutable digest and optional informational tag.
    """
    prefix, digest = reference.rsplit("@", 1)
    final = prefix.rsplit("/", 1)[-1]
    tag = final.split(":", 1)[1] if ":" in final else ""
    repository = prefix.rsplit(":", 1)[0] if tag else prefix
    return repository, digest, tag


def transport_image(current: str, mappings: Sequence[ImageMapping]) -> str:
    """Select verified transport retaining an existing image tag and digest.

    :param current: Current immutable manager or helper reference.
    :param mappings: Independently verified source/destination mappings.
    :returns: Destination with the same digest and existing informational tag.
    :raises ValueError: Current image does not identify exactly one verified mapping.
    """
    repository, digest, tag = _image_parts(current)
    matches = [
        item
        for item in mappings
        if any(
            _image_parts(reference)[:2] == (repository, digest)
            for reference in (item.source, item.destination)
        )
    ]
    if len(matches) != 1:
        raise ValueError("each current runner image needs one verified mapping")
    destination, _, selected_tag = _image_parts(matches[0].destination)
    selected_tag = selected_tag or tag
    return destination + (":" + selected_tag if selected_tag else "") + "@" + digest


def runner_values(
    current: Mapping[str, Any], mappings: Sequence[ImageMapping], secret: str
) -> tuple[dict[str, Any], str, str]:
    """Change image transport and existing pull-Secret links only.

    :param current: Private native Helm values with the existing single-runner layout.
    :param mappings: Independently verified immutable image mappings.
    :param secret: Existing selected registry Secret, never a new credential.
    :returns: Updated private values and selected manager/helper references.
    :raises ValueError: Image mapping or parsed TOML preservation fails.
    """
    values = copy.deepcopy(dict(current))
    image = values["image"]
    original = image["registry"] + "/" + image["image"] + ":" + image["tag"]
    manager = transport_image(original, mappings)
    registry, path = manager.split("/", 1)
    tagged, digest = path.rsplit("@", 1)
    repository, selected_tag = tagged.rsplit(":", 1)
    tag = selected_tag + "@" + digest
    image.update(registry=registry, image=repository, tag=tag)
    config = values["runners"]["config"]
    parsed = tomllib.loads(config)
    entries = parsed["runners"]
    if len(entries) != 1:
        raise ValueError("existing project runner must have one Kubernetes executor")
    executor = entries[0]["kubernetes"]
    helper = transport_image(executor["helper_image"], mappings)
    pull = list(executor.get("image_pull_secrets", []))
    if secret not in pull:
        pull.append(secret)
    replacements = {"helper_image": helper, "image_pull_secrets": pull}
    lines = config.splitlines(keepends=True)
    active = False
    changed = []
    remaining = dict(replacements)
    for line in lines:
        if re.match(r"^\s*\[", line):
            if active:
                changed.extend(
                    "  " + key + " = " + json.dumps(value) + "\n"
                    for key, value in remaining.items()
                )
                remaining = {}
            active = line.strip() == "[runners.kubernetes]"
        match = (
            re.match(r"^(\s*)(helper_image|image_pull_secrets)\s*=", line)
            if active
            else None
        )
        if match:
            key = match[2]
            changed.append(
                match[1] + key + " = " + json.dumps(replacements[key]) + "\n"
            )
            remaining.pop(key, None)
        else:
            changed.append(line)
    if active:
        changed.extend(
            "  " + key + " = " + json.dumps(value) + "\n"
            for key, value in remaining.items()
        )
    expected = copy.deepcopy(parsed)
    expected["runners"][0]["kubernetes"].update(replacements)
    config = "".join(changed)
    if tomllib.loads(config) != expected:
        raise ValueError("runner TOML changed unrelated settings")
    values["runners"]["config"] = config
    pulls = list(values.get("imagePullSecrets") or [])
    if {"name": secret} not in pulls:
        pulls.append({"name": secret})
    values["imagePullSecrets"] = pulls
    return values, manager, helper
