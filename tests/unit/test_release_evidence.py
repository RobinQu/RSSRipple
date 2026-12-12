"""Regression cases from the metadata and organize confirmation queues."""


import pytest

from app.services.resource_parser import (
    detect_batch,
    extract_release_title,
    normalize_parsed_fields,
)


@pytest.mark.parametrize(("raw", "cn", "en", "episode"), [
    ("【奶茶屋】★10月新番★[你好，我是魔女。 / Horemajo][10][1080p][简日双语]",
     "你好，我是魔女。", "Horemajo", 10),
    ("【奶茶屋】★07月新番★[猫与龙 / Neko to Ryuu][01-12][1080p]",
     "猫与龙", "Neko to Ryuu", None),
    ("[DBD制作组][4K][铠甲勇士铠传/The Legend of Armor Hero][01-30TV全集][2160P]",
     "铠甲勇士铠传", "The Legend of Armor Hero", None),
    ("[sins][重启人生][Yarinaoshi Reijou][01-12 合集][WebRip]",
     "重启人生", "Yarinaoshi Reijou", None),
    ("六四位元字幕组★自称恶役千金 Jishou Akuyaku★01~12(完)★1920x1080",
     "自称恶役千金", "Jishou Akuyaku", None),
    ("[搬运][Erai-raws] 罗梅莉亚战记 09|ロメリア戦记 09❘Romelia War Chronicle 09(1080P 繁简中字)",
     "罗梅莉亚战记", "Romelia War Chronicle", 9),
    ("[樱桃花字幕组]侦探已死 第二季 Tantei wa mou Shindeiru Season 2 - 8 [1080p]",
     "侦探已死 第二季", "Tantei wa mou Shindeiru Season 2", 8),
])
def test_release_title_recovery(raw, cn, en, episode):
    mapped = {"title_cn": raw, "search_title": raw}
    out = normalize_parsed_fields(raw, mapped)
    assert (out["title_cn"], out["title_en"], out.get("episode")) == (cn, en, episode)
    assert out["search_title"] in (cn, en)
    assert extract_release_title(raw) in (cn, en, "侦探已死")
    assert normalize_parsed_fields(raw, out) == out


def test_episode_marker_is_not_a_season():
    out = normalize_parsed_fields("【字幕组】某作品 第09集 (换OPED)", {"season": 9})
    assert out.get("season") is None
    assert out["episode"] == 9
    assert out["title_cn"] == "某作品"
    out = normalize_parsed_fields("某作品 第09集 第二季", {"season": 9})
    assert (out["season"], out["episode"]) == (2, 9)
    assert normalize_parsed_fields("作品 第09話", {"season": 3})["season"] == 3


def test_inline_titles_require_agreement_and_keep_clean_mappings():
    assert normalize_parsed_fields("作品 03|Alias 04 (1080p)", {}).get("episode") is None
    assert normalize_parsed_fields("作品 03|1080p", {}).get("episode") is None
    assert normalize_parsed_fields("[G][BDRip][01][1080p]", {}).get("title_en") is None
    out = normalize_parsed_fields("【组】★07月新番★[作品 / Name][03]", {
        "title_cn": "自定义", "title_en": "User Title", "search_title": "Custom",
    })
    assert (out["title_cn"], out["title_en"], out["search_title"]) == (
        "自定义", "User Title", "Custom"
    )
    assert detect_batch("[G][作品][01-30TV全集][4K]") == (True, 1, 30)
    assert detect_batch("组★作品★01~12(完)★1080p") == (True, 1, 12)


async def test_mirrored_alias_and_listing_recovery(db_session, sample_channel):
    from app.models.file_resource import FileResource
    from app.models.resource_file_assignment import ResourceFileAssignment
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.services.batch_content_analysis import bind_single_work_assignments
    from app.services.listing_identity import recover_tv_from_listing
    from app.services.metadata_title_index import WorkTitleIndex
    from app.utils.time import utcnow

    db = db_session
    series = TVSeries(id="s", title_cn="战记", season_number=1,
                      number_of_episodes=12, collection_id="actual")
    db.add_all([WorkCollection(id="actual", title_cn="战记"),
                WorkCollection(id="shell", title_cn="Chronicle"), series])
    prior = FileResource(
        id="prior", title_raw="战记 / Romelia Senki - 09", title_en="Romelia Senki",
        series_id="s", collection_id="actual", season=1, episode=9, episode_confidence="raw",
        metadata_matched_at=utcnow(), channel_id=sample_channel.id, guid="prior", torrent_url="magnet:x",
    )
    video = ResourceFileAssignment(file_path="[G] Romelia Senki - 06v2 [1080p].mkv",
                                   source="auto", episode_start=6, episode_end=6)
    res = FileResource(
        id="new", title_raw=video.file_path, collection_id="shell",
        channel_id=sample_channel.id, guid="new", torrent_url="magnet:y",
        episode_confidence="ambiguous", file_assignments=[video], work_links=[],
    )
    db.add_all([prior, res])
    await db.commit()
    index = WorkTitleIndex()
    assert await index.find_titles(["Romelia Senki"], db) == ("tv", "s")
    for key, val in [("episode", 7), ("season", 2), ("episode_confidence", "manual"),
                     ("metadata_failure_type", "non_work"), ("batch_scope", "multi_season")]:
        old = getattr(res, key)
        setattr(res, key, val)
        assert not await recover_tv_from_listing(db, res, index)
        setattr(res, key, old)
    video.source = "manual"
    assert not await recover_tv_from_listing(db, res, index)
    video.source = "auto"
    assert await recover_tv_from_listing(db, res, index)
    await bind_single_work_assignments(db, res)
    assert (res.series_id, res.collection_id, res.season, res.episode) == ("s", "actual", 1, 6)
    assert (video.series_id, video.season) == ("s", 1)
    assert not await recover_tv_from_listing(db, res, index)
    other = TVSeries(id="other", title_cn="异名", title_en="New Title", aliases=["Romelia Senki"])
    db.add(other)
    await db.commit()
    index = WorkTitleIndex()
    assert await index.find_titles(["Romelia Senki"], db) is None
    assert await index.find_titles(["战记", "New Title"], db) is None


def test_bonus_shorts_do_not_hide_or_duplicate_the_main_run():
    from app.services.torrent_inspect import analyze_torrent_files

    def video(name):
        return {"name": name, "size": 100_000_000}

    shorts = [video("迷你动画/Short - 01.mkv"), video("迷你动画/Short - 02.mkv")]
    report = analyze_torrent_files([video("Show S4 - 01.mkv"), video("Show S4 - 02.mkv"), *shorts])
    assert (report.scope, report.seasons, report.episode_end) == ("season", [4], 2)
    assert [f["file_role"] for f in report.file_entries] == ["episode", "episode", "extra", "extra"]
    assert analyze_torrent_files(shorts).video_file_count == 2


def test_bangumi_numbering_requires_a_consistent_block():
    from app.services.bangumi_continuation import Continuation, episode_block

    good = [{"sort": 14, "ep": 1}, {"sort": 15.0, "ep": 2}]
    assert episode_block(10, good[::-1]) == Continuation(10, 13, 2)
    for bad in [[], good[:1], good * 2, [good[0], {"sort": 16, "ep": 2}],
                [{"sort": 1, "ep": 1}, {"sort": 2, "ep": 2}],
                [good[0], {"sort": 15.5, "ep": 2}], [good[0], {"sort": 15}]]:
        assert episode_block(10, bad) is None


async def test_repair_overflow_with_direct_sequel_and_sync_listing(
    db_session, sample_channel, monkeypatch,
):
    from unittest.mock import AsyncMock

    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.models.file_resource import FileResource
    from app.models.resource_file_assignment import ResourceFileAssignment
    from app.models.resource_work_link import ResourceWorkLink
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.services import bangumi_client as client
    from app.services.bangumi_continuation import reconcile_continuations
    from app.services.resource_listing import apply_resource_listing
    from app.services.resource_publication import publish_resource

    sample_channel.metadata_agent_enabled = True
    sample_channel.metadata_source = "bangumi"
    db = db_session
    for season in [1, 2]:
        collection = WorkCollection(id=f"c{season}", title_cn=f"Show {season}")
        series = TVSeries(
            id=f"s{season}", title_cn=f"Show 第{season}季", collection_id=collection.id,
            season_number=season, number_of_episodes=13 if season == 1 else 11,
            external_source="bangumi", external_id=f"bangumi:{season}",
        )
        db.add_all([collection, series])
    for i, (season, name, src) in enumerate([
        (1, "Show - 22", "auto"), (2, "Show 第二季 - 22", "auto"),
        (1, "Show S01E22", "auto"), (2, "Show - 22", "manual"),
        (2, "Show - 25", "auto"),
    ]):
        number = 25 if i == 4 else 22
        res = FileResource(
            id=f"r{i}", channel_id=sample_channel.id, guid=f"g{i}", title_raw=name,
            torrent_url="magnet:x", season=season, series_id=f"s{season}",
            collection_id=f"c{season}", episode=number, absolute_episode=number,
            episode_confidence="ambiguous", work_links=[ResourceWorkLink(series_id=f"s{season}")],
            file_assignments=[ResourceFileAssignment(
                file_path=name + ".mkv", episode_start=number, episode_end=number,
                source=src, season=season, series_id=f"s{season}",
            )],
        )
        db.add(res)
        await publish_resource(db, res.id, kind="created")
    await db.commit()

    monkeypatch.setattr(client, "bangumi_configured", lambda: True)
    monkeypatch.setattr(client, "get_subject_relations", AsyncMock(return_value=[
        {"id": 2, "type": 2, "relation": "续集"}, {"id": 3, "type": 2, "relation": "番外篇"},
    ]))
    monkeypatch.setattr(client, "get_subject_episodes", AsyncMock(side_effect=lambda _, sid: [
        {"sort": ep + (13 if sid == 2 else 0), "ep": ep} for ep in range(1, 12 if sid == 2 else 14)
    ]))
    assert set(await reconcile_continuations()) == {"r0", "r1"}
    assert not await reconcile_continuations()
    db.expire_all()
    rows = (await db.scalars(select(FileResource).options(
        selectinload(FileResource.file_assignments), selectinload(FileResource.work_links)
    ))).all()
    for r in rows:
        if r.id not in ("r0", "r1"):
            assert r.episode_confidence == "ambiguous"
            continue
        assert (r.series_id, r.collection_id, r.season, r.episode, r.absolute_episode) == ("s2", "c2", 2, 9, 22)
        assert [link.series_id for link in r.work_links] == ["s2"]
        [video] = r.file_assignments
        assert (video.series_id, video.season, video.episode_start) == ("s2", 2, 9)
        await apply_resource_listing(db, r, [{"name": video.file_path, "size": 100_000_000}])
        assert video.episode_start == video.episode_end == 9
        assert r.season_ranges == [{"season": 2, "episode_start": 9, "episode_end": 9}]


def test_magnet_promotion_preserves_true_values_and_episode_placement():
    from types import SimpleNamespace

    from app.services.resource_title import apply_torrent_name_title

    resource = SimpleNamespace(title_raw="Magnet download", episode=None, source="BluRay",
                               resolution="720p", channel_default_fields=["resolution"])
    assert apply_torrent_name_title(resource, "[G] Show - 06v2 [WebRip 1080p HEVC AAC].mkv")
    assert resource.search_title == "Show"
    assert (resource.resolution, resource.video_codec, resource.audio_codec) == ("1080p", "HEVC", "AAC")
    assert resource.channel_default_fields == []
    assert (resource.source, resource.episode) == ("BluRay", None)
    assert not apply_torrent_name_title(resource, "Other S02E09")


async def test_explicit_batch_repairs_only_confirmed_collection_member(db_session, sample_channel):
    from app.models.file_resource import FileResource
    from app.models.resource_file_assignment import ResourceFileAssignment
    from app.models.resource_work_link import ResourceWorkLink
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.services.batch_content_analysis import bind_single_work_assignments
    from app.services.listing_identity import reconcile_explicit_batch
    from app.services.notify_service import _load_resource
    from app.services.resource_coverage import batch_coverage

    db = db_session
    db.add(WorkCollection(id="col", title_cn="作品"))
    for season in (1, 4):
        db.add(TVSeries(id=f"s{season}", title_cn="作品", season_number=season, collection_id="col"))
    videos = [ResourceFileAssignment(
        file_path=path, file_size=100_000_000, file_role="episode",
        series_id="s1", season=1, source="auto"
    ) for path in ("Show S4 - 01.mkv", "Show S4 - 02.mkv", "迷你动画/Mini - 01.mkv")]
    r = FileResource(
        id="batch", channel_id=sample_channel.id, guid="batch", torrent_url="magnet:x",
        title_raw="作品 第四季", is_batch=True, batch_scope="season", collection_id="col",
        work_links=[ResourceWorkLink(series_id="s1")], file_assignments=videos, season=4,
    )
    db.add(r)
    await db.commit()
    for attr, val in (("episode_confidence", "manual"), ("season", 2),
                      ("episode_end", 3), ("title_raw", "作品")):
        old = getattr(r, attr)
        setattr(r, attr, val)
        assert not await reconcile_explicit_batch(db, r)
        setattr(r, attr, old)
    for source in ("manual", "llm"):
        videos[0].source = source
        assert not await reconcile_explicit_batch(db, r)
    videos[0].source = "auto"
    videos[0].file_path = "Show S1 - 01.mkv"
    assert not await reconcile_explicit_batch(db, r)
    videos[0].file_path = "Show S4 - 01.mkv"
    assert await bind_single_work_assignments(db, r) == 3
    await db.commit()
    r = await _load_resource(db, "batch")
    assert [link.series_id for link in r.work_links] == ["s4"]
    assert (r.series_id, r.season, r.episode, r.batch_seasons) == ("s4", 4, None, [4])
    assert r.season_ranges == [{"season": 4, "episode_start": 1, "episode_end": 2}]
    assert batch_coverage(r) == (("series", "s4", 4, ((1, 2),)),)
    assert not await reconcile_explicit_batch(db, r)


async def test_repair_season_leak_needs_independent_s01_evidence(db_session, sample_channel):
    from app.models.episode import Episode
    from app.models.file_resource import FileResource
    from app.models.resource_file_assignment import ResourceFileAssignment
    from app.models.resource_work_link import ResourceWorkLink
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from scripts.recover_resource_confirmations import repair_season_leak

    db = db_session
    work = TVSeries(id="s", title_cn="作品", external_source="bangumi", external_id="bangumi:99",
                    number_of_episodes=12, season_number=9, collection_id="c")
    episode = Episode(series_id="s", season=9, episode=9)
    db.add_all([WorkCollection(id="c", title_cn="作品"), work, episode])
    resources = []
    for i, (season, title) in enumerate([(9, "作品 第09集"), (1, "Show - 09")]):
        video = ResourceFileAssignment(
            file_path=title + ".mkv", episode_start=9, season=season, series_id="s",
        )
        r = FileResource(
            id=f"r{i}", channel_id=sample_channel.id, guid=str(i), title_raw=title,
            series_id="s", season=season, episode=9, episode_confidence="raw", torrent_url="magnet:x",
            work_links=[ResourceWorkLink(series_id="s")], file_assignments=[video],
        )
        db.add(r)
        resources.append(r)
    await db.commit()
    assert not await repair_season_leak(db, work.id)
    r.title_raw = "Show S01E09"
    video.file_path = r.title_raw + ".mkv"
    for source in ("manual", "llm"):
        video.source = source
        assert not await repair_season_leak(db, work.id)
    video.source = "auto"
    work.manually_edited_fields = ["season_number"]
    assert not await repair_season_leak(db, work.id)
    work.manually_edited_fields = []
    assert set(await repair_season_leak(db, work.id)) == set(resources)
    await db.commit()
    assert work.season_number == episode.season == 1
    assert all(row.season == row.file_assignments[0].season == 1 for row in resources)
    assert not await repair_season_leak(db, work.id)


async def test_late_listing_after_source_miss_and_batch_safety(db_session, sample_channel):
    from datetime import date

    from app.models.file_resource import FileResource
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.services.listing_identity import recover_tv_from_listing
    from app.services.metadata_agent import reset_metadata_agent
    from app.services.metadata_title_index import WorkTitleIndex
    from app.services.resource_listing import apply_resource_listing
    from app.services.resource_publication import publish_resource

    db = db_session
    sample_channel.metadata_agent_enabled = True
    reset_metadata_agent()
    db.add_all([WorkCollection(id="c", title_cn="作品"),
                TVSeries(id="s", title_cn="作品", title_en="Chronicle", season_number=1,
                         start_date=date(2026, 7, 1), number_of_episodes=12, collection_id="c")])
    r = FileResource(
        id="r", title_raw="[G][作品 / Chronicle][01-02]", torrent_url="magnet:x",
        metadata_failure_type="not_found", guid="r", channel_id=sample_channel.id,
        file_assignments=[], work_links=[], is_batch=True, batch_scope="season",
    )
    db.add(r)
    await publish_resource(db, r.id, kind="created")
    await db.commit()
    files = [{"name": f"Chronicle - 0{i}.mkv", "size": 100_000_000} for i in [1, 2]]
    await apply_resource_listing(db, r, files)
    index = WorkTitleIndex()
    for key, value in (("title_year", 2000), ("episode_start", 2), ("episode_end", 12)):
        saved = getattr(r, key)
        setattr(r, key, value)
        assert not await recover_tv_from_listing(db, r, index)
        setattr(r, key, saved)
    first = r.file_assignments[0]
    saved = first.file_path
    for name in ("Unknown.mkv", r.file_assignments[1].file_path, "Chronicle - 07.mkv",
                 "Other - " + saved[-6:]):
        first.file_path = name
        assert not await recover_tv_from_listing(db, r, index)
    first.file_path = saved
    await apply_resource_listing(db, r, files, publish=True)
    await db.commit()
    assert r.series_id == "s" and r.episode is None and not r.metadata_failure_type
    assert all(row.series_id == r.series_id and row.season == 1 for row in r.file_assignments)
    reset_metadata_agent()


async def test_same_title_movie_with_conflicting_year_must_not_shortcut(
    db_session, sample_channel, sample_movie, monkeypatch,
):
    from datetime import date
    from unittest.mock import AsyncMock

    from app.models.file_resource import FileResource
    from app.services.metadata_agent import UnifiedMetadataAgent

    sample_movie.release_date = date(2001, 1, 1)
    sample_channel.metadata_source = "wikipedia"
    agent = UnifiedMetadataAgent()
    monkeypatch.setattr(agent, "_get_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(agent, "_set_cache", AsyncMock())
    external = AsyncMock(return_value=(
        {"found": False, "clean_title": "Test Movie", "content_type": "movie", "reason": "not found"},
        {"method": None, "data_sources_used": [], "source_errors": {}, "error": None},
    ))
    monkeypatch.setattr(agent, "_run_search_then_judge", external)
    for year in (2001, 2026):
        resource = FileResource(
            id=str(year), channel_id=sample_channel.id, guid=str(year),
            title_raw=f"Test Movie {year} 2160p WEB-DL", title_en="Test Movie",
            title_year=year, torrent_url="magnet:x",
        )
        db_session.add(resource)
        await db_session.commit()
        await agent.process(resource, sample_channel, db_session)
        assert resource.movie_id == (sample_movie.id if year == 2001 else None)
        assert external.await_count == int(year == 2026)


async def test_release_fallbacks_require_one_number_and_consistent_season(db_session, sample_channel):
    from app.models.file_resource import FileResource
    from app.models.resource_file_assignment import ResourceFileAssignment
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.services.batch_content_analysis import bind_single_work_assignments
    from app.services.metadata_service import reconcile_linked_series_resource

    db = db_session
    work = TVSeries(id="s", title_cn="作品", season_number=1, number_of_episodes=10, collection_id="c")
    db.add_all([WorkCollection(id="c", title_cn="作品"), work])
    video = ResourceFileAssignment(file_path="Show S02E04.mkv", episode_start=4, season=2)
    r = FileResource(
        id="r", channel_id=sample_channel.id, guid="r", torrent_url="magnet:x",
        title_raw="作品", series_id="s", season=1, file_assignments=[video], work_links=[],
    )
    db.add(r)
    await db.commit()
    await reconcile_linked_series_resource(db, r)
    assert not await bind_single_work_assignments(db, r)
    assert r.episode is None and video.series_id is None
    video.file_path = "Show S01E04.mkv"
    video.season = 1
    r.title_raw = "作品 第05集"
    await reconcile_linked_series_resource(db, r)
    assert r.episode is None
    r.title_raw = "作品 第04集"
    await reconcile_linked_series_resource(db, r)
    assert r.episode == 4
    assert await bind_single_work_assignments(db, r) == 1


async def test_bangumi_sequel_requires_unique_direct_relation_and_matching_offset(monkeypatch):
    from unittest.mock import AsyncMock

    from app.services import bangumi_client as client
    from app.services.bangumi_continuation import _fetch_block

    episodes = AsyncMock(return_value=[{"sort": 1, "ep": 1}, {"sort": 2, "ep": 2}])
    relation = {"type": 2, "relation": "续集", "id": 7}
    relations = AsyncMock(return_value=[relation, {**relation, "id": 8}])
    monkeypatch.setattr(client, "get_subject_episodes", episodes)
    monkeypatch.setattr(client, "get_subject_relations", relations)
    assert not await _fetch_block(None, 1)
    assert episodes.await_count == 1
    relations.return_value = [relation]
    episodes.side_effect = [episodes.return_value, [{"sort": 4, "ep": 1}, {"sort": 5, "ep": 2}]]
    assert not await _fetch_block(None, 1)
