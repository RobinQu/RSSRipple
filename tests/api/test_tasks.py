"""API tests for download task endpoints."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest


def _uuid():
    return str(uuid.uuid4())


TEST_FIELD_MAPPING = {
    "list_locator": {"source": "entries"},
    "field_mappings": {"torrent_url": {"source": "link"}},
}


@pytest.fixture
async def setup(client):
    """Create channel + downloader + agent and return their IDs."""
    with patch(
        "app.api.v1.channels.validate_rss_url",
        AsyncMock(return_value=(True, "ok", 5, 5)),
    ):
        ch = await client.post("/api/v1/channels", json={
            "name": "C", "type": "rss_feed",
            "url": "https://example.com/rss", "fetch_interval": 1800,
            "field_mapping": TEST_FIELD_MAPPING,
            "metadata_agent_enabled": False,
        })
    dl = await client.post("/api/v1/downloaders", json={
        "name": "DL", "type": "transmission",
        "url": "http://127.0.0.1:9091/transmission/rpc",
        "download_dir": "/downloads/rssripple",
    })
    a = await client.post("/api/v1/agents", json={
        "name": "A",
        "channel_id": ch.json()["data"]["id"],
        "downloader_id": dl.json()["data"]["id"],
        "scope_channel_wide": True,
    })
    return ch.json()["data"]["id"], dl.json()["data"]["id"], a.json()["data"]["id"]


class TestTasksEndpoints:
    async def test_task_list_empty(self, client, setup):
        ch, dl, aid = setup
        res = await client.get(f"/api/v1/agents/{aid}/tasks")
        assert res.status_code == 200
        assert res.json()["meta"]["total"] == 0

    async def test_task_404(self, client):
        res = await client.get("/api/v1/tasks/nope")
        assert res.status_code == 404

    async def test_list_with_status_filter(self, client, setup):
        ch, dl, aid = setup
        res = await client.get(f"/api/v1/agents/{aid}/tasks?status=downloading")
        assert res.status_code == 200

    async def test_pause_missing_task(self, client, setup):
        ch, dl, aid = setup
        res = await client.post(f"/api/v1/tasks/{_uuid()}/pause")
        assert res.status_code == 404

    async def test_retry_missing_task(self, client, setup):
        ch, dl, aid = setup
        res = await client.post(f"/api/v1/tasks/{_uuid()}/retry")
        assert res.status_code == 404

    async def test_resume_missing_task(self, client, setup):
        ch, dl, aid = setup
        res = await client.post(f"/api/v1/tasks/{_uuid()}/resume")
        assert res.status_code == 404

    async def test_delete_missing_task(self, client, setup):
        ch, dl, aid = setup
        res = await client.delete(f"/api/v1/tasks/{_uuid()}")
        assert res.status_code == 404


async def _create_resource(db_session_factory, ch_id, title_raw):
    from datetime import UTC, datetime

    from app.models.file_resource import FileResource
    rid = _uuid()
    async with db_session_factory() as s:
        r = FileResource(
            id=rid, channel_id=ch_id, guid=_uuid(),
            title_raw=title_raw, search_title=title_raw,
            torrent_url=f"magnet:?xt=urn:btih:{rid}",
            parsed_at=datetime.now(UTC),
        )
        s.add(r)
        await s.commit()
    return rid


class TestManualTaskCreate:
    async def test_direct_download_keeps_original_confirmation(
        self, client, setup, db_session_factory, mock_transmission,
    ):
        from app.models.file_resource import FileResource
        from app.models.resource_file_assignment import ResourceFileAssignment

        channel_id, downloader_id, _ = setup
        rid = await _create_resource(db_session_factory, channel_id, "[G] Unidentified - 04")
        async with db_session_factory() as db:
            file_id = _uuid()
            db.add(ResourceFileAssignment(id=file_id, resource_id=rid, file_path="Show.04.mkv", source="auto"))
            await db.commit()

        async def pending():
            response = await client.get("/api/v1/dashboard/overview")
            assert response.status_code == 200
            return next(item for item in response.json()["data"]["pending_confirmations"]
                        if item["resource"]["id"] == rid)

        before = await pending()
        assert "metadata_unlinked" in before["kinds"]
        assert before["resource"]["has_download_task"] is False
        response = await client.post("/api/v1/tasks", json={
            "resource_id": rid, "downloader_id": downloader_id, "keep_seeding": True,
        })
        assert response.status_code == 201
        task = response.json()["data"]
        assert task["agent_id"] is None and task["file_resource_id"] == rid
        assert task["keep_seeding"] is True and task["status"] == "downloading"
        mock_transmission.add_torrent.assert_awaited_once()
        after = await pending()
        assert after["kinds"] == before["kinds"]
        assert after["resource"]["has_download_task"] is True
        assert after["resource"]["download_status"] == "downloading"
        async with db_session_factory() as db:
            resource = await db.get(FileResource, rid)
            assert resource.confirmation_ignored_at is None
            assert not resource.series_id and not resource.movie_id
            assignment = await db.get(ResourceFileAssignment, file_id)
            assert assignment.resource_id == rid and assignment.file_path == "Show.04.mkv"
            assert not assignment.series_id and not assignment.movie_id

    async def test_create_success(self, client, setup, db_session_factory, mock_transmission):
        ch, dl, aid = setup
        rid = await _create_resource(db_session_factory, ch, "[G] ShowA - 01")
        res = await client.post("/api/v1/tasks", json={
            "resource_id": rid, "downloader_id": dl,
        })
        assert res.status_code == 201
        data = res.json()["data"]
        assert data["agent_id"] is None
        assert data["file_resource_id"] == rid
        assert data["downloader_id"] == dl
        assert data["download_dir"] == "/downloads/rssripple"
        assert data["keep_seeding"] is False
        assert data["auto_delete_on_completion"] is True
        assert data["status"] == "downloading"
        assert data["transmission_torrent_id"] == 42
        assert data["confirmed_at"] is not None
        mock_transmission.add_torrent.assert_awaited()

    @pytest.mark.parametrize(
        ("downloader_default", "override", "expected"),
        [(True, None, True), (True, False, False), (False, True, True)],
    )
    async def test_create_keep_seeding_inherits_downloader_and_accepts_override(
        self, client, setup, db_session_factory, mock_transmission,
        downloader_default, override, expected,
    ):
        ch, dl, aid = setup
        res = await client.put(
            f"/api/v1/downloaders/{dl}",
            json={"keep_seeding": downloader_default},
        )
        assert res.status_code == 200
        rid = await _create_resource(db_session_factory, ch, f"[G] ShowA - {_uuid()}")
        body = {"resource_id": rid, "downloader_id": dl}
        if override is not None:
            body["keep_seeding"] = override
        res = await client.post("/api/v1/tasks", json=body)
        assert res.status_code == 201
        assert res.json()["data"]["keep_seeding"] is expected

    async def test_create_accepts_retired_auto_delete_alias(
        self, client, setup, db_session_factory, mock_transmission,
    ):
        ch, dl, aid = setup
        rid = await _create_resource(db_session_factory, ch, f"[G] Legacy - {_uuid()}")
        res = await client.post("/api/v1/tasks", json={
            "resource_id": rid, "downloader_id": dl,
            "auto_delete_on_completion": False,
        })
        assert res.status_code == 201
        assert res.json()["data"]["keep_seeding"] is True

    async def test_create_submit_failure_marks_error(
        self, client, setup, db_session_factory, mock_transmission
    ):
        ch, dl, aid = setup
        rid = await _create_resource(db_session_factory, ch, "[G] ShowA - 02")
        mock_transmission.add_torrent.side_effect = RuntimeError("boom")
        res = await client.post("/api/v1/tasks", json={
            "resource_id": rid, "downloader_id": dl,
        })
        assert res.status_code == 201
        data = res.json()["data"]
        assert data["status"] == "error"
        assert "boom" in data["error_message"]

    async def test_create_resource_not_found(self, client, setup):
        ch, dl, aid = setup
        res = await client.post("/api/v1/tasks", json={
            "resource_id": _uuid(), "downloader_id": dl,
        })
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "NOT_FOUND"

    async def test_create_downloader_not_found(
        self, client, setup, db_session_factory
    ):
        ch, dl, aid = setup
        rid = await _create_resource(db_session_factory, ch, "[G] ShowA - 03")
        res = await client.post("/api/v1/tasks", json={
            "resource_id": rid, "downloader_id": _uuid(),
        })
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "NOT_FOUND"


class TestGlobalTaskList:
    async def _create_task(self, db_session_factory, ch_id, dl_id, status="downloading",
                           agent_id=None, created_at=None):
        from app.models.download_task import DownloadTask
        rid = await _create_resource(db_session_factory, ch_id, f"[G] GlobalT - {_uuid()}")
        tid = _uuid()
        async with db_session_factory() as s:
            s.add(DownloadTask(
                id=tid, agent_id=agent_id, file_resource_id=rid,
                downloader_id=dl_id, transmission_torrent_id=42,
                download_dir="/downloads/rssripple/AgentA",
                status=status, progress=0.0,
                download_speed=0, upload_speed=0, retry_count=0, max_retries=3,
                **({"created_at": created_at} if created_at else {}),
            ))
            await s.commit()
        return tid

    async def test_default_list_newest_first(self, client, setup, db_session_factory):
        from datetime import UTC, datetime
        ch, dl, aid = setup
        t1 = await self._create_task(db_session_factory, ch, dl,
                                     created_at=datetime(2024, 1, 1, tzinfo=UTC))
        t2 = await self._create_task(db_session_factory, ch, dl,
                                     created_at=datetime(2024, 1, 3, tzinfo=UTC))
        t3 = await self._create_task(db_session_factory, ch, dl,
                                     created_at=datetime(2024, 1, 2, tzinfo=UTC))
        res = await client.get("/api/v1/tasks")
        assert res.status_code == 200
        body = res.json()
        assert body["meta"]["total"] == 3
        assert [t["id"] for t in body["data"]] == [t2, t3, t1]
        item = body["data"][0]
        assert item["downloader_id"] == dl
        assert "file_resource" in item and "agent" in item

    async def test_filter_downloader_id(self, client, setup, db_session_factory):
        ch, dl, aid = setup
        await self._create_task(db_session_factory, ch, dl)
        res = await client.get(f"/api/v1/tasks?downloader_id={dl}")
        assert res.status_code == 200
        assert res.json()["meta"]["total"] == 1
        res = await client.get(f"/api/v1/tasks?downloader_id={_uuid()}")
        assert res.status_code == 200
        assert res.json()["meta"]["total"] == 0

    async def test_filter_agent_id(self, client, setup, db_session_factory):
        ch, dl, aid = setup
        await self._create_task(db_session_factory, ch, dl, agent_id=aid)
        await self._create_task(db_session_factory, ch, dl, agent_id=None)
        res = await client.get(f"/api/v1/tasks?agent_id={aid}")
        assert res.status_code == 200
        body = res.json()
        assert body["meta"]["total"] == 1
        assert body["data"][0]["agent_id"] == aid

    async def test_filter_status(self, client, setup, db_session_factory):
        ch, dl, aid = setup
        await self._create_task(db_session_factory, ch, dl, status="error")
        await self._create_task(db_session_factory, ch, dl, status="completed")
        res = await client.get("/api/v1/tasks?status=error")
        assert res.status_code == 200
        body = res.json()
        assert body["meta"]["total"] == 1
        assert body["data"][0]["status"] == "error"

    async def test_invalid_status_422(self, client, setup):
        res = await client.get("/api/v1/tasks?status=bogus")
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_pagination(self, client, setup, db_session_factory):
        ch, dl, aid = setup
        for _ in range(3):
            await self._create_task(db_session_factory, ch, dl)
        res = await client.get("/api/v1/tasks?page=1&page_size=2")
        assert res.status_code == 200
        body = res.json()
        assert len(body["data"]) == 2
        assert body["meta"]["total"] == 3
        res = await client.get("/api/v1/tasks?page=2&page_size=2")
        assert len(res.json()["data"]) == 1

    async def test_page_size_cap(self, client, setup):
        res = await client.get("/api/v1/tasks?page_size=101")
        assert res.status_code == 422


class TestAgentTaskListing:
    """GET /agents/{id}/tasks: shared task-listing capabilities — ``sort``
    spec, effective-status ``status`` filter, and the completed_at-based
    display status (cancelled rows that actually completed)."""

    async def _make_task(
        self, db_session_factory, ch_id, dl_id, aid, *,
        status, title, created_offset_min=0, completed=False,
    ):
        from datetime import UTC, datetime, timedelta

        from app.models.download_task import DownloadTask

        rid = await _create_resource(db_session_factory, ch_id, title)
        tid = _uuid()
        async with db_session_factory() as s:
            s.add(DownloadTask(
                id=tid, agent_id=aid, file_resource_id=rid,
                downloader_id=dl_id,
                download_dir="/downloads/rssripple",
                status=status, progress=0.0,
                download_speed=0, upload_speed=0, retry_count=0, max_retries=3,
                created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=created_offset_min),
                completed_at=datetime(2026, 1, 2, tzinfo=UTC) if completed else None,
            ))
            await s.commit()
        return tid

    async def test_sort_default_incomplete_first_then_newest(
        self, client, setup, db_session_factory
    ):
        ch, dl, aid = setup
        t_done = await self._make_task(
            db_session_factory, ch, dl, aid, status="completed", title="B", created_offset_min=30
        )
        t_active = await self._make_task(
            db_session_factory, ch, dl, aid, status="downloading", title="A", created_offset_min=10
        )
        t_wait = await self._make_task(
            db_session_factory, ch, dl, aid, status="pending", title="C", created_offset_min=20
        )
        res = await client.get(f"/api/v1/agents/{aid}/tasks")
        assert res.status_code == 200
        got = [t["id"] for t in res.json()["data"]]
        assert got == [t_wait, t_active, t_done]

    async def test_sort_title_uses_resource_join(self, client, setup, db_session_factory):
        ch, dl, aid = setup
        tb = await self._make_task(db_session_factory, ch, dl, aid, status="pending", title="Bbb")
        ta = await self._make_task(db_session_factory, ch, dl, aid, status="pending", title="Aaa")
        res = await client.get(f"/api/v1/agents/{aid}/tasks?sort=title:asc")
        assert [t["id"] for t in res.json()["data"]] == [ta, tb]

    async def test_status_filter_completed_includes_organized(
        self, client, setup, db_session_factory
    ):
        ch, dl, aid = setup
        # Organized row: raw cancelled but completed (organize cleanup flip).
        t_org = await self._make_task(
            db_session_factory, ch, dl, aid, status="cancelled", title="org", completed=True
        )
        t_done = await self._make_task(
            db_session_factory, ch, dl, aid, status="completed", title="done"
        )
        t_cancel = await self._make_task(
            db_session_factory, ch, dl, aid, status="cancelled", title="cancel"
        )
        res = await client.get(f"/api/v1/agents/{aid}/tasks?status=completed")
        got = {t["id"]: t["status"] for t in res.json()["data"]}
        assert set(got) == {t_org, t_done}
        # The organized row reports its effective display status.
        assert got[t_org] == "completed"

        res = await client.get(f"/api/v1/agents/{aid}/tasks?status=cancelled")
        got = {t["id"]: t["status"] for t in res.json()["data"]}
        assert set(got) == {t_cancel}
