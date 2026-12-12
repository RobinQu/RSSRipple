"""Conservative local TV recovery after a source miss or a late listing."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.file_resource import FileResource
from app.models.series import TVSeries
from app.services.metadata_episode_reconcile import work_verified_season
from app.services.metadata_service import _year_mismatch, reconcile_linked_series_resource
from app.services.metadata_title_index import WorkTitleIndex
from app.services.resource_parser import (
    extract_release_title,
    extract_season_episode_from_path,
    normalize_parsed_fields,
)
from app.services.season_resolution import explicit_seasons
from app.utils.time import utcnow


async def recover_tv_from_listing(
    db: AsyncSession, resource: FileResource, index: WorkTitleIndex,
) -> bool:
    """Only link numbered, unassigned main videos to one verified TV work.

    A series-level source may have left an empty collection shell while a
    different channel already identified the same release by season. Never
    displace a populated collection, manual mapping, or another file binding.
    The caller owns binding, publication and commit.
    """
    if (
        resource.series_id or resource.movie_id or resource.audio_work_id
        or resource.batch_scope not in (None, "season")
        or resource.episode_confidence == "manual"
        or vars(resource).get("work_links") != []
    ):
        return False
    rows = vars(resource).get("file_assignments") or []
    videos = [row for row in rows if (row.file_role or "episode") == "episode"]
    if (
        not videos or (not resource.is_batch and len(videos) != 1)
        or any(row.source != "auto" or row.series_id or row.movie_id for row in rows)
    ):
        return False

    paths = [video.file_path for video in videos]
    numbers = [extract_season_episode_from_path(path) for path in paths]
    if any(not ep or season == 0 for season, ep in numbers):
        return False
    episodes = {ep for _, ep in numbers}
    if len(episodes) != len(videos):
        return False
    if resource.is_batch:
        if min(episodes) + len(episodes) - 1 != max(episodes):
            return False
        if resource.episode_start not in (None, min(episodes)) or resource.episode_end not in (None, max(episodes)):
            return False
    elif (
        resource.episode not in (None, numbers[0][1])
        or extract_season_episode_from_path(resource.title_raw)[1] not in (None, numbers[0][1])
    ):
        return False

    parsed = normalize_parsed_fields(resource.title_raw, {})
    release_title = extract_release_title(resource.title_raw)
    file_titles = {
        extract_release_title(path.replace("\\", "/").rsplit("/", 1)[-1])
        for path in paths
    }
    titles = [parsed.get("title_cn"), parsed.get("title_en"), release_title,
              resource.title_cn, resource.title_en, resource.search_title]
    # Do not use a grab bag of unrelated filename variants as work aliases.
    if len(file_titles) != 1:
        return False
    file_title = next(iter(file_titles))
    if resource.metadata_failure_type == "non_work" or resource.collection_id:
        if not file_title or (resource.metadata_failure_type == "non_work" and not numbers[0][0]):
            return False
        if not await index.find_titles([file_title], db):
            return False
    match = await index.find_titles([*titles, file_title], db)
    if not match or match[0] != "tv":
        return False
    work = await db.get(TVSeries, match[1])
    if not work or not work.collection_id or not work.number_of_episodes:
        return False
    season = work_verified_season(work)
    if (
        not season or max(episodes) > work.number_of_episodes
        or resource.season not in (None, season)
        or explicit_seasons(resource, paths) - {season}
        or _year_mismatch(resource.title_year, work.start_date)
    ):
        return False
    if (
        resource.collection_id and resource.collection_id != work.collection_id
        and await db.scalar(select(TVSeries.id).where(TVSeries.collection_id == resource.collection_id).limit(1))
    ):
        return False
    # Resolve while the season is still unset so the common resolver can
    # veto an unsupported high season, even on a collection with one member.
    from app.services.season_resolution import resolve_linked_series_season

    decision = await resolve_linked_series_season(db, resource, work, file_paths=paths)
    if decision.member is not work or decision.season != season or await has_manual_mapping(db, resource):
        return False
    resource.series_id = work.id
    resource.collection_id = work.collection_id
    resource.season = season
    if not resource.is_batch:
        resource.episode = numbers[0][1]
        resource.episode_confidence = "raw"
    cleaned = normalize_parsed_fields(resource.title_raw, {
        key: getattr(resource, key) for key in ("title_cn", "title_en", "search_title")
    })
    for key in ("title_cn", "title_en", "search_title"):
        if value := cleaned.get(key):
            setattr(resource, key, value[:512])
    resource.search_title = resource.search_title or file_title or work.title_cn
    resource.metadata_matched_at = utcnow()
    resource.metadata_failure_type = None
    await reconcile_linked_series_resource(db, resource, series=work)
    return True


async def reconcile_explicit_batch(db: AsyncSession, resource: FileResource) -> bool:
    """Repair stale automatic links within one collection from a complete run.

    Reinspect the local manifest because old assignments can already have
    inherited the wrong season. Never synthesize a missing season work.
    """
    from app.services.batch_content_analysis import (
        apply_auto_assignments,
        compute_season_ranges,
    )
    from app.services.torrent_inspect import analyze_torrent_files

    if (
        not resource.is_batch or resource.batch_scope != "season"
        or not resource.collection_id or resource.movie_id or resource.audio_work_id
        or resource.episode_confidence == "manual"
        or not vars(resource).get("file_assignments")
    ):
        return False
    title_seasons = explicit_seasons(resource)
    if len(title_seasons) != 1:
        return False
    season = title_seasons.pop()
    if not season or resource.season not in (None, season):
        return False
    await db.flush()
    await db.refresh(resource, ["work_links"])
    rows = [*resource.file_assignments, *resource.work_links]
    if any(r.source != "auto" or r.movie_id for r in rows):
        return False
    members = (await db.scalars(select(TVSeries).where(
        TVSeries.collection_id == resource.collection_id
    ))).all()
    targets = [work for work in members if work.season_number == season]
    previous = {r.series_id for r in rows if r.series_id}
    if resource.series_id:
        previous.add(resource.series_id)
    if (
        len(targets) != 1 or len(previous) > 1
        or not previous <= {work.id for work in members}
        or resource.series_id == targets[0].id and previous == {targets[0].id}
    ):
        return False
    work = targets[0]
    report = analyze_torrent_files([
        {"name": a.file_path, "size": a.file_size} for a in resource.file_assignments
    ])
    if (
        report.scope != "season" or report.seasons != [season]
        or not report.file_parses
        or any(p["season"] != season or not p["episode"] for p in report.file_parses)
    ):
        return False
    episodes = sorted(p["episode"] for p in report.file_parses)
    if (
        episodes != list(range(episodes[0], episodes[-1] + 1))
        or resource.episode_start not in (None, episodes[0])
        or resource.episode_end not in (None, episodes[-1])
        or work.number_of_episodes and work.number_of_episodes < episodes[-1]
        or await has_manual_mapping(db, resource)
    ):
        return False
    apply_auto_assignments(resource, report)
    resource.series_id = work.id
    resource.season = season
    resource.episode = None
    resource.batch_seasons = [season]
    resource.season_ranges = compute_season_ranges(resource)
    resource.metadata_matched_at = utcnow()
    resource.metadata_failure_type = None
    await reconcile_linked_series_resource(db, resource, series=work)
    return True


async def has_manual_mapping(db: AsyncSession, resource: FileResource) -> bool:
    from app.models.channel import Channel
    from app.services.metadata_service import find_manual_title_mapping

    channel = await db.get(Channel, resource.channel_id)
    return channel is None or await find_manual_title_mapping(db, resource, channel) is not None
