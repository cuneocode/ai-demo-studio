"""Cancel our own image upload that Prism Central left running.

Prism Central can answer the installer's image data upload with HTTP 500 and
leave the ``kImageUpload`` task RUNNING. A delete of that image then waits
behind the upload, so the installer's retry, its destroy and the scheduled
cleanup all stall on it. Cancelling the upload lets the waiting delete run.

The cancel itself is the library's ``TaskCancellation``: it reads the task
again and sends nothing unless the task still reports the upload operation,
lists the image, is QUEUED or RUNNING, is cancelable and is owned by the
configured Prism user. While the installer that owns an upload may still run,
only an upload that a delete of the same image waits behind is cancelled;
otherwise the image must carry this infrastructure's ownership categories.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from scripts.lib.ocp.installer_categories import installer_named, installer_ownership

if TYPE_CHECKING:
    from nutanix_prism_common import (
        ConnectionOptions,
        PrismClient,
        Task,
        TaskCancellation,
        TaskEntity,
    )

LOGGER: Final = logging.getLogger(__name__)

IMAGE_UPLOAD_OPERATION: Final = "kImageUpload"
"""Native operation of the task that receives an image's data."""

IMAGE_DELETE_OPERATIONS: Final = frozenset(("delete_image_intentful", "kImageDelete"))
"""Native operations of an image delete, which waits behind a stuck upload."""

IMAGE_RELATION: Final = "vmm:content:image"
"""Native ``entitiesAffected`` relation that names an image."""

TASK_STATUS_TYPE: Final = "Prism.Config.TaskStatus"
"""OData type of the native task status in a task filter."""


class ReleaseField(StrEnum):
    """Field names of one release record."""

    TASK = "task"
    IMAGE = "image"
    IMAGE_NAME = "imageName"
    OUTCOME = "outcome"
    REFUSED = "refused"


class ReleaseScope(StrEnum):
    """Which stuck uploads an installer step may cancel."""

    BEHIND_DELETE = "behind-delete"
    """An upload that an active delete of the same image waits behind; the
    create observer uses it while the installer that owns the upload runs."""
    OWNED_IMAGE = "owned-image"
    """An upload whose image a fresh read shows carrying installer_ownership();
    the destroy uses it before the installer deletes that image."""


REFUSED_OUTCOME: Final = "refused"
"""Outcome of an upload the cancel's own checks refused; nothing was sent."""

UNOWNED_OUTCOME: Final = "unowned"
"""Outcome of an upload whose image lacks the installer ownership categories;
nothing was sent."""

RELEASED_UPLOADS: Final = "releasedUploads"
"""Evidence key that lists the uploads cancelled before an image delete."""


def active_task_filter() -> str:
    """Return the native filter that selects QUEUED and RUNNING tasks."""
    from nutanix_prism_common import TaskStatus

    return " or ".join(
        f"status eq {TASK_STATUS_TYPE}'{status.value}'"
        for status in (TaskStatus.QUEUED, TaskStatus.RUNNING)
    )


def owned_image(task: Task, infrastructure_id: str) -> TaskEntity | None:
    """Return the one installer image of this infrastructure the task affects.

    :param task: Native task read.
    :param infrastructure_id: Installer infrastructure ID that names the images.
    :returns: The image entity, or None unless exactly one image of ours is
        listed with its ext-id.
    """
    images = [
        entity
        for entity in task.entities_affected or ()
        if entity.rel == IMAGE_RELATION
        and entity.ext_id
        and installer_named(entity.name, infrastructure_id)
    ]
    return images[0] if len(images) == 1 else None


def stuck_uploads(
    tasks: Sequence[Task], infrastructure_id: str, *, behind_delete: bool
) -> tuple[tuple[Task, TaskEntity], ...]:
    """Select our active uploads, with the image each one holds.

    :param tasks: Active (QUEUED or RUNNING) tasks read in one query.
    :param infrastructure_id: Installer infrastructure ID that names the images.
    :param behind_delete: Select only an upload whose image also has an active
        delete; set it while the installer that owns the upload may still run.
        The delete is matched by image ext-id alone, since Prism can omit the
        image name on a delete task; the upload already proves the image ours.
    :returns: Each selected upload task with its image, in read order.
    """
    deleting = {
        entity.ext_id
        for task in tasks
        if task.operation in IMAGE_DELETE_OPERATIONS
        for entity in task.entities_affected or ()
        if entity.rel == IMAGE_RELATION and entity.ext_id
    }
    return tuple(
        (task, image)
        for task in tasks
        if task.operation == IMAGE_UPLOAD_OPERATION
        and (image := owned_image(task, infrastructure_id)) is not None
        and (not behind_delete or image.ext_id in deleting)
    )


def image_owned(reader: PrismClient, image_ext_id: str, infrastructure_id: str) -> bool:
    """Report whether a fresh image read carries this infrastructure's ownership.

    :param reader: Client for the image read.
    :param image_ext_id: Image ext-id the upload task names.
    :param infrastructure_id: Installer infrastructure ID.
    :returns: True when every installer_ownership() pair is on the image.
    :raises PrismError: The read fails, including for an image already gone.
    """
    categories = reader.get_image_inventory(image_ext_id).categories
    return all(pair in categories for pair in installer_ownership(infrastructure_id))


def _cancel(
    cancel: TaskCancellation,
    remaining: Callable[[], float],
    task_id: str,
    image_ext_id: str,
) -> dict[str, object]:
    """Plan and apply one checked cancel and return its outcome fields.

    :param cancel: The library's cancel of one upload task.
    :param remaining: Seconds left in the caller's budget.
    :param task_id: The upload task, named in the failure log.
    :param image_ext_id: The image the upload holds, named in the failure log.
    :returns: The outcome, plus the failed checks of a refusal.
    :raises PrismError: The cancel or its read-back fails after the send.
    """
    from nutanix_prism_common import PrismError, TaskCancelRefusedError

    try:
        plan = cancel.plan(timeout_seconds=remaining())
        result = cancel.apply(
            confirmation=plan.fingerprint,
            request_id=plan.request_id,
            timeout_seconds=remaining(),
        )
    except TaskCancelRefusedError as refused:
        return {
            ReleaseField.OUTCOME: REFUSED_OUTCOME,
            ReleaseField.REFUSED: [field.value for field in refused.failed],
        }
    except PrismError:
        LOGGER.warning(
            "Stuck image upload %s of image %s: cancel failed", task_id, image_ext_id
        )
        raise
    return {ReleaseField.OUTCOME: result.outcome.value}


def cancel_stuck_uploads(
    options: ConnectionOptions,
    infrastructure_id: str,
    *,
    behind_delete: bool,
    timeout_seconds: float,
    image_ext_id: str | None = None,
    client: PrismClient | None = None,
    cancellation: Callable[..., TaskCancellation] | None = None,
) -> tuple[dict[str, object], ...]:
    """Cancel every upload of ours that Prism left active, and read each back.

    One task query selects the uploads; each cancel is the library's checked
    plan and apply, so a task that ended or is not ours is refused unsent. Each
    outcome is logged as it happens, so a cancel stays on record even when a
    later step fails.

    :param options: Connection to the selected Prism Central; its user must own
        the upload.
    :param infrastructure_id: Installer infrastructure ID that names the images.
    :param behind_delete: Cancel only an upload that an active delete of the
        same image waits behind; when false, cancel only an upload whose image
        a fresh read shows carrying installer_ownership().
    :param timeout_seconds: Finite positive caller budget for the cancels; the
        library's own operation budget caps it, so a cancel that Prism never
        completes cannot hold the caller's whole deadline.
    :param image_ext_id: Cancel only the upload of this image, or None for
        every image of the infrastructure.
    :param client: Optional injected client for the task query.
    :param cancellation: Optional injected ``TaskCancellation`` factory.
    :returns: One record per selected upload with its outcome: applied, no_op,
        refused or unowned.
    :raises ValueError: The infrastructure ID is empty.
    :raises PrismError: The query, a cancel or its read-back fails, including a
        cancel that Prism leaves CANCELING past the budget.
    """
    from nutanix_prism_common import (
        DEFAULT_OPERATION_SECONDS,
        PrismClient,
        TaskCancellation,
    )

    if not infrastructure_id:
        raise ValueError("stuck upload release requires an infrastructure ID")
    deadline = time.monotonic() + min(timeout_seconds, DEFAULT_OPERATION_SECONDS)

    def remaining() -> float:
        """Return the seconds left in the budget, at least one."""
        return max(1.0, deadline - time.monotonic())

    reader = PrismClient(options) if client is None else client
    change = TaskCancellation if cancellation is None else cancellation
    tasks = reader.list_tasks(filter_expression=active_task_filter())
    released: list[dict[str, object]] = []
    for task, image in stuck_uploads(
        tasks, infrastructure_id, behind_delete=behind_delete
    ):
        if image_ext_id is not None and image.ext_id != image_ext_id:
            continue
        record: dict[str, object] = {
            ReleaseField.TASK: task.ext_id,
            ReleaseField.IMAGE: image.ext_id,
            ReleaseField.IMAGE_NAME: image.name,
        }
        if not behind_delete and not image_owned(
            reader, image.ext_id, infrastructure_id
        ):
            record[ReleaseField.OUTCOME] = UNOWNED_OUTCOME
        else:
            cancel = change(
                options,
                task.ext_id,
                task_operation=IMAGE_UPLOAD_OPERATION,
                entity_id=image.ext_id,
                owner=options.username,
            )
            record.update(_cancel(cancel, remaining, task.ext_id, image.ext_id))
        LOGGER.info(
            "Stuck image upload %s of image %s: %s",
            task.ext_id,
            image.ext_id,
            record[ReleaseField.OUTCOME],
        )
        released.append(record)
    return tuple(released)


def delete_with_release(
    delete: Callable[[], Mapping[str, object]],
    release: Callable[[], Sequence[Mapping[str, object]]],
    image_uuid: str,
    *,
    deadline: float,
    poll_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """Delete one owned image, releasing a stuck upload that holds its delete.

    ``delete`` is the library's owned-image delete. When it reports that the
    image already waits on a delete, ``release`` cancels our stuck uploads; if
    the cancel of one that held this image was applied, or found the upload
    already cancelled, the delete is read again until it proves the image
    absent. Otherwise the pending error is raised unchanged. The reads after a
    release stop at the library's operation budget, or earlier at the caller's
    deadline, so one image cannot hold the caller's whole deadline.

    :param delete: One owned-image delete returning its evidence.
    :param release: Cancel our stuck uploads and return their records.
    :param image_uuid: The image the delete targets.
    :param deadline: Absolute monotonic deadline of the caller.
    :param poll_seconds: Positive wait between reads after a release.
    :param clock: Monotonic time source returning seconds.
    :param sleep: Wait function accepting seconds.
    :returns: The delete evidence, plus the released uploads under
        ``RELEASED_UPLOADS`` when a release was needed.
    :raises ImageDeletePendingError: No upload of ours held this image, or the
        delete still waits when its wait after the release runs out.
    """
    from nutanix_prism_common import (
        DEFAULT_OPERATION_SECONDS,
        ChangeOutcome,
        ImageDeletePendingError,
    )

    releasing = (ChangeOutcome.APPLIED.value, ChangeOutcome.NO_OP.value)
    try:
        return dict(delete())
    except ImageDeletePendingError:
        released = [dict(record) for record in release()]
        if not any(
            record.get(ReleaseField.IMAGE) == image_uuid
            and record.get(ReleaseField.OUTCOME) in releasing
            for record in released
        ):
            raise
    stop = min(deadline, clock() + DEFAULT_OPERATION_SECONDS)
    while True:
        try:
            return {**delete(), RELEASED_UPLOADS: released}
        except ImageDeletePendingError:
            left = stop - clock()
            if left <= 0:
                raise
            sleep(min(poll_seconds, left))
