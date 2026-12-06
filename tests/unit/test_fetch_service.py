"""Tests for fetch_channel_resources pipeline."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.agent import Agent
from app.models.channel import Channel
from app.models.downloader import DownloaderInstance
from app.models.file_resource import FileResource
from app.services import fetch_service as fs
from app.services.metadata_concurrency import MetadataConcurrency


def _uuid():
    return str(uuid.uuid4())


TEST_FIELD_MAPPING = {
    "list_locator": {"source": "entries"},
    "field_mappings": {"title_cn": {"source": "title"}},
}


def _mock_feed(entries):
    feed = MagicMock()
    feed.bozo = False
    feed.entries = entries
    return feed


def _entry(guid, title, link=None, enclosures=None, description=None, published=None):
    """Create a feedparser-like entry object supporting .keys(), .get(), [key]
    attribute access, plus the enclosures/published_parsed fields used by
    fetch_service / rss_parser helpers."""
    base = {
        "title": title,
        "link": link or f"https://example.com/{guid}",
        "id": guid,
        "description": description or "",
    }
    enclosures = enclosures or []
    published_parsed = published or (2024, 1, 1, 0, 0, 0, 0, 0, 0)

    class Entry(SimpleNamespace):
        def keys(self):
            return list(base.keys())

        def get(self, key, default=None):
            if key in base:
                return base[key]
            return default

        def __getitem__(self, key):
            return base[key]

    return Entry(
        id=guid,
        title=title,
        link=link or f"https://example.com/{guid}",
        enclosures=enclosures,
        description=description or "",
        published_parsed=published_parsed,
    )


@pytest.fixture
async def channel(db_session):
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    ch = Channel(
        id=_uuid(), name="ch", type="rss_feed", url="https://example.com/rss",
        field_mapping=TEST_FIELD_MAPPING,
        metadata_agent_enabled=False, status="active",
    )
    db_session.add(ch)
    await db_session.commit()
    cur = await db_session.execute(
        select(Channel).where(Channel.id == ch.id).options(
            selectinload(Channel.agents),
            selectinload(Channel.file_resources),
            selectinload(Channel.raw_title_mappings),
        )
    )
    return cur.scalar_one()


@pytest.fixture
async def downloader(db_session):
    dl = DownloaderInstance(
        id=_uuid(), name="dl", type="transmission",
        url="http://127.0.0.1:9091/transmission/rpc",
        download_dir="/downloads/rssripple",
    )
    db_session.add(dl)
    await db_session.flush()
    return dl


@pytest.fixture
def fake_queue(monkeypatch):
    q = MagicMock()
    q.enqueue = AsyncMock(return_value={"job_id": "j"})
    import app.services.task_queue as tq_mod_real
    monkeypatch.setattr(tq_mod_real, "task_queue", q)
    return q


class TestFetchChannelResources:
    async def test_loss_after_created_publication_rolls_back_resource(self, db_session, channel, fake_queue, monkeypatch):
        from sqlalchemy import select

        from app.database import async_session_factory
        from app.models.resource_publication import ResourcePublication
        from app.services import resource_publication, task_queue

        publish = resource_publication.publish_resource
        expired = False

        async def guard():
            if expired:
                raise task_queue.ExecutionOwnershipLostError("Expired after created publication")

        async def publish_then_expire(db, *args, **kwargs):
            nonlocal expired
            result = await publish(db, *args, **kwargs)
            await db.flush()
            expired = True
            return result

        monkeypatch.setattr(task_queue, "require_execution_ownership", guard)
        monkeypatch.setattr(resource_publication, "publish_resource", publish_then_expire)
        entry = _entry("ownership", "Synthetic 01", enclosures=[
            {"url": "magnet:?xt=urn:btih:synthetic", "type": "application/x-bittorrent"},
        ])
        monkeypatch.setattr(fs, "_parse_feed_sync", lambda _: _mock_feed([entry]))
        with pytest.raises(task_queue.ExecutionOwnershipLostError):
            await fs.fetch_channel_resources(channel, db_session)
        await db_session.rollback()
        assert expired
        async with async_session_factory() as observer:
            assert (await observer.scalars(select(FileResource))).all() == []
            assert (await observer.scalars(select(ResourcePublication))).all() == []
        fake_queue.enqueue.assert_not_awaited()

    @pytest.mark.parametrize("raises_loss", [False, True])
    async def test_expired_backfill_cannot_finalize_channel(self, db_session, channel, fake_queue, monkeypatch, raises_loss):
        from app.database import async_session_factory
        from app.services import task_queue

        channel_id = channel.id
        expired = False

        async def guard():
            if expired:
                raise task_queue.ExecutionOwnershipLostError("Expired during backfill")

        async def backfill(*args, **kwargs):
            nonlocal expired
            expired = True
            if raises_loss:
                raise task_queue.ExecutionOwnershipLostError("Backfill lost ownership")
            return 0

        monkeypatch.setattr(task_queue, "require_execution_ownership", guard)
        monkeypatch.setattr(fs, "_parse_feed_sync", lambda _: _mock_feed([]))
        monkeypatch.setattr(fs, "_backfill_unmatched_resources", backfill)
        with pytest.raises(task_queue.ExecutionOwnershipLostError):
            await fs.fetch_channel_resources(channel, db_session)
        async with async_session_factory() as observer:
            saved = await observer.get(Channel, channel_id)
            assert saved.last_fetch_status == "running"
            assert saved.last_fetched_at is None
        fake_queue.enqueue.assert_not_awaited()

    async def test_feed_fetch_failure_marks_channel_error(self, db_session, channel, fake_queue):
        with patch(
            "app.services.fetch_service._parse_feed_sync",
            side_effect=Exception("network error")
        ):
            res = await fs.fetch_channel_resources(channel, db_session)
        assert res["new_count"] == 0
        assert channel.status == "error"
        assert channel.last_fetch_status == "failed"
        assert "network error" in (channel.last_fetch_error or "")

    async def test_bozo_feed_without_entries_marks_error(self, db_session, channel, fake_queue):
        feed = MagicMock()
        feed.bozo = True
        feed.entries = []
        feed.bozo_exception = Exception("bad xml")
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed):
            res = await fs.fetch_channel_resources(channel, db_session)
        assert res["new_count"] == 0
        assert channel.last_fetch_status == "failed"


class TestPausedChannelWriteBack:
    """A pause committed while a fetch is in flight must survive the job's
    status write-back: last_fetch_* still update, status stays "inactive"."""

    async def test_pause_during_fetch_survives_success_writeback(
        self, db_session, channel, fake_queue, monkeypatch
    ):
        from app.database import async_session_factory

        async def pause_mid_flight(*args, **kwargs):
            # Simulate the web process committing a pause mid-fetch.
            async with async_session_factory() as s:
                ch = await s.get(Channel, channel.id)
                ch.status = "inactive"
                await s.commit()
            return 0

        monkeypatch.setattr(fs, "_parse_feed_sync", lambda _: _mock_feed([]))
        monkeypatch.setattr(fs, "_backfill_unmatched_resources", pause_mid_flight)
        res = await fs.fetch_channel_resources(channel, db_session)
        assert res["status"] == "unchanged"
        # The in-session object still holds the stale pre-pause value; reload.
        await db_session.refresh(channel)
        assert channel.status == "inactive"
        assert channel.last_fetch_status == "success"
        assert channel.last_fetched_at is not None

    async def test_paused_channel_feed_failure_keeps_inactive(
        self, db_session, channel, fake_queue
    ):
        channel.status = "inactive"
        await db_session.commit()
        with patch(
            "app.services.fetch_service._parse_feed_sync",
            side_effect=Exception("network error"),
        ):
            res = await fs.fetch_channel_resources(channel, db_session)
        assert res["status"] == "error"
        assert channel.status == "inactive"
        assert channel.last_fetch_status == "failed"
        assert "network error" in (channel.last_fetch_error or "")

    async def test_new_entries_create_resources(self, db_session, channel, fake_queue):
        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa", "type": "application/x-bittorrent"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            res = await fs.fetch_channel_resources(channel, db_session)
        assert res["new_count"] == 1
        from sqlalchemy import func, select
        count = (await db_session.execute(
            select(func.count()).select_from(FileResource).where(FileResource.channel_id == channel.id)
        )).scalar_one()
        assert count == 1

    async def test_http_enclosure_preserves_alternate_magnet(
        self, db_session, channel, fake_queue, monkeypatch,
    ):
        from sqlalchemy import select

        magnet = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        entry = _entry(
            "dual", "[Group] Show - 01", description=f'<a href="{magnet}">magnet</a>',
            enclosures=[{"url": "https://example.com/show.torrent", "type": "application/x-bittorrent"}],
        )
        monkeypatch.setattr(fs, "_parse_feed_sync", lambda _: _mock_feed([entry]))
        monkeypatch.setattr(fs, "_process_resource_metadata", AsyncMock())
        await fs.fetch_channel_resources(channel, db_session)
        row = await db_session.scalar(select(FileResource).where(FileResource.guid == "dual"))
        assert row.torrent_url == "https://example.com/show.torrent"
        assert row.magnet_url == magnet

    async def test_pre_parser_fills_batch_and_subtitle_langs(self, db_session, channel, fake_queue):
        """Batch flag and subtitle language tags land on the row before the
        LLM path runs — even with the metadata agent stubbed out."""
        entries = [
            _entry("gb", "Show S01E01~13 1080p [简繁内封字幕]", enclosures=[
                {"url": "magnet:?xt=urn:btih:bbb"},
            ]),
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            await fs.fetch_channel_resources(channel, db_session)

        from sqlalchemy import select
        row = (await db_session.execute(
            select(FileResource).where(FileResource.guid == "gb")
        )).scalar_one()
        assert row.is_batch is True
        assert row.episode_start == 1
        assert row.episode_end == 13
        assert row.episode is None
        assert row.subtitle_langs == ["zh-CN", "zh-TW"]

    async def test_pre_parser_fills_multi_season_span(self, db_session, channel, fake_queue):
        """A 全N季 title spells out the covered seasons: the title layer
        records them as multi-season coverage (batch_scope + batch_seasons)
        so the pack is dispatchable even before torrent content detection."""
        entries = [
            _entry("gspan", "头文字D.全六季.日语.英文字幕.Initial D [BD] [1080p] [AV1]", enclosures=[
                {"url": "magnet:?xt=urn:btih:span"},
            ]),
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            await fs.fetch_channel_resources(channel, db_session)

        from sqlalchemy import select
        row = (await db_session.execute(
            select(FileResource).where(FileResource.guid == "gspan")
        )).scalar_one()
        assert row.is_batch is True
        assert row.batch_scope == "multi_season"
        assert row.batch_seasons == [1, 2, 3, 4, 5, 6]
        assert row.episode is None

    async def test_batch_detection_clears_field_mapped_episode(self, db_session, fake_queue):
        """A detect_batch hit must clear a stray single ``episode`` parsed by
        the channel field_mapping (e.g. a year like 1975 misparsed as an
        episode number) — batches carry episode_start/end only."""
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        ch = Channel(
            id=_uuid(), name="ch-ep", type="rss_feed", url="https://example.com/rss-ep",
            field_mapping={
                "list_locator": {"source": "entries"},
                "field_mappings": {
                    "episode": {
                        "source": "title", "regex": r"\[(\d{4})\]", "group": 1, "transform": "int",
                    },
                },
            },
            metadata_agent_enabled=False, status="active",
        )
        db_session.add(ch)
        await db_session.commit()
        cur = await db_session.execute(
            select(Channel).where(Channel.id == ch.id).options(
                selectinload(Channel.agents),
                selectinload(Channel.file_resources),
                selectinload(Channel.raw_title_mappings),
            )
        )
        ch = cur.scalar_one()

        entries = [
            _entry("gfin", "[AYN][UFO机器人古连泰沙][TV fin][1975][BD1080P][简中内封]", enclosures=[
                {"url": "magnet:?xt=urn:btih:fin"},
            ]),
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            await fs.fetch_channel_resources(ch, db_session)

        row = (await db_session.execute(
            select(FileResource).where(FileResource.guid == "gfin")
        )).scalar_one()
        assert row.is_batch is True
        assert row.episode is None

    async def test_existing_guid_skipped(self, db_session, channel, fake_queue):
        existing = FileResource(
            id=_uuid(), channel_id=channel.id, guid="g1",
            title_raw="old", torrent_url="magnet:?xt=urn:btih:old",
        )
        db_session.add(existing)
        await db_session.flush()
        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"},
            ]),
            _entry("g2", "[Group] Show - 02 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:bbb"},
            ]),
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            res = await fs.fetch_channel_resources(channel, db_session)
        assert res["new_count"] == 1

    async def test_active_agents_enqueued(self, db_session, channel, downloader, monkeypatch):
        q = MagicMock()
        q.enqueue = AsyncMock(return_value={"job_id": "j"})
        import app.services.task_queue as tq_mod_real
        monkeypatch.setattr(tq_mod_real, "task_queue", q)

        agent = Agent(
            id=_uuid(), name="a", channel_id=channel.id,
            downloader_id=downloader.id, status="active",
            scope_channel_wide=True,
        )
        db_session.add(agent)
        inactive = Agent(
            id=_uuid(), name="paused", channel_id=channel.id,
            downloader_id=downloader.id, status="paused",
            scope_channel_wide=True,
        )
        db_session.add(inactive)
        await db_session.commit()
        # Eager-load agents collection onto the channel instance
        await db_session.refresh(channel, attribute_names=["agents", "file_resources"])

        entries = [_entry("g1", "[G] S - 01", enclosures=[
            {"url": "magnet:?xt=urn:btih:aaa"}
        ])]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            await fs.fetch_channel_resources(channel, db_session)
        # The magnet entry additionally enqueues a resolve_magnet_torrent job
        # (when libtorrent is available); only the run_agent fan-out is
        # asserted here.
        agent_calls = [c for c in q.enqueue.await_args_list if c.args[0] == "run_agent"]
        assert len(agent_calls) == 1
        args = agent_calls[0].args
        assert args[2]["agent_id"] == agent.id

    async def test_no_download_url_entry_skipped(self, db_session, channel, fake_queue):
        e = _entry("g1", "title", link="https://example.com/page", enclosures=[])
        feed = _mock_feed([e])
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            res = await fs.fetch_channel_resources(channel, db_session)
        assert res["new_count"] == 0

    async def test_empty_feed(self, db_session, channel, fake_queue):
        feed = _mock_feed([])
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed):
            res = await fs.fetch_channel_resources(channel, db_session)
        assert res["new_count"] == 0
        assert channel.last_fetch_status == "success"

    # ------------------------------------------------------------------
    # Field mapping parsing failure (lines 101-103)
    # ------------------------------------------------------------------
    async def test_field_mapping_parse_failure_falls_back_to_empty(self, db_session, channel, fake_queue):
        """When parse_entry raises, parsed should fall back to {} and the
        entry is still processed using auto-extracted torrent URL."""
        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa", "type": "application/x-bittorrent"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.parse_entry", side_effect=Exception("mapping boom")), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            res = await fs.fetch_channel_resources(channel, db_session)
        # Entry still created because torrent_url comes from enclosure fallback
        assert res["new_count"] == 1

    # ------------------------------------------------------------------
    # Metadata agent exception handling
    # ------------------------------------------------------------------
    async def test_metadata_agent_exception_uses_fallback(self, db_session, channel, fake_queue):
        """When metadata agent raises, search_title falls back to _simple_title_clean."""
        channel.metadata_agent_enabled = True
        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.metadata_agent.UnifiedMetadataAgent.process",
                   new_callable=AsyncMock, side_effect=Exception("llm timeout")):
            res = await fs.fetch_channel_resources(channel, db_session)
        assert res["new_count"] == 1
        from sqlalchemy import select as sa_select
        row = (await db_session.execute(
            sa_select(FileResource).where(FileResource.channel_id == channel.id)
        )).scalar_one()
        # _simple_title_clean should produce a search_title from the raw title
        assert row.search_title is not None

    async def test_metadata_agent_disabled_uses_local_match(self, db_session, channel, fake_queue):
        """When metadata_agent_enabled=False, only local DB match runs."""
        channel.metadata_agent_enabled = False
        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            res = await fs.fetch_channel_resources(channel, db_session)
        assert res["new_count"] == 1

    # ------------------------------------------------------------------
    # Metadata linking exception handling
    # ------------------------------------------------------------------
    async def test_metadata_linking_exception_swallowed(self, db_session, channel, fake_queue):
        """When fetch_and_link_metadata raises, the resource is still created."""
        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata",
                   new_callable=AsyncMock, side_effect=Exception("metadata boom")):
            res = await fs.fetch_channel_resources(channel, db_session)
        # Resource still created despite metadata linking failure
        assert res["new_count"] == 1
        assert channel.last_fetch_status == "success"

    # ------------------------------------------------------------------
    # Poster download for linked series (lines 160-167)
    # ------------------------------------------------------------------
    async def test_poster_download_for_series_with_http_url(self, db_session, channel, fake_queue):
        """When resource is linked to a series with http poster_url, poster is downloaded."""
        from app.models.series import TVSeries

        series = TVSeries(
            id=_uuid(), title_cn="Test", title_en="Test",
            poster_url="https://example.com/poster.jpg"
        )
        db_session.add(series)
        await db_session.flush()

        async def _link_metadata(db, resource, ch):
            resource.series_id = series.id

        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata",
                   new_callable=AsyncMock, side_effect=_link_metadata), \
             patch("app.services.metadata_service.download_and_cache_poster",
                   new_callable=AsyncMock, return_value="/posters/abc123.jpg") as mock_dl:
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["new_count"] == 1
        mock_dl.assert_awaited_once_with("https://example.com/poster.jpg")
        # Verify poster_url was updated to local path
        await db_session.refresh(series)
        assert series.poster_url == "/posters/abc123.jpg"

    async def test_poster_download_series_local_url_skipped(self, db_session, channel, fake_queue):
        """When series poster_url is already local (/posters/...), no download is attempted."""
        from app.models.series import TVSeries

        series = TVSeries(
            id=_uuid(), title_cn="Test", title_en="Test",
            poster_url="/posters/already_local.jpg"
        )
        db_session.add(series)
        await db_session.flush()

        async def _link_metadata(db, resource, ch):
            resource.series_id = series.id

        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata",
                   new_callable=AsyncMock, side_effect=_link_metadata), \
             patch("app.services.metadata_service.download_and_cache_poster",
                   new_callable=AsyncMock) as mock_dl:
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["new_count"] == 1
        mock_dl.assert_not_awaited()

    async def test_poster_download_series_returns_none(self, db_session, channel, fake_queue):
        """When download_and_cache_poster returns None, poster_url is not updated."""
        from app.models.series import TVSeries

        original_url = "https://example.com/poster.jpg"
        series = TVSeries(
            id=_uuid(), title_cn="Test", title_en="Test",
            poster_url=original_url
        )
        db_session.add(series)
        await db_session.flush()

        async def _link_metadata(db, resource, ch):
            resource.series_id = series.id

        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata",
                   new_callable=AsyncMock, side_effect=_link_metadata), \
             patch("app.services.metadata_service.download_and_cache_poster",
                   new_callable=AsyncMock, return_value=None):
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["new_count"] == 1
        # poster_url should remain the original http URL
        await db_session.refresh(series)
        assert series.poster_url == original_url

    async def test_poster_download_series_no_poster_url(self, db_session, channel, fake_queue):
        """When series has no poster_url (None), no download is attempted."""
        from app.models.series import TVSeries

        series = TVSeries(
            id=_uuid(), title_cn="Test", title_en="Test",
            poster_url=None
        )
        db_session.add(series)
        await db_session.flush()

        async def _link_metadata(db, resource, ch):
            resource.series_id = series.id

        entries = [
            _entry("g1", "[Group] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata",
                   new_callable=AsyncMock, side_effect=_link_metadata), \
             patch("app.services.metadata_service.download_and_cache_poster",
                   new_callable=AsyncMock) as mock_dl:
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["new_count"] == 1
        mock_dl.assert_not_awaited()

    # ------------------------------------------------------------------
    # Poster download for linked movie (lines 168-175)
    # ------------------------------------------------------------------
    async def test_poster_download_for_movie_with_http_url(self, db_session, channel, fake_queue):
        """When resource is linked to a movie with http poster_url, poster is downloaded."""
        from app.models.movie import Movie

        movie = Movie(
            id=_uuid(), title_cn="Test Movie", title_en="Test Movie",
            poster_url="https://example.com/movie_poster.jpg"
        )
        db_session.add(movie)
        await db_session.flush()

        async def _link_metadata(db, resource, ch):
            resource.movie_id = movie.id

        entries = [
            _entry("g1", "[Group] Movie Title [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata",
                   new_callable=AsyncMock, side_effect=_link_metadata), \
             patch("app.services.metadata_service.download_and_cache_poster",
                   new_callable=AsyncMock, return_value="/posters/movie123.jpg") as mock_dl:
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["new_count"] == 1
        mock_dl.assert_awaited_once_with("https://example.com/movie_poster.jpg")
        await db_session.refresh(movie)
        assert movie.poster_url == "/posters/movie123.jpg"

    async def test_poster_download_movie_local_url_skipped(self, db_session, channel, fake_queue):
        """When movie poster_url is already local, no download is attempted."""
        from app.models.movie import Movie

        movie = Movie(
            id=_uuid(), title_cn="Test Movie", title_en="Test Movie",
            poster_url="/posters/local_movie.jpg"
        )
        db_session.add(movie)
        await db_session.flush()

        async def _link_metadata(db, resource, ch):
            resource.movie_id = movie.id

        entries = [
            _entry("g1", "[Group] Movie Title [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata",
                   new_callable=AsyncMock, side_effect=_link_metadata), \
             patch("app.services.metadata_service.download_and_cache_poster",
                   new_callable=AsyncMock) as mock_dl:
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["new_count"] == 1
        mock_dl.assert_not_awaited()

    async def test_poster_download_movie_returns_none(self, db_session, channel, fake_queue):
        """When download_and_cache_poster returns None for movie, poster_url unchanged."""
        from app.models.movie import Movie

        original_url = "https://example.com/movie_poster.jpg"
        movie = Movie(
            id=_uuid(), title_cn="Test Movie", title_en="Test Movie",
            poster_url=original_url
        )
        db_session.add(movie)
        await db_session.flush()

        async def _link_metadata(db, resource, ch):
            resource.movie_id = movie.id

        entries = [
            _entry("g1", "[Group] Movie Title [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata",
                   new_callable=AsyncMock, side_effect=_link_metadata), \
             patch("app.services.metadata_service.download_and_cache_poster",
                   new_callable=AsyncMock, return_value=None):
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["new_count"] == 1
        await db_session.refresh(movie)
        assert movie.poster_url == original_url

    # ------------------------------------------------------------------
    # Task queue enqueue failure (lines 200-201)
    # ------------------------------------------------------------------
    async def test_enqueue_failure_logged_but_does_not_raise(self, db_session, channel, downloader):
        """When task_queue.enqueue raises, the error is logged but fetch still succeeds."""
        q = MagicMock()
        q.enqueue = AsyncMock(side_effect=Exception("queue full"))
        import app.services.task_queue as tq_mod_real
        # Patch at the module level where it's imported inside the function
        with patch.object(tq_mod_real, "task_queue", q):
            agent = Agent(
                id=_uuid(), name="a", channel_id=channel.id,
                downloader_id=downloader.id, status="active",
                scope_channel_wide=True,
            )
            db_session.add(agent)
            await db_session.commit()
            await db_session.refresh(channel, attribute_names=["agents", "file_resources"])

            entries = [_entry("g1", "[G] S - 01", enclosures=[
                {"url": "magnet:?xt=urn:btih:aaa"}
            ])]
            feed = _mock_feed(entries)
            with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
                 patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
                # Should NOT raise despite enqueue failure
                res = await fs.fetch_channel_resources(channel, db_session)

        assert res["new_count"] == 1
        assert channel.last_fetch_status == "success"


# ---------------------------------------------------------------------------
# Metadata backfill: retry-eligibility + fetch-time re-processing of existing
# unmatched resources.
# ---------------------------------------------------------------------------


def _res(**over):
    from types import SimpleNamespace
    base = dict(
        metadata_attempts=0, metadata_failure_type=None,
        last_metadata_attempt_at=None,
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_is_retry_eligible_never_tried():
    from app.services.fetch_service import _is_retry_eligible
    from app.utils.time import utcnow
    assert _is_retry_eligible(_res(), utcnow()) is True


def test_is_retry_eligible_non_work_never():
    from datetime import timedelta

    from app.services.fetch_service import _is_retry_eligible
    from app.utils.time import utcnow
    now = utcnow()
    r = _res(metadata_attempts=3, metadata_failure_type="non_work",
             last_metadata_attempt_at=now - timedelta(days=400))
    assert _is_retry_eligible(r, now) is False


def test_is_retry_eligible_transient_backoff():
    from datetime import timedelta

    from app.services.fetch_service import _is_retry_eligible
    from app.utils.time import utcnow
    now = utcnow()
    # attempts=1 → 1h backoff; 30min ago → not yet
    r = _res(metadata_attempts=1, metadata_failure_type="transient",
             last_metadata_attempt_at=now - timedelta(minutes=30))
    assert _is_retry_eligible(r, now) is False
    # 2h ago → eligible
    r2 = _res(metadata_attempts=1, metadata_failure_type="transient",
              last_metadata_attempt_at=now - timedelta(hours=2))
    assert _is_retry_eligible(r2, now) is True


def test_is_retry_eligible_not_found_ttl():
    from datetime import timedelta

    from app.services.fetch_service import NOT_FOUND_RETRY_DAYS, _is_retry_eligible
    from app.utils.time import utcnow
    now = utcnow()
    r = _res(metadata_attempts=1, metadata_failure_type="not_found",
             last_metadata_attempt_at=now - timedelta(days=NOT_FOUND_RETRY_DAYS - 1))
    assert _is_retry_eligible(r, now) is False
    r2 = _res(metadata_attempts=1, metadata_failure_type="not_found",
              last_metadata_attempt_at=now - timedelta(days=NOT_FOUND_RETRY_DAYS + 1))
    assert _is_retry_eligible(r2, now) is True


class TestMetadataBackfill:
    async def test_backfill_caps_and_records_attempts(self, db_session, channel, fake_queue, monkeypatch):
        """40 never-tried unmatched resources → exactly MAX_BACKFILL_PER_FETCH
        re-processed, each stamped with a not_found attempt."""
        import asyncio

        from sqlalchemy import select

        # This exercises concurrent real transactions and publication-counter
        # contention. The global fast-sleep stub removes real retry backoff and
        # can exhaust retries while another transaction is still committing.
        monkeypatch.setattr(asyncio, "sleep", asyncio.tasks.sleep)
        # Retain parent-session instances deliberately. Metadata is committed
        # by other sessions; verification must not depend on weak-map GC.
        resources = [FileResource(
            id=_uuid(), channel_id=channel.id, guid=f"g{i}",
            title_raw=f"[G] Show{i} - 01 [1080p]",
            torrent_url=f"magnet:?xt=urn:btih:{i}",
        ) for i in range(40)]
        db_session.add_all(resources)
        await db_session.flush()
        from app.services.publication_migration import bootstrap_publications

        await bootstrap_publications(db_session, writers_stopped=True)
        await db_session.commit()

        feed = _mock_feed([])  # empty feed: no new entries, backfill still runs
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed):
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["backfilled_count"] == 30
        from app.database import async_session_factory

        async with async_session_factory() as observer:
            rows = (await observer.execute(
                select(FileResource).where(FileResource.channel_id == channel.id)
            )).scalars().all()
        attempted = [r for r in rows if r.metadata_attempts == 1]
        untouched = [r for r in rows if r.metadata_attempts == 0]
        assert len(attempted) == 30
        assert len(untouched) == 10
        assert all(r.metadata_failure_type == "not_found" for r in attempted)
        assert all(r.last_metadata_attempt_at is not None for r in attempted)

    async def test_backfill_skips_non_work(self, db_session, channel, fake_queue):
        """A correctly-identified non-work resource is never auto-retried."""
        from datetime import timedelta

        from sqlalchemy import select

        from app.utils.time import utcnow
        db_session.add(FileResource(
            id=_uuid(), channel_id=channel.id, guid="nw",
            title_raw="[ASMR] something", torrent_url="magnet:?xt=urn:btih:nw",
            metadata_attempts=1, metadata_failure_type="non_work",
            last_metadata_attempt_at=utcnow() - timedelta(days=400),
        ))
        await db_session.commit()

        feed = _mock_feed([])
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed):
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["backfilled_count"] == 0
        row = (await db_session.execute(
            select(FileResource).where(FileResource.guid == "nw")
        )).scalar_one()
        assert row.metadata_attempts == 1  # untouched


async def test_backfill_runs_even_when_feed_fetch_fails(db_session, channel, fake_queue):
    """A feed outage must not block repair: the backfill still re-runs
    retry-eligible unmatched resources even though the RSS fetch failed."""
    from sqlalchemy import select
    for i in range(5):
        db_session.add(FileResource(
            id=_uuid(), channel_id=channel.id, guid=f"g{i}",
            title_raw=f"[G] Show{i} - 01 [1080p]",
            torrent_url=f"magnet:?xt=urn:btih:{i}",
        ))
    await db_session.flush()
    from app.services.publication_migration import bootstrap_publications

    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()

    with patch("app.services.fetch_service._parse_feed_sync",
               side_effect=Exception("network error")):
        res = await fs.fetch_channel_resources(channel, db_session)

    assert res["status"] == "error"
    assert res["new_count"] == 0
    assert res["backfilled_count"] == 5  # backfill ran despite the feed failure
    assert channel.last_fetch_status == "failed"
    rows = (await db_session.execute(
        select(FileResource).where(FileResource.channel_id == channel.id)
    )).scalars().all()
    assert all(r.metadata_attempts == 1 for r in rows)


async def test_backfill_force_bypasses_cooldown(db_session, channel, fake_queue):
    """force=True (manual fetch) bypasses the not_found cooldown; force=False
    (automatic) respects it."""
    from datetime import timedelta

    from app.utils.time import utcnow

    # not_found, attempted 1h ago - well within the 7-day cooldown.
    db_session.add(FileResource(
        id=_uuid(), channel_id=channel.id, guid="nf",
        title_raw="[G] Show - 01 [1080p]", torrent_url="magnet:?xt=urn:btih:nf",
        metadata_attempts=1, metadata_failure_type="not_found",
        last_metadata_attempt_at=utcnow() - timedelta(hours=1),
    ))
    await db_session.commit()

    sem = MetadataConcurrency(4)
    # Automatic: in cooldown -> not eligible -> 0 processed.
    assert await fs._backfill_unmatched_resources(channel, db_session, sem, force=False) == 0
    # Manual (force): bypasses cooldown -> 1 processed.
    assert await fs._backfill_unmatched_resources(channel, db_session, sem, force=True) == 1


async def test_backfill_force_reprocesses_all_linked_resource_shapes(
    db_session, channel, fake_queue
):
    """Explicit re-fetch includes linked non-batch resources so missing work
    metadata and file assignments can be repaired."""

    from app.models.movie import Movie
    from app.models.series import TVSeries

    series = TVSeries(id=_uuid(), title_cn="Series without year")
    movie = Movie(id=_uuid(), title_cn="Movie without year")
    db_session.add_all([series, movie])
    resources = [
        FileResource(
            id=_uuid(), channel_id=channel.id, guid="linked-series",
            title_raw="Series - 01", torrent_url="magnet:?xt=urn:btih:series",
            series_id=series.id, is_batch=False,
        ),
        FileResource(
            id=_uuid(), channel_id=channel.id, guid="linked-movie",
            title_raw="Movie", torrent_url="magnet:?xt=urn:btih:movie",
            movie_id=movie.id, is_batch=False,
        ),
    ]
    db_session.add_all(resources)
    await db_session.commit()

    sem = MetadataConcurrency(4)
    with patch(
        "app.services.fetch_service._process_resource_metadata",
        new_callable=AsyncMock,
    ) as process:
        count = await fs._backfill_unmatched_resources(
            channel, db_session, sem, force=True
        )

    assert count == 2
    assert {call.args[0] for call in process.await_args_list} == {
        resources[0].id,
        resources[1].id,
    }
    assert all(call.kwargs["force_refresh"] is True for call in process.await_args_list)


# ---------------------------------------------------------------------------
# Standalone global metadata backfill (scheduler-driven, cross-channel)
# ---------------------------------------------------------------------------


def test_not_found_retry_days_shortened_to_seven():
    """not_found TTL lowered 14d -> 7d so LLM finalization misses (agent
    identified the work but finalized found=false) get another chance sooner
    without hammering genuinely-nonexistent works too hard."""
    from app.services.fetch_service import NOT_FOUND_RETRY_DAYS
    assert NOT_FOUND_RETRY_DAYS == 7


async def _agent_channel(db_session, *, name):
    ch = Channel(
        id=_uuid(), name=name, type="rss_feed", url=f"https://{name}.example/rss",
        field_mapping=TEST_FIELD_MAPPING, metadata_agent_enabled=True, status="active",
    )
    db_session.add(ch)
    await db_session.flush()
    return ch


def _stamp_process():
    """An async stand-in for UnifiedMetadataAgent.process that records a
    not_found attempt on the resource."""
    from app.utils.time import utcnow

    async def _process(resource, channel, db, force_refresh=False):
        resource.metadata_attempts = int(getattr(resource, "metadata_attempts", 0) or 0) + 1
        resource.metadata_failure_type = "not_found"
        resource.last_metadata_attempt_at = utcnow()
    return _process


async def test_global_backfill_processes_agent_enabled_channels_only(db_session):
    """Global backfill re-runs unmatched resources across ALL agent-enabled
    channels and skips agent-disabled channels."""
    from unittest.mock import MagicMock, patch

    from app.services.manual_task_import import (
        MANUAL_CHANNEL_ID,
        MANUAL_CHANNEL_URL,
    )

    ch_on = await _agent_channel(db_session, name="on")
    ch_off = Channel(
        id=_uuid(), name="off", type="rss_feed", url="https://off.example/rss",
        field_mapping=TEST_FIELD_MAPPING, metadata_agent_enabled=False, status="active",
    )
    db_session.add(ch_off)
    manual = Channel(
        id=MANUAL_CHANNEL_ID, name="Manual Imports", type="rss_feed",
        url=MANUAL_CHANNEL_URL, field_mapping=TEST_FIELD_MAPPING,
        metadata_agent_enabled=True, status="inactive",
    )
    db_session.add(manual)
    for ch, n in ((ch_on, 3), (ch_off, 2), (manual, 2)):
        for i in range(n):
            db_session.add(FileResource(
                id=_uuid(), channel_id=ch.id, guid=f"{ch.name}-{i}",
                title_raw=f"[G] {ch.name}{i} - 01", torrent_url=f"magnet:?xt=urn:btih:{ch.name}{i}",
            ))
    await db_session.commit()

    seen: list[str] = []
    async def _process(resource, channel, db, force_refresh=False):
        await _stamp_process()(resource, channel, db, force_refresh=force_refresh)
        seen.append(resource.channel_id)

    mock_agent = MagicMock()
    mock_agent.process = _process
    with patch("app.services.metadata_agent.get_agent", return_value=mock_agent):
        count = await fs.backfill_unmatched_resources_global(db_session, limit=10)

    assert count == 3  # only the 3 agent-enabled subscription resources
    assert all(cid == ch_on.id for cid in seen)
    from sqlalchemy import select
    manual_rows = (await db_session.execute(
        select(FileResource).where(FileResource.channel_id == manual.id)
    )).scalars().all()
    assert manual_rows
    assert all(r.metadata_attempts == 0 for r in manual_rows)


async def test_global_backfill_reprocesses_linked_resources_with_missing_fields(db_session):
    """A linked work with an incomplete Channel contract is eligible for the
    same background pipeline; it is not hidden behind the unmatched-only
    query."""
    from unittest.mock import MagicMock, patch

    from app.models.series import TVSeries

    ch = await _agent_channel(db_session, name="linked-repair")
    series = TVSeries(id=_uuid(), title_cn="Known work", is_anime=None)
    db_session.add(series)
    await db_session.flush()
    resource = FileResource(
        id=_uuid(), channel_id=ch.id, guid="linked-repair",
        title_raw="Known work - 01", torrent_url="magnet:?xt=urn:btih:linked-repair",
        series_id=series.id, is_batch=False, season=1, episode=1,
    )
    db_session.add(resource)
    await db_session.commit()

    mock_agent = MagicMock()
    mock_agent.process = AsyncMock(side_effect=_stamp_process())
    with patch("app.services.metadata_agent.get_agent", return_value=mock_agent):
        count = await fs.backfill_unmatched_resources_global(db_session, limit=10)

    assert count == 1
    assert mock_agent.process.await_count == 1
    assert mock_agent.process.await_args.kwargs["force_refresh"] is True


async def test_global_backfill_batch_candidate_keeps_channel_loaded(db_session):
    from app.models.series import TVSeries

    ch = await _agent_channel(db_session, name="batch-channel")
    series = TVSeries(id=_uuid(), title_cn="Batch work", season_number=1)
    db_session.add(series)
    await db_session.flush()
    db_session.add(FileResource(
        id=_uuid(), channel_id=ch.id, guid="batch-channel",
        title_raw="Batch work S01", torrent_url="magnet:?xt=urn:btih:batch-channel",
        series_id=series.id, is_batch=True, batch_scope="season", season=1,
    ))
    await db_session.commit()

    with patch("app.services.fetch_service._gather_metadata", new=AsyncMock()):
        count = await fs.backfill_unmatched_resources_global(db_session, limit=10)

    assert count == 1


async def test_global_backfill_includes_links_only_when_agent_disabled(db_session):
    from app.models.resource_work_link import ResourceWorkLink
    from app.models.series import TVSeries

    ch = await _agent_channel(db_session, name="links-only")
    ch.metadata_agent_enabled = False
    series = TVSeries(id=_uuid(), title_cn="Linked season", season_number=1)
    resource = FileResource(
        id=_uuid(), channel_id=ch.id, guid="links-only",
        title_raw="Linked season", torrent_url="magnet:?xt=urn:btih:links-only",
        is_batch=True, batch_scope="multi_season", batch_seasons=[1],
    )
    db_session.add_all([series, resource])
    await db_session.flush()
    db_session.add(ResourceWorkLink(resource_id=resource.id, series_id=series.id, source="auto"))
    await db_session.commit()

    with patch("app.services.fetch_service._gather_metadata", new=AsyncMock()):
        count = await fs.backfill_unmatched_resources_global(db_session, limit=10)

    assert count == 1


async def test_global_backfill_respects_per_run_limit(db_session):
    """The per-run limit caps how many resources are re-processed in one tick."""
    from unittest.mock import MagicMock, patch

    ch = await _agent_channel(db_session, name="lim")
    for i in range(10):
        db_session.add(FileResource(
            id=_uuid(), channel_id=ch.id, guid=f"lim-{i}",
            title_raw=f"[G] lim{i} - 01", torrent_url=f"magnet:?xt=urn:btih:lim{i}",
        ))
    await db_session.commit()

    mock_agent = MagicMock()
    mock_agent.process = _stamp_process()
    with patch("app.services.metadata_agent.get_agent", return_value=mock_agent):
        count = await fs.backfill_unmatched_resources_global(db_session, limit=4)

    assert count == 4


async def test_global_backfill_prioritizes_unlinked_over_satisfied_scan_rows(db_session):
    from datetime import timedelta

    from app.models.movie import Movie
    from app.utils.time import utcnow

    ch_on = await _agent_channel(db_session, name="retry-starved")
    ch_off = await _agent_channel(db_session, name="satisfied-linked")
    ch_off.metadata_agent_enabled = False
    ch_off.required_metadata_fields = []
    movie = Movie(id=_uuid(), title_cn="Complete movie")
    db_session.add(movie)
    await db_session.flush()
    for index in range(fs.MAX_GLOBAL_BACKFILL_SCAN):
        db_session.add(FileResource(
            id=_uuid(), channel_id=ch_off.id, guid=f"satisfied-{index}",
            title_raw="Complete movie", torrent_url=f"magnet:?xt=urn:btih:satisfied-{index}",
            movie_id=movie.id,
        ))
    db_session.add(FileResource(
        id=_uuid(), channel_id=ch_on.id, guid="retry-starved",
        title_raw="Retry movie", torrent_url="magnet:?xt=urn:btih:retry-starved",
        metadata_attempts=1, metadata_failure_type="transient",
        last_metadata_attempt_at=utcnow() - timedelta(days=2),
    ))
    await db_session.commit()

    with (
        patch("app.services.fetch_service._gather_metadata", new=AsyncMock()),
        patch("app.services.fetch_service._is_linked_enrichment_eligible", return_value=False),
    ):
        count = await fs.backfill_unmatched_resources_global(db_session, limit=10)

    assert count == 1


async def test_global_backfill_skips_non_work_and_respects_cooldown(db_session):
    """non_work resources are never retried; a recently-attempted transient is
    still within backoff and is skipped - only the never-tried resource runs."""
    from datetime import timedelta
    from unittest.mock import MagicMock, patch

    from app.utils.time import utcnow

    ch = await _agent_channel(db_session, name="elig")
    now = utcnow()
    db_session.add(FileResource(
        id=_uuid(), channel_id=ch.id, guid="nw",
        title_raw="[ASMR] x", torrent_url="magnet:?xt=urn:btih:nw",
        metadata_attempts=2, metadata_failure_type="non_work",
        last_metadata_attempt_at=now - timedelta(days=400),
    ))
    db_session.add(FileResource(
        id=_uuid(), channel_id=ch.id, guid="recent",
        title_raw="[G] recent - 01", torrent_url="magnet:?xt=urn:btih:recent",
        metadata_attempts=1, metadata_failure_type="transient",
        last_metadata_attempt_at=now - timedelta(minutes=10),  # 1h backoff not elapsed
    ))
    db_session.add(FileResource(
        id=_uuid(), channel_id=ch.id, guid="ok",
        title_raw="[G] ok - 01", torrent_url="magnet:?xt=urn:btih:ok",
        # never tried -> eligible
    ))
    await db_session.commit()

    mock_agent = MagicMock()
    mock_agent.process = _stamp_process()
    with patch("app.services.metadata_agent.get_agent", return_value=mock_agent):
        count = await fs.backfill_unmatched_resources_global(db_session, limit=10)

    assert count == 1  # only the never-tried "ok" resource


async def test_reset_channel_metadata_for_source_change(db_session, channel, fake_queue):
    """Switching a channel's source resets its not_found/transient unmatched
    resources so the backfill reprocesses them under the new source."""
    from datetime import timedelta

    from sqlalchemy import select

    # not_found (in cooldown), transient (in cooldown), already-matched, non_work,
    # collection-only and links-only associated packs.
    from app.models.resource_work_link import ResourceWorkLink
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.utils.time import utcnow
    series = TVSeries(id=_uuid(), title_cn="Matched", season_number=1)
    collection = WorkCollection(id=_uuid(), title_cn="Pack")
    db_session.add_all([series, collection])
    await db_session.flush()
    db_session.add(FileResource(
        id=_uuid(), channel_id=channel.id, guid="nf",
        title_raw="[G] nf", torrent_url="magnet:?xt=urn:btih:nf",
        metadata_attempts=1, metadata_failure_type="not_found",
        last_metadata_attempt_at=utcnow() - timedelta(days=1),
    ))
    db_session.add(FileResource(
        id=_uuid(), channel_id=channel.id, guid="tr",
        title_raw="[G] tr", torrent_url="magnet:?xt=urn:btih:tr",
        metadata_attempts=2, metadata_failure_type="transient",
        last_metadata_attempt_at=utcnow() - timedelta(minutes=10),
    ))
    db_session.add(FileResource(
        id=_uuid(), channel_id=channel.id, guid="mt",
        title_raw="[G] mt", torrent_url="magnet:?xt=urn:btih:mt",
        series_id=series.id, metadata_attempts=1, metadata_failure_type=None,
    ))
    db_session.add(FileResource(
        id=_uuid(), channel_id=channel.id, guid="nw",
        title_raw="[ASMR] nw", torrent_url="magnet:?xt=urn:btih:nw",
        metadata_attempts=1, metadata_failure_type="non_work",
        last_metadata_attempt_at=utcnow() - timedelta(days=400),
    ))
    db_session.add(FileResource(
        id=_uuid(), channel_id=channel.id, guid="coll",
        title_raw="[G] coll", torrent_url="magnet:?xt=urn:btih:coll",
        collection_id=collection.id, is_batch=True, batch_scope="multi_season",
        metadata_attempts=1, metadata_failure_type="not_found",
    ))
    links_res = FileResource(
        id=_uuid(), channel_id=channel.id, guid="links",
        title_raw="[G] links", torrent_url="magnet:?xt=urn:btih:links",
        is_batch=True, batch_scope="multi_season",
        metadata_attempts=1, metadata_failure_type="transient",
    )
    db_session.add(links_res)
    await db_session.flush()
    db_session.add(ResourceWorkLink(resource_id=links_res.id, series_id=series.id, source="manual"))
    await db_session.commit()

    reset = await fs.reset_channel_metadata_for_source_change(db_session, channel.id)
    await db_session.commit()

    assert reset == 2  # only not_found + transient (matched + non_work untouched)
    rows = {r.guid: r for r in (await db_session.execute(
        select(FileResource).where(FileResource.channel_id == channel.id)
    )).scalars().all()}
    assert rows["nf"].metadata_failure_type is None
    assert rows["nf"].metadata_attempts == 0
    assert rows["nf"].last_metadata_attempt_at is None
    assert rows["tr"].metadata_failure_type is None
    assert rows["mt"].metadata_failure_type is None  # untouched (matched)
    assert rows["nw"].metadata_failure_type == "non_work"  # untouched
    assert rows["coll"].metadata_failure_type == "not_found"  # associated pack untouched
    assert rows["links"].metadata_failure_type == "transient"  # links-only pack untouched


async def test_reconcile_stale_raw_episodes(db_session, channel):
    """Resources linked before the series' per-season data existed (still
    ``raw`` with an absolute-looking episode) are reconciled once seasons
    data is available; per-season-looking and manual rows are untouched."""
    from app.models.series import TVSeries

    series = TVSeries(
        id=_uuid(), title_cn="Slime",
        seasons=[
            {"season_number": 1, "episode_count": 24},
            {"season_number": 2, "episode_count": 24},
            {"season_number": 3, "episode_count": 24},
            {"season_number": 4, "episode_count": 24},
        ],
    )
    no_map_series = TVSeries(id=_uuid(), title_cn="NoMap")
    db_session.add_all([series, no_map_series])
    await db_session.flush()

    stale = FileResource(
        id=_uuid(), channel_id=channel.id, guid="stale",
        title_raw="[ANi] Slime S4 - 90", torrent_url="magnet:?xt=urn:btih:s1",
        series_id=series.id, season=4, episode=90, episode_confidence="raw",
    )
    per_season = FileResource(
        id=_uuid(), channel_id=channel.id, guid="per-season",
        title_raw="[ANi] Slime S4 - 18", torrent_url="magnet:?xt=urn:btih:s2",
        series_id=series.id, season=4, episode=18, episode_confidence="raw",
    )
    manual = FileResource(
        id=_uuid(), channel_id=channel.id, guid="manual",
        title_raw="[ANi] Slime S4 - 89", torrent_url="magnet:?xt=urn:btih:s3",
        series_id=series.id, season=4, episode=89, episode_confidence="manual",
    )
    no_map = FileResource(
        id=_uuid(), channel_id=channel.id, guid="no-map",
        title_raw="[G] X - 90", torrent_url="magnet:?xt=urn:btih:s4",
        series_id=no_map_series.id, season=1, episode=90, episode_confidence="raw",
    )
    db_session.add_all([stale, per_season, manual, no_map])
    await db_session.flush()
    from app.services.publication_migration import bootstrap_publications

    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()

    changed = await fs.reconcile_stale_raw_episodes(db_session)

    assert changed == 1
    await db_session.refresh(stale)
    assert (stale.season, stale.episode) == (4, 18)
    assert stale.episode_confidence == "reconciled"
    assert stale.absolute_episode == 90
    await db_session.refresh(per_season)
    assert per_season.episode == 18 and per_season.episode_confidence == "raw"
    await db_session.refresh(manual)
    assert manual.episode == 89 and manual.episode_confidence == "manual"
    await db_session.refresh(no_map)
    assert no_map.episode == 90 and no_map.episode_confidence == "raw"

    # Second run is a no-op (converted row no longer matches the filter).
    assert await fs.reconcile_stale_raw_episodes(db_session) == 0


# ---------------------------------------------------------------------------
# _process_resource_metadata: torrent caching wiring
# ---------------------------------------------------------------------------

async def test_process_resource_metadata_fetches_torrent_before_inspect(
    db_session, sample_channel, monkeypatch,
):
    """Classified HTTP acquisition precedes the batch report pipeline."""
    import app.services.torrent_inspect as ti

    res = FileResource(
        id=_uuid(), channel_id=sample_channel.id, guid=_uuid(),
        title_raw="[G] Show - 01 [1080p]",
        torrent_url="https://x/a.torrent", search_title="Show",
    )
    db_session.add(res)
    await db_session.commit()

    calls: list[str] = []

    async def _fetch(db, resource, *, force=False):
        calls.append("fetch")
        return SimpleNamespace(files=[])

    async def _inspect(db, resource, channel):
        calls.append("inspect")
        return False

    async def _link(db, resource, channel):
        calls.append("link")

    monkeypatch.setattr("app.services.resource_listing.fetch_resource_torrent", _fetch)
    monkeypatch.setattr(ti, "maybe_inspect_torrent", _inspect)
    monkeypatch.setattr(fs, "fetch_and_link_metadata", _link)

    await fs._process_resource_metadata(
        res.id, sample_channel.id, MetadataConcurrency(1),
    )
    assert calls == ["fetch", "inspect", "link"]


async def test_http_fetch_failure_enqueues_alternate_magnet(
    db_session, sample_channel, monkeypatch,
):
    resource = FileResource(
        id=_uuid(), channel_id=sample_channel.id, guid=_uuid(), title_raw="Show - 01",
        torrent_url="https://example.com/a.torrent", magnet_url="magnet:?xt=urn:btih:abc",
        search_title="Show",
    )
    db_session.add(resource)
    await db_session.commit()
    monkeypatch.setattr(
        "app.services.resource_listing.fetch_resource_torrent",
        AsyncMock(return_value=SimpleNamespace(files=[], error="HTTP 503")),
    )
    monkeypatch.setattr("app.services.torrent_inspect.maybe_inspect_torrent", AsyncMock(return_value=False))
    monkeypatch.setattr(fs, "fetch_and_link_metadata", AsyncMock())
    enqueue = AsyncMock()
    monkeypatch.setattr("app.services.magnet_resolve.enqueue_resolution", enqueue)

    await fs._process_resource_metadata(resource.id, sample_channel.id, MetadataConcurrency(1))

    enqueue.assert_awaited_once_with(resource.id)


async def test_manual_reparse_forces_http_fetch(db_session, sample_channel, monkeypatch):
    resource = FileResource(
        id=_uuid(), channel_id=sample_channel.id, guid=_uuid(), title_raw="Show - 01",
        torrent_url="https://example.com/a.torrent", search_title="Show",
        torrent_fetch_status="failed", torrent_fetch_error="disk full",
    )
    db_session.add(resource)
    await db_session.commit()
    fetch = AsyncMock(return_value=SimpleNamespace(files=[]))
    monkeypatch.setattr("app.services.resource_listing.fetch_resource_torrent", fetch)
    monkeypatch.setattr("app.services.torrent_inspect.maybe_inspect_torrent", AsyncMock(return_value=False))
    monkeypatch.setattr(fs, "fetch_and_link_metadata", AsyncMock())

    await fs._process_resource_metadata(
        resource.id, sample_channel.id, MetadataConcurrency(1), force_refresh=True
    )

    assert fetch.call_args.kwargs["force"] is True


# ---------------------------------------------------------------------------
# Small eligibility helpers + title cleanup gaps
# ---------------------------------------------------------------------------


def test_simple_title_clean_empty():
    assert fs._simple_title_clean("") is None


def test_is_retry_eligible_missing_timestamp_is_true():
    from app.utils.time import utcnow
    r = _res(metadata_attempts=2, metadata_failure_type="transient",
             last_metadata_attempt_at=None)
    assert fs._is_retry_eligible(r, utcnow()) is True


def test_is_retry_eligible_unknown_failure_type_is_true():
    from datetime import timedelta

    from app.utils.time import utcnow
    now = utcnow()
    r = _res(metadata_attempts=3, metadata_failure_type="mystery",
             last_metadata_attempt_at=now - timedelta(seconds=1))
    assert fs._is_retry_eligible(r, now) is True


def test_is_linked_enrichment_eligible_no_channel_is_false():
    from app.utils.time import utcnow
    r = SimpleNamespace(series_id="s", movie_id=None, audio_work_id=None,
                        collection_id=None, channel=None)
    assert fs._is_linked_enrichment_eligible(r, utcnow()) is False


def test_is_linked_enrichment_eligible_contract_satisfied_is_false(monkeypatch):
    from app.utils.time import utcnow
    monkeypatch.setattr(
        fs, "inspect_resource_confirmation",
        lambda resource, required: SimpleNamespace(required=False),
    )
    r = SimpleNamespace(series_id="s", movie_id=None, audio_work_id=None,
                        collection_id=None, channel=SimpleNamespace(
                            required_metadata_fields=["x"]))
    assert fs._is_linked_enrichment_eligible(r, utcnow()) is False


# ---------------------------------------------------------------------------
# _process_resource_metadata: early exit, invariant, error paths
# ---------------------------------------------------------------------------


async def test_process_resource_metadata_missing_resource_returns(db_engine, sample_channel):

    await fs._process_resource_metadata(
        "does-not-exist", sample_channel.id, MetadataConcurrency(1),
    )


async def test_process_resource_metadata_restored_fk_is_cleared(
    db_session, sample_channel, monkeypatch,
):

    res = FileResource(
        id=_uuid(), channel_id=sample_channel.id, guid=_uuid(),
        title_raw="[G] Show - 01", torrent_url="https://x/a.torrent",
        search_title="Show",
    )
    db_session.add(res)
    await db_session.flush()
    from app.services.publication_migration import bootstrap_publications

    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()

    async def _inspect(db, resource, channel):
        return False

    async def _link(db, resource, channel):
        return None

    monkeypatch.setattr(
        "app.services.resource_listing.fetch_resource_torrent",
        AsyncMock(return_value=SimpleNamespace(files=[])),
    )
    monkeypatch.setattr("app.services.torrent_inspect.maybe_inspect_torrent", _inspect)
    monkeypatch.setattr(fs, "fetch_and_link_metadata", _link)
    monkeypatch.setattr(
        "app.services.franchise_service.enforce_franchise_resource_invariant",
        lambda resource: True,
    )

    await fs._process_resource_metadata(
        res.id, sample_channel.id, MetadataConcurrency(1),
    )


async def test_process_resource_metadata_outer_exception_is_swallowed(
    db_session, sample_channel, monkeypatch,
):

    res = FileResource(
        id=_uuid(), channel_id=sample_channel.id, guid=_uuid(),
        title_raw="[G] Show - 01", torrent_url="https://x/a.torrent",
        search_title="Show",
    )
    db_session.add(res)
    await db_session.commit()

    async def _boom(db, resource, *, force=False):
        raise RuntimeError("torrent cache exploded")

    monkeypatch.setattr("app.services.resource_listing.fetch_resource_torrent", _boom)

    # No exception should escape.
    await fs._process_resource_metadata(
        res.id, sample_channel.id, MetadataConcurrency(1),
    )


async def test_process_resource_metadata_rollback_failure_is_swallowed(
    db_engine, monkeypatch,
):

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *a, **kw):
            raise RuntimeError("db down")

        async def rollback(self):
            raise RuntimeError("rollback also down")

    monkeypatch.setattr(
        "app.database.async_session_factory", MagicMock(return_value=_FakeSession())
    )
    # No exception escapes despite the failing rollback.
    await fs._process_resource_metadata("r", "c", MetadataConcurrency(1))


async def test_process_resource_metadata_batch_enrichment_failures_are_swallowed(
    db_session, sample_channel, monkeypatch,
):

    res = FileResource(
        id=_uuid(), channel_id=sample_channel.id, guid=_uuid(),
        title_raw="[G] Pack", torrent_url="https://x/pack.torrent",
        search_title="Pack", is_batch=True, batch_scope="franchise",
    )
    db_session.add(res)
    await db_session.flush()
    from app.services.publication_migration import bootstrap_publications

    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()

    async def _inspect(db, resource, channel):
        return False

    async def _link(db, resource, channel):
        return None

    def _raise(*a, **kw):
        raise RuntimeError("enrichment down")

    monkeypatch.setattr(
        "app.services.resource_listing.fetch_resource_torrent",
        AsyncMock(return_value=SimpleNamespace(files=[])),
    )
    monkeypatch.setattr("app.services.torrent_inspect.maybe_inspect_torrent", _inspect)
    monkeypatch.setattr(fs, "fetch_and_link_metadata", _link)
    monkeypatch.setattr(
        "app.services.bangumi_relations.expand_bangumi_series_graph", _raise,
    )
    monkeypatch.setattr("app.services.cluster_work_binding.bind_hint_clusters", _raise)
    monkeypatch.setattr("app.services.franchise_service.dedupe_resource_movies", _raise)

    await fs._process_resource_metadata(
        res.id, sample_channel.id, MetadataConcurrency(1),
    )


# ---------------------------------------------------------------------------
# Parsing sub-paths inside the new-entry loop
# ---------------------------------------------------------------------------


async def test_entry_with_subtitle_groups_sets_legacy_scalar(
    db_session, channel, fake_queue, monkeypatch,
):
    entries = [_entry("gsub", "Show - 01 1080p", enclosures=[
        {"url": "magnet:?xt=urn:btih:sub"},
    ])]
    feed = _mock_feed(entries)

    monkeypatch.setattr(fs, "parse_entry", lambda *a, **kw: {"subtitle_groups": ["A", "B"]})
    from sqlalchemy import select
    with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
         patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
        await fs.fetch_channel_resources(channel, db_session)

    row = (await db_session.execute(
        select(FileResource).where(FileResource.guid == "gsub")
    )).scalar_one()
    assert row.subtitle_group == "A&B"


async def test_compilation_title_marks_batch_and_sets_search_title(
    db_session, channel, fake_queue,
):
    entries = [_entry(
        "gcomp",
        "[整理搬运] 猫眼三姐妹／猫之眼：TV动画+剧场版+漫画+CD",
        enclosures=[{"url": "magnet:?xt=urn:btih:comp"}],
    )]
    feed = _mock_feed(entries)
    from sqlalchemy import select
    with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
         patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
        await fs.fetch_channel_resources(channel, db_session)

    row = (await db_session.execute(
        select(FileResource).where(FileResource.guid == "gcomp")
    )).scalar_one()
    assert row.is_batch is True
    assert row.batch_scope == "franchise"
    assert row.search_title == "猫眼三姐妹"


async def test_compilation_ignores_detected_multi_season_coverage_for_dispatch(
    db_session, channel, fake_queue,
):
    entries = [_entry(
        "gcomp-multi",
        "[整理搬运] 某动画 全三季：TV动画+剧场版",
        enclosures=[{"url": "magnet:?xt=urn:btih:comp-multi"}],
    )]
    with patch(
        "app.services.fetch_service._parse_feed_sync",
        return_value=_mock_feed(entries),
    ), patch(
        "app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock
    ):
        await fs.fetch_channel_resources(channel, db_session)

    from sqlalchemy import select

    row = (await db_session.execute(
        select(FileResource).where(FileResource.guid == "gcomp-multi")
    )).scalar_one()
    assert row.batch_scope == "franchise"
    assert row.batch_seasons == [1, 2, 3]


async def test_metadata_reprocess_backfills_group_and_preserves_manual_value(
    db_session, sample_channel, fake_queue, monkeypatch,
):
    missing = FileResource(
        id=_uuid(), channel_id=sample_channel.id, guid=_uuid(),
        title_raw="[LoliHouse] 某作品 S01E01 [WebRip 1080p HEVC-10bit AAC]",
        torrent_url="https://example.com/missing.torrent", search_title="某作品",
    )
    manual = FileResource(
        id=_uuid(), channel_id=sample_channel.id, guid=_uuid(),
        title_raw="[WrongGroup] 某作品 S01E02 [WebRip 1080p]",
        torrent_url="https://example.com/manual.torrent", search_title="某作品",
        subtitle_group="ManualGroup", subtitle_groups=["ManualGroup"],
        subtitle_groups_source="manual",
    )
    db_session.add_all([missing, manual])
    await db_session.flush()
    from app.services.publication_migration import bootstrap_publications

    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()

    async def _inspect(db, resource, channel):
        return False

    async def _link(db, resource, channel):
        return None

    monkeypatch.setattr(
        "app.services.resource_listing.fetch_resource_torrent",
        AsyncMock(return_value=SimpleNamespace(files=[])),
    )
    monkeypatch.setattr("app.services.torrent_inspect.maybe_inspect_torrent", _inspect)
    monkeypatch.setattr(fs, "fetch_and_link_metadata", _link)

    missing_id, manual_id = missing.id, manual.id
    for resource_id in (missing_id, manual_id):
        await fs._process_resource_metadata(
            resource_id, sample_channel.id, MetadataConcurrency(1), force_refresh=True
        )

    db_session.expire_all()
    missing_row = await db_session.get(FileResource, missing_id)
    manual_row = await db_session.get(FileResource, manual_id)
    assert missing_row.subtitle_group == "LoliHouse"
    assert missing_row.subtitle_groups == ["LoliHouse"]
    assert missing_row.subtitle_groups_source == "heuristic"
    assert manual_row.subtitle_group == "ManualGroup"
    assert manual_row.subtitle_groups == ["ManualGroup"]
    assert manual_row.subtitle_groups_source == "manual"


async def test_nn_mm_title_records_absolute_episode(
    db_session, channel, fake_queue,
):
    entries = [_entry("gnnmm", "[G] Show - 13(85) [1080p]", enclosures=[
        {"url": "magnet:?xt=urn:btih:nnmm"},
    ])]
    feed = _mock_feed(entries)
    from sqlalchemy import select
    with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
         patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
        await fs.fetch_channel_resources(channel, db_session)

    row = (await db_session.execute(
        select(FileResource).where(FileResource.guid == "gnnmm")
    )).scalar_one()
    assert row.episode == 13
    assert row.absolute_episode == 85
    assert row.episode_confidence == "reconciled"


async def test_backfill_phase_exception_is_swallowed(db_session, channel, fake_queue):
    feed = _mock_feed([])
    with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
         patch("app.services.fetch_service._backfill_unmatched_resources",
               new_callable=AsyncMock, side_effect=RuntimeError("backfill down")):
        res = await fs.fetch_channel_resources(channel, db_session)
    assert res["backfilled_count"] == 0
    assert channel.last_fetch_status == "success"


async def test_global_backfill_empty_returns_zero(db_session):
    assert await fs.backfill_unmatched_resources_global(db_session) == 0


async def test_reconcile_stale_raw_episodes_empty_returns_zero(db_session):
    assert await fs.reconcile_stale_raw_episodes(db_session) == 0
    assert await fs.reconcile_stale_raw_episodes(db_session, return_resource_ids=True) == []


@pytest.mark.parametrize("phase", ["entry", "published"])
async def test_reconcile_loss_preserves_episode_and_publications(db_session, channel, monkeypatch, phase):
    from sqlalchemy import func, select

    from app.database import async_session_factory, committed_session
    from app.models.resource_publication import ResourcePublication
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.services import resource_publication, task_queue
    from app.services.publication_migration import bootstrap_publications

    collection = WorkCollection(title_cn="Synthetic history")
    db_session.add(collection)
    await db_session.flush()
    series = TVSeries(title_cn="Synthetic history", collection_id=collection.id,
                      season_number=4, number_of_episodes=24)
    db_session.add(series)
    await db_session.flush()
    for guid, absolute, confidence in (("anchor", 89, "manual"), ("target", 90, "raw")):
        row = FileResource(channel_id=channel.id, guid=guid, title_raw="[G] Synthetic S4 - 18",
                           torrent_url="magnet:?xt=synthetic", series_id=series.id, season=4,
                           episode=18, absolute_episode=absolute, episode_confidence=confidence,
                           subtitle_group="GROUP")
        db_session.add(row)
    await db_session.flush()
    target_id = row.id
    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()
    before = await db_session.scalar(select(func.count()).select_from(ResourcePublication))
    expired = phase == "entry"
    original = resource_publication.publish_resource

    async def publish(*args, **kwargs):
        nonlocal expired
        result = await original(*args, **kwargs)
        expired = True
        return result

    async def guard():
        if expired:
            raise task_queue.ExecutionOwnershipLostError("reconciliation expired")

    monkeypatch.setattr(resource_publication, "publish_resource", publish)
    monkeypatch.setattr(task_queue, "require_execution_ownership", guard)
    with pytest.raises(task_queue.ExecutionOwnershipLostError):
        async with committed_session() as working:
            await fs.reconcile_stale_raw_episodes(working)
    async with async_session_factory() as observer:
        saved = await observer.get(FileResource, target_id)
        assert (saved.episode, saved.episode_confidence, saved.absolute_episode) == (18, "raw", 90)
        assert await observer.scalar(select(func.count()).select_from(ResourcePublication)) == before


async def test_reconcile_stale_history_backed_path(db_session, channel):
    """A manual same-group sibling anchors the numbering convention: the
    stale target is reconciled via history (not arithmetic)."""
    from app.models.series import TVSeries

    series = TVSeries(
        id=_uuid(), title_cn="History Show",
        seasons=[{"season_number": 4, "episode_count": 24}],
    )
    db_session.add(series)
    await db_session.flush()

    manual = FileResource(
        id=_uuid(), channel_id=channel.id, guid="hist-manual",
        title_raw="[G] History S4 - 18", torrent_url="magnet:?xt=urn:btih:h1",
        series_id=series.id, season=4, episode=18, absolute_episode=89,
        episode_confidence="manual", subtitle_group="GROUP",
    )
    target = FileResource(
        id=_uuid(), channel_id=channel.id, guid="hist-target",
        title_raw="[G] History S4 - 18", torrent_url="magnet:?xt=urn:btih:h2",
        series_id=series.id, season=4, episode=18, absolute_episode=90,
        episode_confidence="raw", subtitle_group="GROUP",
    )
    db_session.add_all([manual, target])
    await db_session.flush()
    from app.services.publication_migration import bootstrap_publications

    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()

    changed = await fs.reconcile_stale_raw_episodes(db_session, return_resource_ids=True)
    assert target.id in changed
    await db_session.refresh(target)
    assert target.episode_confidence == "reconciled"


async def test_reconcile_restores_manual_absolute_from_title_and_heals(db_session, channel):
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection

    collection = WorkCollection(id=_uuid(), title_cn="History Show")
    db_session.add(collection)
    await db_session.flush()
    series = TVSeries(
        id=_uuid(), title_cn="History Show", season_number=3,
        number_of_episodes=12, collection_id=collection.id,
    )
    db_session.add_all([
        TVSeries(title_cn="History Show", season_number=season, number_of_episodes=12,
                 collection_id=collection.id)
        for season in (1, 2)
    ] + [series])
    await db_session.flush()
    manual = FileResource(
        id=_uuid(), channel_id=channel.id, guid="audit-manual",
        title_raw="[G] History 第三季 - 27", torrent_url="magnet:?xt=urn:btih:audit1",
        series_id=series.id, season=3, episode=3, absolute_episode=None,
        episode_confidence="manual", subtitle_group="GROUP",
    )
    target = FileResource(
        id=_uuid(), channel_id=channel.id, guid="audit-target",
        title_raw="[G] History 第三季 - 28", torrent_url="magnet:?xt=urn:btih:audit2",
        series_id=series.id, season=3, episode=28, absolute_episode=None,
        episode_confidence="ambiguous", subtitle_group="GROUP",
    )
    db_session.add_all([manual, target])
    await db_session.flush()
    from app.services.publication_migration import bootstrap_publications

    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()

    changed = await fs.reconcile_stale_raw_episodes(db_session, return_resource_ids=True)

    assert changed == [target.id]
    await db_session.refresh(manual)
    await db_session.refresh(target)
    assert manual.absolute_episode == 27
    assert manual.episode == 3
    assert manual.episode_confidence == "manual"
    assert (target.episode, target.absolute_episode, target.episode_confidence) == (4, 28, "reconciled")


async def test_reconcile_uses_consistent_manual_offsets_when_counts_are_stale(db_session, channel):
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.services.publication_migration import bootstrap_publications

    collection = WorkCollection(id=_uuid(), title_cn="History Show")
    db_session.add(collection)
    await db_session.flush()
    series = TVSeries(
        id=_uuid(), title_cn="History Show", season_number=3,
        number_of_episodes=12, collection_id=collection.id,
    )
    db_session.add_all([
        TVSeries(title_cn="History Show", season_number=1, number_of_episodes=13,
                 collection_id=collection.id),
        TVSeries(title_cn="History Show", season_number=2, number_of_episodes=12,
                 collection_id=collection.id),
        series,
    ])
    await db_session.flush()
    first = FileResource(
        id=_uuid(), channel_id=channel.id, guid="stale-manual-26",
        title_raw="[G] History S03 - 26", torrent_url="magnet:?xt=urn:btih:stale26",
        series_id=series.id, season=3, episode=2, absolute_episode=None,
        episode_confidence="manual", subtitle_group="GROUP",
    )
    target = FileResource(
        id=_uuid(), channel_id=channel.id, guid="stale-target-28",
        title_raw="[G] History S03 - 28", torrent_url="magnet:?xt=urn:btih:stale28",
        series_id=series.id, season=3, episode=28, absolute_episode=None,
        episode_confidence="ambiguous", subtitle_group="GROUP",
    )
    db_session.add_all([first, target])
    await db_session.flush()
    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()

    assert await fs.reconcile_stale_raw_episodes(db_session) == 0
    await db_session.refresh(first)
    assert first.absolute_episode is None

    second = FileResource(
        id=_uuid(), channel_id=channel.id, guid="stale-manual-27",
        title_raw="[G] History S03 - 27", torrent_url="magnet:?xt=urn:btih:stale27",
        series_id=series.id, season=3, episode=3, absolute_episode=None,
        episode_confidence="manual", subtitle_group="GROUP",
    )
    db_session.add(second)
    await db_session.commit()
    changed = await fs.reconcile_stale_raw_episodes(db_session, return_resource_ids=True)

    assert changed == [target.id]
    await db_session.refresh(first)
    await db_session.refresh(second)
    await db_session.refresh(target)
    assert first.absolute_episode == 26
    assert second.absolute_episode == 27
    assert (target.episode, target.absolute_episode, target.episode_confidence) == (4, 28, "reconciled")


async def test_reconcile_does_not_turn_plain_episode_fix_into_absolute(db_session, channel):
    from app.models.series import TVSeries

    series = TVSeries(id=_uuid(), title_cn="History Show", season_number=3, number_of_episodes=12)
    db_session.add(series)
    await db_session.flush()
    manual = FileResource(
        id=_uuid(), channel_id=channel.id, guid="plain-manual",
        title_raw="[G] History S03 - 05", torrent_url="magnet:?xt=urn:btih:plain",
        series_id=series.id, season=3, episode=3, absolute_episode=None,
        episode_confidence="manual", subtitle_group="GROUP",
    )
    db_session.add(manual)
    await db_session.commit()

    assert await fs.reconcile_stale_raw_episodes(db_session) == 0
    await db_session.refresh(manual)
    assert manual.absolute_episode is None


async def test_reconcile_absolute_requires_complete_collection_counts(db_session, channel):
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection

    collection = WorkCollection(id=_uuid(), title_cn="History Show")
    db_session.add(collection)
    await db_session.flush()
    series = TVSeries(
        id=_uuid(), title_cn="History Show", season_number=3,
        number_of_episodes=12, collection_id=collection.id,
    )
    db_session.add_all([
        TVSeries(title_cn="History Show", season_number=1, number_of_episodes=12,
                 collection_id=collection.id),
        TVSeries(title_cn="History Show", season_number=2, number_of_episodes=None,
                 collection_id=collection.id),
        series,
    ])
    await db_session.flush()
    manual = FileResource(
        id=_uuid(), channel_id=channel.id, guid="incomplete-manual",
        title_raw="[G] History S03 - 27", torrent_url="magnet:?xt=urn:btih:incomplete",
        series_id=series.id, season=3, episode=3, absolute_episode=None,
        episode_confidence="manual", subtitle_group="GROUP",
    )
    db_session.add(manual)
    await db_session.commit()

    assert await fs.reconcile_stale_raw_episodes(db_session) == 0
    await db_session.refresh(manual)
    assert manual.absolute_episode is None


# ---------------------------------------------------------------------------
# _WORK_METADATA_LOCKS: bounded LRU registry
# ---------------------------------------------------------------------------


class TestWorkMetadataLocks:
    def setup_method(self):
        fs._WORK_METADATA_LOCKS.clear()

    def teardown_method(self):
        fs._WORK_METADATA_LOCKS.clear()

    def test_locks_registry_is_lru_bounded(self, monkeypatch):
        monkeypatch.setattr(fs, "_MAX_WORK_METADATA_LOCKS", 5)
        locks = [fs._work_metadata_lock(f"k{i}") for i in range(10)]
        assert len(fs._WORK_METADATA_LOCKS) == 5
        # Oldest keys evicted, newest retained with stable identity.
        assert "k0" not in fs._WORK_METADATA_LOCKS
        assert fs._work_metadata_lock("k9") is locks[9]
        assert fs._work_metadata_lock("k5") is locks[5]

    async def test_held_lock_is_never_evicted(self, monkeypatch):
        monkeypatch.setattr(fs, "_MAX_WORK_METADATA_LOCKS", 3)
        held = fs._work_metadata_lock("held")
        await held.acquire()
        try:
            for i in range(10):
                fs._work_metadata_lock(f"k{i}")
            # Evicting a held lock would split its critical section.
            assert fs._WORK_METADATA_LOCKS.get("held") is held
        finally:
            held.release()

    def test_same_key_returns_same_lock_while_retained(self):
        first = fs._work_metadata_lock("same")
        assert fs._work_metadata_lock("same") is first


# ---------------------------------------------------------------------------
# fetch_channel_resources: batched GUID snapshot + per-entry IntegrityError
# ---------------------------------------------------------------------------


class TestFetchGuidSnapshot:
    async def test_guid_lookup_is_chunked_and_dedup_unchanged(
        self, db_session, channel, fake_queue, monkeypatch
    ):
        """The dedup snapshot only loads GUIDs carried by this batch (IN query
        chunked under the host-variable limit); dedup semantics are unchanged."""
        monkeypatch.setattr(fs, "_GUID_LOOKUP_CHUNK", 2)
        db_session.add(FileResource(
            id=_uuid(), channel_id=channel.id, guid="pre-existing",
            title_raw="old", torrent_url="magnet:?xt=urn:btih:old",
        ))
        await db_session.commit()

        entries = [
            _entry(f"gc{i}", f"[G] Show - {i:02d}", enclosures=[
                {"url": f"magnet:?xt=urn:btih:gc{i}"},
            ])
            for i in range(5)
        ]
        # Duplicate of a pre-existing row is still skipped via the IN lookup.
        entries.append(_entry("pre-existing", "[G] Show - 00", enclosures=[
            {"url": "magnet:?xt=urn:btih:dup"},
        ]))
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            res = await fs.fetch_channel_resources(channel, db_session)

        assert res["new_count"] == 5
        from sqlalchemy import func, select
        count = (await db_session.execute(
            select(func.count()).select_from(FileResource).where(
                FileResource.channel_id == channel.id
            )
        )).scalar_one()
        assert count == 6  # 5 new + the pre-existing row


class TestFetchIntegrityError:
    async def test_concurrent_guid_insert_skips_entry_and_continues(
        self, db_session, channel, fake_queue, monkeypatch
    ):
        """A concurrent writer storing the same (channel, guid) between the
        dedup snapshot and the insert must not abort the fetch job: that entry
        is treated as already-known and the remaining entries are stored."""
        from sqlalchemy import select

        import app.services.subtitle_groups as sg_mod
        from app.database import async_session_factory

        real_resolve = sg_mod.resolve_subtitle_groups
        raced = False

        async def resolve_with_race(db, value):
            nonlocal raced
            if not raced:
                raced = True
                # Simulate a concurrent fetch process inserting the same
                # (channel, guid) after this job's dedup snapshot.
                async with async_session_factory() as other:
                    other.add(FileResource(
                        id=_uuid(), channel_id=channel.id, guid="race",
                        title_raw="concurrent", torrent_url="magnet:?xt=urn:btih:race",
                    ))
                    await other.commit()
            return await real_resolve(db, value)

        monkeypatch.setattr(sg_mod, "resolve_subtitle_groups", resolve_with_race)
        # Deterministic subtitle_group so resolve_subtitle_groups runs for
        # every entry (the race hook lives there — after the snapshot, before
        # the insert).
        monkeypatch.setattr(fs, "parse_entry", lambda *a, **kw: {"subtitle_group": "G"})

        entries = [
            _entry("race", "[G] Show - 01 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:race-new"},
            ]),
            _entry("after", "[G] Show - 02 [1080p]", enclosures=[
                {"url": "magnet:?xt=urn:btih:after"},
            ]),
        ]
        feed = _mock_feed(entries)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            res = await fs.fetch_channel_resources(channel, db_session)

        assert raced
        # The raced entry folded into the concurrent row; the later entry was
        # still processed.
        assert res["new_count"] == 1
        assert channel.last_fetch_status == "success"
        guids = set((await db_session.execute(
            select(FileResource.guid).where(FileResource.channel_id == channel.id)
        )).scalars().all())
        assert guids == {"race", "after"}

    async def test_non_guid_integrity_error_still_raises(
        self, db_session, channel, fake_queue, monkeypatch
    ):
        """Only the (channel, guid) unique conflict is absorbed; other
        integrity failures still abort the job."""
        from sqlalchemy.exc import IntegrityError

        monkeypatch.setattr(fs, "parse_entry", lambda *a, **kw: {})
        entries = [_entry("g-boom", "[G] Show - 01", enclosures=[
            {"url": "magnet:?xt=urn:btih:boom"},
        ])]
        feed = _mock_feed(entries)

        async def flush_boom(*a, **kw):
            raise IntegrityError("INSERT", {}, Exception("FOREIGN KEY constraint failed"))

        monkeypatch.setattr(db_session, "flush", flush_boom)
        with patch("app.services.fetch_service._parse_feed_sync", return_value=feed), \
             patch("app.services.fetch_service.fetch_and_link_metadata", new_callable=AsyncMock):
            with pytest.raises(IntegrityError):
                await fs.fetch_channel_resources(channel, db_session)


async def test_reconcile_uses_collection_counts_when_season_is_known(db_session, channel):
    from app.models.series import TVSeries
    from app.models.work_collection import WorkCollection
    from app.services.publication_migration import bootstrap_publications

    collection = WorkCollection(id=_uuid(), title_cn="Hotel")
    db_session.add(collection)
    await db_session.flush()
    first = TVSeries(
        id=_uuid(), title_cn="Hotel", season_number=1,
        number_of_episodes=13, collection_id=collection.id,
    )
    second = TVSeries(
        id=_uuid(), title_cn="Hotel", season_number=2,
        number_of_episodes=13, collection_id=collection.id,
    )
    target = FileResource(
        id=_uuid(), channel_id=channel.id, guid="hotel-absolute-18",
        title_raw="[G] Hotel S02 - 18", torrent_url="magnet:?xt=urn:btih:hotel18",
        series_id=second.id, season=2, episode=18, absolute_episode=18,
        episode_confidence="ambiguous",
    )
    db_session.add_all([first, second, target])
    await db_session.flush()
    await bootstrap_publications(db_session, writers_stopped=True)
    await db_session.commit()

    changed = await fs.reconcile_stale_raw_episodes(db_session, return_resource_ids=True)

    assert changed == [target.id]
    assert target.series_id == second.id
    assert (target.season, target.episode, target.absolute_episode) == (2, 5, 18)
    assert target.episode_confidence == "reconciled"
