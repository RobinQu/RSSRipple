"""Dashboard confirmation scan parity: SQL narrowing must not hide a todo."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.app_log import AppLog
from app.models.resource_reparse_request import ResourceReparseRequest
from app.services.resource_confirmation import inspect_resource_confirmation


def _uuid() -> str:
    return str(uuid.uuid4())


async def _authoritative_confirmation_ids(db_session_factory) -> list[str]:
    """Brute-force the unified policy over every resource, no SQL prefilter."""
    from sqlalchemy.orm import joinedload, raiseload, selectinload

    from app.models.file_resource import FileResource
    from app.models.movie import Movie
    from app.models.resource_work_link import ResourceWorkLink
    from app.models.series import TVSeries

    async with db_session_factory() as s:
        resources = (await s.execute(
            select(FileResource)
            .where(
                FileResource.confirmation_ignored_at.is_(None),
                FileResource.metadata_failure_type.is_distinct_from("transient"),
                ~select(ResourceReparseRequest.id).where(
                    ResourceReparseRequest.resource_id == FileResource.id,
                    ResourceReparseRequest.error_message.is_(None),
                ).exists(),
                ~select(AppLog.id).where(
                    AppLog.resource_id == FileResource.id,
                    AppLog.status.in_(("failed", "retrying")),
                ).exists(),
            )
            .options(
                raiseload("*"),
                joinedload(FileResource.channel),
                joinedload(FileResource.series).joinedload(TVSeries.collection),
                joinedload(FileResource.movie).joinedload(Movie.collection),
                joinedload(FileResource.audio_work),
                joinedload(FileResource.collection),
                selectinload(FileResource.work_links).selectinload(ResourceWorkLink.series),
                selectinload(FileResource.work_links).selectinload(ResourceWorkLink.movie),
                selectinload(FileResource.file_assignments),
            )
        )).scalars().all()
        matched = [
            resource
            for resource in resources
            if inspect_resource_confirmation(
                resource,
                resource.channel.required_metadata_fields if resource.channel else None,
            ).required
        ]
    matched.sort(key=lambda r: (r.created_at, r.id), reverse=True)
    return [resource.id for resource in matched]


@pytest.mark.asyncio
async def test_confirmation_scan_matches_authoritative_policy(
    client, db_session_factory,
):
    from app.models.audio_work import AudioWork
    from app.models.channel import Channel
    from app.models.file_resource import FileResource
    from app.models.movie import Movie
    from app.models.resource_file_assignment import ResourceFileAssignment
    from app.models.resource_work_link import ResourceWorkLink
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.services.required_fields import normalize_required_fields

    now = datetime.now(UTC)
    baseline = normalize_required_fields([])
    extended = normalize_required_fields([
        "resolution", "genre", "collection", "subtitle_group",
        "resource_collection", "rating",
    ])

    collection_id = _uuid()
    series_ok = TVSeries(
        id=_uuid(), title_cn="完整剧集", title_en="Complete", season_number=1,
        content_type="tv", is_anime=True, start_date=date(2020, 1, 1),
        rating=8.0, genre=["Drama"], collection_id=collection_id,
    )
    series_no_year = TVSeries(
        id=_uuid(), title_cn="缺年份", season_number=1, content_type="tv",
        is_anime=True,
    )
    series_no_anime = TVSeries(
        id=_uuid(), title_cn="缺动画标记", season_number=6, content_type="tv",
        start_date=date(2020, 1, 1), rating=8.0, genre=["Drama"],
    )
    series_no_genre = TVSeries(
        id=_uuid(), title_cn="缺类型", season_number=3, content_type="tv",
        is_anime=True, start_date=date(2020, 1, 1), rating=8.0,
        collection_id=collection_id,
    )
    series_no_collection = TVSeries(
        id=_uuid(), title_cn="缺合集", season_number=4, content_type="tv",
        is_anime=True, start_date=date(2020, 1, 1), rating=8.0,
        genre=["Drama"],
    )
    series_no_rating = TVSeries(
        id=_uuid(), title_cn="缺评分", season_number=5, content_type="tv",
        is_anime=True, start_date=date(2020, 1, 1), genre=["Drama"],
        collection_id=collection_id,
    )
    movie_ok = Movie(
        id=_uuid(), title_cn="完整电影", content_type="movie", is_anime=False,
        release_date=date(2021, 5, 1), rating=7.0, genre=["Action"],
    )
    movie_no_date = Movie(
        id=_uuid(), title_cn="缺日期", content_type="movie", is_anime=False,
    )
    movie_no_anime = Movie(
        id=_uuid(), title_cn="电影缺动画标记", content_type="movie",
        release_date=date(2022, 1, 1), rating=6.0, genre=["Action"],
    )
    movie_no_genre = Movie(
        id=_uuid(), title_cn="电影缺类型", content_type="movie", is_anime=True,
        release_date=date(2022, 2, 1), rating=6.0, collection_id=collection_id,
    )
    audio = AudioWork(id=_uuid(), title_cn="音频作品", content_type="asmr")
    collection = WorkCollection(id=collection_id, title_cn="合集")
    empty_collection = WorkCollection(id=_uuid(), title_cn="空合集")

    async with db_session_factory() as s:
        s.add_all([
            collection, empty_collection,
            series_ok, series_no_year, series_no_anime, series_no_genre,
            series_no_collection, series_no_rating,
            movie_ok, movie_no_date, movie_no_anime, movie_no_genre, audio,
            Channel(
                id=_uuid(), name="Baseline", type="rss_feed",
                url="https://scan.example/baseline/rss", status="active",
                field_mapping={}, required_metadata_fields=baseline,
            ),
            Channel(
                id=_uuid(), name="Extended", type="rss_feed",
                url="https://scan.example/extended/rss", status="active",
                field_mapping={}, required_metadata_fields=extended,
            ),
        ])
        await s.commit()

    async with db_session_factory() as s:
        channels = (await s.execute(select(Channel))).scalars().all()
        base_channel = next(c for c in channels if c.name == "Baseline")
        ext_channel = next(c for c in channels if c.name == "Extended")
        series_ok_id, series_no_year_id = series_ok.id, series_no_year.id
        series_no_anime_id = series_no_anime.id
        series_no_genre_id = series_no_genre.id
        series_no_collection_id = series_no_collection.id
        series_no_rating_id = series_no_rating.id
        movie_ok_id, movie_no_date_id = movie_ok.id, movie_no_date.id
        movie_no_anime_id = movie_no_anime.id
        movie_no_genre_id = movie_no_genre.id
        audio_id = audio.id
        collection_id, empty_collection_id = collection.id, empty_collection.id

        def resource(
            channel, guid, *, series_id=None, movie_id=None, audio_work_id=None,
            collection_id=None, is_batch=False, batch_scope=None,
            batch_seasons=None, season=1, episode=1, episode_start=None,
            episode_end=None, episode_confidence="manual", search_title="Title",
            resolution=None, subtitle_group=None,
        ):
            return FileResource(
                id=_uuid(), channel_id=channel.id, guid=guid,
                title_raw=f"[Scan] {guid}",
                torrent_url=f"magnet:?xt=urn:btih:{guid}",
                series_id=series_id, movie_id=movie_id,
                audio_work_id=audio_work_id, collection_id=collection_id,
                is_batch=is_batch, batch_scope=batch_scope,
                batch_seasons=batch_seasons, season=season, episode=episode,
                episode_start=episode_start, episode_end=episode_end,
                episode_confidence=episode_confidence,
                search_title=search_title, resolution=resolution,
                subtitle_group=subtitle_group,
            )

        rows = []
        # Complete linked shapes: no confirmation.
        rows.append(resource(base_channel, "tv-ok", series_id=series_ok_id))
        rows.append(resource(base_channel, "movie-ok", movie_id=movie_ok_id))
        rows.append(resource(base_channel, "audio-ok", audio_work_id=audio_id))
        rows.append(resource(
            base_channel, "batch-known", series_id=series_ok_id, is_batch=True,
            batch_scope="season", episode_start=1, episode_end=12,
        ))
        rows.append(resource(
            base_channel, "franchise-ok", collection_id=collection_id,
            is_batch=True, batch_scope="franchise", season=None, episode=None,
        ))
        # Broken linked shapes: all must surface.
        rows.append(resource(base_channel, "tv-no-title", series_id=series_ok_id, search_title=None))
        rows.append(resource(base_channel, "tv-no-episode", series_id=series_ok_id, episode=None))
        rows.append(resource(
            base_channel, "tv-ambiguous", series_id=series_ok_id,
            episode_confidence="ambiguous", season=None,
        ))
        rows.append(resource(base_channel, "movie-no-date", movie_id=movie_no_date_id))
        rows.append(resource(base_channel, "movie-no-anime", movie_id=movie_no_anime_id))
        rows.append(resource(base_channel, "series-no-year", series_id=series_no_year_id))
        rows.append(resource(base_channel, "series-no-anime", series_id=series_no_anime_id))
        rows.append(resource(
            base_channel, "batch-no-bounds", series_id=series_ok_id, is_batch=True,
            batch_scope="season", episode_start=None, episode_end=None,
        ))
        rows.append(resource(
            base_channel, "batch-no-seasons", series_id=series_ok_id, is_batch=True,
            batch_scope="multi_season", batch_seasons=None,
        ))
        rows.append(resource(
            base_channel, "franchise-empty", collection_id=empty_collection_id,
            is_batch=True, batch_scope="franchise", season=None, episode=None,
        ))
        rows.append(resource(base_channel, "unlinked"))
        # Links-only row has work through the link table, so it is NOT unlinked.
        rows.append(resource(base_channel, "links-only"))
        # Extended channel: each resource misses exactly one optional field,
        # except the last one which is complete.
        rows.append(resource(
            ext_channel, "ext-resolution", series_id=series_ok_id,
            subtitle_group="Sub", resolution=None,
        ))
        rows.append(resource(
            ext_channel, "ext-subtitle", series_id=series_ok_id, resolution="1080p",
        ))
        rows.append(resource(
            ext_channel, "ext-collection", series_id=series_no_collection_id,
            resolution="1080p", subtitle_group="Sub",
        ))
        rows.append(resource(
            ext_channel, "ext-genre", series_id=series_no_genre_id,
            resolution="1080p", subtitle_group="Sub",
        ))
        rows.append(resource(
            ext_channel, "ext-rating", series_id=series_no_rating_id,
            resolution="1080p", subtitle_group="Sub",
        ))
        rows.append(resource(
            ext_channel, "ext-movie-genre", movie_id=movie_no_genre_id,
            resolution="1080p", subtitle_group="Sub",
        ))
        rows.append(resource(
            ext_channel, "ext-franchise-ok", collection_id=collection_id,
            is_batch=True, batch_scope="franchise", season=None, episode=None,
            resolution="1080p", subtitle_group="Sub",
        ))
        rows.append(resource(
            ext_channel, "ext-franchise-none", is_batch=True,
            batch_scope="franchise", season=None, episode=None,
            resolution="1080p", subtitle_group="Sub",
        ))
        rows.append(resource(
            ext_channel, "ext-ok", series_id=series_ok_id,
            resolution="1080p", subtitle_group="Sub",
        ))
        # Ignored/transient rows never surface.
        rows.append(FileResource(
            id=_uuid(), channel_id=base_channel.id, guid="ignored",
            title_raw="ignored", torrent_url="magnet:?xt=urn:btih:ignored",
            confirmation_ignored_at=now,
        ))
        rows.append(FileResource(
            id=_uuid(), channel_id=base_channel.id, guid="transient",
            title_raw="transient", torrent_url="magnet:?xt=urn:btih:transient",
            metadata_failure_type="transient",
        ))
        reparse_row = FileResource(
            id=_uuid(), channel_id=base_channel.id, guid="reparse-pending",
            title_raw="reparse pending", torrent_url="magnet:?xt=urn:btih:reparse",
        )
        issue_row = FileResource(
            id=_uuid(), channel_id=base_channel.id, guid="external-issue",
            title_raw="external issue", torrent_url="magnet:?xt=urn:btih:issue",
        )
        rows.extend([reparse_row, issue_row])
        for index, row in enumerate(rows):
            row.created_at = now + timedelta(seconds=index)
        s.add_all(rows)
        await s.flush()
        s.add(AppLog(
            id=_uuid(), category="metadata", message="exhausted",
            resource_id=issue_row.id, status="failed",
        ))
        s.add(ResourceReparseRequest(
            id=_uuid(), resource_id=reparse_row.id,
            next_attempt_at=now, error_message=None,
        ))

        # A fully covered multi-season pack exercises the links + assignments
        # path: two works, both represented by episode assignments.
        second_series = TVSeries(
            id=_uuid(), title_cn="完整剧集 S2", season_number=2,
            content_type="tv", is_anime=True, start_date=date(2021, 1, 1),
            rating=8.0, genre=["Drama"], collection_id=collection_id,
        )
        s.add(second_series)
        await s.flush()
        multi = resource(
            base_channel, "batch-multi-ok", is_batch=True,
            batch_scope="multi_season", batch_seasons=[1, 2],
            season=None, episode=None,
        )
        multi.created_at = now + timedelta(seconds=len(rows))
        s.add(multi)
        await s.flush()
        s.add_all([
            ResourceWorkLink(resource_id=multi.id, series_id=series_ok_id),
            ResourceWorkLink(resource_id=multi.id, series_id=second_series.id),
            ResourceFileAssignment(
                resource_id=multi.id, series_id=series_ok_id, season=1,
                file_path="S1/e01.mkv", episode_start=1, episode_end=12,
            ),
            ResourceFileAssignment(
                resource_id=multi.id, series_id=second_series.id, season=2,
                file_path="S2/e01.mkv", episode_start=1, episode_end=12,
            ),
        ])
        # Links-only non-batch row: work association lives on the link table.
        links_only = next(r for r in rows if r.guid == "links-only")
        s.add(ResourceWorkLink(resource_id=links_only.id, series_id=series_ok_id))
        await s.commit()

    expected = await _authoritative_confirmation_ids(db_session_factory)
    page_size = 3
    total_pages = max(1, (len(expected) + page_size - 1) // page_size)
    seen: list[str] = []
    for page in range(1, total_pages + 1):
        res = await client.get(
            f"/api/v1/dashboard/overview?page_size={page_size}"
            f"&confirmation_page={page}"
        )
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["pending_confirmations_total"] == len(expected)
        page_ids = [item["resource"]["id"] for item in data["pending_confirmations"]]
        assert page_ids == expected[(page - 1) * page_size:page * page_size]
        seen.extend(page_ids)
    assert seen == expected
