"""Offline, transactional recovery of incomplete associations. Dry run by default.

Run via python -m scripts.recover_resource_confirmations. This command never
executes a plan or contacts a provider. Workers consume committed changes.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
from collections import Counter

from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from app.api.v1.dashboard import _page_pending_confirmations
from app.database import async_session_factory
from app.models.channel import Channel
from app.models.download_notification import DownloadNotification
from app.models.download_task import DownloadTask
from app.models.file_resource import FileResource
from app.models.library import Library
from app.models.organize_plan import OrganizePlan
from app.models.organize_rule import OrganizeRule
from app.models.resource_file_assignment import ResourceFileAssignment
from app.models.resource_work_link import ResourceWorkLink
from app.models.series import TVSeries
from app.models.work_external_id import WorkExternalId
from app.schemas.notification import NotificationPayload
from app.services import organize_service as organize
from app.services.bangumi_relations import _correct_work_season
from app.services.batch_content_analysis import bind_single_work_assignments
from app.services.listing_identity import (
    has_manual_mapping,
    reconcile_explicit_batch,
    recover_tv_from_listing,
)
from app.services.manual_task_import import MANUAL_CHANNEL_URL
from app.services.metadata_service import reconcile_linked_series_resource
from app.services.metadata_title_index import WorkTitleIndex
from app.services.notify_service import snapshot_options
from app.services.resource_organize_refresh import ready_snapshot
from app.services.resource_parser import extract_season_episode_from_path, season_from_title
from app.services.resource_publication import publish_resource
from app.services.season_resolution import explicit_seasons


def _resources():
    return select(FileResource).options(
        selectinload(FileResource.file_assignments), selectinload(FileResource.work_links)
    ).order_by(FileResource.channel_id, FileResource.id).with_for_update().execution_options(
        populate_existing=True
    )


async def repair_season_leak(db, series_id: str) -> list[FileResource]:
    """Explicitly scoped repair for 第NN集 copied into the work season."""
    work = await db.get(TVSeries, series_id, with_for_update=True)
    if (
        not work or work.season_number <= 1 or not work.collection_id
        or work.external_source != "bangumi" or not re.fullmatch(r"bangumi:\d+", work.external_id or "")
        or work.manually_edited_fields or not work.number_of_episodes
        or any(season_from_title(t) not in (None, 1) for t in (
            work.title_cn, work.title_en, work.original_title, *(work.aliases or [])
        ) if t)
        or await db.scalar(select(TVSeries.id).where(
            TVSeries.collection_id == work.collection_id, TVSeries.id != series_id
        ))
        or await db.scalar(select(WorkExternalId.id).where(
            WorkExternalId.work_id == series_id, WorkExternalId.external_id != work.external_id
        ))
    ):
        return []
    rows = (await db.scalars(_resources().where(or_(
        FileResource.series_id == series_id,
        FileResource.work_links.any(ResourceWorkLink.series_id == series_id),
        FileResource.file_assignments.any(ResourceFileAssignment.series_id == series_id),
    )))).all()
    leaked = explicit = False
    for r in rows:
        videos = [a for a in r.file_assignments if a.file_role == "episode"]
        if (
            r.series_id != series_id or r.is_batch or r.episode_confidence != "raw"
            or r.confirmation_ignored_at or r.collection_id not in (None, work.collection_id)
            or len(videos) != 1 or not r.episode or r.episode > work.number_of_episodes
            or videos[0].episode_start != r.episode or videos[0].episode_end not in (None, r.episode)
            or any(a.source != "auto" or a.movie_id or a.series_id not in (None, series_id)
                   for a in [*r.file_assignments, *r.work_links])
            or explicit_seasons(r, [videos[0].file_path]) - {1}
            or await has_manual_mapping(db, r)
        ):
            return []
        marker = re.search(r"第\s*(\d{1,3})\s*[集话話]", r.title_raw)
        leak = marker and int(marker[1]) == r.episode == r.season
        if r.season not in (None, 1, work.season_number) and not leak:
            return []
        if leak and r.season == work.season_number:
            leaked = True
        if all(extract_season_episode_from_path(path) == (1, r.episode)
               for path in (r.title_raw, videos[0].file_path)):
            explicit = True
    if not (leaked and explicit):
        return []
    if not await _correct_work_season(db, work, 1, {"sid": work.external_id}):
        return []
    for r in rows:
        r.season = 1
        await bind_single_work_assignments(db, r)
    return rows


async def preview(db, failed):
    rules = [organize._rule_ns(r) for r in await db.scalars(select(OrganizeRule).where(
        OrganizeRule.enabled.is_(True)
    ).order_by(OrganizeRule.priority, OrganizeRule.created_at))]
    libraries = {lib.id: organize._library_ns(lib) for lib in await db.scalars(
        select(Library).options(selectinload(Library.volume))
    )}
    ids = {task.file_resource_id for _, _, task in failed}
    resources = {r.id: r for r in await db.scalars(
        select(FileResource).where(FileResource.id.in_(ids)).options(*snapshot_options())
        .execution_options(populate_existing=True)
    )}
    destinations = Counter()
    plans = []
    for plan, notification, task in failed:
        resource = resources[task.file_resource_id]
        data = ready_snapshot(notification, task, resource, notification.agent)
        key = resource.id[:8]
        if data is None or plan.manual_destination:
            print("held", key, resource.title_raw[:72], resource.season, resource.episode)
            continue
        payload = NotificationPayload.model_validate(data)
        downloader = await organize._resolve_downloader(db, payload)
        try:
            result = organize._collect_and_plan(
                payload, downloader,
                organize._restrict_rules_for_keep_seeding(rules, keep_seeding=task.keep_seeding),
                libraries, plan.category, recovered=True,
            )
        except organize.PlanError as exc:
            print("plan error", key, exc)
            continue
        ops = [op for op in result.ops if op.dst]
        destinations.update(op.dst for op in ops)
        plans.append((key, result, ops))
    for key, result, ops in plans:
        conflicts = sum(destinations[op.dst] > 1 or os.path.lexists(op.dst) for op in ops)
        mismatches = sum(not os.path.isfile(op.src) or os.path.getsize(op.src) != op.size for op in ops)
        print("preview", key, getattr(result.rule, "name", None), len(ops),
              "conflicts", conflicts, "mismatches", mismatches,
              os.path.basename(ops[0].dst) if ops else "-")
    print("failed plans", len(failed), "ready", len(plans))


async def recover(db, series_id: str | None):
    pending, total = await _page_pending_confirmations(db, 1, 100)
    for page in range(2, (total + 99) // 100 + 1):
        pending.extend((await _page_pending_confirmations(db, page, 100))[0])
    failed = (await db.execute(
        select(OrganizePlan, DownloadNotification, DownloadTask)
        .join(DownloadNotification, DownloadNotification.id == OrganizePlan.notification_id)
        .join(DownloadTask, DownloadTask.id == DownloadNotification.download_task_id)
        .where(OrganizePlan.status == "failed", DownloadTask.status == "completed",
               DownloadTask.file_resource_id.is_not(None),
               OrganizePlan.payload["file_associations"]["status"].as_string().in_(("partial", "unavailable")))
        .options(selectinload(DownloadNotification.agent))
    )).all()
    ids = {item["resource"]["id"] for item in pending}
    ids.update(task.file_resource_id for _, _, task in failed)
    changed = await repair_season_leak(db, series_id) if series_id else []
    print("season correction", len(changed))
    await db.flush()
    index = WorkTitleIndex()
    # Imports bypass the channel confirmation queue by construction. Retain
    # this flag and consider only imports with an actual failed plan.
    resources = (await db.scalars(_resources().where(
        FileResource.id.in_(ids), or_(
            FileResource.confirmation_ignored_at.is_(None),
            FileResource.channel_id.in_(select(Channel.id).where(Channel.url == MANUAL_CHANNEL_URL)),
        )
    ))).all()
    for r in resources:
        if r.episode_confidence == "manual":
            continue
        if await reconcile_explicit_batch(db, r) or await recover_tv_from_listing(db, r, index):
            pass
        elif (
            r.series_id and not r.is_batch and not r.episode
            and r.episode_confidence != "ambiguous"
            and all(row.source == "auto" for row in [*r.file_assignments, *r.work_links])
            and not await has_manual_mapping(db, r)
        ):
            await reconcile_linked_series_resource(db, r)
            if not r.episode:
                continue
        else:
            continue
        await bind_single_work_assignments(db, r)
        changed.append(r)
        print("linked", r.id[:8], (r.series_id or "-")[:8], r.season, r.episode, r.title_raw[:58])
    await db.flush()
    await preview(db, failed)
    for r in sorted(set(changed), key=lambda item: (item.channel_id, item.id)):
        await publish_resource(db, r.id, kind="metadata")
    db.expire_all()
    remaining, count = await _page_pending_confirmations(db, 1, 100)
    print("metadata pending", count, Counter(kind for item in remaining for kind in item["kinds"]))
    print("resources changed", len(set(changed)))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repair-season-leak", metavar="SERIES_ID")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    async with async_session_factory() as db:
        await recover(db, args.repair_season_leak)
        if args.apply:
            await db.commit()
            print("Committed metadata")
        else:
            await db.rollback()
            print("Dry run rolled back")


if __name__ == "__main__":
    asyncio.run(main())
