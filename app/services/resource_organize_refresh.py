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


__all__ = ["enqueue_resource_organize_refresh"]
