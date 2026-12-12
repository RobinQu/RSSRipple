"""Resolve overflow episodes from paired Bangumi global and local numbers."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import httpx
from sqlalchemy import select, text
from sqlalchemy.orm import selectinload

from app.models.channel import Channel
from app.models.file_resource import FileResource
from app.models.series import TVSeries
from app.services import bangumi_client as bangumi
from app.services.bangumi_relations import _bangumi_id_of
from app.services.batch_content_analysis import bind_single_work_assignments
from app.services.listing_identity import has_manual_mapping
from app.services.metadata_episode_reconcile import _RECONCILE_TOLERANCE
from app.services.metadata_service import reconcile_linked_series_resource
from app.services.resource_parser import extract_season_episode_from_path
from app.services.resource_publication import publish_resource
from app.services.season_resolution import explicit_seasons
from app.services.task_queue import require_execution_ownership

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Continuation:
    subject: int
    offset: int
    count: int


def episode_block(subject: int, entries: list[dict]) -> Continuation | None:
    """Accept only a consecutive 1..N block with a single positive offset."""
    pairs = []
    for entry in entries:
        absolute, local = entry.get("sort"), entry.get("ep")
        if not all(type(n) in (int, float) and n > 0 and n % 1 == 0 for n in (absolute, local)):
            return None
        pairs.append((int(absolute), int(local)))
    if len(pairs) < 2:
        return None
    offset = min(pairs)[0] - 1
    if offset <= 0 or sorted(pairs) != [(i + offset, i) for i in range(1, len(pairs) + 1)]:
        return None
    return Continuation(subject, offset, len(pairs))


async def _fetch_block(client: httpx.AsyncClient, sid: int) -> Continuation | None:
    # No title searches, graph expansion or work creation. Only consult the
    # linked subject and at most one directly identified TV sequel.
    rows = await bangumi.get_subject_episodes(client, sid)
    block = episode_block(sid, rows)
    if block or not rows or sorted(
        (row.get("sort"), row.get("ep")) for row in rows
    ) != [(n, n) for n in range(1, len(rows) + 1)]:
        return block
    relations = await bangumi.get_subject_relations(client, sid)
    sequels = {
        r["id"] for r in relations if r.get("type") == bangumi.SUBJECT_TYPE_ANIME
        and r.get("relation") == "续集" and type(r.get("id")) is int
    }
    if len(sequels) != 1:
        return None
    target = sequels.pop()
    block = episode_block(target, await bangumi.get_subject_episodes(client, target))
    return block if block and block.offset == len(rows) else None


async def apply_continuation(db, resource: FileResource, source: TVSeries,
                             target: TVSeries, block: Continuation) -> bool:
    """Revalidate the locked resource against the fetched episode evidence."""
    absolute = resource.absolute_episode
    if (
        resource.series_id != source.id or resource.episode_confidence != "ambiguous"
        or resource.is_batch or resource.movie_id or resource.audio_work_id
        or resource.season not in (None, source.season_number)
        or not absolute or absolute != resource.episode
        or not source.number_of_episodes
        or absolute <= source.number_of_episodes + _RECONCILE_TOLERANCE
        or target.external_id != f"bangumi:{block.subject}"
        or target.season_number <= 1 or not target.collection_id
        or not target.number_of_episodes
        or not 1 <= absolute - block.offset <= min(block.count, target.number_of_episodes)
    ):
        return False
    if source.id != target.id and (
        source.season_number != 1 or target.season_number != 2
        or source.number_of_episodes != block.offset
    ):
        return False
    if any(
        row.source != "auto" or row.movie_id or row.series_id not in (None, source.id)
        for row in [*resource.file_assignments, *resource.work_links]
    ):
        return False
    videos = [row for row in resource.file_assignments if (row.file_role or "episode") == "episode"]
    paths = [row.file_path for row in videos]
    if (
        len(videos) != 1 or explicit_seasons(resource, paths) - {target.season_number}
        or await has_manual_mapping(db, resource)
    ):
        return False
    if (
        videos[0].episode_start != absolute or videos[0].episode_end not in (None, absolute)
        or extract_season_episode_from_path(paths[0])[1] != absolute
    ):
        return False
    resource.series_id = target.id
    resource.collection_id = target.collection_id
    resource.season = target.season_number
    resource.episode = absolute - block.offset
    resource.episode_confidence = "reconciled"
    await reconcile_linked_series_resource(db, resource, series=target, repair_season_identity=False)
    if (resource.series_id, resource.season, resource.episode) != (
        target.id, target.season_number, absolute - block.offset
    ):
        raise ValueError("Continuation conflicts with season history")
    await bind_single_work_assignments(db, resource)
    return True


async def reconcile_continuations() -> list[str]:
    """Bounded backfill. Never hold a write transaction over network I/O."""
    from app.database import async_session_factory, committed_session

    if not bangumi.bangumi_configured():
        return []
    candidates = (
        select(FileResource.id, TVSeries.external_id, TVSeries.season_number, FileResource.title_raw)
        .join(TVSeries, FileResource.series_id == TVSeries.id)
        .join(Channel, FileResource.channel_id == Channel.id)
        .where(
            Channel.metadata_agent_enabled.is_(True), Channel.metadata_source == "bangumi",
            FileResource.confirmation_ignored_at.is_(None),
            FileResource.episode_confidence == "ambiguous", FileResource.is_batch.is_(False),
            FileResource.absolute_episode == FileResource.episode,
            FileResource.absolute_episode > TVSeries.number_of_episodes + _RECONCILE_TOLERANCE,
            TVSeries.external_source == "bangumi",
        )
        .order_by(FileResource.created_at.desc()).limit(100)
    )
    async with async_session_factory() as db:
        rows = (await db.execute(candidates)).all()
    groups: dict[int, list[str]] = {}
    for rid, external_id, season, title in rows:
        sid = _bangumi_id_of(external_id)
        if not sid or (season == 1 and extract_season_episode_from_path(title)[0] == 1):
            continue
        if sid in groups or len(groups) < 5:
            groups.setdefault(sid, []).append(rid)
    changed = []
    if not groups:
        return changed
    async with httpx.AsyncClient(timeout=8) as client:
        for sid, ids in groups.items():
            await require_execution_ownership()
            try:
                async with asyncio.timeout(20):
                    block = await _fetch_block(client, sid)
            except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as exc:
                logger.warning("Bangumi continuation %s unavailable (%s)", sid, type(exc).__name__)
                continue
            if block is None:
                continue
            async with committed_session() as db:
                works = (await db.scalars(select(TVSeries).where(
                    TVSeries.external_source == "bangumi",
                    TVSeries.external_id.in_([f"bangumi:{sid}", f"bangumi:{block.subject}"]),
                ))).all()
                owners = {w.external_id: w for w in works}
                source = owners.get(f"bangumi:{sid}")
                target = owners.get(f"bangumi:{block.subject}")
                if not source or not target or len(owners) != len(works):
                    continue
                resources = (await db.scalars(select(FileResource).where(
                    FileResource.id.in_(ids), FileResource.confirmation_ignored_at.is_(None),
                    FileResource.channel_id.in_(select(Channel.id).where(
                        Channel.metadata_agent_enabled.is_(True), Channel.metadata_source == "bangumi",
                    )),
                ).options(
                    selectinload(FileResource.work_links), selectinload(FileResource.file_assignments),
                ).order_by(FileResource.channel_id, FileResource.id).with_for_update())).all()
                if resources and db.get_bind().dialect.name == "sqlite":
                    # Turso begins a physical transaction on DML. Otherwise
                    # releasing the first savepoint can commit before publication.
                    await db.execute(text("UPDATE file_resources SET id = id WHERE 1 = 0"))
                for resource in resources:
                    rid = resource.id
                    try:
                        async with db.begin_nested():
                            corrected = await apply_continuation(db, resource, source, target, block)
                    except ValueError as exc:
                        logger.warning("Skipping inconsistent episode %s (%s)", rid, exc)
                        continue
                    if corrected:
                        await publish_resource(db, rid, kind="metadata")
                        changed.append(rid)
                await require_execution_ownership()
    return changed
