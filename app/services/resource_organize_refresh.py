"""Re-enqueue notification/organize refresh for one resource.

Metadata linking, file-assignment writes and late torrent-list reconciles can
happen after a download task already completed. The notification payload is a
frozen snapshot, so it must be regenerated and its pending/failed organize
plans replanned when the authoritative associations change.

The queue wakeup is best-effort: the create/update transaction that produced
the new state is already committed, and the periodic notification/organize
runner remains the durable fallback. Using a stable key dedupes bursts of
metadata/listing updates for the same resource.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


async def enqueue_resource_organize_refresh(resource_id: str) -> bool:
    """Enqueue the shared ``refresh_resource_organize`` job for a resource."""
    from app.services import task_queue

    try:
        await task_queue.task_queue.enqueue(
            "refresh_resource_organize",
            f"resource-organize:{resource_id}",
            {"resource_id": resource_id},
        )
        return True
    except Exception:  # noqa: BLE001 — committed data remains the source of truth
        logger.warning(
            "[organize] failed to enqueue notification refresh for %s",
            resource_id,
            exc_info=True,
        )
        return False


def ready_snapshot(notification, task, resource, agent):
    """Rebuild only the work graph of a previously incomplete notification.

    Recovery must use the original task's exact manifest. A listing obtained
    for another task, an ambiguous episode or a changed size is not proof.
    """
    from app.services.notify_service import build_payload

    old = notification.payload
    files = old.get("files") or []
    frozen_task = old.get("task") or {}
    if (
        not files or not resource or resource.episode_confidence == "ambiguous"
        or resource.id != (old.get("resource") or {}).get("id")
        or task.file_resource_id != resource.id or task.status != "completed"
        or task.id != notification.download_task_id
        or task.id != frozen_task.get("download_task_id")
        or task.download_dir != frozen_task.get("download_dir")
        or notification.id != old.get("notification_id")
        or bool(frozen_task.get("keep_seeding")) != bool(task.keep_seeding)
    ):
        return None
    manifest = {
        f["name"]: f["size"] for f in files
        if isinstance(f, dict) and isinstance(f.get("name"), str)
        and type(f.get("size")) is int and f["size"] > 0
    }
    if len(manifest) != len(files) or len(resource.file_assignments) != len(files):
        return None
    if not resource.is_batch and sum(
        (row.file_role or "episode") == "episode" for row in resource.file_assignments
    ) != 1:
        return None
    for row in resource.file_assignments:
        if not row.file_size or manifest.get(row.file_path) != row.file_size:
            return None
        if (row.file_role or "episode") == "episode" and not resource.is_batch and (
            (row.series_id, row.movie_id) != (resource.series_id, resource.movie_id)
            or (row.series_id and (
                not resource.series or resource.series.season_number != row.season
                or row.season != resource.season or not row.episode_start
                or row.episode_start != resource.episode
                or row.episode_end not in (None, row.episode_start)
            ))
        ):
            return None
    payload = build_payload(
        notification.id, agent, task, resource,
        {"name": frozen_task.get("torrent_name"), "files": files},
    )
    associations = payload["file_associations"]
    if associations["status"] != "complete" or not any(
        item["file_role"] == "episode" for item in associations["items"]
    ):
        return None
    return payload


async def recover_ready_notifications(db, limit: int = 50):
    """Recover lost/deduped refresh wakeups without pausing or re-fetching."""
    from sqlalchemy import select
    from sqlalchemy.orm import raiseload, selectinload

    from app.models.download_notification import DownloadNotification
    from app.models.download_task import DownloadTask
    from app.models.file_resource import FileResource
    from app.models.organize_plan import OrganizePlan
    from app.models.organize_plan_op import OrganizePlanOp
    from app.models.resource_file_assignment import ResourceFileAssignment
    from app.services.notify_service import _invalidate_delivery_attempts, snapshot_options
    from app.services.task_queue import require_execution_ownership

    candidates = (
        select(DownloadNotification, DownloadTask, FileResource)
        .join(OrganizePlan, OrganizePlan.notification_id == DownloadNotification.id)
        .join(DownloadTask, DownloadTask.id == DownloadNotification.download_task_id)
        .join(FileResource, FileResource.id == DownloadTask.file_resource_id)
        .where(
            (OrganizePlan.status == "failed") | (
                (OrganizePlan.status == "pending") & (OrganizePlan.mode == "undecided")
            ),
            ~select(OrganizePlanOp.id).where(OrganizePlanOp.plan_id == OrganizePlan.id).exists(),
            OrganizePlan.payload["file_associations"]["status"].as_string().in_(("partial", "unavailable")),
            DownloadTask.status == "completed",
            FileResource.episode_confidence.is_distinct_from("ambiguous"),
            FileResource.file_assignments.any(
                (ResourceFileAssignment.file_role == "episode")
                & (ResourceFileAssignment.series_id.is_not(None) | ResourceFileAssignment.movie_id.is_not(None))
            ),
        )
        .order_by(FileResource.updated_at.desc(), DownloadNotification.id)
        .options(raiseload("*"), *snapshot_options(), selectinload(DownloadNotification.agent))
        .limit(limit).with_for_update(skip_locked=True, of=DownloadNotification)
        .execution_options(populate_existing=True)
    )
    ready = []
    for notification, task, resource in (await db.execute(candidates)).all():
        payload = ready_snapshot(notification, task, resource, notification.agent)
        if payload:
            # A job can commit the notification and die before planning.
            if payload != notification.payload:
                await require_execution_ownership()
                notification.payload = payload
                await _invalidate_delivery_attempts(db, notification.id)
            ready.append(notification)
    await require_execution_ownership()
    return ready
