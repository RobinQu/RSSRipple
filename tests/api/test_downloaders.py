"""API tests for downloader endpoints."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

TEST_FIELD_MAPPING = {
    "list_locator": {"source": "entries"},
    "field_mappings": {"torrent_url": {"source": "link"}},
}


class TestDownloadersCRUD:
    async def test_create_downloader(self, client):
        res = await client.post("/api/v1/downloaders", json={
            "name": "DL", "type": "transmission",
            "url": "http://127.0.0.1:9091/transmission/rpc",
            "download_dir": "/downloads/rssripple",
        })
        assert res.status_code == 201
        assert res.json()["data"]["name"] == "DL"
        assert res.json()["data"]["download_dir"] == "/downloads/rssripple"
        assert res.json()["data"]["keep_seeding"] is False
        assert res.json()["data"]["auto_delete_on_completion"] is True

    async def test_keep_seeding_create_and_update(self, client):
        res = await client.post("/api/v1/downloaders", json={
            "name": "PT", "type": "transmission",
            "url": "http://127.0.0.1:9092/transmission/rpc",
            "download_dir": "/downloads/pt",
            "keep_seeding": True,
        })
        assert res.status_code == 201
        assert res.json()["data"]["keep_seeding"] is True
        assert res.json()["data"]["auto_delete_on_completion"] is False
        downloader_id = res.json()["data"]["id"]

        res = await client.put(
            f"/api/v1/downloaders/{downloader_id}",
            json={"keep_seeding": False},
        )
        assert res.status_code == 200
        assert res.json()["data"]["keep_seeding"] is False
        res = await client.get(f"/api/v1/downloaders/{downloader_id}")
        assert res.json()["data"]["keep_seeding"] is False
        res = await client.put(
            f"/api/v1/downloaders/{downloader_id}",
            json={"keep_seeding": None},
        )
        assert res.status_code == 422

    async def test_retired_auto_delete_field_maps_inversely(self, client):
        res = await client.post("/api/v1/downloaders", json={
            "name": "PT-legacy", "type": "transmission",
            "url": "http://127.0.0.1:9093/transmission/rpc",
            "download_dir": "/downloads/pt-legacy",
            "auto_delete_on_completion": False,
        })
        assert res.status_code == 201
        assert res.json()["data"]["keep_seeding"] is True
        downloader_id = res.json()["data"]["id"]

        res = await client.put(
            f"/api/v1/downloaders/{downloader_id}",
            json={"auto_delete_on_completion": True},
        )
        assert res.status_code == 200
        assert res.json()["data"]["keep_seeding"] is False

        res = await client.put(
            f"/api/v1/downloaders/{downloader_id}",
            json={"keep_seeding": True, "auto_delete_on_completion": True},
        )
        assert res.status_code == 422
        res = await client.put(
            f"/api/v1/downloaders/{downloader_id}",
            json={"auto_delete_on_completion": None},
        )
        assert res.status_code == 422

    async def test_create_downloader_rejects_relative_download_dir(self, client):
        res = await client.post("/api/v1/downloaders", json={
            "name": "DL", "type": "transmission",
            "url": "http://127.0.0.1:9091/transmission/rpc",
            "download_dir": "downloads/rssripple",
        })
        assert res.status_code == 422

    async def test_list_downloaders(self, client, sample_downloader):
        res = await client.get("/api/v1/downloaders")
        assert res.status_code == 200
        assert res.json()["meta"]["total"] >= 1

    async def test_get_downloader(self, client, sample_downloader):
        res = await client.get(f"/api/v1/downloaders/{sample_downloader.id}")
        assert res.status_code == 200
        assert res.json()["data"]["id"] == sample_downloader.id

    async def test_update_downloader(self, client, sample_downloader):
        res = await client.put(
            f"/api/v1/downloaders/{sample_downloader.id}",
            json={"name": "Renamed"},
        )
        assert res.status_code == 200
        assert res.json()["data"]["name"] == "Renamed"

    async def test_delete_downloader(self, client, sample_downloader):
        res = await client.delete(f"/api/v1/downloaders/{sample_downloader.id}")
        assert res.status_code == 200
        res2 = await client.get(f"/api/v1/downloaders/{sample_downloader.id}")
        assert res2.status_code == 404

    async def test_get_404(self, client):
        res = await client.get("/api/v1/downloaders/nope")
        assert res.status_code == 404


class TestDownloaderVolumeBinding:
    """R1 卷绑定：volume_id + volume_subpath 取代 P1 的 path_map。"""

    async def _create_volume(self, client, mount_path: str, name: str = "vol"):
        res = await client.post(
            "/api/v1/volumes", json={"name": name, "mount_path": mount_path}
        )
        assert res.status_code == 201
        return res.json()["data"]["id"]

    async def test_create_with_volume_binding(self, client, tmp_path):
        volume_id = await self._create_volume(client, str(tmp_path))
        res = await client.post("/api/v1/downloaders", json={
            "name": "DL", "type": "transmission",
            "url": "http://127.0.0.1:9091/transmission/rpc",
            "download_dir": "/downloads/rssripple",
            "volume_id": volume_id, "volume_subpath": "rss/complete",
        })
        assert res.status_code == 201
        data = res.json()["data"]
        assert data["volume_id"] == volume_id
        assert data["volume_subpath"] == "rss/complete"

    async def test_create_without_binding_is_identity(self, client):
        res = await client.post("/api/v1/downloaders", json={
            "name": "DL", "type": "transmission",
            "url": "http://127.0.0.1:9091/transmission/rpc",
            "download_dir": "/downloads/rssripple",
        })
        assert res.status_code == 201
        data = res.json()["data"]
        assert data["volume_id"] is None
        assert data["volume_subpath"] is None

    async def test_create_volume_not_found(self, client):
        res = await client.post("/api/v1/downloaders", json={
            "name": "DL", "type": "transmission",
            "url": "http://127.0.0.1:9091/transmission/rpc",
            "download_dir": "/downloads/rssripple",
            "volume_id": "no-such-volume",
        })
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "NOT_FOUND"

    async def test_create_rejects_absolute_volume_subpath(self, client, tmp_path):
        volume_id = await self._create_volume(client, str(tmp_path))
        res = await client.post("/api/v1/downloaders", json={
            "name": "DL", "type": "transmission",
            "url": "http://127.0.0.1:9091/transmission/rpc",
            "download_dir": "/downloads/rssripple",
            "volume_id": volume_id, "volume_subpath": "/abs/path",
        })
        assert res.status_code == 422

    async def test_create_rejects_subpath_without_volume(self, client):
        res = await client.post("/api/v1/downloaders", json={
            "name": "DL", "type": "transmission",
            "url": "http://127.0.0.1:9091/transmission/rpc",
            "download_dir": "/downloads/rssripple",
            "volume_subpath": "rss",
        })
        assert res.status_code == 422

    async def test_create_volume_subpath_empty_string_normalizes_to_null(
        self, client, tmp_path
    ):
        volume_id = await self._create_volume(client, str(tmp_path))
        res = await client.post("/api/v1/downloaders", json={
            "name": "DL", "type": "transmission",
            "url": "http://127.0.0.1:9091/transmission/rpc",
            "download_dir": "/downloads/rssripple",
            "volume_id": volume_id, "volume_subpath": "",
        })
        assert res.status_code == 201
        assert res.json()["data"]["volume_subpath"] is None

    async def test_update_bind_and_unbind(self, client, sample_downloader, tmp_path):
        volume_id = await self._create_volume(client, str(tmp_path))
        res = await client.put(
            f"/api/v1/downloaders/{sample_downloader.id}",
            json={"volume_id": volume_id, "volume_subpath": "complete"},
        )
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["volume_id"] == volume_id
        assert data["volume_subpath"] == "complete"
        # 只更新子路径（沿用已存卷）
        res = await client.put(
            f"/api/v1/downloaders/{sample_downloader.id}",
            json={"volume_subpath": "other"},
        )
        assert res.status_code == 200
        assert res.json()["data"]["volume_subpath"] == "other"
        # 解绑 → 恒等
        res = await client.put(
            f"/api/v1/downloaders/{sample_downloader.id}",
            json={"volume_id": None, "volume_subpath": None},
        )
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["volume_id"] is None
        assert data["volume_subpath"] is None

    async def test_update_volume_not_found(self, client, sample_downloader):
        res = await client.put(
            f"/api/v1/downloaders/{sample_downloader.id}",
            json={"volume_id": "no-such-volume"},
        )
        assert res.status_code == 404


class TestDownloaderActions:
    async def test_test_endpoint(self, client, sample_downloader, mock_transmission):
        res = await client.post(f"/api/v1/downloaders/{sample_downloader.id}/test")
        assert res.status_code == 200
        assert res.json()["data"]["success"] is True
        assert res.json()["data"]["free_space"] is not None

    async def test_torrents_live(self, client, sample_downloader, mock_transmission):
        res = await client.get(f"/api/v1/downloaders/{sample_downloader.id}/torrents")
        assert res.status_code == 200

    async def test_tasks_list(self, client, sample_downloader):
        res = await client.get(f"/api/v1/downloaders/{sample_downloader.id}/tasks")
        assert res.status_code == 200

    async def test_test_endpoint_failure(self, client, sample_downloader, mock_transmission):
        mock_transmission.test_connection.return_value = (False, "connection refused")
        res = await client.post(f"/api/v1/downloaders/{sample_downloader.id}/test")
        assert res.status_code == 200
        assert res.json()["data"]["success"] is False

    async def test_test_endpoint_free_space_failure(self, client, sample_downloader, mock_transmission):
        mock_transmission.free_space.side_effect = RuntimeError("no such directory")
        res = await client.post(f"/api/v1/downloaders/{sample_downloader.id}/test")
        assert res.status_code == 200
        assert res.json()["data"]["success"] is False
        assert "download_dir check failed" in res.json()["data"]["message"]

    async def test_test_endpoint_with_form_overrides(
        self, client, sample_downloader, mock_transmission, monkeypatch, db_session
    ):
        """Edit-form probe: unsaved form values override the stored config for
        the probe only, and the stored health status is left untouched."""
        from app.clients import transmission as tx_mod

        seen = {}
        orig_init = tx_mod.TransmissionWrapper.__init__

        def spy_init(self, *a, **kw):
            downloader = kw.get("downloader") if "downloader" in kw else (a[0] if a else None)
            seen["url"] = downloader.url if downloader is not None else kw.get("url")
            orig_init(self, *a, **kw)

        monkeypatch.setattr(tx_mod.TransmissionWrapper, "__init__", spy_init)

        res = await client.post(
            f"/api/v1/downloaders/{sample_downloader.id}/test",
            json={"url": "http://10.0.0.2:9091/transmission/rpc", "download_dir": "/downloads/complete"},
        )
        assert res.status_code == 200
        assert res.json()["data"]["success"] is True
        # The probe used the form's URL and download_dir, not the stored ones.
        assert seen["url"] == "http://10.0.0.2:9091/transmission/rpc"
        mock_transmission.free_space.assert_awaited_with("/downloads/complete")
        # Status is persisted only for stored-config probes.
        await db_session.refresh(sample_downloader)
        assert sample_downloader.status == "disconnected"

    async def test_torrents_live_error(self, client, sample_downloader, mock_transmission):
        mock_transmission.list_torrents.side_effect = Exception("conn err")
        res = await client.get(f"/api/v1/downloaders/{sample_downloader.id}/torrents")
        assert res.status_code == 502
        body = res.json()
        assert body["error"]["code"] == "TRANSMISSION_ERROR"
        # Internal exception details must not leak into the response.
        assert "conn err" not in body["error"]["message"]
        assert body["meta"] == {}

    async def test_delete_rejects_linked_agents(self, client, sample_downloader):
        # Create an agent pointing at this downloader first
        with patch("app.api.v1.channels.validate_rss_url", AsyncMock(return_value=(True, "ok", 5, 5))):
            ch = await client.post("/api/v1/channels", json={
                "name": "DCh", "type": "rss_feed", "url": "https://x/rss",
                "field_mapping": TEST_FIELD_MAPPING,
            })
        ch_id = ch.json()["data"]["id"]
        agent_res = await client.post("/api/v1/agents", json={
            "name": "DA", "channel_id": ch_id, "downloader_id": sample_downloader.id,
            "scope_channel_wide": True,
        })
        agent_id = agent_res.json()["data"]["id"]
        # Delete downloader
        res = await client.delete(f"/api/v1/downloaders/{sample_downloader.id}")
        assert res.status_code == 409
        body = res.json()
        assert body["success"] is False
        # F1: response must include the specific agents blocking the delete
        # so the UI can offer a "jump to agent" link. Verify both id and
        # human-readable name appear.
        details = body["error"].get("details") or {}
        agents = details.get("agents") or []
        assert len(agents) == 1
        assert agents[0]["id"] == agent_id
        assert agents[0]["name"] == "DA"
        assert "DA" in body["error"]["message"]

    async def test_test_404(self, client):
        res = await client.post("/api/v1/downloaders/nope/test")
        assert res.status_code == 404

    async def test_torrents_404(self, client):
        res = await client.get("/api/v1/downloaders/nope/torrents")
        assert res.status_code == 404

    async def test_tasks_404(self, client):
        res = await client.get("/api/v1/downloaders/nope/tasks")
        assert res.status_code == 404


class TestDownloaderTestVolumeCheck:
    """「测试连接」同时校验卷配置有效性（存在且可读可写）。"""

    async def _create_volume(self, client, mount_path, name="vol"):
        res = await client.post(
            "/api/v1/volumes", json={"name": name, "mount_path": mount_path}
        )
        assert res.status_code == 201
        return res.json()["data"]["id"]

    async def _create_bound_downloader(self, client, volume_id, volume_subpath=None):
        res = await client.post("/api/v1/downloaders", json={
            "name": "BoundDL", "type": "transmission",
            "url": "http://127.0.0.1:9091/transmission/rpc",
            "download_dir": "/downloads/rssripple",
            "volume_id": volume_id,
            "volume_subpath": volume_subpath,
        })
        assert res.status_code == 201
        return res.json()["data"]["id"]

    async def test_bound_volume_valid(self, client, tmp_path, mock_transmission):
        volume_id = await self._create_volume(client, str(tmp_path))
        (tmp_path / "sub").mkdir()
        dl_id = await self._create_bound_downloader(client, volume_id, "sub")
        res = await client.post(f"/api/v1/downloaders/{dl_id}/test")
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["success"] is True
        assert data["volume_check"] == {
            "exists": True, "readable": True, "writable": True,
        }

    async def test_bound_volume_missing_subpath(self, client, tmp_path, mock_transmission):
        volume_id = await self._create_volume(client, str(tmp_path))
        dl_id = await self._create_bound_downloader(client, volume_id, "missing")
        res = await client.post(f"/api/v1/downloaders/{dl_id}/test")
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["success"] is False
        assert data["volume_check"]["exists"] is False
        assert "volume path does not exist" in data["message"]

    async def test_override_volume_binding(self, client, sample_downloader, tmp_path, mock_transmission):
        volume_id = await self._create_volume(client, str(tmp_path))
        (tmp_path / "complete").mkdir()
        res = await client.post(
            f"/api/v1/downloaders/{sample_downloader.id}/test",
            json={"volume_id": volume_id, "volume_subpath": "complete"},
        )
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["success"] is True
        assert data["volume_check"]["exists"] is True

    async def test_override_null_unbinds(self, client, sample_downloader, mock_transmission):
        res = await client.post(
            f"/api/v1/downloaders/{sample_downloader.id}/test",
            json={"volume_id": None, "volume_subpath": None},
        )
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["success"] is True
        assert data["volume_check"] is None


class TestDownloaderTaskSorting:
    """GET /downloaders/{id}/tasks ``sort`` param: comma-separated
    ``key:asc|desc`` entries applied in order; default is incomplete-first,
    newest-enqueued-first."""

    async def _make_tasks(self, db_session, sample_downloader, sample_channel):
        import uuid
        from datetime import UTC, datetime, timedelta

        from app.models.download_task import DownloadTask
        from app.models.file_resource import FileResource

        base = datetime(2026, 1, 1, tzinfo=UTC)
        specs = [
            # (status, created offset minutes, progress, title)
            ("completed", 30, 1.0, "B done"),
            ("downloading", 10, 0.5, "A active"),
            ("pending", 20, 0.0, "C waiting"),
            ("cancelled", 40, 0.2, "D cancelled"),
        ]
        ids = []
        for status, mins, prog, title in specs:
            rid = str(uuid.uuid4())
            db_session.add(FileResource(
                id=rid,
                channel_id=sample_channel.id,
                guid=str(uuid.uuid4()),
                title_raw=title,
                torrent_url=f"magnet:?xt=urn:btih:{rid}",
            ))
            task = DownloadTask(
                id=str(uuid.uuid4()),
                file_resource_id=rid,
                downloader_id=sample_downloader.id,
                download_dir="/downloads/rssripple",
                status=status,
                progress=prog,
                created_at=base + timedelta(minutes=mins),
            )
            db_session.add(task)
            ids.append(task.id)
        await db_session.commit()
        return ids

    async def _ids(self, client, downloader_id, sort=None):
        url = f"/api/v1/downloaders/{downloader_id}/tasks"
        if sort:
            url += f"?sort={sort}"
        res = await client.get(url)
        assert res.status_code == 200
        return [t["id"] for t in res.json()["data"]]

    async def test_default_sort_incomplete_first_then_newest(
        self, client, db_session, sample_downloader, sample_channel
    ):
        ids = await self._make_tasks(db_session, sample_downloader, sample_channel)
        got = await self._ids(client, sample_downloader.id)
        # pending(20min) > downloading(10min) within the incomplete group;
        # cancelled(40min) > completed(30min) within the finished group.
        assert got == [ids[2], ids[1], ids[3], ids[0]]

    async def test_explicit_created_at_asc(
        self, client, db_session, sample_downloader, sample_channel
    ):
        ids = await self._make_tasks(db_session, sample_downloader, sample_channel)
        got = await self._ids(client, sample_downloader.id, "created_at:asc")
        assert got == [ids[1], ids[2], ids[0], ids[3]]

    async def test_status_desc_finished_first(
        self, client, db_session, sample_downloader, sample_channel
    ):
        ids = await self._make_tasks(db_session, sample_downloader, sample_channel)
        got = await self._ids(client, sample_downloader.id, "status:desc,created_at:desc")
        assert got == [ids[3], ids[0], ids[2], ids[1]]

    async def test_title_sort_uses_resource_join(
        self, client, db_session, sample_downloader, sample_channel
    ):
        ids = await self._make_tasks(db_session, sample_downloader, sample_channel)
        got = await self._ids(client, sample_downloader.id, "title:asc")
        assert got == [ids[1], ids[0], ids[2], ids[3]]

    async def test_unknown_keys_fall_back_to_default(
        self, client, db_session, sample_downloader, sample_channel
    ):
        ids = await self._make_tasks(db_session, sample_downloader, sample_channel)
        got = await self._ids(client, sample_downloader.id, "bogus:asc")
        assert got == [ids[2], ids[1], ids[3], ids[0]]


class TestDownloaderTaskResourceTitle:
    async def test_collection_only_resource_exposes_collection_name(
        self, client, db_session, sample_downloader, sample_channel
    ):
        """Task payloads use FileResourceResponse, so collection-only packs
        expose the derived collection_name for collection-aware titles."""
        import uuid

        from app.models.download_task import DownloadTask
        from app.models.file_resource import FileResource
        from app.models.work_collection import WorkCollection

        rid = str(uuid.uuid4())
        collection = WorkCollection(
            id=str(uuid.uuid4()), title_cn="西部世界", title_en="Westworld",
        )
        db_session.add(collection)
        await db_session.flush()
        db_session.add(FileResource(
            id=rid,
            channel_id=sample_channel.id,
            guid=str(uuid.uuid4()),
            title_raw="[G] 西部世界 S01-S04 1080p",
            title_cn="西部世界 第一季",
            torrent_url=f"magnet:?xt=urn:btih:{rid}",
            is_batch=True,
            batch_scope="multi_season",
            collection_id=collection.id,
        ))
        db_session.add(DownloadTask(
            id=str(uuid.uuid4()),
            file_resource_id=rid,
            downloader_id=sample_downloader.id,
            download_dir="/downloads/rssripple",
            status="downloading",
        ))
        await db_session.commit()

        res = await client.get(f"/api/v1/downloaders/{sample_downloader.id}/tasks")
        assert res.status_code == 200
        item = res.json()["data"][0]
        assert item["file_resource"]["collection_id"] == collection.id
        assert item["file_resource"]["collection_name"] == "西部世界"


class TestDownloaderTaskEffectiveStatus:
    """GET /downloaders/{id}/tasks display status: the raw row lies about
    completion — organize cleanup flips a *completed* task to ``cancelled``
    after moving its files into the library. ``completed_at`` is the reliable
    marker (same semantics as the channel resource list's dispatch outcome):
    cancelled + completed_at → ``completed``, or ``organized`` when the
    task's organize plan is done; a genuine cancel (no completed_at) stays
    ``cancelled``."""

    async def _make_cancelled_task(
        self, db_session, sample_downloader, sample_channel, *, completed: bool
    ):
        import uuid
        from datetime import UTC, datetime

        from app.models.download_task import DownloadTask
        from app.models.file_resource import FileResource

        rid = str(uuid.uuid4())
        db_session.add(FileResource(
            id=rid,
            channel_id=sample_channel.id,
            guid=str(uuid.uuid4()),
            title_raw="res",
            torrent_url=f"magnet:?xt=urn:btih:{rid}",
        ))
        task = DownloadTask(
            id=str(uuid.uuid4()),
            file_resource_id=rid,
            downloader_id=sample_downloader.id,
            download_dir="/downloads/rssripple",
            status="cancelled",
            progress=1.0 if completed else 0.2,
            completed_at=datetime(2026, 1, 1, tzinfo=UTC) if completed else None,
        )
        db_session.add(task)
        await db_session.commit()
        return task

    async def _statuses(self, client, downloader_id):
        res = await client.get(f"/api/v1/downloaders/{downloader_id}/tasks")
        assert res.status_code == 200
        return {t["id"]: t["status"] for t in res.json()["data"]}

    async def test_genuine_cancel_stays_cancelled(
        self, client, db_session, sample_downloader, sample_channel
    ):
        task = await self._make_cancelled_task(
            db_session, sample_downloader, sample_channel, completed=False
        )
        got = await self._statuses(client, sample_downloader.id)
        assert got[task.id] == "cancelled"

    async def test_status_filter_completed_includes_organized(
        self, client, db_session, sample_downloader, sample_channel
    ):
        organized = await self._make_cancelled_task(
            db_session, sample_downloader, sample_channel, completed=True
        )
        genuine = await self._make_cancelled_task(
            db_session, sample_downloader, sample_channel, completed=False
        )
        res = await client.get(
            f"/api/v1/downloaders/{sample_downloader.id}/tasks?status=completed"
        )
        assert res.status_code == 200
        got = {t["id"]: t["status"] for t in res.json()["data"]}
        assert set(got) == {organized.id}
        assert got[organized.id] == "completed"
        res = await client.get(
            f"/api/v1/downloaders/{sample_downloader.id}/tasks?status=cancelled"
        )
        got = {t["id"]: t["status"] for t in res.json()["data"]}
        assert set(got) == {genuine.id}

    async def test_completed_then_cancelled_shows_completed(
        self, client, db_session, sample_downloader, sample_channel
    ):
        task = await self._make_cancelled_task(
            db_session, sample_downloader, sample_channel, completed=True
        )
        got = await self._statuses(client, sample_downloader.id)
        assert got[task.id] == "completed"

    async def test_completed_with_done_plan_shows_organized(
        self, client, db_session, sample_downloader, sample_channel
    ):
        from app.models.download_notification import DownloadNotification
        from app.models.organize_plan import OrganizePlan

        task = await self._make_cancelled_task(
            db_session, sample_downloader, sample_channel, completed=True
        )
        notification = DownloadNotification(download_task_id=task.id, payload={})
        db_session.add(notification)
        await db_session.flush()
        db_session.add(OrganizePlan(
            notification_id=notification.id, status="done", payload={}
        ))
        await db_session.commit()
        got = await self._statuses(client, sample_downloader.id)
        assert got[task.id] == "organized"


class TestManualTaskImport:
    @pytest.fixture(autouse=True)
    def _request_database(self, db_session_factory, monkeypatch):
        # Import wakes a durable reparse request after commit; its delivery
        # bookkeeping opens the global committer/session factory.
        monkeypatch.setattr("app.database.async_session_factory", db_session_factory)

    async def _mock_downloader(self, client, keep_seeding=False):
        res = await client.post("/api/v1/downloaders", json={
            "name": "Mock import target",
            "type": "mock",
            "download_dir": "/tmp/mock-downloads",
            "keep_seeding": keep_seeding,
        })
        assert res.status_code == 201
        return res.json()["data"]

    @staticmethod
    def _torrent_bytes(name="Upload.Movie.2026.mkv"):
        import bencodepy

        return bencodepy.encode({
            b"info": {
                b"name": name.encode(),
                b"length": 1234,
                b"piece length": 16384,
                b"pieces": b"x" * 20,
            }
        })

    async def test_import_magnets_creates_tasks_and_visible_internal_channel(
        self, client, sample_channel, db_session_factory
    ):
        dl = await self._mock_downloader(client)
        links = [
            "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Example.Show.S01E01",
            "magnet:?xt=urn:btih:" + "b" * 40,
        ]
        res = await client.post(
            f"/api/v1/downloaders/{dl['id']}/tasks/import",
            json={"magnet_links": links, "keep_seeding": True},
        )
        assert res.status_code == 201
        data = res.json()["data"]
        assert len(data["created"]) == 2
        assert data["failed"] == []
        assert {item["title"] for item in data["created"]} == {
            "Example.Show.S01E01", "Magnet bbbbbbbbbbbb",
        }
        assert all(item["status"] == "downloading" for item in data["created"])
        assert all(item["metadata_queued"] is True for item in data["created"])

        tasks = await client.get(f"/api/v1/downloaders/{dl['id']}/tasks")
        assert tasks.json()["meta"]["total"] == 2
        assert all(task["agent_id"] is None for task in tasks.json()["data"])
        assert all(task["keep_seeding"] is True for task in tasks.json()["data"])
        assert all(task["file_resource"]["torrent_url"].startswith("magnet:")
                   for task in tasks.json()["data"])

        from sqlalchemy import select

        from app.models.resource_reparse_request import ResourceReparseRequest

        async with db_session_factory() as session:
            requests = (await session.execute(
                select(ResourceReparseRequest)
            )).scalars().all()
        assert {request.resource_id for request in requests} == {
            item["resource_id"] for item in data["created"]
        }

        # A second import reuses the existing internal channel.
        again = await client.post(
            f"/api/v1/downloaders/{dl['id']}/tasks/import",
            json={"magnet_links": ["magnet:?xt=urn:btih:" + "d" * 40]},
        )
        assert again.status_code == 201
        assert len(again.json()["data"]["created"]) == 1

        channels = await client.get("/api/v1/channels")
        assert channels.status_code == 200
        assert channels.json()["meta"]["total"] == 2
        manual = next(
            item for item in channels.json()["data"]
            if item["url"] == "manual://downloads"
        )
        assert manual["name"] == "Manual Imports"
        assert manual["status"] == "inactive"
        assert manual["metadata_agent_enabled"] is True
        assert {item["id"] for item in channels.json()["data"]} == {
            sample_channel.id, manual["id"],
        }

        # The visible internal channel is protected from feed lifecycle actions,
        # but its metadata configuration remains editable.
        resumed = await client.post(f"/api/v1/channels/{manual['id']}/resume")
        assert resumed.status_code == 409
        deleted = await client.delete(f"/api/v1/channels/{manual['id']}")
        assert deleted.status_code == 409
        activated = await client.put(
            f"/api/v1/channels/{manual['id']}", json={"status": "active"}
        )
        assert activated.status_code == 422
        edited = await client.put(
            f"/api/v1/channels/{manual['id']}", json={"metadata_source": "tmdb"}
        )
        assert edited.status_code == 200
        assert edited.json()["data"]["metadata_source"] == "tmdb"

    async def test_import_can_skip_metadata_parsing(
        self, client, sample_channel, db_session_factory
    ):
        dl = await self._mock_downloader(client)
        res = await client.post(
            f"/api/v1/downloaders/{dl['id']}/tasks/import",
            json={
                "magnet_links": ["magnet:?xt=urn:btih:" + "f" * 40],
                "parse_metadata": False,
            },
        )
        assert res.status_code == 201
        created = res.json()["data"]["created"]
        assert len(created) == 1
        assert created[0]["metadata_queued"] is False

        from sqlalchemy import func, select

        from app.models.resource_reparse_request import ResourceReparseRequest

        async with db_session_factory() as session:
            count = await session.scalar(
                select(func.count()).select_from(ResourceReparseRequest)
            )
        assert count == 0

    async def test_imported_torrent_runs_metadata_and_binds_assignments(
        self,
        client,
        db_session_factory,
        tmp_path,
        monkeypatch,
        sample_series,
    ):
        import base64

        from sqlalchemy import select

        from app.config import settings
        from app.job_handlers import _handle_reprocess_resource_metadata
        from app.models.file_resource import FileResource
        from app.models.resource_file_assignment import ResourceFileAssignment
        from app.models.resource_reparse_request import ResourceReparseRequest
        from app.utils.time import utcnow

        monkeypatch.setattr(settings, "torrent_cache_dir", str(tmp_path))
        monkeypatch.setattr("app.job_handlers._refresh_runtime_config", AsyncMock())
        refresh = AsyncMock(return_value=True)
        monkeypatch.setattr(
            "app.services.resource_organize_refresh.enqueue_resource_organize_refresh",
            refresh,
        )

        dl = await self._mock_downloader(client)
        raw = self._torrent_bytes("Upload.Show.S01E01.mkv")
        res = await client.post(
            f"/api/v1/downloaders/{dl['id']}/tasks/import",
            json={"torrents": [{
                "filename": "show.torrent",
                "content_base64": base64.b64encode(raw).decode(),
            }]},
        )
        assert res.status_code == 201
        resource_id = res.json()["data"]["created"][0]["resource_id"]

        async with db_session_factory() as session:
            request = await session.scalar(
                select(ResourceReparseRequest).where(
                    ResourceReparseRequest.resource_id == resource_id
                )
            )
            channel_id = (
                await session.get(FileResource, resource_id)
            ).channel_id
        assert request is not None

        class FakeAgent:
            async def process(self, resource, channel, db, force_refresh=False):
                resource.series_id = sample_series.id
                resource.season = 1
                resource.episode = 1
                resource.episode_confidence = "raw"
                resource.metadata_matched_at = utcnow()

        monkeypatch.setattr(
            "app.services.metadata_agent.get_agent", lambda: FakeAgent()
        )
        result = await _handle_reprocess_resource_metadata({
            "request_id": request.id,
            "resource_id": resource_id,
            "channel_id": channel_id,
        })
        assert result == {"status": "done"}

        async with db_session_factory() as session:
            resource = await session.get(FileResource, resource_id)
            assignments = (await session.execute(
                select(ResourceFileAssignment).where(
                    ResourceFileAssignment.resource_id == resource_id
                )
            )).scalars().all()
        assert resource.series_id == sample_series.id
        assert len(assignments) == 1
        assert assignments[0].file_role == "episode"
        assert assignments[0].series_id == sample_series.id
        assert assignments[0].season == 1
        assert assignments[0].episode_start == 1
        refresh.assert_awaited_once_with(resource_id)

    async def test_import_torrent_upload_caches_bytes(
        self, client, db_session_factory, tmp_path, monkeypatch
    ):
        import base64
        from pathlib import Path

        from app.config import settings

        monkeypatch.setattr(settings, "torrent_cache_dir", str(tmp_path))
        dl = await self._mock_downloader(client)
        payload = base64.b64encode(self._torrent_bytes()).decode()
        res = await client.post(
            f"/api/v1/downloaders/{dl['id']}/tasks/import",
            json={"torrents": [{"filename": "upload.torrent", "content_base64": payload}]},
        )
        assert res.status_code == 201
        data = res.json()["data"]
        assert len(data["created"]) == 1
        assert data["created"][0]["title"] == "Upload.Movie.2026.mkv"

        from app.models.file_resource import FileResource

        async with db_session_factory() as session:
            resource = await session.get(FileResource, data["created"][0]["resource_id"])
        assert resource is not None
        assert resource.title_raw == "Upload.Movie.2026.mkv"
        assert resource.torrent_file is not None
        assert Path(resource.torrent_file).read_bytes() == self._torrent_bytes()
        assert resource.torrent_file.startswith(str(tmp_path))
        assert resource.torrent_url.startswith("magnet:?xt=urn:btih:")
        assert resource.confirmation_ignored_at is not None

    async def test_import_reports_invalid_items_and_keeps_valid_ones(
        self, client, sample_channel
    ):
        dl = await self._mock_downloader(client)
        res = await client.post(
            f"/api/v1/downloaders/{dl['id']}/tasks/import",
            json={
                "magnet_links": [
                    "magnet:?xt=urn:btih:" + "c" * 40 + "&dn=Valid",
                    "not-a-magnet",
                ],
                "torrents": [{"filename": "bad.torrent", "content_base64": "bm90IGEgdG9ycmVudA=="}],
            },
        )
        assert res.status_code == 201
        data = res.json()["data"]
        assert len(data["created"]) == 1
        assert {item["kind"] for item in data["failed"]} == {"magnet", "torrent"}
        assert all(item["message"] for item in data["failed"])

    async def test_placeholder_magnet_title_is_promoted_before_metadata(
        self,
        client,
        db_session_factory,
        tmp_path,
        monkeypatch,
        sample_series,
    ):
        from app.job_handlers import _handle_reprocess_resource_metadata
        from app.models.file_resource import FileResource
        from app.services.resource_reparse_requests import create_request
        from app.utils.time import utcnow

        monkeypatch.setattr("app.job_handlers._refresh_runtime_config", AsyncMock())
        monkeypatch.setattr(
            "app.services.resource_organize_refresh.enqueue_resource_organize_refresh",
            AsyncMock(return_value=True),
        )
        captured: dict[str, str | None] = {}

        class FakeAgent:
            async def process(self, resource, channel, db, force_refresh=False):
                captured["title_raw"] = resource.title_raw
                captured["search_title"] = resource.search_title
                resource.series_id = sample_series.id
                resource.season = 1
                resource.episode = 1
                resource.episode_confidence = "raw"
                resource.metadata_matched_at = utcnow()

        monkeypatch.setattr(
            "app.services.metadata_agent.get_agent", lambda: FakeAgent()
        )
        dl = await self._mock_downloader(client)
        res = await client.post(
            f"/api/v1/downloaders/{dl['id']}/tasks/import",
            json={
                "magnet_links": ["magnet:?xt=urn:btih:" + "9" * 40],
                "parse_metadata": False,
            },
        )
        assert res.status_code == 201
        resource_id = res.json()["data"]["created"][0]["resource_id"]

        cached = tmp_path / "resolved.torrent"
        cached.write_bytes(self._torrent_bytes("Placeholder.Show.S01E01.mkv"))
        async with db_session_factory() as session:
            resource = await session.get(FileResource, resource_id)
            assert resource is not None
            assert resource.title_raw.startswith("Magnet ")
            resource.torrent_file = str(cached)
            request = await create_request(session, resource_id, resource.channel_id)
            await session.commit()
            channel_id = resource.channel_id
        assert request is not None

        result = await _handle_reprocess_resource_metadata({
            "request_id": request.id,
            "resource_id": resource_id,
            "channel_id": channel_id,
        })
        assert result == {"status": "done"}
        assert captured["title_raw"] == "Placeholder.Show.S01E01.mkv"
        assert captured["search_title"] == "Placeholder Show"

        async with db_session_factory() as session:
            resource = await session.get(FileResource, resource_id)
        assert resource.title_raw == "Placeholder.Show.S01E01.mkv"
        assert resource.series_id == sample_series.id

    async def test_import_validation_and_downloader_lookup(self, client):
        res = await client.post(
            "/api/v1/downloaders/missing/tasks/import",
            json={"magnet_links": ["magnet:?xt=urn:btih:" + "d" * 40]},
        )
        assert res.status_code == 404

        dl = await self._mock_downloader(client)
        res = await client.post(
            f"/api/v1/downloaders/{dl['id']}/tasks/import", json={}
        )
        assert res.status_code == 422

        too_many = ["magnet:?xt=urn:btih:" + "e" * 40] * 51
        res = await client.post(
            f"/api/v1/downloaders/{dl['id']}/tasks/import",
            json={"magnet_links": too_many},
        )
        assert res.status_code == 422
