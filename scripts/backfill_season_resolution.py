"""Backfill ambiguous TV resources with deterministic season evidence.

Dry-run by default. Only acts on resources that are still ``ambiguous`` and
already carry a collection or season-work link; it never changes a work's
``season_number`` and never overwrites a manual correction.

The resolver only applies unique evidence:
  * explicit season marker in title/path;
  * a collection with exactly one non-suspect season work;
  * an episode number that fits exactly one season work;
  * trusted sibling resources with the same episode and season;
  * an absolute episode number located across collection members.

Unresolved rows are reported and left untouched. This script does not call the
LLM or any external network service.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter

from sqlalchemy import select

from app.database import async_session_factory
from app.models.file_resource import FileResource
from app.models.series import TVSeries
from app.models.work_collection import WorkCollection
from app.services.batch_content_analysis import bind_single_work_assignments
from app.services.declared_season_links import link_declared_seasons
from app.services.resource_organize_refresh import enqueue_resource_organize_refresh
from app.services.season_resolution import (
    resolve_collection_resource,
    resolve_linked_series_season,
)
from app.utils.time import utcnow


async def _resolve(db, resource: FileResource):
    if resource.series_id:
        series = await db.get(TVSeries, resource.series_id)
        if series is None:
            return None, "series row missing"
        decision = await resolve_linked_series_season(db, resource, series)
        return decision, "linked series"
    if resource.collection_id:
        collection = await db.get(WorkCollection, resource.collection_id)
        if collection is None:
            return None, "collection row missing"
        decision = await resolve_collection_resource(db, resource, collection)
        return decision, "collection"
    return None, "no work or collection link"


async def run(
    *,
    apply: bool,
    channel_id: str | None,
    collection_id: str | None,
    limit: int | None,
) -> None:
    async with async_session_factory() as db:
        query = (
            select(FileResource)
            .where(
                FileResource.episode_confidence == "ambiguous",
                FileResource.is_batch.is_(False),
                FileResource.series_id.isnot(None) | FileResource.collection_id.isnot(None),
            )
            .order_by(FileResource.created_at, FileResource.id)
        )
        if channel_id:
            query = query.where(FileResource.channel_id == channel_id)
        if collection_id:
            query = query.where(FileResource.collection_id == collection_id)
        if limit is not None:
            query = query.limit(limit)
        resources = list((await db.execute(query)).scalars().all())
        print(f"ambiguous candidates={len(resources)} apply={apply}")

        stats: Counter[str] = Counter()
        applied = 0
        for resource in resources:
            decision, source = await _resolve(db, resource)
            if decision is None:
                stats["no_link"] += 1
                print(f"[skip] {resource.id} {source}: {resource.title_raw[:90]}")
                continue
            if decision.season is None or decision.member is None:
                stats[decision.confidence] += 1
                print(
                    f"[skip] {resource.id} {decision.confidence}: "
                    f"{decision.evidence} | {resource.title_raw[:90]}"
                )
                continue

            stats[decision.confidence] += 1
            print(
                f"[candidate] {resource.id} season={decision.season} "
                f"via={decision.confidence} ({decision.evidence}) | "
                f"{resource.title_raw[:90]}"
            )
            if not apply:
                continue

            resource.series_id = decision.member.id
            resource.collection_id = decision.member.collection_id or resource.collection_id
            resource.movie_id = None
            resource.audio_work_id = None
            resource.season = decision.season
            resource.metadata_matched_at = utcnow()
            if resource.episode_confidence != "manual":
                resource.episode_confidence = (
                    "raw"
                    if decision.confidence
                    in ("explicit", "work_identity", "collection_single")
                    else "reconciled"
                )
            await db.flush()
            await bind_single_work_assignments(db, resource)
            await link_declared_seasons(db, resource)
            await db.commit()
            await enqueue_resource_organize_refresh(resource.id)
            applied += 1

        print("summary", dict(stats), "applied", applied)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write deterministic resolutions; without this flag only report",
    )
    parser.add_argument("--channel-id", help="limit to one channel UUID")
    parser.add_argument("--collection-id", help="limit to one collection UUID")
    parser.add_argument("--limit", type=int, help="limit candidate rows")
    args = parser.parse_args()
    asyncio.run(
        run(
            apply=args.apply,
            channel_id=args.channel_id,
            collection_id=args.collection_id,
            limit=args.limit,
        )
    )


if __name__ == "__main__":
    main()
