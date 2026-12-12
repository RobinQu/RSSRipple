"""A release year can arrive after the title lookup that linked a film."""

from datetime import date
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.channel_raw_title_mapping import ChannelRawTitleMapping
from app.models.download_task import DownloadTask
from app.models.file_resource import FileResource
from app.models.movie import Movie
from app.models.resource_file_assignment import ResourceFileAssignment
from app.models.resource_publication import ResourcePublication
from app.models.resource_work_link import ResourceWorkLink
from app.schemas.metadata_search import MetadataCandidate
from app.services.metadata_agent import ResourceMetadata, UnifiedMetadataAgent
from app.services.metadata_search import refresh_work_by_source
from app.services.movie_release_evidence import check_movie_candidate, recheck_movie_links, verified_movie_year
from app.services.resource_publication import publish_resource
from app.utils.time import utcnow


def _release(channel, key, movie=None, year=2025):
    mid = movie.id if movie else None
    return FileResource(
        id=key, guid=key, title_raw=f"[{key}] Example {year} 2160p", title_year=year,
        channel_id=channel.id, torrent_url=f"magnet:{key}", search_title="Example",
        movie_id=mid, metadata_matched_at=utcnow() if movie else None,
        work_links=[ResourceWorkLink(movie_id=mid, source="auto")] if movie else [],
        file_assignments=[ResourceFileAssignment(
            file_path=f"dir/Example.{year}.2160p.mkv", source="auto", movie_id=mid,
        )],
    )


async def test_first_movie_date_rechecks_only_unprotected_links(
    db_session, sample_channel, sample_downloader, monkeypatch,
):
    db = db_session
    work = Movie(id="film", title_en="Example", external_id="tmdb:123", external_source="tmdb")
    db.add(work)
    await db.flush()
    rows = {k: _release(sample_channel, k, work) for k in (
        "auto", "manual", "llm", "mapped", "ignored", "download", "mixed", "batch",
    )}
    rows["slack"] = _release(sample_channel, "slack", work, year=2000)
    main = rows["auto"].file_assignments[0]
    rows["auto"].file_assignments.append(ResourceFileAssignment(
        file_path="dir/Example.srt", file_role="subtitle", movie_id=work.id,
        attached_to_path=main.file_path, source="auto",
    ))
    rows["manual"].work_links[0].source = "manual"
    rows["llm"].file_assignments[0].source = "llm"
    rows["ignored"].confirmation_ignored_at = utcnow()
    rows["mixed"].file_assignments[0].file_path = "2025/Example.1999.mkv"
    rows["batch"].is_batch = True
    db.add_all(rows.values())
    db.add(ChannelRawTitleMapping(
        channel_id=sample_channel.id, raw_title=rows["mapped"].title_raw,
        search_title_key="mapped", movie_id=work.id,
    ))
    await db.flush()
    db.add(DownloadTask(
        file_resource_id="download", downloader_id=sample_downloader.id, download_dir="/downloads",
    ))
    for key in rows:
        await publish_resource(db, key, kind="created")
    await db.commit()

    candidate = MetadataCandidate(
        origin="external", content_type="movie", title_en="Example", primary_source="tmdb",
        identity_source="tmdb", external_id="tmdb:123", match_path="primary",
        selectable=True, metadata={"release_date": "1999-07-28"},
    )
    monkeypatch.setattr("app.services.metadata_search.search_metadata_candidates", AsyncMock(return_value=[candidate]))
    result = await refresh_work_by_source(db, work, "movie", "tmdb")
    assert "release_date" in result["applied"]
    assert work.release_date == date(1999, 7, 28)
    changed = rows.pop("auto")
    assert changed.movie_id is None and changed.metadata_matched_at is None
    assert changed.metadata_failure_type == "not_found"
    assert await db.scalar(select(ResourceWorkLink).where(ResourceWorkLink.resource_id == changed.id)) is None
    assert {a.file_path: (a.movie_id, a.attached_to_path) for a in changed.file_assignments} == {
        main.file_path: (None, None), "dir/Example.srt": (None, main.file_path),
    }
    assert all(r.movie_id == work.id for r in rows.values())
    assert await recheck_movie_links(db, work) == []
    assert list(await db.scalars(select(ResourcePublication.resource_id).where(
        ResourcePublication.kind == "metadata",
    ))) == ["auto"]


@pytest.mark.parametrize("cache", [True, False])
async def test_conflicting_movie_does_not_link_from_cache_or_live_lookup(
    db_session, sample_channel, monkeypatch, cache,
):
    r = _release(sample_channel, "unmatched")
    work = Movie(id="old", title_en="Example", external_id="tmdb:123",
                 external_source="tmdb", release_date=date(1999, 7, 28))
    sample_channel.metadata_source = "wikipedia"
    db_session.add_all([r, work])
    await db_session.commit()
    entity = {"external_id": "tmdb:123", "title_en": "Example"}
    if not cache:
        entity["release_date"] = "1999-07-28"
    verdict = dict(found=True, content_type="movie", clean_title="Example", matched_entity=entity)
    agent = UnifiedMetadataAgent()
    cached = ResourceMetadata(**verdict) if cache else None
    monkeypatch.setattr(agent, "_get_cache", AsyncMock(return_value=cached))
    monkeypatch.setattr(agent, "_set_cache", AsyncMock())
    monkeypatch.setattr(agent, "_run_search_then_judge", AsyncMock(return_value=(verdict, {})))
    monkeypatch.setattr(agent, "_ensure_genre", AsyncMock())
    result = await agent.process(r, sample_channel, db_session, force_refresh=not cache)
    assert not result.found and "conflicts" in result.reason
    assert r.metadata_failure_type == "not_found" and r.movie_id is None
    assert (cached is None or cached.found) and work.release_date.year == 1999
    agent._set_cache.assert_not_awaited()
    assert agent._run_search_then_judge.await_count == int(not cache)


async def test_year_evidence_requires_single_auto_video_and_is_scoped(db_session, sample_channel):
    work = Movie(id="film", title_en="Example")
    r = _release(sample_channel, "auto", work)
    db_session.add_all([work, r])
    await db_session.flush()
    await publish_resource(db_session, r.id, kind="created")
    assert await recheck_movie_links(db_session, work) == []
    assert verified_movie_year(r) == 2025
    meta = ResourceMetadata(found=True, clean_title="Example", content_type="movie",
                            matched_entity={"year": 2024, "title_en": "Example"})
    assert await check_movie_candidate(db_session, r, meta) is meta
    work.release_date = date(1999, 7, 28)
    work.manually_edited_fields = ["title_en"]
    assert await recheck_movie_links(db_session, work) == []
    work.manually_edited_fields = []
    assert await recheck_movie_links(db_session, work, resource_id="another") == []
    r.file_assignments.append(ResourceFileAssignment(file_path="Example.2025.2.mkv", source="auto"))
    assert verified_movie_year(r) is None
    assert await check_movie_candidate(db_session, r, meta) is meta
