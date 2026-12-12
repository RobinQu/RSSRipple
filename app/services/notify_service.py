"""Download notification service.

Builds the per-task notification snapshot and fans it out to the Agent's
registered webhooks as individual ``WebhookDelivery`` rows, each delivered
with its own exponential backoff. RSSRipple's responsibility ends at
"persist the notification and deliver it" — all file planning/execution
lives in the external consumer (vault-organizer). See
docs/design/notifications.md.

Delivery has a single code path: the scheduler's per-minute tick calls
:func:`ensure_deliveries` (create missing fan-out rows) and then
:func:`deliver_due_deliveries`, which picks up every due ``pending``
delivery — fresh ones (``next_attempt_at`` set to now at creation), backoff
retries, and manual UI retries (which reset rows to due-now). Nothing else
sends webhooks.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import set_committed_value

from app.config import settings
from app.models.agent import Agent
from app.models.agent_webhook import AgentWebhook
from app.models.download_notification import DownloadNotification
from app.models.download_task import DownloadTask
from app.models.downloader import DownloaderInstance
from app.models.file_resource import FileResource
from app.models.movie import Movie
from app.models.resource_work_link import ResourceWorkLink
from app.models.series import TVSeries
from app.models.webhook_delivery import WebhookDelivery
from app.services.genre_registry import normalize_genres
from app.services.subtitle_groups import subtitle_groups_for_resource
from app.utils.time import utcnow

logger = logging.getLogger(__name__)

MAX_BACKOFF_SECONDS = 1800  # 30 min cap on the exponential backoff
WEBHOOK_TIMEOUT_SECONDS = 180.0
_DELIVERY_BATCH = 50  # max deliveries attempted per scheduler tick
_DELIVERY_CONCURRENCY = 10  # max simultaneous webhook HTTP calls
_REGENERATE_COMMIT_EVERY = 20


def backoff_delay(attempt_count: int) -> timedelta:
    """Exponential backoff after ``attempt_count`` failed deliveries."""
    seconds = settings.notify_retry_base_seconds * (2 ** max(0, attempt_count))
    return timedelta(seconds=min(seconds, MAX_BACKOFF_SECONDS))


def _series_payload(series: TVSeries) -> dict:
    """Per-season work snapshot (payload v2).

    The work IS one season: ``seasons`` is gone, ``episodes[]`` carries no
    season component (all rows belong to ``season_number``), and
    ``season_number``/``number_of_episodes`` describe the season itself.
    """
    return {
        "type": "series", "series_id": series.id,
        "title_en": series.title_en, "title_cn": series.title_cn,
        "original_title": series.original_title,
        "year": series.start_date.year if series.start_date else None,
        "content_type": series.content_type, "is_anime": series.is_anime,
        "collection": series.collection.display_name if series.collection else None,
        "genre": normalize_genres(series.genre),
        "season_number": series.season_number,
        "number_of_episodes": series.number_of_episodes,
        "episodes": [
            {"episode": ep.episode, "title": ep.title}
            for ep in series.episodes
        ],
    }


def _movie_payload(movie: Movie) -> dict:
    return {
        "type": "movie", "movie_id": movie.id,
        "title_en": movie.title_en, "title_cn": movie.title_cn,
        "original_title": movie.original_title,
        "year": movie.release_date.year if movie.release_date else None,
        "content_type": movie.content_type, "is_anime": movie.is_anime,
        "collection": movie.collection.display_name if movie.collection else None,
        "genre": normalize_genres(movie.genre),
        "season_number": None, "number_of_episodes": None, "episodes": None,
    }


def build_payload(
    notification_id: str,
    agent: Agent | None,
    task: DownloadTask,
    resource: FileResource | None,
    torrent_info: dict | None,
) -> dict:
    """Pure snapshot builder — everything the consumer needs, frozen at
    creation time. Later metadata changes do not affect this notification."""
    work: dict = {"type": None}
    if resource is not None and resource.series is not None:
        work = _series_payload(resource.series)
    elif resource is not None and resource.movie is not None:
        work = _movie_payload(resource.movie)

    works: dict[str, dict] = {}
    if resource is not None:
        if resource.series is not None:
            works[f"series:{resource.series.id}"] = _series_payload(resource.series)
        if resource.movie is not None:
            works[f"movie:{resource.movie.id}"] = _movie_payload(resource.movie)
        for link in list(getattr(resource, "work_links", []) or []):
            if link.series is not None:
                works[f"series:{link.series.id}"] = _series_payload(link.series)
            elif link.movie is not None:
                works[f"movie:{link.movie.id}"] = _movie_payload(link.movie)

    assignment_rows = list(getattr(resource, "file_assignments", []) or []) if resource else []
    association_items = []
    for row in assignment_rows:
        role = getattr(row, "file_role", None) or "episode"
        work_type = "series" if row.series_id else "movie" if row.movie_id else None
        work_id = row.series_id or row.movie_id
        association_items.append({
            "file_path": row.file_path,
            "file_size": row.file_size,
            "file_role": role,
            "attached_to_path": getattr(row, "attached_to_path", None),
            "work_type": work_type,
            "work_id": work_id,
            "season": row.season,
            "episode_start": row.episode_start,
            "episode_end": row.episode_end,
            "source": row.source,
        })

    def normalized_path(path: str | None) -> str:
        return "/".join(part for part in (path or "").replace("\\", "/").split("/") if part)

    def work_key(item: dict) -> tuple[str | None, str | None]:
        return item["work_type"], item["work_id"]

    episode_items = [
        item for item in association_items if item["file_role"] == "episode"
    ]
    episodes_by_path: dict[str, list[dict]] = {}
    for item in episode_items:
        episodes_by_path.setdefault(normalized_path(item["file_path"]), []).append(item)

    def attached_episode(subtitle: dict) -> dict | None:
        path = subtitle.get("attached_to_path")
        if path is None:
            return None
        targets = episodes_by_path.get(normalized_path(path), [])
        return targets[0] if len(targets) == 1 else None

    subtitles = [
        item for item in association_items if item["file_role"] == "subtitle"
    ]
    if subtitles:
        from app.services.batch_content_analysis import _subtitle_attachments
        from app.services.resource_parser import extract_season_episode_from_path

        inferred_paths = _subtitle_attachments(association_items)
        bound_episodes = [item for item in episode_items if item["work_id"]]
        episode_works = {work_key(item) for item in bound_episodes}
        for subtitle in subtitles:
            target = attached_episode(subtitle)
            if subtitle.get("attached_to_path") is None:
                inferred = inferred_paths.get(subtitle["file_path"])
                candidates = episodes_by_path.get(normalized_path(inferred), []) if inferred else []
                if len(candidates) == 1:
                    target = candidates[0]
                else:
                    subtitle_season, subtitle_episode = extract_season_episode_from_path(
                        subtitle["file_path"]
                    )
                    if subtitle_season is None and subtitle_episode is None:
                        same_work = [
                            item for item in bound_episodes
                            if subtitle["work_id"] is None or work_key(item) == work_key(subtitle)
                        ]
                        if len(same_work) == 1:
                            target = same_work[0]
                if (
                    target is not None
                    and target["work_id"]
                    and (subtitle["work_id"] is None or work_key(target) == work_key(subtitle))
                ):
                    subtitle["attached_to_path"] = target["file_path"]
            if target is not None and target["work_id"] and subtitle["work_id"] is None:
                subtitle["work_type"] = target["work_type"]
                subtitle["work_id"] = target["work_id"]
            if subtitle["work_id"] is None and len(episode_works) == 1:
                subtitle["work_type"], subtitle["work_id"] = next(iter(episode_works))

    def valid_subtitle_graph(subtitle: dict) -> bool:
        target = attached_episode(subtitle)
        return bool(
            target is not None
            and target["work_id"]
            and subtitle["work_id"]
            and work_key(target) == work_key(subtitle)
        )

    if assignment_rows:
        expected_paths: set[str] = set()
        if torrent_info is not None and torrent_info.get("files"):
            from app.services.torrent_inspect import analyze_torrent_files

            expected_paths = {
                row["path"] for row in analyze_torrent_files(
                    torrent_info["files"]
                ).file_parses
            }
        non_episode_paths = {
            normalized_path(item["file_path"])
            for item in association_items if item["file_role"] != "episode"
        }
        expected_paths = {
            normalized_path(path) for path in expected_paths
            if normalized_path(path) not in non_episode_paths
        }
        bound_episode_paths = {
            normalized_path(item["file_path"])
            for item in episode_items if item["work_id"]
        }
        association_status = (
            "complete"
            if all(item["work_id"] for item in episode_items)
            and expected_paths <= bound_episode_paths
            and all(valid_subtitle_graph(item) for item in subtitles)
            else "partial"
        )
    else:
        association_status = "unavailable"

    payload = {
        # Payload contract version. v2 (per-season works): work.seasons
        # removed, work.episodes[] carries no season component, work gains
        # season_number / number_of_episodes. Breaking change for webhook
        # consumers (vault-organizer) — see docs/design/per-season-works.md.
        "version": 2,
        "notification_id": notification_id,
        "agent": {"id": agent.id, "name": agent.name} if agent else None,
        "task": {
            "download_task_id": task.id,
            "download_dir": task.download_dir,
            "torrent_name": (torrent_info or {}).get("name"),
            "keep_seeding": bool(getattr(task, "keep_seeding", False)),
        },
        "resource": {
            "id": getattr(resource, "id", None) if resource else None,
            "title_raw": resource.title_raw if resource else None,
            "season": resource.season if resource else None,
            "episode": resource.episode if resource else None,
            "is_batch": resource.is_batch if resource else False,
            # batch_scope 驱动 organize 的合集分流（season/multi_season/
            # franchise）；collection 是资源级合集显示名（franchise 包经
            # collection_id 直挂 WorkCollection），供规则 DSL 的
            # ``collection`` 字段求值。
            "batch_scope": resource.batch_scope if resource else None,
            "collection": (
                resource.collection.display_name
                if resource is not None and resource.collection is not None
                else None
            ),
            "episode_start": resource.episode_start if resource else None,
            "episode_end": resource.episode_end if resource else None,
            "subtitle_langs": resource.subtitle_langs if resource else None,
            "subtitle_groups": subtitle_groups_for_resource(resource) if resource else None,
            "resolution": resource.resolution if resource else None,
            "container": resource.container if resource else None,
            "title_year": resource.title_year if resource else None,
        },
        "work": work,
        "works": works,
        "file_associations": {
            "version": 1,
            "status": association_status,
            "items": association_items,
        },
    }
    if torrent_info is not None:
        payload["files"] = torrent_info.get("files")
    return payload


def snapshot_options():
    """All relationships read by build_payload, for individual or batched loads."""
    return (
        selectinload(FileResource.series).selectinload(TVSeries.episodes),
        selectinload(FileResource.series).selectinload(TVSeries.collection),
        selectinload(FileResource.movie).selectinload(Movie.collection),
        # 资源级合集（franchise 包）进快照供 organize 规则 DSL 求值。
        selectinload(FileResource.collection),
        selectinload(FileResource.file_assignments),
        selectinload(FileResource.work_links),
        selectinload(FileResource.work_links)
        .selectinload(ResourceWorkLink.series)
        .selectinload(TVSeries.episodes),
        selectinload(FileResource.work_links)
        .selectinload(ResourceWorkLink.series)
        .selectinload(TVSeries.collection),
        selectinload(FileResource.work_links)
        .selectinload(ResourceWorkLink.movie)
        .selectinload(Movie.collection),
    )


async def _load_resource(db, file_resource_id: str) -> FileResource | None:
    stmt = (
        select(FileResource)
        .where(FileResource.id == file_resource_id)
        .options(*snapshot_options())
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _find_by_task(
    db, download_task_id: str
) -> DownloadNotification | None:
    return (
        await db.execute(
            select(DownloadNotification).where(
                DownloadNotification.download_task_id == download_task_id
            )
        )
    ).scalar_one_or_none()


async def _build_snapshot(
    db, task: DownloadTask, notification_id: str
) -> tuple[dict, bool]:
    """Build a frozen payload through the shared listing/apply pipeline.

    Pausing remains a best-effort notification operation for normal tasks so
    the consumer can move completed files; it is not a prerequisite for
    obtaining a listing. Keep-seeding tasks are never paused here.
    """
    from app.services.resource_listing import (
        apply_resource_listing,
        mark_listing_reconcile_pending,
        resolve_resource_listing,
    )
    from app.services.task_queue import require_execution_ownership

    await require_execution_ownership()
    agent = await db.get(Agent, task.agent_id) if task.agent_id else None
    resource = await _load_resource(db, task.file_resource_id)

    # A keep-seeding task must never be paused by notification generation.
    # Normal tasks retain the historical pause so external consumers can move
    # completed files; keep-seeding tasks are organized with hardlink/copy
    # only, which needs no pause.
    should_pause = not bool(getattr(task, "keep_seeding", False))
    if should_pause and task.transmission_torrent_id is not None and task.downloader_id:
        downloader = await db.get(DownloaderInstance, task.downloader_id)
        if downloader is not None:
            from app.clients.downloader import get_downloader_client

            await require_execution_ownership()
            try:
                await get_downloader_client(downloader).pause_torrent(
                    task.transmission_torrent_id
                )
            except Exception as e:
                logger.warning(
                    "[notify] pause torrent %s failed: %s",
                    task.transmission_torrent_id, e,
                )

    await require_execution_ownership()
    listing = None
    if resource is not None:
        listing = await resolve_resource_listing(
            db, resource, fetch_http=False, preferred_task_id=task.id,
            only_task_id=task.id, include_notifications=False,
        )
        if listing.files:
            await mark_listing_reconcile_pending(db, resource.id)
        from app.services.resource_title import apply_torrent_name_title

        title_changed = apply_torrent_name_title(resource, listing.name)
        await apply_resource_listing(db, resource, listing.files)
        if listing.files:
            # A binding can change the work FK and link table during this
            # transaction. Snapshot the same graph a fresh reader would see.
            await db.flush()
            resource = await _load_resource(db, task.file_resource_id)
        if title_changed:
            # The downloader supplied the resolved torrent name after the
            # original (placeholder-title) metadata attempt had already
            # finished. Queue a durable reparse in this transaction; the
            # periodic dispatcher wakes it after commit.
            from app.services.resource_reparse_requests import create_request

            await create_request(db, resource.id, resource.channel_id)
    await require_execution_ownership()
    torrent_info = (
        {"name": listing.name, "files": listing.files}
        if listing is not None and listing.files else None
    )
    return (
        build_payload(notification_id, agent, task, resource, torrent_info),
        torrent_info is not None,
    )


async def create_notification_for_task(
    db, task: DownloadTask
) -> tuple[DownloadNotification, bool]:
    """Create the notification for a completed task (idempotent).

    Returns ``(notification, created)``. Concurrency-safe: the pre-check +
    insert is not atomic against the per-minute scheduler tick (or a
    concurrent regenerate), so the insert runs in a SAVEPOINT and a lost race
    against the ``download_task_id`` UNIQUE constraint falls back to reading
    the row the concurrent writer committed.

    The payload comes from the full generation chain (see
    :func:`_build_snapshot`). Does not commit; the caller owns the
    transaction.
    """
    existing = await _find_by_task(db, task.id)
    if existing is not None:
        return existing, False

    notification = DownloadNotification(
        # Python-side column defaults only apply at flush time; the payload
        # embeds the id, so assign it explicitly here.
        id=str(uuid.uuid4()),
        agent_id=task.agent_id,
        download_task_id=task.id,
        payload={},  # placeholder, filled below once the id exists
    )
    notification.payload, _ = await _build_snapshot(db, task, notification.id)
    try:
        async with db.begin_nested():  # SAVEPOINT: keep the caller's batch
            db.add(notification)
            await db.flush()
    except IntegrityError:
        # Lost a race against a concurrent creator (scheduler tick / parallel
        # regenerate): the row exists now — adopt it.
        return await _find_by_task(db, task.id), False
    return notification, True


async def ensure_deliveries(db, agent_id: str | None = None) -> int:
    """Fan out: create missing ``pending`` deliveries for every notification
    × every ENABLED webhook of the notification's agent.

    Idempotent via the ``(notification_id, webhook_id)`` unique constraint:
    existing pairs are pre-selected and skipped, and a lost race against a
    concurrent fan-out (scheduler tick vs. webhook registration) is absorbed
    by a SAVEPOINT, like :func:`create_notification_for_task`. A webhook
    registered (or re-enabled) later receives the whole backlog on the next
    run. Commits in batches.
    """
    n_stmt = select(DownloadNotification).where(
        DownloadNotification.agent_id.isnot(None)
    )
    if agent_id is not None:
        n_stmt = n_stmt.where(DownloadNotification.agent_id == agent_id)
    notifications = (await db.execute(n_stmt)).scalars().all()
    if not notifications:
        return 0

    agent_ids = {n.agent_id for n in notifications}
    webhooks = (
        await db.execute(
            select(AgentWebhook).where(
                AgentWebhook.agent_id.in_(agent_ids),
                AgentWebhook.enabled.is_(True),
            )
        )
    ).scalars().all()
    if not webhooks:
        return 0

    by_agent: dict[str, list[AgentWebhook]] = {}
    for w in webhooks:
        by_agent.setdefault(w.agent_id, []).append(w)
    wanted = {
        (n.id, w.id)
        for n in notifications
        for w in by_agent.get(n.agent_id, [])  # type: ignore[arg-type]
    }
    if not wanted:
        return 0

    existing = {
        (row[0], row[1])
        for row in (
            await db.execute(
                select(
                    WebhookDelivery.notification_id, WebhookDelivery.webhook_id
                ).where(
                    WebhookDelivery.notification_id.in_(
                        {n.id for n in notifications}
                    )
                )
            )
        ).all()
    }
    missing = wanted - existing

    created = 0
    for notification_id, webhook_id in sorted(missing):
        delivery = WebhookDelivery(
            notification_id=notification_id,
            webhook_id=webhook_id,
            status="pending",
            next_attempt_at=utcnow(),
        )
        try:
            async with db.begin_nested():  # SAVEPOINT: keep the batch alive
                db.add(delivery)
                await db.flush()
        except IntegrityError:
            continue  # lost a race — the row exists now
        created += 1
        if created % _DELIVERY_BATCH == 0:
            await db.commit()
    await db.commit()
    return created


async def deliver_due_deliveries(db) -> dict:
    """Deliver every due ``pending`` delivery to its webhook.

    - mock webhook: delivery counts as success without any HTTP call
      (payload inspection only).
    - webhook deleted or disabled since fan-out: skipped, stays pending;
      delivery resumes automatically once a webhook is available again.
    - HTTP failure: exponential backoff; exhausting ``notify_max_attempts``
      flips the row to ``failed`` (recoverable via manual UI retry).

    Deliveries run concurrently (bounded by ``_DELIVERY_CONCURRENCY``); each
    delivery commits individually so one failure never rolls back another,
    and the DB write lock is never held across an HTTP call. Conditional
    writes use fresh sessions and retry only transient database conflicts.
    ``commit_lock`` serializes writes and synchronization of the caller's
    loaded rows; HTTP remains concurrent.
    """
    now = utcnow()
    stmt = (
        select(WebhookDelivery)
        .where(
            WebhookDelivery.status == "pending",
            (
                WebhookDelivery.next_attempt_at.is_(None)
                | (WebhookDelivery.next_attempt_at <= now)
            ),
        )
        .options(
            selectinload(WebhookDelivery.notification),
            selectinload(WebhookDelivery.webhook),
        )
        .order_by(WebhookDelivery.created_at.asc())
        .limit(_DELIVERY_BATCH)
    )
    due = (await db.execute(stmt)).scalars().all()
    # Release the read transaction before independent, retryable writes.
    await db.commit()
    stats = {"delivered": 0, "failed": 0, "skipped": 0}
    semaphore = asyncio.Semaphore(_DELIVERY_CONCURRENCY)
    commit_lock = asyncio.Lock()

    from app.services.task_queue import require_execution_ownership

    async def _deliver_one(d: WebhookDelivery) -> None:
        async with semaphore:
            await require_execution_ownership()
            webhook = d.webhook
            if webhook is None or not webhook.enabled:
                stats["skipped"] += 1
                return
            # A short committed claim fences completion, without a DB lock
            # spanning HTTP. A later attempt or snapshot reset rotates it.
            token = str(uuid.uuid4())
            async with commit_lock:
                acquired = await _commit_delivery_update(db,
                    update(WebhookDelivery)
                    .where(
                        WebhookDelivery.id == d.id,
                        WebhookDelivery.status == "pending",
                        WebhookDelivery.attempt_token == d.attempt_token,
                    )
                    .values(attempt_token=token)
                    .returning(WebhookDelivery.id)
                    .execution_options(synchronize_session="fetch")
                )
                if acquired:
                    set_committed_value(d, "attempt_token", token)
            if not acquired:
                stats["skipped"] += 1
                return
            error: Exception | None = None
            if not webhook.mock:
                try:
                    async with httpx.AsyncClient(
                        timeout=WEBHOOK_TIMEOUT_SECONDS
                    ) as client:
                        resp = await client.post(
                            webhook.url,
                            json={
                                "event": "download.completed",
                                "notification": d.notification.payload,
                            },
                        )
                        resp.raise_for_status()
                except Exception as e:
                    error = e
            async with commit_lock:
                await require_execution_ownership()
                if error is None:
                    values = {"status": "done", "delivered_at": utcnow(), "error_message": None}
                    outcome = "delivered"
                else:
                    attempts = d.attempt_count + 1
                    values = {"attempt_count": attempts}
                    if attempts >= settings.notify_max_attempts:
                        values.update(
                            status="failed",
                            error_message=f"webhook 投递失败（已达最大重试次数）: {error}"[:2000],
                        )
                        outcome = "failed"
                    else:
                        values.update(
                            next_attempt_at=utcnow() + backoff_delay(attempts),
                            error_message=f"webhook 投递失败，将退避重试: {error}"[:2000],
                        )
                        outcome = "skipped"
                accepted = await _commit_delivery_update(db,
                    update(WebhookDelivery)
                    .where(
                        WebhookDelivery.id == d.id,
                        WebhookDelivery.status == "pending",
                        WebhookDelivery.attempt_token == token,
                    )
                    .values(**values)
                    .returning(WebhookDelivery.id)
                    .execution_options(synchronize_session="fetch")
                )
                if accepted:
                    for field, value in values.items():
                        set_committed_value(d, field, value)
                stats[outcome if accepted else "skipped"] += 1

    # Do not return the shared session while another delivery is still using
    # it. Ownership/DB errors must propagate only after in-flight work ends.
    outcomes = await asyncio.gather(*(_deliver_one(d) for d in due), return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    return stats


async def _commit_delivery_update(db, statement) -> bool:
    """Retry only a short conditional write, never its preceding HTTP call."""
    from app.database import retry_on_lock

    bind = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind

    async def attempt():
        async with AsyncSession(bind=bind) as writer, writer.begin():
            result = await writer.execute(statement)
            return result.scalar_one_or_none() is not None

    return await retry_on_lock(attempt)


async def _invalidate_delivery_attempts(db, notification_id: str) -> None:
    # Fan-out can have inserted rows after an ORM relationship was loaded.
    # Invalidate the durable set, including pending deliveries of old payloads.
    await db.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.notification_id == notification_id)
        .values(attempt_token=str(uuid.uuid4()))
        .execution_options(synchronize_session="fetch")
    )


async def regenerate_notifications(
    db, agent_id: str, since: datetime | None
) -> dict:
    """Regenerate notifications by re-running the full generation chain
    (:func:`_build_snapshot`) for every completed task of the agent
    (optionally ``completed_at >= since``; ``None`` = from the earliest).

    For each task in scope:

    - no notification yet → create one (same path as the scheduler tick);
    - notification exists → rebuild its payload from scratch and replace it
      (the row — and thus ``payload["notification_id"]`` — is kept), then
      reset its non-``pending`` deliveries to due-immediately ``pending`` so
      consumers receive the regenerated snapshot. If the chain cannot obtain
      a torrent snapshot this time (RPC down / torrent removed / no torrent
      attached), the existing payload is kept as-is: re-running must never
      degrade a previously good snapshot.

    Manual-only (never called by the scheduler tick). Commits in batches;
    fan-out and delivery are left to the per-minute loop, which naturally
    rate-limits the webhook calls. Afterwards, notifications touched here are
    handed to the built-in organize planner (pending/failed plans get rebuilt
    from the new snapshot). Returns ``{"created", "regenerated"}``.
    """
    stmt = (
        select(DownloadTask)
        .where(
            DownloadTask.agent_id == agent_id,
            DownloadTask.status == "completed",
        )
        .order_by(DownloadTask.completed_at.asc().nulls_first())
    )
    if since is not None:
        stmt = stmt.where(DownloadTask.completed_at >= since)
    tasks = (await db.execute(stmt)).scalars().all()

    stats = {"created": 0, "regenerated": 0}
    touched: list[DownloadNotification] = []
    for task in tasks:
        existing = (
            await db.execute(
                select(DownloadNotification)
                .where(DownloadNotification.download_task_id == task.id)
                .options(selectinload(DownloadNotification.deliveries))
            )
        ).scalar_one_or_none()
        if existing is None:
            notification, was_created = await create_notification_for_task(db, task)
            if was_created:
                stats["created"] += 1
                if notification is not None:
                    touched.append(notification)
        else:
            payload, has_torrent_snapshot = await _build_snapshot(
                db, task, existing.id
            )
            if not has_torrent_snapshot:
                continue  # keep the old snapshot rather than degrade it
            existing.payload = payload
            await _invalidate_delivery_attempts(db, existing.id)
            now = utcnow()
            for d in existing.deliveries:
                if d.status != "pending":
                    d.status = "pending"
                    d.attempt_count = 0
                    d.next_attempt_at = now
                    d.error_message = None
            stats["regenerated"] += 1
            touched.append(existing)
        done = stats["created"] + stats["regenerated"]
        if done and done % _REGENERATE_COMMIT_EVERY == 0:
            await db.commit()
    await db.commit()
    # organize：对本次新建/重建的通知触发计划重建（失败只记日志，不影响
    # regenerate 结果）。
    if touched:
        try:
            from app.services.organize_service import plan_for_notifications

            await plan_for_notifications(db, touched)
        except Exception as e:
            logger.warning("[notify] organize replan after regenerate failed: %s", e)
    return stats


async def regenerate_resource_notifications(db, resource_id: str) -> dict:
    """Refresh frozen snapshots and open organize plans for one resource.

    Used after manual file-association edits. Existing snapshot files are a
    safe fallback when downloader RPC is unavailable: only metadata and
    associations are refreshed, while the established manifest is retained.
    """
    from app.services.task_queue import require_execution_ownership

    await require_execution_ownership()
    tasks = (await db.execute(
        select(DownloadTask).where(
            DownloadTask.file_resource_id == resource_id,
            DownloadTask.status == "completed",
        )
    )).scalars().all()
    touched: list[DownloadNotification] = []
    for task in tasks:
        await require_execution_ownership()
        notification = (await db.execute(
            select(DownloadNotification)
            .where(DownloadNotification.download_task_id == task.id)
            .options(selectinload(DownloadNotification.deliveries))
        )).scalar_one_or_none()
        if notification is None:
            continue
        payload, has_snapshot = await _build_snapshot(db, task, notification.id)
        if not has_snapshot:
            old = notification.payload or {}
            old_files = old.get("files")
            if not old_files:
                continue
            resource = await _load_resource(db, resource_id)
            payload = build_payload(
                notification.id,
                await db.get(Agent, task.agent_id) if task.agent_id else None,
                task,
                resource,
                {
                    "name": (old.get("task") or {}).get("torrent_name"),
                    "files": old_files,
                },
            )
        await require_execution_ownership()
        notification.payload = payload
        await _invalidate_delivery_attempts(db, notification.id)
        touched.append(notification)
    await require_execution_ownership()
    await db.commit()
    if touched:
        from app.services.organize_service import plan_for_notifications

        await require_execution_ownership()
        await plan_for_notifications(db, touched)
    return {"regenerated": len(touched)}


async def reset_deliveries_for_retry(
    db,
    mode: str,
    since: datetime | None = None,
    agent_id: str | None = None,
    notification_id: str | None = None,
) -> int:
    """Manual retry: make matching deliveries due for immediate redelivery.

    ``mode="failed"`` resets only ``failed`` deliveries; ``mode="all"``
    resets every non-pending delivery (``done`` + ``failed``). Optionally
    scoped by the notification's ``created_at >= since``, ``agent_id``
    and/or a single ``notification_id``. Returns the number reset.
    """
    statuses = ("failed",) if mode == "failed" else ("done", "failed")
    stmt = (
        select(WebhookDelivery)
        .join(
            DownloadNotification,
            WebhookDelivery.notification_id == DownloadNotification.id,
        )
        .where(WebhookDelivery.status.in_(statuses))
    )
    if since is not None:
        stmt = stmt.where(DownloadNotification.created_at >= since)
    if agent_id is not None:
        stmt = stmt.where(DownloadNotification.agent_id == agent_id)
    if notification_id is not None:
        stmt = stmt.where(DownloadNotification.id == notification_id)
    rows = (await db.execute(stmt)).scalars().all()
    for d in rows:
        d.attempt_token = str(uuid.uuid4())
        d.status = "pending"
        d.attempt_count = 0
        d.next_attempt_at = utcnow()
        d.error_message = None
    await db.commit()
    return len(rows)
