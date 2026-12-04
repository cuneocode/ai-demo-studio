"""Create a public Harbor project when it is missing.

The release mirror push (scripts/lib/release_mirror.py, step project) calls
ensure_public_project with the CI Harbor account, K8S_DEPLOYER_HARBOR_USERNAME
and K8S_DEPLOYER_HARBOR_PASSWORD. In OIDC mode Harbor accepts that account's
CLI secret on only a few API calls (oidc_cli.go valid() in goharbor/harbor);
for projects these are GET /api/v2.0/projects (the list) and
POST /api/v2.0/projects. GET /api/v2.0/projects/{name} is refused, so the
project is read through the list with the exact-match query q=name=<project>.
"""

import base64
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from .http_api import (
    JSON_MEDIA_TYPE,
    TRANSIENT_ATTEMPTS,
    decode_json,
    retry_transient,
)
from .registry_account import (
    HARBOR_PROJECTS_PATH,
    RETRY_AFTER_HEADER,
    TOKEN_REFUSED,
    RegistryRequest,
    bounded_request,
    registry_repository,
)

# Harbor metadata values are strings (swagger ProjectMetadata.public).
PROJECT_PUBLIC: Final = "true"
# Two results prove the exact-match query returned more than one project.
PROJECT_PAGE_SIZE: Final = 2
CREATED: Final = 201
LISTED: Final = 200
# POST answers 409 for a name that exists; a project missing from the list
# but known to POST is private and not visible to the account.
EXISTS: Final = 409


class ProjectOutcome(StrEnum):
    """What ensure_public_project did to the project."""

    CREATED = "created"
    UNCHANGED = "no-op"


class HarborProjectError(ValueError):
    """The project is private, or a Harbor call was refused or failed."""


@dataclass(frozen=True, slots=True)
class HarborLogin:
    """A Harbor user name and its password or CLI secret; repr hides the secret.

    :param username: Harbor user name.
    :param password: Password or OIDC CLI secret.
    :param label: CI key that holds the user name; named in errors.
    """

    username: str
    password: str = field(repr=False)
    label: str = ""

    def basic(self) -> str:
        """Return base64 of <username>:<password>, the auth value of a Docker entry."""
        return base64.b64encode((self.username + ":" + self.password).encode()).decode()


def harbor_project(repository: str) -> str:
    """Return the Harbor project of <host>/<project>[/<path>].

    :param repository: Mirror destination, such as K8S_DEPLOYER_RELEASE_MIRROR.
    :returns: First path segment.
    :raises ValueError: The repository has no host or path.
    """
    return registry_repository(repository)[1].split("/", 1)[0]


def _refused(login: HarborLogin, method: str, status: int) -> HarborProjectError:
    """Return the error for a 401 or 403; it names the CI key, not the value."""
    return HarborProjectError(
        "Harbor refused "
        + (login.label or "the Harbor account")
        + " for "
        + method
        + " "
        + HARBOR_PROJECTS_PATH
        + " (HTTP "
        + str(status)
        + ")"
    )


def _listed_project(
    request: RegistryRequest, origin: str, project: str, login: HarborLogin
) -> Mapping[str, object] | None:
    """Return the project from the list, or None when the account does not see it.

    :raises HarborProjectError: The list call was refused or failed, or more
        than one project has the name.
    """
    query = urllib.parse.urlencode(
        {"q": "name=" + project, "page": 1, "page_size": PROJECT_PAGE_SIZE}
    )
    status, _, raw = request(
        "GET",
        origin + HARBOR_PROJECTS_PATH + "?" + query,
        "Basic " + login.basic(),
        accept=JSON_MEDIA_TYPE,
    )
    if status in TOKEN_REFUSED:
        raise _refused(login, "GET", status)
    if status != LISTED:
        raise HarborProjectError("Harbor project list returned HTTP " + str(status))
    document = decode_json(raw) if raw.strip() else []
    if not isinstance(document, list):
        raise HarborProjectError("Harbor project list returned HTTP " + str(status))
    found = [
        item
        for item in document
        if isinstance(item, Mapping) and item.get("name") == project
    ]
    if len(found) > 1:
        raise HarborProjectError("Harbor lists more than one project " + project)
    return found[0] if found else None


def ensure_public_project(
    host: str, project: str, login: HarborLogin, *, deadline: float
) -> ProjectOutcome:
    """Create the project as public when it is missing; fail when it is private.

    A second call with the same project changes nothing and returns
    ProjectOutcome.UNCHANGED. A list read that fails transiently is repeated. A
    create that fails transiently lists the project again before it posts
    again, so a create that reached Harbor is not sent twice.

    :param host: Harbor host, the mirror registry host.
    :param project: Project name, from harbor_project.
    :param login: CI Harbor account.
    :param deadline: time.monotonic() value at which the budget ends.
    :returns: ProjectOutcome.CREATED or ProjectOutcome.UNCHANGED.
    :raises HarborProjectError: The project exists and is private, a call was
        refused, or the created project is not listed as public.
    :raises HttpApiError: Transport failure or an invalid JSON body.
    """
    request = bounded_request(deadline, attempts=TRANSIENT_ATTEMPTS)
    origin = "https://" + host
    private = HarborProjectError(
        "Harbor project "
        + project
        + " exists and is private; the release mirror needs a public project. "
        "Make it public in Harbor or remove it."
    )
    document = _listed_project(request, origin, project, login)
    outcome = ProjectOutcome.UNCHANGED
    if document is None:
        posts = 0

        def create() -> tuple[int, str | None, int]:
            """Post the project; on a repeat, first list it again."""
            nonlocal posts
            if posts and _listed_project(request, origin, project, login) is not None:
                return CREATED, None, CREATED
            posts += 1
            status, headers, _ = request(
                "POST",
                origin + HARBOR_PROJECTS_PATH,
                "Basic " + login.basic(),
                accept=JSON_MEDIA_TYPE,
                payload={
                    "project_name": project,
                    "metadata": {"public": PROJECT_PUBLIC},
                },
            )
            return status, headers.get(RETRY_AFTER_HEADER), status

        status = retry_transient(create, attempts=TRANSIENT_ATTEMPTS, deadline=deadline)
        if status in TOKEN_REFUSED:
            raise _refused(login, "POST", status)
        if status == EXISTS:
            raise private
        if status != CREATED:
            raise HarborProjectError(
                "Harbor project " + project + " create returned HTTP " + str(status)
            )
        outcome = ProjectOutcome.CREATED
        document = _listed_project(request, origin, project, login)
        if document is None:
            raise HarborProjectError(
                "Harbor project " + project + " is not listed after create"
            )
    metadata = document.get("metadata")
    if not isinstance(metadata, Mapping) or metadata.get("public") != PROJECT_PUBLIC:
        raise private
    return outcome
