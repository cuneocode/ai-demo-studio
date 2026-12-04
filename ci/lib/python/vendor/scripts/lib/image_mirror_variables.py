"""Bind already verified image identities to explicit project CI variables.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import re
from collections.abc import Mapping, Sequence
from typing import Final
from urllib.parse import quote

from scripts.lib.toolbox.toolbox_promotion import project_api

from .gitlab_api import GitLabApiError
from .image_mirror import ImageMapping
from .project_config import TOOLBOX_IMAGE

VARIABLE_NAME: Final = re.compile(r"[A-Z_][A-Z0-9_]*")


def publish_variables(
    bindings: Sequence[str],
    mappings: Sequence[ImageMapping],
    environment: Mapping[str, str],
) -> list[dict[str, str]]:
    """Publish only image references independently verified by this operation.

    :param bindings: Explicit NAME=destination selections made by the caller.
    :param mappings: Successfully mirrored and verified immutable images.
    :param environment: Existing project-bound GitLab API inputs and File credential.
    :returns: Independently read-back consumer variable names and image references.
    :raises ValueError: A binding or existing variable has incompatible semantics.
    :raises GitLabApiError: A project variable request fails.
    """
    selected = {}
    destinations = {item.destination for item in mappings}
    for value in bindings:
        name, separator, reference = value.partition("=")
        if name == TOOLBOX_IMAGE:
            raise ValueError(
                "promoted toolbox aliases require the existing aggregate promotion owner"
            )
        if (
            not separator
            or VARIABLE_NAME.fullmatch(name) is None
            or reference not in destinations
            or name in selected
        ):
            raise ValueError(
                "consumer binding must select one verified image destination"
            )
        selected[name] = reference
    api = project_api(environment)
    result = []
    for name, reference in selected.items():
        endpoint = "/variables/" + quote(name, safe="")
        try:
            before = api.request("GET", endpoint).data
        except GitLabApiError as error:
            if error.status_code != 404:
                raise
            before = None
        if before is None:
            api.request(
                "POST",
                "/variables",
                {
                    "key": name,
                    "value": reference,
                    "variable_type": "env_var",
                    "environment_scope": "*",
                },
            )
        elif (
            not isinstance(before, Mapping)
            or before.get("variable_type") != "env_var"
            or before.get("environment_scope") != "*"
        ):
            raise ValueError("existing image variable type or scope differs")
        elif before.get("value") != reference:
            api.request("PUT", endpoint, {"value": reference})
        after = api.request("GET", endpoint).data
        if not isinstance(after, Mapping) or any(
            after.get(key) != expected
            for key, expected in {
                "key": name,
                "value": reference,
                "variable_type": "env_var",
                "environment_scope": "*",
            }.items()
        ):
            raise ValueError("image consumer variable read-back differs")
        result.append({"key": name, "image": reference})
    return result
