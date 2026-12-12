"""API tests for FileResource endpoints."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest


def _uuid():
    return str(uuid.uuid4())


async def _make_resource(db_session_factory, channel_id, **overrides):
    from app.models.file_resource import FileResource
    rid = overrides.pop("id", _uuid())
    defaults = dict(
        id=rid,
        channel_id=channel_id,
        guid=_uuid(),
        title_raw="[Group] Show - 01 [1080p]",
        torrent_url="magnet:?xt=urn:btih:abc",
        search_title="Show",
        parsed_at=datetime.now(UTC),
    )
    defaults.update(overrides)
    async with db_session_factory() as s:
        r = FileResource(**defaults)
        s.add(r)
        await s.commit()
    return rid


class TestResourceList:
    async def test_list_resources(self, client, sample_channel, db_session_factory):
        await _make_resource(db_session_factory, sample_channel.id, title_raw="R1")
        res = await client.get(f"/api/v1/channels/{sample_channel.id}/resources")
        assert res.status_code == 200
        assert res.json()["meta"]["total"] >= 1
        # API timestamps keep the project-wide ISO 8601 UTC contract.
        assert res.json()["data"][0]["created_at"].endswith("Z")

    async def test_list_grouped(self, client, sample_channel, db_session_factory):
        await _make_resource(db_session_factory, sample_channel.id, title_raw="R-group")
        res = await client.get(f"/api/v1/channels/{sample_channel.id}/resources?grouped=true")
        assert res.status_code == 200
        assert "groups" in res.json()["data"]
        groups = res.json()["data"]["groups"]
        assert any(g["type"] == "unknown" for g in groups)

    async def test_keyword_search_matches_resource_text_and_tokens(
        self, client, sample_channel, db_session_factory
    ):
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="[LoliHouse] Fate/Zero - 01 [1080p]",
            resolution="1080p",
        )
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="[Other] Unrelated Show - 02 [720p]",
            resolution="720p",
        )
        base = f"/api/v1/channels/{sample_channel.id}/resources"
        # Case-insensitive substring over the raw title.
        r = (await client.get(f"{base}?q=FATE")).json()
        assert r["meta"]["total"] == 1
        assert "Fate/Zero" in r["data"][0]["title_raw"]
        # Multi-token query is AND-ed across resource fields.
        r = (await client.get(f"{base}?q=fate 1080P")).json()
        assert r["meta"]["total"] == 1
        # No match -> empty page, not the unfiltered list.
        r = (await client.get(f"{base}?q=does-not-exist")).json()
        assert r["meta"]["total"] == 0
        assert r["data"] == []

    async def test_keyword_search_matches_linked_work_title_via_fts(
        self, client, sample_channel, db_session_factory
    ):
        sid = _uuid()
        async with db_session_factory() as s:
            from app.models.series import TVSeries

            s.add(TVSeries(
                id=sid, title_cn="葬送的芙莉莲", title_en="Frieren",
                original_title="Sousou no Frieren", content_type="tv", season_number=1,
            ))
            await s.commit()
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="[Group] Some Release - 03 [1080p]", series_id=sid,
        )
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="[Group] Another Release - 04 [1080p]",
        )
        base = f"/api/v1/channels/{sample_channel.id}/resources"
        r = (await client.get(f"{base}?q=芙莉莲")).json()
        assert r["meta"]["total"] == 1
        assert r["data"][0]["series_id"] == sid
        r = (await client.get(f"{base}?q=Frieren")).json()
        assert r["meta"]["total"] == 1
        assert r["data"][0]["series_id"] == sid

    async def test_field_filters_apply_before_pagination(
        self, client, sample_channel, db_session_factory
    ):
        import json as _json

        for idx in range(3):
            await _make_resource(
                db_session_factory, sample_channel.id,
                title_raw=f"1080-{idx}", resolution="1080p", season=1,
                title_year=2024,
            )
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="720-only", resolution="720p", season=2, title_year=2020,
        )
        base = f"/api/v1/channels/{sample_channel.id}/resources"
        filters = _json.dumps([
            {"field": "resolution", "operator": "eq", "value": "1080P"},
            {"field": "title_year", "operator": "gte", "value": 2023},
        ])
        r = (await client.get(f"{base}?filters={filters}&page=1&page_size=2")).json()
        assert r["meta"]["total"] == 3
        assert len(r["data"]) == 2
        assert {item["resolution"] for item in r["data"]} == {"1080p"}

        filters = _json.dumps([
            {"field": "season", "operator": "in", "value": [2]},
        ])
        r = (await client.get(f"{base}?filters={filters}")).json()
        assert r["meta"]["total"] == 1
        assert r["data"][0]["title_raw"] == "720-only"

        filters = _json.dumps([
            {"field": "subtitle_group", "operator": "is_empty"},
        ])
        r = (await client.get(f"{base}?filters={filters}")).json()
        assert r["meta"]["total"] == 4

    async def test_grouped_search_filters_groups_and_total(
        self, client, sample_channel, db_session_factory
    ):
        sid = _uuid()
        other_sid = _uuid()
        async with db_session_factory() as s:
            from app.models.series import TVSeries

            s.add_all([
                TVSeries(id=sid, title_cn="目标作品", content_type="tv", season_number=1),
                TVSeries(id=other_sid, title_cn="其他作品", content_type="tv", season_number=1),
            ])
            await s.commit()
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="[G] 目标作品 - 01 [1080p]", series_id=sid,
        )
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="[G] 其他作品 - 01 [1080p]", series_id=other_sid,
        )
        r = await client.get(
            f"/api/v1/channels/{sample_channel.id}/resources?grouped=true&matched=true&q=目标"
        )
        payload = r.json()
        assert payload["meta"]["total"] == 1
        groups = payload["data"]["groups"]
        assert len(groups) == 1
        assert groups[0]["id"] == sid
        assert len(groups[0]["resources"]) == 1

    async def test_invalid_filters_return_422(self, client, sample_channel):
        base = f"/api/v1/channels/{sample_channel.id}/resources"
        for raw in (
            "not-json",
            '{"field": "resolution"}',
            '[{"field": "nope", "operator": "eq", "value": "x"}]',
            '[{"field": "resolution", "operator": "eq", "value": ""}]',
            '[{"field": "season", "operator": "gt"}]',
        ):
            r = await client.get(f"{base}?filters={raw}")
            assert r.status_code == 422, raw
            assert r.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_list_marks_resources_with_any_download_task(
        self, client, sample_channel, sample_downloader, db_session_factory
    ):
        from app.models.download_task import DownloadTask

        with_task = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="task-created"
        )
        without_task = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="no-task"
        )
        async with db_session_factory() as session:
            session.add(DownloadTask(
                id=_uuid(), agent_id=None, file_resource_id=with_task,
                downloader_id=sample_downloader.id, download_dir="/d",
                status="pending",
            ))
            await session.commit()

        for suffix in ("", "?grouped=true"):
            response = await client.get(
                f"/api/v1/channels/{sample_channel.id}/resources{suffix}"
            )
            assert response.status_code == 200
            payload = response.json()["data"]
            items = payload["groups"] if isinstance(payload, dict) else payload
            resources = [
                resource
                for item in items
                for resource in (item.get("resources", []) if isinstance(item, dict) else [])
            ] if suffix else items
            by_id = {resource["id"]: resource for resource in resources}
            assert by_id[with_task]["has_download_task"] is True
            assert by_id[with_task]["download_status"] == "pending"
            assert by_id[with_task]["pending_decision"] is False
            assert by_id[without_task]["has_download_task"] is False
            assert by_id[without_task]["download_status"] is None

    async def test_list_reports_latest_task_status_and_pending_decision(
        self, client, sample_channel, sample_downloader, db_session_factory
    ):
        """With multiple tasks the latest one wins; pending-decision
        candidates of the channel's agents are flagged."""
        from datetime import UTC, datetime, timedelta

        from app.models.agent import Agent
        from app.models.download_task import DownloadTask
        from app.models.movie import Movie
        from app.models.pending_decision import PendingDecision
        from app.services.decision_store import choice_identity

        multi = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="multi-task"
        )
        movie_id = _uuid()
        async with db_session_factory() as session:
            session.add(Movie(id=movie_id, title_cn="Synthetic resource-list choice"))
            await session.commit()
        candidate = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="pd-candidate", movie_id=movie_id
        )
        alternative = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="pd-alternative", movie_id=movie_id
        )
        key, scope = choice_identity("movie", movie_id, None, None)
        now = datetime.now(UTC)
        agent_id = _uuid()
        async with db_session_factory() as session:
            session.add_all([
                DownloadTask(
                    id=_uuid(), agent_id=None, file_resource_id=multi,
                    downloader_id=sample_downloader.id, download_dir="/d",
                    status="cancelled", created_at=now - timedelta(days=1),
                ),
                DownloadTask(
                    id=_uuid(), agent_id=None, file_resource_id=multi,
                    downloader_id=sample_downloader.id, download_dir="/d",
                    status="completed", created_at=now,
                ),
                Agent(
                    id=agent_id, name="A", channel_id=sample_channel.id,
                    downloader_id=sample_downloader.id,
                ),
            ])
            await session.commit()
        async with db_session_factory() as session:
            session.add(PendingDecision(
                agent_id=agent_id, status="pending",
                movie_id=movie_id, decision_key=key, decision_scope=scope,
                candidates=[candidate, alternative], reason="冲突",
            ))
            await session.commit()

        res = await client.get(f"/api/v1/channels/{sample_channel.id}/resources")
        assert res.status_code == 200
        by_id = {r["id"]: r for r in res.json()["data"]}
        assert by_id[multi]["download_status"] == "completed"
        assert by_id[candidate]["download_status"] is None
        assert by_id[candidate]["pending_decision"] is True
        assert by_id[alternative]["pending_decision"] is True
        assert by_id[multi]["pending_decision"] is False

    async def test_list_effective_status_distinguishes_organized_cancel(
        self, client, sample_channel, sample_downloader, db_session_factory
    ):
        """Organize cleanup flips completed tasks to cancelled — the effective
        status must follow completed_at and the organize plan, not the raw
        status."""
        from datetime import UTC, datetime

        from app.models.download_notification import DownloadNotification
        from app.models.download_task import DownloadTask
        from app.models.organize_plan import OrganizePlan

        organized = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="organized"
        )
        completed_no_plan = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="completed-no-plan"
        )
        genuine_cancel = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="genuine-cancel"
        )
        now = datetime.now(UTC)
        organized_task_id = _uuid()
        async with db_session_factory() as session:
            session.add_all([
                # completed, organized (move), then cleanup flipped cancelled
                DownloadTask(
                    id=organized_task_id, agent_id=None,
                    file_resource_id=organized,
                    downloader_id=sample_downloader.id, download_dir="/d",
                    status="cancelled", completed_at=now, created_at=now,
                ),
                # completed, cleanup flipped cancelled, plan failed/absent
                DownloadTask(
                    id=_uuid(), agent_id=None, file_resource_id=completed_no_plan,
                    downloader_id=sample_downloader.id, download_dir="/d",
                    status="cancelled", completed_at=now, created_at=now,
                ),
                # never completed — a real cancellation
                DownloadTask(
                    id=_uuid(), agent_id=None, file_resource_id=genuine_cancel,
                    downloader_id=sample_downloader.id, download_dir="/d",
                    status="cancelled", created_at=now,
                ),
            ])
            await session.commit()
        async with db_session_factory() as session:
            notification = DownloadNotification(
                id=_uuid(), download_task_id=organized_task_id, payload={},
            )
            session.add(notification)
            await session.flush()
            session.add(OrganizePlan(
                id=_uuid(), notification_id=notification.id,
                status="done", payload={},
            ))
            await session.commit()

        res = await client.get(f"/api/v1/channels/{sample_channel.id}/resources")
        assert res.status_code == 200
        by_id = {r["id"]: r for r in res.json()["data"]}
        assert by_id[organized]["download_status"] == "organized"
        assert by_id[completed_no_plan]["download_status"] == "completed"
        assert by_id[genuine_cancel]["download_status"] == "cancelled"

    async def test_get_resource(self, client, sample_channel, db_session_factory):
        rid = await _make_resource(db_session_factory, sample_channel.id, title_raw="Rget")
        res = await client.get(f"/api/v1/resources/{rid}")
        assert res.status_code == 200
        assert res.json()["data"]["id"] == rid

    async def test_get_resource_loads_assignment_works_without_other_links(
        self, client, sample_channel, db_session_factory,
    ):
        from app.models.movie import Movie
        from app.models.resource_file_assignment import ResourceFileAssignment
        from app.models.series import TVSeries

        rid = await _make_resource(
            db_session_factory, sample_channel.id, is_batch=True,
        )
        sid, mid = _uuid(), _uuid()
        async with db_session_factory() as session:
            session.add_all([
                TVSeries(id=sid, title_cn="剧集", content_type="tv"),
                Movie(id=mid, title_cn="电影", content_type="movie"),
            ])
            await session.flush()
            session.add_all([
                ResourceFileAssignment(
                    resource_id=rid, series_id=sid, file_path="episode.mkv",
                ),
                ResourceFileAssignment(
                    resource_id=rid, movie_id=mid, file_path="movie.mkv",
                ),
            ])
            await session.commit()

        res = await client.get(f"/api/v1/resources/{rid}")

        assert res.status_code == 200, res.text[:500]
        assignments = res.json()["data"]["file_assignments"]
        assert {item["work_title"] for item in assignments} == {"剧集", "电影"}

    async def test_list_includes_work_collection(
        self, client, sample_channel, db_session_factory
    ):
        """The work-collection brief rides along on the nested series/movie
        (eager-loaded); serialization must not recurse on the
        collection.members backref."""
        from app.models.series import TVSeries
        from app.models.work_collection import WorkCollection

        async with db_session_factory() as s:
            coll = WorkCollection(
                title_cn="测试合集", external_source="tmdb_collection", external_id="1"
            )
            series = TVSeries(
                title_cn="剧集", external_id="tmdb:1", external_source="tmdb",
                collection=coll,
            )
            s.add_all([coll, series])
            await s.flush()
            sid = series.id
            await s.commit()
        await _make_resource(
            db_session_factory, sample_channel.id, title_raw="R-coll", series_id=sid
        )
        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/resources?matched=true"
        )
        assert res.status_code == 200, res.text[:500]
        data = res.json()["data"]
        items = data["groups"] if isinstance(data, dict) else data
        item = items[0]
        if "resources" in item:
            item = item["resources"][0]
        assert item["series"]["collection"]["title_cn"] == "测试合集"

    async def test_get_resource_404(self, client):
        res = await client.get("/api/v1/resources/nope")
        assert res.status_code == 404

    async def test_list_resources_404(self, client):
        res = await client.get("/api/v1/channels/nope/resources")
        assert res.status_code == 404


class TestChannelFieldValues:
    """Autocomplete endpoint used by the Filter DSL editor."""

    async def test_top_string_values_by_frequency(
        self, client, sample_channel, db_session_factory,
    ):
        # Two 1080p rows + one 720p — expect 1080p first.
        for _ in range(2):
            await _make_resource(
                db_session_factory, sample_channel.id, resolution="1080p",
            )
        await _make_resource(
            db_session_factory, sample_channel.id, resolution="720p",
        )
        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/field-values"
            "?field=resolution"
        )
        assert res.status_code == 200
        values = res.json()["data"]
        assert values[0] == "1080p"
        assert set(values) == {"1080p", "720p"}

    async def test_prefix_filter(self, client, sample_channel, db_session_factory):
        await _make_resource(db_session_factory, sample_channel.id, resolution="1080p")
        await _make_resource(db_session_factory, sample_channel.id, resolution="2160p")
        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/field-values"
            "?field=resolution&q=10"
        )
        assert res.status_code == 200
        assert res.json()["data"] == ["1080p"]

    async def test_prefix_filter_escapes_like_wildcards(
        self, client, sample_channel, db_session_factory,
    ):
        """User input must be matched literally: % and _ are not wildcards."""
        await _make_resource(db_session_factory, sample_channel.id, resolution="1080p")
        await _make_resource(db_session_factory, sample_channel.id, resolution="10_0p")
        # A bare % would match everything if left unescaped.
        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/field-values"
            "?field=resolution&q=%25"  # q="%"
        )
        assert res.status_code == 200
        assert res.json()["data"] == []
        # A bare _ would match any single leading char if left unescaped.
        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/field-values"
            "?field=resolution&q=_"
        )
        assert res.status_code == 200
        assert res.json()["data"] == []
        # Literal underscore prefix still matches.
        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/field-values"
            "?field=resolution&q=10_"
        )
        assert res.status_code == 200
        assert res.json()["data"] == ["10_0p"]

    async def test_subtitle_langs_unnest(self, client, sample_channel, db_session_factory):
        await _make_resource(
            db_session_factory, sample_channel.id,
            subtitle_langs=["zh-CN", "zh-TW"],
        )
        await _make_resource(
            db_session_factory, sample_channel.id, subtitle_langs=["zh-CN", "ja"],
        )
        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/field-values"
            "?field=subtitle_langs"
        )
        assert res.status_code == 200
        values = res.json()["data"]
        # zh-CN appears twice → sorts first; the other tags follow.
        assert values[0] == "zh-CN"
        assert set(values) == {"zh-CN", "zh-TW", "ja"}

    async def test_unsupported_field_rejected(
        self, client, sample_channel, db_session_factory,
    ):
        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/field-values"
            "?field=file_size"
        )
        assert res.status_code == 422

    async def test_unknown_channel_404(self, client):
        res = await client.get(
            "/api/v1/channels/nope/field-values?field=resolution"
        )
        assert res.status_code == 404


class TestResourceMetadata:
    async def test_metadata_drawer_cannot_restore_a_disproved_film(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from app.models.channel import Channel
        from app.models.file_resource import FileResource
        from app.models.resource_file_assignment import ResourceFileAssignment

        rid = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="Example 2025 2160p",
            search_title="Example", title_year=2025, metadata_failure_type="not_found",
            file_assignments=[ResourceFileAssignment(file_path="Example.2025.mkv", source="auto")],
        )
        async with db_session_factory() as db:
            channel = await db.get(Channel, sample_channel.id)
            channel.metadata_agent_enabled = True
            await db.commit()
        search = AsyncMock(return_value=[{
            "content_type": "movie", "title_en": "Example", "release_date": "1999-07-28",
        }])
        monkeypatch.setattr("app.services.metadata_service.search_metadata_via_llm", search)
        result = await client.get(f"/api/v1/resources/{rid}/metadata")
        assert result.status_code == 200
        search.assert_awaited_once()
        assert result.json()["data"]["linked"] is None
        async with db_session_factory() as db:
            resource = await db.get(FileResource, rid)
            assert resource.movie_id is None and resource.metadata_failure_type == "not_found"

    async def test_metadata_404(self, client):
        res = await client.get("/api/v1/resources/nope/metadata")
        assert res.status_code == 404
        body = res.json()
        assert body["error"]["code"] == "NOT_FOUND"
        assert body["meta"] == {}

    async def test_metadata_500_hides_internal_error(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        monkeypatch.setattr(
            "app.api.v1.resources.fetch_and_link_metadata",
            AsyncMock(side_effect=RuntimeError("boom-details")),
        )
        res = await client.get(f"/api/v1/resources/{rid}/metadata")
        assert res.status_code == 500
        body = res.json()
        assert body["error"]["code"] == "INTERNAL_SERVER_ERROR"
        assert "boom-details" not in body["error"]["message"]
        assert body["meta"] == {}

    async def test_metadata_unlinked_triggers_match(self, client, sample_channel, db_session_factory):
        rid = await _make_resource(db_session_factory, sample_channel.id, title_raw="RAW-unlinked")
        res = await client.get(f"/api/v1/resources/{rid}/metadata")
        assert res.status_code == 200
        d = res.json()["data"]
        # Not linked because no matches and metadata_source=none
        assert d["series_id"] is None
        assert d["movie_id"] is None

    async def test_metadata_linked_returns_entity(self, client, sample_channel, db_session_factory):
        # create a series and link resource directly
        from app.models.series import TVSeries
        sid = _uuid()
        async with db_session_factory() as s:
            series = TVSeries(id=sid, title_cn="剧", title_en="LinkedShow", content_type="tv")
            s.add(series)
            await s.commit()
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="RAW-linked", series_id=sid, metadata_matched_at=datetime.now(UTC),
        )
        res = await client.get(f"/api/v1/resources/{rid}/metadata")
        assert res.status_code == 200
        assert res.json()["data"]["series_id"] == sid


@pytest.mark.skip(reason="resource-scoped metadata endpoints were replaced by the unified metadata/associations APIs")
class TestResourceSearchLink:
    async def test_search_404(self, client):
        res = await client.post("/api/v1/resources/nope/metadata/search",
                                json={"search_title": "x", "content_type": "tv"})
        assert res.status_code == 404

    async def test_search_returns_results(self, client, sample_channel, db_session_factory):
        rid = await _make_resource(db_session_factory, sample_channel.id, title_raw="RAW-s")
        fake = [{"content_type": "tv", "title_cn": "候选", "title_en": "Cand",
                 "original_title": "Cand", "external_id": "cid",
                 "external_source": "llm_search", "description": "d", "poster_url": None}]
        with patch(
            "app.services.metadata_service.search_metadata_via_llm",
            new_callable=AsyncMock, return_value=fake,
        ):
            res = await client.post(f"/api/v1/resources/{rid}/metadata/search",
                                    json={"search_title": "unk", "content_type": "tv"})
        assert res.status_code == 200
        assert len(res.json()["data"]["results"]) == 1

    async def test_search_result_none_genre_coerced(self, client, sample_channel, db_session_factory):
        """LLM 候选 genre=None（未提供）不再 500，响应统一为空列表。"""
        rid = await _make_resource(db_session_factory, sample_channel.id, title_raw="RAW-g")
        fake = [{"content_type": "tv", "title_cn": "猫与龙", "genre": None}]
        with patch(
            "app.services.metadata_service.search_metadata_via_llm",
            new_callable=AsyncMock, return_value=fake,
        ):
            res = await client.post(f"/api/v1/resources/{rid}/metadata/search",
                                    json={"search_title": "猫与龙", "content_type": "tv"})
        assert res.status_code == 200
        assert res.json()["data"]["results"][0]["genre"] == []

    async def test_search_forwards_source_and_fallback_sites(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="RAW-source",
        )
        with patch(
            "app.services.metadata_service.search_metadata_via_llm",
            new_callable=AsyncMock,
            return_value=[],
        ) as search:
            res = await client.post(
                f"/api/v1/resources/{rid}/metadata/search",
                json={
                    "search_title": "Someya-san",
                    "content_type": "tv",
                    "data_source_type": "bangumi",
                    "fallback_sources": ["bangumi", "anilist"],
                },
            )
        assert res.status_code == 200
        search.assert_awaited_once_with(
            "Someya-san", "bangumi", ["bangumi", "anilist"]
        )

    async def test_search_llm_error_returns_502(self, client, sample_channel, db_session_factory):
        rid = await _make_resource(db_session_factory, sample_channel.id, title_raw="RAW-e")
        with patch(
            "app.services.metadata_service.search_metadata_via_llm",
            new_callable=AsyncMock, side_effect=RuntimeError("LLM fail"),
        ):
            res = await client.post(f"/api/v1/resources/{rid}/metadata/search",
                                    json={"search_title": "x", "content_type": "tv"})
        assert res.status_code == 502

    async def test_link_creates_series(self, client, sample_channel, db_session_factory):
        rid = await _make_resource(db_session_factory, sample_channel.id, title_raw="RAW-link")
        sel = {
            "content_type": "tv",
            "title_cn": "新剧", "title_en": "New Show", "original_title": "New Show",
            "external_id": "ext-new", "external_source": "manual",
        }
        with patch(
            "app.services.metadata_service.download_and_cache_poster",
            new_callable=AsyncMock, return_value=None,
        ):
            res = await client.put(f"/api/v1/resources/{rid}/metadata/link",
                                   json={"selected_result": sel})
        assert res.status_code == 200
        assert res.json()["data"]["series_id"] is not None

    async def test_link_404(self, client):
        res = await client.put("/api/v1/resources/nope/metadata/link",
                               json={"selected_result": {"content_type": "tv", "external_id": "x"}})
        assert res.status_code == 404

    async def test_link_movie_clears_ambiguous(
        self, client, sample_channel, db_session_factory
    ):
        """Relinking an ambiguous resource to a movie settles the episode/
        season question — a movie carries no episode number."""
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            season=None, episode=5, episode_confidence="ambiguous",
        )
        sel = {
            "content_type": "movie",
            "title_cn": "电影", "title_en": "Film", "original_title": "Film",
            "external_id": "ext-movie", "external_source": "manual",
        }
        with patch(
            "app.services.metadata_service.download_and_cache_poster",
            new_callable=AsyncMock, return_value=None,
        ):
            res = await client.put(f"/api/v1/resources/{rid}/metadata/link",
                                   json={"selected_result": sel})
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["movie_id"] is not None
        assert d["series_id"] is None
        assert d["episode_confidence"] is None


class TestEpisodeCorrection:
    """PATCH /resources/{id}/episode — user manually confirms the per-season
    episode number for ambiguous / reconciled resources."""

    async def test_marks_manual_and_preserves_absolute(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            episode=200, absolute_episode=200, episode_confidence="ambiguous",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode",
            json={"episode": 13, "absolute_episode": 85},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["episode"] == 13
        assert body["absolute_episode"] == 85
        assert body["episode_confidence"] == "manual"

    async def test_preserves_prior_absolute_when_omitted(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            episode=200, absolute_episode=200, episode_confidence="ambiguous",
        )
        # User only wants to change the per-season episode; leave absolute alone.
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode",
            json={"episode": 13},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["episode"] == 13
        assert body["absolute_episode"] == 200  # untouched
        assert body["episode_confidence"] == "manual"

    async def test_updates_season_when_provided(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            season=1, episode=3, episode_confidence="ambiguous",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode",
            json={"episode": 5, "season": 2},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["episode"] == 5
        assert body["season"] == 2
        assert body["episode_confidence"] == "manual"

    async def test_preserves_prior_season_when_omitted(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            season=3, episode=10, episode_confidence="ambiguous",
        )
        # User only corrects the episode; season should be left untouched.
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode",
            json={"episode": 11},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["episode"] == 11
        assert body["season"] == 3  # untouched
        assert body["episode_confidence"] == "manual"

    async def test_404(self, client):
        res = await client.patch(
            "/api/v1/resources/nope/episode",
            json={"episode": 5},
        )
        assert res.status_code == 404

    async def _make_series_with_seasons(self, db_session_factory):
        from app.models.series import TVSeries
        sid = _uuid()
        async with db_session_factory() as s:
            s.add(TVSeries(
                id=sid, title_cn="剧", title_en="Show", content_type="tv",
                number_of_seasons=4,
                seasons=[{"season_number": n, "episode_count": 24} for n in (1, 2, 3, 4)],
            ))
            await s.commit()
        return sid

    async def test_derives_season_from_absolute_when_omitted(
        self, client, sample_channel, db_session_factory,
    ):
        """absolute 89 + known per-season counts pins down S4E17 — the caller
        only confirmed the episode, so the season is derived."""
        sid = await self._make_series_with_seasons(db_session_factory)
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            series_id=sid, season=None, episode=89, absolute_episode=89,
            episode_confidence="ambiguous",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode",
            json={"episode": 17},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["season"] == 4
        assert body["episode"] == 17
        assert body["episode_confidence"] == "manual"

    async def test_explicit_season_wins_over_derivation(
        self, client, sample_channel, db_session_factory,
    ):
        sid = await self._make_series_with_seasons(db_session_factory)
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            series_id=sid, season=None, episode=89, absolute_episode=89,
            episode_confidence="ambiguous",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode",
            json={"episode": 17, "season": 2},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["season"] == 2  # explicit value wins; no derivation

    async def test_no_seasons_data_no_derivation(
        self, client, sample_channel, db_session_factory,
    ):
        """Series without per-season counts → nothing to derive from."""
        from app.models.series import TVSeries
        sid = _uuid()
        async with db_session_factory() as s:
            s.add(TVSeries(id=sid, title_cn="剧", title_en="Show", content_type="tv"))
            await s.commit()
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            series_id=sid, season=None, episode=89, absolute_episode=89,
            episode_confidence="ambiguous",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode",
            json={"episode": 17},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["season"] is None
        assert body["episode"] == 17
        assert body["episode_confidence"] == "manual"


class TestResourceMatchedFilter:
    """The channel page splits parsed/unparsed into tabs via the `matched` param."""

    async def test_matched_filter_splits_parsed_and_unparsed(self, client, sample_channel, db_session_factory):
        from app.models.series import TVSeries
        # Two unmatched + one matched (linked to a series)
        await _make_resource(db_session_factory, sample_channel.id, title_raw="U1")
        await _make_resource(db_session_factory, sample_channel.id, title_raw="U2")
        sid = _uuid()
        async with db_session_factory() as s:
            s.add(TVSeries(id=sid, title_cn="剧", title_en="Show", content_type="tv"))
            await s.commit()
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="M1", series_id=sid, metadata_matched_at=datetime.now(UTC),
        )
        base = f"/api/v1/channels/{sample_channel.id}/resources"

        # matched=true -> only the linked resource
        r = (await client.get(f"{base}?matched=true")).json()
        assert r["meta"]["total"] == 1
        assert r["data"][0]["title_raw"] == "M1"

        # matched=false -> only the two unmatched
        r = (await client.get(f"{base}?matched=false")).json()
        assert r["meta"]["total"] == 2
        assert {d["title_raw"] for d in r["data"]} == {"U1", "U2"}

        # default (no matched) -> all three
        r = (await client.get(base)).json()
        assert r["meta"]["total"] == 3

    async def test_matched_includes_collection_and_work_links(
        self, client, sample_channel, db_session_factory
    ):
        """Collection-only / multi-work packs are parsed even without a flat FK."""
        from app.models.resource_work_link import ResourceWorkLink
        from app.models.series import TVSeries
        from app.models.work_collection import WorkCollection

        cid, sid = _uuid(), _uuid()
        async with db_session_factory() as s:
            s.add(WorkCollection(id=cid, title_cn="合集"))
            s.add(TVSeries(id=sid, title_cn="剧", content_type="tv", season_number=1))
            await s.commit()
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="C1", collection_id=cid, is_batch=True,
            batch_scope="multi_season",
        )
        links_rid = await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="L1", is_batch=True, batch_scope="multi_season",
        )
        async with db_session_factory() as s:
            s.add(ResourceWorkLink(resource_id=links_rid, series_id=sid, source="manual"))
            await s.commit()
        await _make_resource(db_session_factory, sample_channel.id, title_raw="U1")
        base = f"/api/v1/channels/{sample_channel.id}/resources"

        r = (await client.get(f"{base}?matched=true")).json()
        assert r["meta"]["total"] == 2
        assert {d["title_raw"] for d in r["data"]} == {"C1", "L1"}

        r = (await client.get(f"{base}?matched=false")).json()
        assert r["meta"]["total"] == 1
        assert r["data"][0]["title_raw"] == "U1"

        # Grouped parsed view must keep them visible instead of dropping them.
        r = (await client.get(f"{base}?grouped=true&matched=true")).json()
        groups = r["data"]["groups"]
        assert {g["type"] for g in groups} == {"collection"}
        assert sum(len(g["resources"]) for g in groups) == 2

    async def test_matched_true_grouped_excludes_unknown(self, client, sample_channel, db_session_factory):
        from app.models.series import TVSeries
        await _make_resource(db_session_factory, sample_channel.id, title_raw="U1")  # unmatched
        sid = _uuid()
        async with db_session_factory() as s:
            s.add(TVSeries(id=sid, title_cn="剧", title_en="Show", content_type="tv"))
            await s.commit()
        await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="M1", series_id=sid, metadata_matched_at=datetime.now(UTC),
        )
        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/resources?grouped=true&matched=true"
        )
        groups = res.json()["data"]["groups"]
        types = {g["type"] for g in groups}
        assert types == {"series"}  # no "unknown" bucket when matched=true

    async def test_matched_false_paginates(self, client, sample_channel, db_session_factory):
        for i in range(3):
            await _make_resource(db_session_factory, sample_channel.id, title_raw=f"U{i}")
        base = f"/api/v1/channels/{sample_channel.id}/resources?matched=false"
        p1 = (await client.get(f"{base}&page=1&page_size=2")).json()
        assert p1["meta"]["total"] == 3
        assert len(p1["data"]) == 2
        p2 = (await client.get(f"{base}&page=2&page_size=2")).json()
        assert len(p2["data"]) == 1


# ---------------------------------------------------------------------------
# GET /resources/{id}/files
# ---------------------------------------------------------------------------

def _write_torrent(tmp_path, entries):
    """Build a multi-file .torrent from (path components, length) pairs."""
    import bencodepy

    p = tmp_path / "r.torrent"
    p.write_bytes(bencodepy.encode({
        b"info": {
            b"name": b"root",
            b"files": [
                {b"length": length, b"path": [c.encode() for c in parts]}
                for parts, length in entries
            ],
            b"piece length": 16384,
            b"pieces": b"x" * 20,
        }
    }))
    return str(p)


class TestResourceFiles:
    async def test_404(self, client):
        res = await client.get("/api/v1/resources/nope/files")
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "NOT_FOUND"

    async def test_torrent_cache_hit(
        self, client, sample_channel, db_session_factory, tmp_path,
    ):
        path = _write_torrent(tmp_path, [(["a.mkv"], 100), (["sub", "b.mkv"], 200)])
        rid = await _make_resource(
            db_session_factory, sample_channel.id, torrent_file=path,
        )
        res = await client.get(f"/api/v1/resources/{rid}/files")
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["source"] == "torrent_cache"
        assert d["files"] == [
            {"name": "a.mkv", "size": 100},
            {"name": "sub/b.mkv", "size": 200},
        ]

    async def test_torrent_fetch_live(
        self, client, sample_channel, db_session_factory, tmp_path,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            torrent_url="https://x/r.torrent",
        )
        path = _write_torrent(tmp_path, [(["c.mkv"], 300)])
        with patch(
            "app.services.resource_listing.fetch_torrent_file_detailed",
            new_callable=AsyncMock, return_value=path,
        ):
            res = await client.get(f"/api/v1/resources/{rid}/files")
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["source"] == "torrent_fetch"
        assert d["files"] == [{"name": "c.mkv", "size": 300}]
        # The freshly cached path is persisted back onto the resource.
        from app.models.file_resource import FileResource
        async with db_session_factory() as s:
            r = await s.get(FileResource, rid)
            assert r.torrent_file == path
            assert r.torrent_fetch_status == "done"
            assert r.torrent_fetch_attempts == 1
            assert r.torrent_fetch_attempt_id is not None
            assert r.torrent_fetch_error is None
            assert r.torrent_fetch_next_attempt_at is None

    async def test_downloader_fallback(
        self, client, sample_channel, sample_downloader, db_session_factory, monkeypatch,
    ):
        from types import SimpleNamespace

        from app.models.download_task import DownloadTask
        rid = await _make_resource(db_session_factory, sample_channel.id)  # magnet URL
        async with db_session_factory() as s:
            s.add(DownloadTask(
                id=_uuid(), file_resource_id=rid,
                downloader_id=sample_downloader.id, download_dir="/d",
                transmission_torrent_id=42, status="completed",
            ))
            await s.commit()
        fake_client = SimpleNamespace(
            get_torrent_files=AsyncMock(return_value={
                "name": "t",
                "files": [{"name": "root/x.mkv", "size": 5}],
            }),
        )
        monkeypatch.setattr(
            "app.clients.downloader.get_downloader_client", lambda d: fake_client,
        )
        res = await client.get(f"/api/v1/resources/{rid}/files")
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["source"] == "downloader"
        assert d["files"] == [{"name": "root/x.mkv", "size": 5}]

    async def test_downloader_rpc_failure_falls_through(
        self, client, sample_channel, sample_downloader, db_session_factory, monkeypatch,
    ):
        from types import SimpleNamespace

        from app.models.download_task import DownloadTask
        rid = await _make_resource(db_session_factory, sample_channel.id)
        async with db_session_factory() as s:
            s.add(DownloadTask(
                id=_uuid(), file_resource_id=rid,
                downloader_id=sample_downloader.id, download_dir="/d",
                transmission_torrent_id=42, status="completed",
            ))
            await s.commit()
        fake_client = SimpleNamespace(
            get_torrent_files=AsyncMock(side_effect=RuntimeError("rpc down")),
        )
        monkeypatch.setattr(
            "app.clients.downloader.get_downloader_client", lambda d: fake_client,
        )
        res = await client.get(f"/api/v1/resources/{rid}/files")
        assert res.status_code == 200
        # Magnet resource without a listing carries the resolve-state block.
        assert res.json()["data"] == {
            "files": [],
            "source": "none",
            "magnet_resolve": {
                "status": None, "error": None, "attempts": 0, "updated_at": None,
                "trackers": None,
            },
        }

    async def test_notification_snapshot_fallback(
        self, client, sample_channel, sample_downloader, db_session_factory,
    ):
        from app.models.download_notification import DownloadNotification
        from app.models.download_task import DownloadTask
        rid = await _make_resource(db_session_factory, sample_channel.id)
        task_id = _uuid()
        async with db_session_factory() as s:
            s.add(DownloadTask(
                id=task_id, file_resource_id=rid,
                downloader_id=sample_downloader.id, download_dir="/d",
                transmission_torrent_id=None, status="completed",
            ))
            s.add(DownloadNotification(
                id=_uuid(), agent_id=None, download_task_id=task_id,
                payload={"files": [{"name": "n.mkv", "size": 9}]},
            ))
            await s.commit()
        res = await client.get(f"/api/v1/resources/{rid}/files")
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["source"] == "notification"
        assert d["files"] == [{"name": "n.mkv", "size": 9}]

    async def test_none_when_no_source(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)  # magnet, no task
        res = await client.get(f"/api/v1/resources/{rid}/files")
        assert res.status_code == 200
        assert res.json()["data"] == {
            "files": [],
            "source": "none",
            "magnet_resolve": {
                "status": None, "error": None, "attempts": 0, "updated_at": None,
                "trackers": None,
            },
        }

    async def test_magnet_resolve_block_reflects_columns(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            magnet_resolve_status="failed", magnet_resolve_error="boom",
            magnet_resolve_attempts=2,
            magnet_resolve_trackers=["udp://tried:1/announce"],
        )
        res = await client.get(f"/api/v1/resources/{rid}/files")
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["files"] == [] and d["source"] == "none"
        assert d["magnet_resolve"] == {
            "status": "failed", "error": "boom", "attempts": 2, "updated_at": None,
            "trackers": ["udp://tried:1/announce"],
        }

    async def test_magnet_resolve_block_absent_when_listing_found(
        self, client, sample_channel, db_session_factory, tmp_path,
    ):
        path = _write_torrent(tmp_path, [(["a.mkv"], 100)])
        rid = await _make_resource(
            db_session_factory, sample_channel.id, torrent_file=path,
        )
        res = await client.get(f"/api/v1/resources/{rid}/files")
        assert res.status_code == 200
        assert res.json()["data"]["magnet_resolve"] is None


class TestMagnetResolve:
    """POST /resources/{id}/magnet-resolve — manual retry."""

    async def test_404(self, client):
        res = await client.post("/api/v1/resources/nope/magnet-resolve")
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "NOT_FOUND"

    async def test_422_for_non_magnet(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id, torrent_url="https://x/r.torrent",
        )
        res = await client.post(f"/api/v1/resources/{rid}/magnet-resolve")
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_409_while_running(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        monkeypatch.setattr("app.services.magnet_resolve.lt", object())
        rid = await _make_resource(
            db_session_factory, sample_channel.id, magnet_resolve_status="running",
        )
        res = await client.post(f"/api/v1/resources/{rid}/magnet-resolve")
        assert res.status_code == 409
        assert res.json()["error"]["code"] == "INVALID_STATE"

    async def test_422_when_libtorrent_unavailable(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        monkeypatch.setattr("app.services.magnet_resolve.lt", None)
        monkeypatch.setattr("app.services.magnet_resolve.settings.magnet_resolve_cache_mirrors", [])
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.post(f"/api/v1/resources/{rid}/magnet-resolve")
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_happy_path_resets_and_enqueues(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        monkeypatch.setattr("app.services.magnet_resolve.lt", object())
        enqueue = AsyncMock()
        monkeypatch.setattr("app.services.magnet_resolve.enqueue_resolution", enqueue)
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            magnet_resolve_status="failed", magnet_resolve_error="boom",
            magnet_resolve_attempts=3,
        )
        res = await client.post(f"/api/v1/resources/{rid}/magnet-resolve")
        assert res.status_code == 200
        d = res.json()["data"]["magnet_resolve"]
        assert d["status"] == "pending"
        assert d["error"] is None
        assert d["attempts"] == 0
        enqueue.assert_awaited_once_with(rid)
        from app.models.file_resource import FileResource
        async with db_session_factory() as s:
            r = await s.get(FileResource, rid)
            assert r.magnet_resolve_attempts == 0
            assert r.magnet_resolve_error is None

    async def test_custom_trackers_persisted_and_echoed(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        monkeypatch.setattr("app.services.magnet_resolve.lt", object())
        enqueue = AsyncMock()
        monkeypatch.setattr("app.services.magnet_resolve.enqueue_resolution", enqueue)
        rid = await _make_resource(
            db_session_factory, sample_channel.id, magnet_resolve_status="failed",
        )
        res = await client.post(
            f"/api/v1/resources/{rid}/magnet-resolve",
            json={"trackers": ["udp://tr.example:1337/announce"]},
        )
        assert res.status_code == 200
        d = res.json()["data"]["magnet_resolve"]
        assert d["trackers"] == ["udp://tr.example:1337/announce"]
        from app.models.file_resource import FileResource
        async with db_session_factory() as s:
            r = await s.get(FileResource, rid)
            assert r.magnet_resolve_trackers == ["udp://tr.example:1337/announce"]

    async def test_invalid_tracker_422_names_url(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        monkeypatch.setattr("app.services.magnet_resolve.lt", object())
        rid = await _make_resource(
            db_session_factory, sample_channel.id, magnet_resolve_status="failed",
        )
        res = await client.post(
            f"/api/v1/resources/{rid}/magnet-resolve",
            json={"trackers": ["ftp://bad/announce"]},
        )
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "VALIDATION_ERROR"
        assert "ftp://bad/announce" in res.json()["error"]["message"]

    async def test_omitted_body_clears_trackers(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        monkeypatch.setattr("app.services.magnet_resolve.lt", object())
        monkeypatch.setattr(
            "app.services.magnet_resolve.enqueue_resolution", AsyncMock()
        )
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            magnet_resolve_status="failed",
            magnet_resolve_trackers=["udp://old:1/announce"],
        )
        res = await client.post(f"/api/v1/resources/{rid}/magnet-resolve")
        assert res.status_code == 200
        assert res.json()["data"]["magnet_resolve"]["trackers"] is None
        from app.models.file_resource import FileResource
        async with db_session_factory() as s:
            r = await s.get(FileResource, rid)
            assert r.magnet_resolve_trackers is None


class TestReparseMetadata:
    """POST /resources/{id}/reparse-metadata — background metadata reparse."""

    @pytest.fixture(autouse=True)
    def _request_database(self, db_session_factory, monkeypatch):
        monkeypatch.setattr("app.database.async_session_factory", db_session_factory)

    async def test_404(self, client):
        res = await client.post("/api/v1/resources/nope/reparse-metadata")
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "NOT_FOUND"

    async def test_happy_path_ignores_and_enqueues(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        enqueue = AsyncMock(return_value={"job_id": "j1"})
        monkeypatch.setattr("app.services.task_queue.task_queue.enqueue", enqueue)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.post(f"/api/v1/resources/{rid}/reparse-metadata")
        assert res.status_code == 200
        assert res.json()["data"]["reparse"] == {"status": "pending"}
        from unittest.mock import ANY

        enqueue.assert_awaited_once_with(
            "reprocess_resource_metadata",
            f"reprocess-resource:{rid}",
            {"request_id": ANY, "resource_id": rid, "channel_id": sample_channel.id},
        )
        from app.models.file_resource import FileResource
        async with db_session_factory() as s:
            r = await s.get(FileResource, rid)
            assert r.confirmation_ignored_at is None
            from app.models.resource_reparse_request import ResourceReparseRequest

            assert await s.get(ResourceReparseRequest, enqueue.call_args.args[2]["request_id"])

    async def test_uses_live_queue_singleton(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        """Regression: the endpoint must read the live queue via its module.

        A stale ``from app.services.task_queue import task_queue`` binding
        enqueues into the never-started import-time MemoryQueue, so the job
        silently never runs. Replacing only the module attribute must be
        observed by the endpoint.
        """
        from types import SimpleNamespace

        import app.services.task_queue as tq_mod
        enqueue = AsyncMock(return_value={"job_id": "j1"})
        monkeypatch.setattr(tq_mod, "task_queue", SimpleNamespace(enqueue=enqueue))
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.post(f"/api/v1/resources/{rid}/reparse-metadata")
        assert res.status_code == 200
        enqueue.assert_awaited_once()

    async def test_409_when_job_active(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        enqueue = AsyncMock(return_value=None)
        monkeypatch.setattr("app.services.task_queue.task_queue.enqueue", enqueue)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.post(f"/api/v1/resources/{rid}/reparse-metadata")
        assert res.status_code == 200
        res = await client.post(f"/api/v1/resources/{rid}/reparse-metadata")
        assert res.status_code == 409
        assert res.json()["error"]["code"] == "ALREADY_RUNNING"


class TestParseCorrection:
    """PATCH /resources/{id} — manual correction of parsed fields."""

    async def test_single_to_batch_clears_episode_and_defaults_scope(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            episode=5, season=1, is_batch=False,
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}",
            json={"is_batch": True, "episode_start": 1, "episode_end": 12},
        )
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["is_batch"] is True
        assert d["episode"] is None
        assert d["batch_scope"] == "season"
        assert d["episode_start"] == 1
        assert d["episode_end"] == 12

    async def test_batch_to_single_clears_scope_and_range(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            is_batch=True, batch_scope="season",
            episode=None, episode_start=1, episode_end=12,
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}",
            json={"is_batch": False, "episode": 7},
        )
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["is_batch"] is False
        assert d["batch_scope"] is None
        assert d["episode_start"] is None
        assert d["episode_end"] is None
        assert d["episode"] == 7
        assert d["episode_confidence"] == "manual"

    async def test_explicit_episode_marks_manual(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            episode=200, episode_confidence="ambiguous",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"episode": 13},
        )
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["episode"] == 13
        assert d["episode_confidence"] == "manual"

    async def test_non_episode_fields_do_not_mark_manual(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id, is_batch=False,
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"is_batch": True},
        )
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["is_batch"] is True
        assert d["batch_scope"] == "season"
        assert d["episode_confidence"] is None

    async def test_batch_mark_clears_ambiguous(
        self, client, sample_channel, db_session_factory,
    ):
        """Marking an ambiguous resource as 合集 settles the episode/season
        question even when no episode field is sent — a batch bypasses
        per-episode flow, so the ambiguous flag would otherwise pin it on
        the dashboard 待确认 list forever."""
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            season=None, episode=None, episode_confidence="ambiguous",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"is_batch": True},
        )
        assert res.status_code == 200
        d = res.json()["data"]
        assert d["is_batch"] is True
        assert d["episode_confidence"] == "manual"

    async def test_explicit_batch_scope_wins_over_default(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.patch(
            f"/api/v1/resources/{rid}",
            json={"is_batch": True, "batch_scope": "multi_season"},
        )
        assert res.status_code == 200
        assert res.json()["data"]["batch_scope"] == "multi_season"

    async def test_invalid_batch_scope_422(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.patch(
            f"/api/v1/resources/{rid}",
            json={"is_batch": True, "batch_scope": "bogus"},
        )
        assert res.status_code == 422

    async def test_enqueues_targeted_agent_run(
        self, client, sample_channel, sample_downloader, db_session_factory, monkeypatch,
    ):
        from types import SimpleNamespace

        from app.models.agent import Agent
        agent_id = _uuid()
        async with db_session_factory() as s:
            s.add(Agent(
                id=agent_id, name="A", channel_id=sample_channel.id,
                downloader_id=sample_downloader.id,
                scope_channel_wide=True, status="active",
            ))
            await s.commit()
        rid = await _make_resource(db_session_factory, sample_channel.id)
        enqueue = AsyncMock(return_value={"job_id": "j", "status": "queued"})
        monkeypatch.setattr(
            "app.services.task_queue.task_queue", SimpleNamespace(enqueue=enqueue),
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"episode": 3},
        )
        assert res.status_code == 200
        enqueue.assert_awaited_once_with(
            "run_agent", f"agent:{agent_id}",
            {"agent_id": agent_id, "resource_ids": [rid], "automatic": True},
        )

    async def test_404(self, client):
        res = await client.patch("/api/v1/resources/nope", json={"episode": 5})
        assert res.status_code == 404


class TestTorrentRecacheOnConfirmation:
    """Manual-confirmation endpoints re-cache a missing .torrent before the
    targeted rerun (best-effort; failures never block the response)."""

    async def test_recaches_when_torrent_file_missing(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            torrent_url="https://x/pack.torrent", torrent_file=None,
        )
        ensure = AsyncMock(return_value=None)
        inspect = AsyncMock(return_value=False)
        monkeypatch.setattr("app.api.v1.resources.ensure_torrent_cached", ensure)
        monkeypatch.setattr("app.api.v1.resources.maybe_inspect_torrent", inspect)
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"episode": 3},
        )
        assert res.status_code == 200
        ensure.assert_awaited_once()
        inspect.assert_awaited_once()

    async def test_episode_confirmation_with_real_torrent_inspection(
        self, client, sample_channel, db_session_factory, monkeypatch, tmp_path,
    ):
        cached = tmp_path / "cached.torrent"
        cached.write_bytes(b"torrent")
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            torrent_url="https://x/episode.torrent", torrent_file=None,
            episode=5, episode_confidence="ambiguous",
        )

        async def _ensure(resource):
            resource.torrent_file = str(cached)

        monkeypatch.setattr("app.api.v1.resources.ensure_torrent_cached", _ensure)
        monkeypatch.setattr(
            "app.services.torrent_inspect.parse_torrent_files",
            lambda path: [{"name": "Show.S01E03.1080p.mkv", "size": 100 * 1024 * 1024}],
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode", json={"episode": 3},
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["episode"] == 3
        assert data["episode_confidence"] == "manual"
        assert len(data["file_assignments"]) == 1

    async def test_skips_when_cache_exists(
        self, client, sample_channel, db_session_factory, monkeypatch, tmp_path,
    ):
        cached = tmp_path / "cached.torrent"
        cached.write_bytes(b"d8:announce0:e")
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            torrent_url="https://x/pack.torrent", torrent_file=str(cached),
        )
        ensure = AsyncMock(return_value=None)
        inspect = AsyncMock(return_value=False)
        monkeypatch.setattr("app.api.v1.resources.ensure_torrent_cached", ensure)
        monkeypatch.setattr("app.api.v1.resources.maybe_inspect_torrent", inspect)
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"episode": 3},
        )
        assert res.status_code == 200
        ensure.assert_not_awaited()
        inspect.assert_not_awaited()

    async def test_recache_failure_does_not_block_response(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from sqlalchemy.ext.asyncio import AsyncSession

        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            torrent_url="https://x/pack.torrent", torrent_file=None,
        )
        ensure = AsyncMock(side_effect=RuntimeError("network down"))
        monkeypatch.setattr("app.api.v1.resources.ensure_torrent_cached", ensure)
        rollback_calls = 0
        original_rollback = AsyncSession.rollback

        async def _tracked_rollback(session):
            nonlocal rollback_calls
            rollback_calls += 1
            await original_rollback(session)

        monkeypatch.setattr(AsyncSession, "rollback", _tracked_rollback)
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"episode": 3},
        )
        assert res.status_code == 200
        assert res.json()["data"]["episode"] == 3
        ensure.assert_awaited_once()
        assert rollback_calls == 1

    async def test_skips_magnet_url(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)  # magnet
        ensure = AsyncMock(return_value=None)
        inspect = AsyncMock(return_value=False)
        monkeypatch.setattr("app.api.v1.resources.ensure_torrent_cached", ensure)
        monkeypatch.setattr("app.api.v1.resources.maybe_inspect_torrent", inspect)
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"episode": 3},
        )
        assert res.status_code == 200
        ensure.assert_not_awaited()
        inspect.assert_not_awaited()


class TestParseCorrectionGenericFields:
    """PATCH /resources/{id} also accepts generic media-descriptor fields
    (wizard step 3); they never touch episode_confidence."""

    async def test_generic_fields_applied(self, client, sample_channel, db_session_factory):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            resolution="2160p", channel_default_fields=["resolution"],
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}",
            json={"resolution": "720p", "subtitle_langs": ["zh-CN"], "source": "WEB-DL"},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["resolution"] == "720p"
        assert body["subtitle_langs"] == ["zh-CN"]
        assert body["source"] == "WEB-DL"
        assert body["channel_default_fields"] == []

    async def test_generic_fields_do_not_mark_manual(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id, episode_confidence="raw",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"resolution": "720p"},
        )
        assert res.status_code == 200
        assert res.json()["data"]["episode_confidence"] == "raw"


class TestResourceAssociations:
    """PUT /resources/{id}/associations — the edit wizard's write path."""

    async def _make_series(
        self, db_session_factory, title="剧", *, season_number=1, collection_id=None,
    ):
        from app.models.series import TVSeries

        sid = _uuid()
        async with db_session_factory() as s:
            s.add(TVSeries(
                id=sid, title_cn=title, title_en="Show", content_type="tv",
                season_number=season_number, collection_id=collection_id,
            ))
            await s.commit()
        return sid

    async def _make_movie(self, db_session_factory, title="影"):
        from app.models.movie import Movie

        mid = _uuid()
        async with db_session_factory() as s:
            s.add(Movie(id=mid, title_cn=title, title_en="Movie", content_type="movie"))
            await s.commit()
        return mid

    async def test_non_batch_single_work_writes_fk_and_clears_enrichment(
        self, client, sample_channel, db_session_factory,
    ):
        from app.models.work_collection import WorkCollection

        sid = await self._make_series(db_session_factory)
        coll_id = _uuid()
        async with db_session_factory() as s:
            s.add(WorkCollection(
                id=coll_id, title_cn="作品集", external_source="franchise_pack",
            ))
            await s.commit()
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            is_batch=True, batch_scope="franchise", collection_id=coll_id,
        )
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={"is_batch": False, "works": [{"work_type": "series", "work_id": sid}]},
        )
        assert res.status_code == 200, res.text[:500]
        body = res.json()["data"]
        assert body["is_batch"] is False
        assert body["batch_scope"] is None
        assert body["series_id"] == sid
        assert body["collection_id"] is None
        assert body["work_links"] == []
        assert body["file_assignments"] == []

    async def test_non_batch_two_works_rejected(
        self, client, sample_channel, db_session_factory,
    ):
        sid = await self._make_series(db_session_factory)
        mid = await self._make_movie(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={"is_batch": False, "works": [
                {"work_type": "series", "work_id": sid},
                {"work_type": "movie", "work_id": mid},
            ]},
        )
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "VALIDATION_ERROR"
        # Machine-readable wizard step: works/collection violations → step 0.
        assert res.json()["meta"] == {"step": "collection"}

    async def test_unknown_work_rejected(self, client, sample_channel, db_session_factory):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={"is_batch": False, "works": [
                {"work_type": "series", "work_id": "missing"},
            ]},
        )
        assert res.status_code == 422
        # Unclassifiable validation messages carry no step hint.
        assert res.json()["meta"] == {}

    async def test_single_tv_season_pack_derives_season_and_mirrors_fk(
        self, client, sample_channel, db_session_factory,
    ):
        sid = await self._make_series(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id, season=None)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "works": [{"work_type": "series", "work_id": sid}],
                "assignments": [
                    {
                        "file_path": f"Show.S01E0{n}.mkv",
                        "work_type": "series", "work_id": sid,
                        "season": 1, "episode_start": n, "episode_end": n,
                    }
                    for n in (1, 2, 3)
                ],
            },
        )
        assert res.status_code == 200, res.text[:500]
        body = res.json()["data"]
        assert body["is_batch"] is True
        assert body["batch_scope"] == "season"
        # Single work mirrors into the legacy FK (dedup coverage key reads it).
        assert body["series_id"] == sid
        assert len(body["work_links"]) == 1
        assert body["work_links"][0]["series_id"] == sid
        assert len(body["file_assignments"]) == 3
        assert all(a["season"] == 1 for a in body["file_assignments"])
        assert body["season_ranges"] == [{"season": 1, "episode_start": 1, "episode_end": 3}]
        assert body["season"] == 1
        assert body["episode_start"] == 1
        assert body["episode_end"] == 3

    async def test_batch_association_repeated_save_is_idempotent(
        self, client, sample_channel, db_session_factory,
    ):
        sid = await self._make_series(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        payload = {
            "is_batch": True,
            "works": [{"work_type": "series", "work_id": sid}],
            "assignments": [{
                "file_path": "Show.S01E01.mkv",
                "work_type": "series",
                "work_id": sid,
                "season": 1,
                "episode_start": 1,
                "episode_end": 1,
            }],
        }

        first = await client.put(
            f"/api/v1/resources/{rid}/associations", json=payload,
        )
        second = await client.put(
            f"/api/v1/resources/{rid}/associations", json=payload,
        )

        assert first.status_code == 200, first.text[:500]
        assert second.status_code == 200, second.text[:500]
        links = second.json()["data"]["work_links"]
        assert len(links) == 1
        assert links[0]["series_id"] == sid
        assert links[0]["source"] == "manual"

    async def test_association_fields_can_correct_missing_titles(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id, title_raw="RAW-title",
        )
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": False,
                "works": [],
                "assignments": [],
                "fields": {
                    "title_cn": "新 攻壳机动队",
                    "search_title": "THE.GHOST.IN.THE.SHELL",
                },
            },
        )
        assert res.status_code == 200, res.text[:500]
        assert res.json()["data"]["title_cn"] == "新 攻壳机动队"
        assert res.json()["data"]["search_title"] == "THE.GHOST.IN.THE.SHELL"

    async def test_association_work_fields_clear_missing_year_and_rating(
        self, client, sample_channel, db_session_factory,
    ):
        from app.models.channel import Channel
        from app.models.series import TVSeries

        sid = await self._make_series(db_session_factory, title="Black Spines")
        async with db_session_factory() as s:
            channel = await s.get(Channel, sample_channel.id)
            channel.required_metadata_fields = [
                *(channel.required_metadata_fields or []), "rating",
            ]
            await s.commit()
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            title_raw="Black.Spines.2024.1080p", series_id=sid,
        )
        before = await client.get(f"/api/v1/resources/{rid}")
        assert {"year", "rating"} <= set(before.json()["data"]["missing_fields"])

        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": False,
                "works": [{"work_type": "series", "work_id": sid}],
                "assignments": [],
                "work_fields": [{
                    "work_type": "series",
                    "work_id": sid,
                    "fields": {"start_date": "2024", "rating": 8.1},
                }],
            },
        )

        assert res.status_code == 200, res.text[:500]
        assert res.json()["data"]["series"]["start_date"] == "2024-01-01"
        assert res.json()["data"]["series"]["rating"] == 8.1
        after = await client.get(f"/api/v1/resources/{rid}")
        assert "year" not in after.json()["data"]["missing_fields"]
        assert "rating" not in after.json()["data"]["missing_fields"]
        async with db_session_factory() as s:
            series = await s.get(TVSeries, sid)
            assert {"start_date", "rating"} <= set(series.manually_edited_fields)

    async def test_multi_season_evidence_derives_multi_season(
        self, client, sample_channel, db_session_factory,
    ):
        from app.models.work_collection import WorkCollection

        collection_id = _uuid()
        async with db_session_factory() as session:
            session.add(WorkCollection(
                id=collection_id, title_cn="合集", external_source="series_group",
            ))
            await session.commit()
        sid = await self._make_series(
            db_session_factory, season_number=1, collection_id=collection_id,
        )
        sid2 = await self._make_series(
            db_session_factory, title="剧 S2", season_number=2,
            collection_id=collection_id,
        )
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "works": [
                    {"work_type": "series", "work_id": sid},
                    {"work_type": "series", "work_id": sid2},
                ],
                "assignments": [
                    {
                        "file_path": "S01E01.mkv",
                        "work_type": "series", "work_id": sid,
                        "season": 1, "episode_start": 1, "episode_end": 1,
                    },
                    {
                        "file_path": "S02E01.mkv",
                        "work_type": "series", "work_id": sid2,
                        "season": 2, "episode_start": 1, "episode_end": 1,
                    },
                ],
            },
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["batch_scope"] == "multi_season"
        assert body["batch_seasons"] == [1, 2]
        assert len(body["season_ranges"]) == 2

    async def test_mixed_works_derive_franchise_and_clear_fks(
        self, client, sample_channel, db_session_factory,
    ):
        sid = await self._make_series(db_session_factory)
        mid = await self._make_movie(db_session_factory)
        rid = await _make_resource(
            db_session_factory, sample_channel.id, series_id=sid,
        )
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "works": [
                    {"work_type": "series", "work_id": sid},
                    {"work_type": "movie", "work_id": mid},
                ],
                "assignments": [
                    {
                        "file_path": "TV/S01E01.mkv",
                        "work_type": "series", "work_id": sid,
                        "season": 1, "episode_start": 1, "episode_end": 1,
                    },
                    {
                        "file_path": "Movie.mkv",
                        "work_type": "movie", "work_id": mid,
                    },
                ],
            },
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["batch_scope"] == "franchise"
        assert body["series_id"] is None
        assert body["movie_id"] is None
        assert {link["source"] for link in body["work_links"]} == {"manual"}

    async def test_all_movies_derive_movies_scope(
        self, client, sample_channel, db_session_factory,
    ):
        m1 = await self._make_movie(db_session_factory, title="影1")
        m2 = await self._make_movie(db_session_factory, title="影2")
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "works": [
                    {"work_type": "movie", "work_id": m1},
                    {"work_type": "movie", "work_id": m2},
                ],
                "assignments": [
                    {"file_path": "A.mkv", "work_type": "movie", "work_id": m1},
                    {"file_path": "B.mkv", "work_type": "movie", "work_id": m2},
                ],
            },
        )
        assert res.status_code == 200
        assert res.json()["data"]["batch_scope"] == "movies"

    async def test_overlap_rejected_with_422(
        self, client, sample_channel, db_session_factory,
    ):
        sid = await self._make_series(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "works": [{"work_type": "series", "work_id": sid}],
                "assignments": [
                    {
                        "file_path": "A.mkv", "work_type": "series", "work_id": sid,
                        "season": 1, "episode_start": 1, "episode_end": 5,
                    },
                    {
                        "file_path": "B.mkv", "work_type": "series", "work_id": sid,
                        "season": 1, "episode_start": 5, "episode_end": 8,
                    },
                ],
            },
        )
        assert res.status_code == 422
        assert "重叠" in res.json()["error"]["message"]
        # Episode-run overlap is fixed on the wizard's file-mapping step.
        assert res.json()["meta"] == {"step": "assignments"}

    async def test_gap_returns_warning_not_error(
        self, client, sample_channel, db_session_factory,
    ):
        sid = await self._make_series(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "works": [{"work_type": "series", "work_id": sid}],
                "assignments": [
                    {
                        "file_path": "A.mkv", "work_type": "series", "work_id": sid,
                        "season": 1, "episode_start": 1, "episode_end": 2,
                    },
                    {
                        "file_path": "B.mkv", "work_type": "series", "work_id": sid,
                        "season": 1, "episode_start": 5, "episode_end": 6,
                    },
                ],
            },
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert any("断档" in w for w in body["warnings"])

    async def test_tv_assignment_without_season_rejected(
        self, client, sample_channel, db_session_factory,
    ):
        sid = await self._make_series(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "works": [{"work_type": "series", "work_id": sid}],
                "assignments": [
                    {"file_path": "A.mkv", "work_type": "series", "work_id": sid},
                ],
            },
        )
        assert res.status_code == 422
        assert "季" in res.json()["error"]["message"]
        assert res.json()["meta"] == {"step": "assignments"}

    async def test_assignment_outside_works_rejected(
        self, client, sample_channel, db_session_factory,
    ):
        sid = await self._make_series(db_session_factory)
        other = await self._make_series(db_session_factory, title="别的")
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "works": [{"work_type": "series", "work_id": sid}],
                "assignments": [
                    {
                        "file_path": "A.mkv", "work_type": "series", "work_id": other,
                        "season": 1, "episode_start": 1, "episode_end": 1,
                    },
                ],
            },
        )
        assert res.status_code == 422

    async def test_unknown_collection_rejected(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "collection_id": "missing-coll",
            },
        )
        assert res.status_code == 422
        assert res.json()["meta"] == {"step": "collection"}

    async def test_fields_applied_in_same_call(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": False,
                "fields": {"resolution": "2160p", "container": "mkv"},
            },
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["resolution"] == "2160p"
        assert body["container"] == "mkv"


    async def test_collection_consistency_rejected(
        self, client, sample_channel, db_session_factory,
    ):
        """两级关联（per-season works）：提交 collection_id 时，每个 series
        作品必须属于该合集。"""
        from app.models.work_collection import WorkCollection

        coll_a, coll_b = _uuid(), _uuid()
        sid = _uuid()
        async with db_session_factory() as s:
            from app.models.series import TVSeries

            s.add(WorkCollection(id=coll_a, title_cn="合集A"))
            s.add(WorkCollection(id=coll_b, title_cn="合集B"))
            s.add(TVSeries(
                id=sid, title_cn="剧", title_en="Show", content_type="tv",
                collection_id=coll_a,
            ))
            await s.commit()
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "collection_id": coll_b,
                "works": [{"work_type": "series", "work_id": sid}],
            },
        )
        assert res.status_code == 422
        assert "合集" in res.json()["error"]["message"]
        assert res.json()["meta"] == {"step": "collection"}

    async def test_collection_consistency_accepted(
        self, client, sample_channel, db_session_factory,
    ):
        from app.models.work_collection import WorkCollection

        coll_a = _uuid()
        sid = _uuid()
        async with db_session_factory() as s:
            from app.models.series import TVSeries

            s.add(WorkCollection(id=coll_a, title_cn="合集A"))
            s.add(TVSeries(
                id=sid, title_cn="剧", title_en="Show", content_type="tv",
                collection_id=coll_a,
            ))
            await s.commit()
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "collection_id": coll_a,
                "works": [{"work_type": "series", "work_id": sid}],
            },
        )
        assert res.status_code == 200, res.text[:500]
        assert res.json()["data"]["collection_id"] == coll_a

    async def test_cross_collection_save_with_null_collection(
        self, client, sample_channel, db_session_factory,
    ):
        """Cross-collection packs are legal: ``collection_id=None`` plus works
        spanning collections must save, derive ``franchise`` scope, and settle
        the resource's collection to NULL (sync_resource_collection)."""
        from sqlalchemy import select

        from app.models.file_resource import FileResource
        from app.models.series import TVSeries
        from app.models.work_collection import WorkCollection

        coll_a, coll_b = _uuid(), _uuid()
        s1, s2 = _uuid(), _uuid()
        async with db_session_factory() as s:
            s.add(WorkCollection(id=coll_a, title_cn="合集A"))
            s.add(WorkCollection(id=coll_b, title_cn="合集B"))
            s.add(TVSeries(
                id=s1, title_cn="剧A", content_type="tv",
                season_number=1, collection_id=coll_a,
            ))
            s.add(TVSeries(
                id=s2, title_cn="剧B", content_type="tv",
                season_number=1, collection_id=coll_b,
            ))
            await s.commit()
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "collection_id": None,
                "works": [
                    {"work_type": "series", "work_id": s1},
                    {"work_type": "series", "work_id": s2},
                ],
                "assignments": [
                    {
                        "file_path": "A/E01.mkv", "work_type": "series",
                        "work_id": s1, "season": 1,
                        "episode_start": 1, "episode_end": 1,
                    },
                    {
                        "file_path": "B/E01.mkv", "work_type": "series",
                        "work_id": s2, "season": 1,
                        "episode_start": 1, "episode_end": 1,
                    },
                ],
            },
        )
        assert res.status_code == 200, res.text[:500]
        assert res.json()["data"]["collection_id"] is None
        from app.models.resource_work_link import ResourceWorkLink

        async with db_session_factory() as s:
            row = (
                await s.execute(
                    select(FileResource).where(FileResource.id == rid)
                )
            ).scalar_one()
            assert row.collection_id is None
            assert row.batch_scope == "franchise"
            assert row.series_id is None and row.movie_id is None
            links = (
                await s.execute(
                    select(ResourceWorkLink).where(
                        ResourceWorkLink.resource_id == rid
                    )
                )
            ).scalars().all()
            assert {link.series_id for link in links} == {s1, s2}

    async def _make_multi_work_setup(self, db_session_factory):
        """Two per-season works (S1/S2) of one collection + a pack resource."""
        from app.models.series import TVSeries
        from app.models.work_collection import WorkCollection

        coll_id = _uuid()
        s1, s2 = _uuid(), _uuid()
        async with db_session_factory() as s:
            s.add(WorkCollection(id=coll_id, title_cn="无职转生（系列）"))
            s.add(TVSeries(
                id=s1, title_cn="无职转生", content_type="tv",
                season_number=1, number_of_episodes=2, collection_id=coll_id,
            ))
            s.add(TVSeries(
                id=s2, title_cn="无职转生", content_type="tv",
                season_number=2, number_of_episodes=2, collection_id=coll_id,
            ))
            await s.commit()
        return coll_id, s1, s2

    async def test_multi_work_every_work_needs_assignment(
        self, client, sample_channel, db_session_factory,
    ):
        coll_id, s1, s2 = await self._make_multi_work_setup(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "collection_id": coll_id,
                "works": [
                    {"work_type": "series", "work_id": s1},
                    {"work_type": "series", "work_id": s2},
                ],
                "assignments": [
                    {
                        "file_path": "S01/E01.mkv", "work_type": "series",
                        "work_id": s1, "season": 1,
                        "episode_start": 1, "episode_end": 2,
                    },
                ],
            },
        )
        assert res.status_code == 422
        assert "每个关联作品都必须有文件指派" in res.json()["error"]["message"]

    async def test_multi_work_whole_range_miss_rejected(
        self, client, sample_channel, db_session_factory,
    ):
        coll_id, s1, s2 = await self._make_multi_work_setup(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "collection_id": coll_id,
                "works": [
                    {"work_type": "series", "work_id": s1},
                    {"work_type": "series", "work_id": s2},
                ],
                "assignments": [
                    {
                        "file_path": "S01/E01.mkv", "work_type": "series",
                        "work_id": s1, "season": 1,
                        "episode_start": 1, "episode_end": 2,
                    },
                    # s2 有指派但完全未覆盖其应有集数（1-2）。
                    {
                        "file_path": "S02/E09.mkv", "work_type": "series",
                        "work_id": s2, "season": 2,
                        "episode_start": 9, "episode_end": 9,
                    },
                ],
            },
        )
        assert res.status_code == 422
        assert "完全未覆盖" in res.json()["error"]["message"]

    async def test_multi_work_tail_shortfall_warns(
        self, client, sample_channel, db_session_factory,
    ):
        coll_id, s1, s2 = await self._make_multi_work_setup(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "collection_id": coll_id,
                "works": [
                    {"work_type": "series", "work_id": s1},
                    {"work_type": "series", "work_id": s2},
                ],
                "assignments": [
                    {
                        "file_path": "S01/E01.mkv", "work_type": "series",
                        "work_id": s1, "season": 1,
                        "episode_start": 1, "episode_end": 2,
                    },
                    {
                        "file_path": "S02/E01.mkv", "work_type": "series",
                        "work_id": s2, "season": 2,
                        "episode_start": 1, "episode_end": 1,
                    },
                ],
            },
        )
        assert res.status_code == 200, res.text[:500]
        warnings = res.json()["data"]["warnings"]
        assert any("结尾" in w and "e02" in w for w in warnings)

    async def test_multi_work_unassigned_media_file_rejected(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from app.services import resource_association

        coll_id, s1, s2 = await self._make_multi_work_setup(db_session_factory)
        rid = await _make_resource(db_session_factory, sample_channel.id)

        async def _fake_listing(resource):
            return {"S01/E01.mkv", "S01/E02.mkv", "S02/E01.mkv", "S02/E02.mkv"}

        monkeypatch.setattr(
            resource_association, "_known_media_files", _fake_listing
        )
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={
                "is_batch": True,
                "collection_id": coll_id,
                "works": [
                    {"work_type": "series", "work_id": s1},
                    {"work_type": "series", "work_id": s2},
                ],
                "assignments": [
                    {
                        "file_path": "S01/E01.mkv", "work_type": "series",
                        "work_id": s1, "season": 1,
                        "episode_start": 1, "episode_end": 2,
                    },
                    {
                        "file_path": "S02/E01.mkv", "work_type": "series",
                        "work_id": s2, "season": 2,
                        "episode_start": 1, "episode_end": 2,
                    },
                ],
            },
        )
        assert res.status_code == 422
        assert "未指派" in res.json()["error"]["message"]
        assert "S01/E02.mkv" in res.json()["error"]["message"]


class TestAnalyzeBatch:
    """POST /resources/{id}/analyze-batch — non-persistent LLM suggestions."""

    async def test_no_listing_returns_null_suggestion(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.post(f"/api/v1/resources/{rid}/analyze-batch")
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["suggestion"] is None
        assert body["listing_source"] == "none"

    async def test_suggestion_returned_without_persistence(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)

        async with db_session_factory() as s:
            from app.models.file_resource import FileResource

            row = await s.get(FileResource, rid)
            cache = row.torrent_file  # None — patch the resolver instead
        assert cache is None

        async def fake_resolve(db, resource):
            return (
                [
                    {"name": "作品A TV/作品A S01E01.mkv", "size": 500 * 1024 * 1024},
                    {"name": "作品B 剧场版/电影.mkv", "size": 4 * 1024 * 1024 * 1024},
                ],
                "torrent_cache",
            )

        monkeypatch.setattr(
            "app.api.v1.resources._resolve_resource_files", fake_resolve,
        )
        monkeypatch.setattr(
            "app.services.batch_content_analysis.analyze_listing",
            AsyncMock(return_value={
                "scope": "mixed",
                "works": [
                    {
                        "title": "作品A",
                        "content_type": "tv",
                        "files": [{
                            "path": "作品A TV/作品A S01E01.mkv",
                            "season": 1, "episode_start": 1, "episode_end": 1,
                        }],
                    },
                    {
                        "title": "作品B 剧场版",
                        "content_type": "movie",
                        "files": [{"path": "作品B 剧场版/电影.mkv"}],
                    },
                ],
            }),
        )
        res = await client.post(f"/api/v1/resources/{rid}/analyze-batch")
        assert res.status_code == 200, res.text[:500]
        data = res.json()["data"]
        sug = data["suggestion"]
        assert sug is not None
        # Deterministic layer always present (no LLM needed).
        det = sug["deterministic"]
        assert len(det["files"]) == 2
        assert det["files"][0]["season"] == 1 and det["files"][0]["episode"] == 1
        assert data["listing_source"] == "torrent_cache"
        # LLM works block rides along when the analyzer produced one.
        assert len(sug["works"]) == 2
        # Nothing persisted.
        async with db_session_factory() as s:
            from app.models.resource_file_assignment import ResourceFileAssignment

            rows = (await s.execute(
                __import__("sqlalchemy").select(ResourceFileAssignment)
                .where(ResourceFileAssignment.resource_id == rid)
            )).scalars().all()
        assert rows == []

    async def test_404(self, client):
        res = await client.post("/api/v1/resources/nope/analyze-batch")
        assert res.status_code == 404


class TestAssociationAudioPreservation:
    """A media-fields-only save (works=[]) must not unlink an AudioWork."""

    async def test_empty_works_preserves_audio_link(
        self, client, sample_channel, db_session_factory,
    ):
        from app.models.audio_work import AudioWork

        aid = _uuid()
        async with db_session_factory() as s:
            s.add(AudioWork(id=aid, title_cn="ASMR"))
            await s.commit()
        rid = await _make_resource(
            db_session_factory, sample_channel.id, audio_work_id=aid,
        )
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={"is_batch": False, "works": [], "fields": {"resolution": "1080p"}},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["audio_work_id"] == aid
        assert body["resolution"] == "1080p"


class TestResourceListGroupedBuckets:
    """Grouped listing with series/movie/audio/unknown buckets, and the
    matched=false filter that leaves the linked buckets empty."""

    async def test_grouped_all_buckets(
        self, client, sample_channel, db_session_factory,
    ):
        from app.models.audio_work import AudioWork
        from app.models.movie import Movie
        from app.models.series import TVSeries

        sid, mid, aid = _uuid(), _uuid(), _uuid()
        async with db_session_factory() as s:
            s.add(TVSeries(id=sid, title_cn="剧", title_en="Show", content_type="tv"))
            s.add(Movie(id=mid, title_cn="影", title_en="Movie", content_type="movie"))
            s.add(AudioWork(id=aid, title_cn="音", content_type="music"))
            await s.commit()
        await _make_resource(db_session_factory, sample_channel.id, series_id=sid)
        await _make_resource(db_session_factory, sample_channel.id, movie_id=mid)
        await _make_resource(db_session_factory, sample_channel.id, audio_work_id=aid)
        await _make_resource(db_session_factory, sample_channel.id, title_raw="未识别")

        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/resources?grouped=true"
        )
        assert res.status_code == 200
        groups = res.json()["data"]["groups"]
        types = {g["type"] for g in groups}
        assert types == {"series", "movie", "audio", "unknown"}
        audio = next(g for g in groups if g["type"] == "audio")
        assert audio["resources"][0]["audio_work_id"] == aid
        movie = next(g for g in groups if g["type"] == "movie")
        assert movie["resources"][0]["movie_id"] == mid

    async def test_grouped_matched_false_skips_empty_linked_buckets(
        self, client, sample_channel, db_session_factory,
    ):
        from app.models.audio_work import AudioWork
        from app.models.movie import Movie
        from app.models.series import TVSeries

        sid, mid, aid = _uuid(), _uuid(), _uuid()
        async with db_session_factory() as s:
            s.add(TVSeries(id=sid, title_cn="剧", content_type="tv"))
            s.add(Movie(id=mid, title_cn="影", content_type="movie"))
            s.add(AudioWork(id=aid, title_cn="音", content_type="music"))
            await s.commit()
        await _make_resource(db_session_factory, sample_channel.id, series_id=sid)
        await _make_resource(db_session_factory, sample_channel.id, movie_id=mid)
        await _make_resource(db_session_factory, sample_channel.id, audio_work_id=aid)
        await _make_resource(db_session_factory, sample_channel.id, title_raw="未识别")

        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/resources"
            "?grouped=true&matched=false"
        )
        assert res.status_code == 200
        groups = res.json()["data"]["groups"]
        assert {g["type"] for g in groups} == {"unknown"}

    async def test_list_empty_channel(self, client, sample_channel):
        res = await client.get(f"/api/v1/channels/{sample_channel.id}/resources")
        assert res.status_code == 200
        assert res.json()["meta"]["total"] == 0


class TestChannelFieldValuesEdges:
    """subtitle_langs unnest edge cases: empty lists, non-string tags and
    whitespace-only tags must be skipped; the prefix filter prunes the rest."""

    async def test_subtitle_langs_skips_empty_nonstring_whitespace(
        self, client, sample_channel, db_session_factory,
    ):
        await _make_resource(db_session_factory, sample_channel.id, subtitle_langs=[])
        await _make_resource(db_session_factory, sample_channel.id, subtitle_langs=[123])
        await _make_resource(db_session_factory, sample_channel.id, subtitle_langs=["  "])
        await _make_resource(db_session_factory, sample_channel.id, subtitle_langs=["ja", "zh-CN"])

        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/field-values?field=subtitle_langs"
        )
        assert res.status_code == 200
        assert set(res.json()["data"]) == {"ja", "zh-CN"}

        res = await client.get(
            f"/api/v1/channels/{sample_channel.id}/field-values"
            "?field=subtitle_langs&q=zh"
        )
        assert res.status_code == 200
        assert res.json()["data"] == ["zh-CN"]


class TestResourceMetadataAudioMovie:
    """GET /resources/{id}/metadata linked entities for movie/audio works and
    the 500 when the live metadata match blows up."""

    async def test_metadata_linked_movie_and_audio(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from app.models.audio_work import AudioWork
        from app.models.movie import Movie

        mid, aid = _uuid(), _uuid()
        async with db_session_factory() as s:
            s.add(Movie(id=mid, title_cn="影", title_en="Movie", content_type="movie"))
            s.add(AudioWork(id=aid, title_cn="音", content_type="music"))
            await s.commit()
        mrid = await _make_resource(
            db_session_factory, sample_channel.id,
            movie_id=mid, metadata_matched_at=datetime.now(UTC),
        )
        arid = await _make_resource(
            db_session_factory, sample_channel.id,
            audio_work_id=aid, metadata_matched_at=datetime.now(UTC),
        )
        monkeypatch.setattr(
            "app.api.v1.resources.fetch_and_link_metadata", AsyncMock()
        )
        movie = await client.get(f"/api/v1/resources/{mrid}/metadata")
        assert movie.status_code == 200
        assert movie.json()["data"]["linked"]["type"] == "movie"
        assert movie.json()["data"]["movie_id"] == mid

        audio = await client.get(f"/api/v1/resources/{arid}/metadata")
        assert audio.status_code == 200
        assert audio.json()["data"]["linked"]["type"] == "audio"
        assert audio.json()["data"]["audio_work_id"] == aid

    async def test_metadata_linked_collection_and_work_links(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from app.models.resource_work_link import ResourceWorkLink
        from app.models.series import TVSeries
        from app.models.work_collection import WorkCollection

        cid, sid = _uuid(), _uuid()
        async with db_session_factory() as s:
            s.add(WorkCollection(id=cid, title_cn="西部世界", poster_url="/posters/w.jpg"))
            s.add(TVSeries(id=sid, title_cn="西部世界", title_en="Westworld", season_number=1))
            await s.commit()
        crid = await _make_resource(
            db_session_factory, sample_channel.id,
            collection_id=cid, is_batch=True, batch_scope="multi_season",
            metadata_matched_at=datetime.now(UTC),
        )
        lrid = await _make_resource(
            db_session_factory, sample_channel.id,
            is_batch=True, batch_scope="multi_season",
            metadata_matched_at=datetime.now(UTC),
        )
        async with db_session_factory() as s:
            s.add(ResourceWorkLink(resource_id=lrid, series_id=sid, source="manual"))
            await s.commit()
        monkeypatch.setattr(
            "app.api.v1.resources.fetch_and_link_metadata", AsyncMock()
        )

        collection = await client.get(f"/api/v1/resources/{crid}/metadata")
        assert collection.status_code == 200
        body = collection.json()["data"]
        assert body["linked"]["type"] == "collection"
        assert body["linked"]["entity"]["id"] == cid
        assert body["linked"]["entity"]["title_cn"] == "西部世界"

        links = await client.get(f"/api/v1/resources/{lrid}/metadata")
        assert links.status_code == 200
        body = links.json()["data"]
        assert body["linked"]["type"] == "works"
        assert body["linked"]["entities"] == [
            {
                "type": "series",
                "id": sid,
                "title": "西部世界",
                "poster_url": None,
                "season_number": 1,
            }
        ]

    async def test_metadata_match_error_500(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        monkeypatch.setattr(
            "app.api.v1.resources.fetch_and_link_metadata",
            AsyncMock(side_effect=RuntimeError("boom")),
        )
        res = await client.get(f"/api/v1/resources/{rid}/metadata")
        assert res.status_code == 500
        assert res.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"


class TestEpisodeCorrectionCollection:
    """PATCH /resources/{id}/episode season derivation along collection
    members (per-season works) + failure-tolerant siblings heal/reenqueue."""

    async def _make_collection(self, db_session_factory):
        from app.models.series import TVSeries
        from app.models.work_collection import WorkCollection

        coll_id, s1, s2 = _uuid(), _uuid(), _uuid()
        async with db_session_factory() as s:
            s.add(WorkCollection(id=coll_id, title_cn="系列合集"))
            s.add(TVSeries(
                id=s1, title_cn="系列", content_type="tv",
                season_number=1, number_of_episodes=24, collection_id=coll_id,
            ))
            s.add(TVSeries(
                id=s2, title_cn="系列", content_type="tv",
                season_number=2, number_of_episodes=24, collection_id=coll_id,
            ))
            await s.commit()
        return coll_id, s1, s2

    async def test_derives_season_along_collection_members(
        self, client, sample_channel, db_session_factory,
    ):
        """absolute 30 along a 2×24 collection pins down S2E6 and re-points
        the resource at the second season's work."""
        coll_id, s1, s2 = await self._make_collection(db_session_factory)
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            series_id=s1, season=None, episode=None,
            absolute_episode=30, episode_confidence="ambiguous",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode",
            json={"episode": None, "absolute_episode": 30},
        )
        assert res.status_code == 200, res.text[:500]
        body = res.json()["data"]
        assert body["series_id"] == s2
        assert body["season"] == 2
        assert body["episode_confidence"] == "manual"

    async def test_derives_episode_too_when_episode_omitted(
        self, client, sample_channel, db_session_factory,
    ):
        """The schema requires ``episode``, but a direct call with the field
        missing from ``model_fields_set`` fills in the derived episode."""
        from app.api.v1.resources import correct_episode
        from app.schemas.file_resource import EpisodeCorrectionRequest

        coll_id, s1, s2 = await self._make_collection(db_session_factory)
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            series_id=s1, season=None, episode=99,
            absolute_episode=30, episode_confidence="ambiguous",
        )
        body = EpisodeCorrectionRequest.model_validate({
            "episode": None, "season": None, "absolute_episode": 30,
        })
        # Simulate a client that omitted ``episode`` entirely.
        object.__setattr__(
            body, "__pydantic_fields_set__", frozenset({"absolute_episode"})
        )
        async with db_session_factory() as s:
            response = await correct_episode(rid, body, s)
        payload = response["data"]
        assert payload["episode"] == 6
        assert payload["season"] == 2

    async def test_heal_failure_swallowed(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            episode=1, absolute_episode=1, episode_confidence="ambiguous",
        )
        monkeypatch.setattr(
            "app.services.episode_history.heal_sibling_episodes",
            AsyncMock(side_effect=RuntimeError("heal boom")),
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode", json={"episode": 3},
        )
        assert res.status_code == 200
        assert res.json()["data"]["episode"] == 3

    async def test_reenqueues_active_agents(
        self, client, sample_channel, sample_downloader, db_session_factory,
        monkeypatch,
    ):
        from types import SimpleNamespace

        from app.models.agent import Agent

        agent_id = _uuid()
        async with db_session_factory() as s:
            s.add(Agent(
                id=agent_id, name="A", channel_id=sample_channel.id,
                downloader_id=sample_downloader.id,
                scope_channel_wide=True, status="active",
            ))
            await s.commit()
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            episode=1, absolute_episode=1, episode_confidence="ambiguous",
        )
        enqueue = AsyncMock(return_value={"job_id": "j", "status": "queued"})
        monkeypatch.setattr(
            "app.services.task_queue.task_queue", SimpleNamespace(enqueue=enqueue),
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode", json={"episode": 3},
        )
        assert res.status_code == 200
        enqueue.assert_awaited_once_with(
            "run_agent", f"agent:{agent_id}",
            {"agent_id": agent_id, "resource_ids": [rid], "automatic": True},
        )

    async def test_reenqueue_failure_swallowed(
        self, client, sample_channel, sample_downloader, db_session_factory,
        monkeypatch,
    ):
        from types import SimpleNamespace

        from app.models.agent import Agent

        async with db_session_factory() as s:
            s.add(Agent(
                id=_uuid(), name="A", channel_id=sample_channel.id,
                downloader_id=sample_downloader.id, status="active",
            ))
            await s.commit()
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            episode=1, absolute_episode=1, episode_confidence="ambiguous",
        )
        enqueue = AsyncMock(side_effect=RuntimeError("queue down"))
        monkeypatch.setattr(
            "app.services.task_queue.task_queue", SimpleNamespace(enqueue=enqueue),
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}/episode", json={"episode": 3},
        )
        assert res.status_code == 200
        assert res.json()["data"]["episode"] == 3


class TestMagnetResolveDisabled:
    async def test_422_when_feature_disabled(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from app.config import settings

        monkeypatch.setattr("app.services.magnet_resolve.lt", object())
        monkeypatch.setattr(settings, "magnet_resolve_enabled", False)
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.post(f"/api/v1/resources/{rid}/magnet-resolve")
        assert res.status_code == 422
        assert "disabled" in res.json()["error"]["message"]


class TestResourceAssociationsErrors:
    """PUT /resources/{id}/associations failure modes + agent reenqueue."""

    async def test_404(self, client):
        res = await client.put(
            "/api/v1/resources/nope/associations",
            json={"is_batch": False, "works": []},
        )
        assert res.status_code == 404

    async def test_apply_unexpected_error_500(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        monkeypatch.setattr(
            "app.services.resource_association.apply_association_update",
            AsyncMock(side_effect=RuntimeError("boom")),
        )
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={"is_batch": False, "works": []},
        )
        assert res.status_code == 500
        body = res.json()
        assert body["error"]["code"] == "INTERNAL_SERVER_ERROR"
        # Internal exception details must not leak into the response.
        assert "boom" not in body["error"]["message"]
        assert body["meta"] == {}

    async def test_active_agent_reenqueue_and_organize_refresh(
        self, client, sample_channel, sample_downloader, db_session_factory,
        monkeypatch,
    ):
        from types import SimpleNamespace

        from app.models.agent import Agent
        from app.models.series import TVSeries

        agent_id, sid = _uuid(), _uuid()
        async with db_session_factory() as s:
            s.add(Agent(
                id=agent_id, name="A", channel_id=sample_channel.id,
                downloader_id=sample_downloader.id, status="active",
            ))
            s.add(TVSeries(id=sid, title_cn="剧", title_en="Show", content_type="tv"))
            await s.commit()
        rid = await _make_resource(db_session_factory, sample_channel.id)
        enqueue = AsyncMock(return_value={"job_id": "j", "status": "queued"})
        monkeypatch.setattr(
            "app.services.task_queue.task_queue", SimpleNamespace(enqueue=enqueue),
        )
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={"is_batch": False, "works": [{"work_type": "series", "work_id": sid}]},
        )
        assert res.status_code == 200, res.text[:500]
        calls = [call.args[0] for call in enqueue.await_args_list]
        assert calls == ["refresh_resource_organize", "run_agent"]

    async def test_enqueue_failures_swallowed(
        self, client, sample_channel, sample_downloader, db_session_factory,
        monkeypatch,
    ):
        from types import SimpleNamespace

        from app.models.agent import Agent
        from app.models.series import TVSeries

        sid = _uuid()
        async with db_session_factory() as s:
            s.add(Agent(
                id=_uuid(), name="A", channel_id=sample_channel.id,
                downloader_id=sample_downloader.id, status="active",
            ))
            s.add(TVSeries(id=sid, title_cn="剧", title_en="Show", content_type="tv"))
            await s.commit()
        rid = await _make_resource(db_session_factory, sample_channel.id)
        enqueue = AsyncMock(side_effect=RuntimeError("queue down"))
        monkeypatch.setattr(
            "app.services.task_queue.task_queue", SimpleNamespace(enqueue=enqueue),
        )
        res = await client.put(
            f"/api/v1/resources/{rid}/associations",
            json={"is_batch": False, "works": [{"work_type": "series", "work_id": sid}]},
        )
        assert res.status_code == 200, res.text[:500]
        assert res.json()["data"]["series_id"] == sid


class TestAnalyzeBatchStream:
    """POST /resources/{id}/analyze-batch-stream — cached replay and live
    SSE events (status/delta/result plus ``event: error`` failure frames)."""

    async def _stream(self, client, rid, fake_queue, monkeypatch):
        monkeypatch.setattr("app.services.task_queue.task_queue", fake_queue)
        return await client.post(f"/api/v1/resources/{rid}/analyze-batch-stream")

    @staticmethod
    def _events(res):
        import json

        return [
            json.loads(line[len("data: "):])
            for line in res.text.splitlines()
            if line.startswith("data: ")
        ]

    async def test_404(self, client):
        res = await client.post("/api/v1/resources/nope/analyze-batch-stream")
        assert res.status_code == 404
        assert res.json()["meta"] == {}

    async def test_status_poll_error_emits_error_event(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from types import SimpleNamespace

        rid = await _make_resource(db_session_factory, sample_channel.id)
        fake = SimpleNamespace(
            status=AsyncMock(side_effect=[None, RuntimeError("queue exploded")]),
            enqueue=AsyncMock(return_value={"job_id": "j", "status": "queued"}),
        )
        res = await self._stream(client, rid, fake, monkeypatch)
        assert res.status_code == 200
        assert "event: error" in res.text
        assert "queue exploded" not in res.text
        events = self._events(res)
        assert events[-1]["type"] == "error"

    async def test_overall_timeout_emits_error_event(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from types import SimpleNamespace

        rid = await _make_resource(db_session_factory, sample_channel.id)
        fake = SimpleNamespace(
            status=AsyncMock(return_value={"status": "running", "result": {}}),
            enqueue=AsyncMock(return_value={"job_id": "j", "status": "queued"}),
        )
        monkeypatch.setattr(
            "app.api.v1.resources._BATCH_STREAM_TIMEOUT_SECONDS", 0,
        )
        res = await self._stream(client, rid, fake, monkeypatch)
        assert res.status_code == 200
        assert "event: error" in res.text
        events = self._events(res)
        assert events[-1]["type"] == "error"
        assert "超时" in events[-1]["message"]

    async def test_cached_result_replayed(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from app.api.v1.resources import _BATCH_ANALYSIS_SOURCE
        from app.models.metadata_cache import METADATA_CACHE_GENERATION, MetadataCache

        rid = await _make_resource(db_session_factory, sample_channel.id)
        async with db_session_factory() as s:
            s.add(MetadataCache(
                title="fp-cached",
                source=_BATCH_ANALYSIS_SOURCE,
                content_type="batch_analysis",
                metadata_json={"suggestion": {"works": []}, "files": []},
                generation=METADATA_CACHE_GENERATION,
            ))
            await s.commit()

        async def fake_resolve(db, resource):
            return [{"name": "A.mkv", "size": 100}], "torrent_cache"

        monkeypatch.setattr("app.api.v1.resources._resolve_resource_files", fake_resolve)
        monkeypatch.setattr(
            "app.api.v1.resources._batch_analysis_fingerprint",
            lambda resource, files: "fp-cached",
        )
        res = await client.post(f"/api/v1/resources/{rid}/analyze-batch-stream")
        assert res.status_code == 200
        assert "text/event-stream" in res.headers["content-type"]
        events = self._events(res)
        assert any(e["type"] == "status" for e in events)
        result_events = [e for e in events if e["type"] == "result"]
        assert result_events and result_events[-1]["suggestion"]["works"] == []

    async def test_live_stream_running_to_done(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from types import SimpleNamespace

        rid = await _make_resource(db_session_factory, sample_channel.id)

        async def fake_resolve(db, resource):
            return [{"name": "A.mkv", "size": 100}], "torrent_cache"

        monkeypatch.setattr("app.api.v1.resources._resolve_resource_files", fake_resolve)
        monkeypatch.setattr(
            "app.api.v1.resources._batch_analysis_fingerprint",
            lambda resource, files: "fp-live",
        )
        fake = SimpleNamespace(
            status=AsyncMock(side_effect=[
                None,
                {"status": "running", "result": {"message": "开始", "output": "A"}},
                {"status": "running", "result": {"message": "继续", "output": "AB"}},
                {"status": "running", "result": {"message": "跳到X", "output": "XY"}},
                {"status": "done", "result": {
                    "message": "完成", "output": "XYZ", "suggestion": {"works": ["w"]},
                }},
            ]),
            enqueue=AsyncMock(return_value={"job_id": "j", "status": "queued"}),
        )
        res = await self._stream(client, rid, fake, monkeypatch)
        assert res.status_code == 200
        events = self._events(res)
        types = [e["type"] for e in events]
        assert "status" in types
        assert "delta" in types
        result = next(e for e in events if e["type"] == "result")
        assert result["suggestion"]["works"] == ["w"]

    async def test_live_stream_job_state_lost(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from types import SimpleNamespace

        rid = await _make_resource(db_session_factory, sample_channel.id)
        fake = SimpleNamespace(
            status=AsyncMock(side_effect=[None, None]),
            enqueue=AsyncMock(return_value={"job_id": "j", "status": "queued"}),
        )
        res = await self._stream(client, rid, fake, monkeypatch)
        assert res.status_code == 200
        assert "event: error" in res.text
        events = self._events(res)
        assert events[-1]["type"] == "error"

    async def test_live_stream_failed(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        from types import SimpleNamespace

        rid = await _make_resource(db_session_factory, sample_channel.id)
        fake = SimpleNamespace(
            status=AsyncMock(side_effect=[
                {"status": "done", "result": {}},
                {"status": "failed", "error": "boom"},
            ]),
            enqueue=AsyncMock(return_value={"job_id": "j", "status": "queued"}),
        )
        res = await self._stream(client, rid, fake, monkeypatch)
        assert res.status_code == 200
        assert "event: error" in res.text
        events = self._events(res)
        assert events[-1]["type"] == "error"
        assert events[-1]["message"] == "boom"


class TestParseCorrectionSeasonSubtitleAndFailures:
    """PATCH /resources/{id}: explicit season/absolute fields, subtitle-group
    synchronization, and the failure-tolerant heal/reenqueue paths."""

    async def test_explicit_season_and_absolute_applied(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.patch(
            f"/api/v1/resources/{rid}",
            json={"season": 3, "absolute_episode": 100},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["season"] == 3
        assert body["absolute_episode"] == 100
        assert body["episode_confidence"] == "manual"

    async def test_subtitle_groups_syncs_legacy(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.patch(
            f"/api/v1/resources/{rid}",
            json={"subtitle_groups": ["组A", "组B"]},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["subtitle_groups"] == ["组A", "组B"]
        assert body["subtitle_group"] == "组A&组B"
        async with db_session_factory() as s:
            from app.models.file_resource import FileResource

            row = await s.get(FileResource, rid)
            assert row.subtitle_groups_source == "manual"

    async def test_legacy_subtitle_group_syncs_list(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)
        res = await client.patch(
            f"/api/v1/resources/{rid}", json={"subtitle_group": "字幕组"},
        )
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["subtitle_group"] == "字幕组"
        assert body["subtitle_groups"] == ["字幕组"]
        async with db_session_factory() as s:
            from app.models.file_resource import FileResource

            row = await s.get(FileResource, rid)
            assert row.subtitle_groups_source == "manual"

    async def test_subtitle_group_disagreement_422(
        self, client, sample_channel, db_session_factory,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id,
            subtitle_group="原组", subtitle_groups=["原组"],
            subtitle_groups_source="heuristic",
        )
        res = await client.patch(
            f"/api/v1/resources/{rid}",
            json={"subtitle_group": "组A", "subtitle_groups": ["组B"]},
        )
        assert res.status_code == 422
        assert "disagree" in res.json()["error"]["message"]
        async with db_session_factory() as s:
            from app.models.file_resource import FileResource

            row = await s.get(FileResource, rid)
            assert row.subtitle_group == "原组"
            assert row.subtitle_groups == ["原组"]
            assert row.subtitle_groups_source == "heuristic"

    async def test_heal_failure_swallowed(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        rid = await _make_resource(
            db_session_factory, sample_channel.id, episode=5,
            episode_confidence="raw",
        )
        monkeypatch.setattr(
            "app.services.episode_history.heal_sibling_episodes",
            AsyncMock(side_effect=RuntimeError("heal boom")),
        )
        res = await client.patch(f"/api/v1/resources/{rid}", json={"episode": 7})
        assert res.status_code == 200
        assert res.json()["data"]["episode"] == 7

    async def test_agent_enqueue_failure_swallowed(
        self, client, sample_channel, sample_downloader, db_session_factory,
        monkeypatch,
    ):
        from types import SimpleNamespace

        from app.models.agent import Agent

        async with db_session_factory() as s:
            s.add(Agent(
                id=_uuid(), name="A", channel_id=sample_channel.id,
                downloader_id=sample_downloader.id, status="active",
            ))
            await s.commit()
        rid = await _make_resource(
            db_session_factory, sample_channel.id, episode=5,
            episode_confidence="raw",
        )
        enqueue = AsyncMock(side_effect=RuntimeError("queue down"))
        monkeypatch.setattr(
            "app.services.task_queue.task_queue", SimpleNamespace(enqueue=enqueue),
        )
        res = await client.patch(f"/api/v1/resources/{rid}", json={"episode": 7})
        assert res.status_code == 200
        assert res.json()["data"]["episode"] == 7


class TestBatchAnalysisCacheHelpers:
    """Internal cache helpers exercised directly: analysis storage creates then
    updates, and the torrent re-cache no-ops on a missing resource."""

    async def test_store_batch_analysis_create_then_update(
        self, client, db_session_factory, monkeypatch,
    ):
        from sqlalchemy import select

        from app.api.v1.resources import _store_batch_analysis
        from app.models.metadata_cache import MetadataCache

        monkeypatch.setattr(
            "app.api.v1.resources.async_session_factory", db_session_factory,
        )
        await _store_batch_analysis("fp-key", {"suggestion": "v1"})
        await _store_batch_analysis("fp-key", {"suggestion": "v2"})
        async with db_session_factory() as s:
            rows = (await s.execute(
                select(MetadataCache).where(MetadataCache.title == "fp-key")
            )).scalars().all()
        assert len(rows) == 1
        assert rows[0].metadata_json == {"suggestion": "v2"}

    async def test_retry_torrent_cache_skips_missing_resource(self, client, db_session):
        from app.api.v1.resources import _retry_torrent_cache

        await _retry_torrent_cache(db_session, str(uuid.uuid4()))


class TestAnalyzeBatchSuggestFailure:
    """POST /resources/{id}/analyze-batch: an LLM analysis failure degrades to
    a null suggestion instead of an error response."""

    async def test_suggest_failure_swallowed(
        self, client, sample_channel, db_session_factory, monkeypatch,
    ):
        rid = await _make_resource(db_session_factory, sample_channel.id)

        async def fake_resolve(db, resource):
            return [{"name": "A.mkv", "size": 100}], "torrent_cache"

        monkeypatch.setattr("app.api.v1.resources._resolve_resource_files", fake_resolve)
        monkeypatch.setattr(
            "app.services.batch_content_analysis.suggest_batch_content",
            AsyncMock(side_effect=RuntimeError("llm boom")),
        )
        res = await client.post(f"/api/v1/resources/{rid}/analyze-batch")
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["suggestion"] is None
        assert body["listing_source"] == "torrent_cache"
