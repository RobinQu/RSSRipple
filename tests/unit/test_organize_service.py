"""整理服务（organize_service）单元测试。

覆盖：notification→计划落库与幂等、regenerate 后 pending 计划重建（保留
人工 category）、done 短路、auto_execute 触发、待分类→classify→重渲染、
规划失败不落计划下 tick 重试、执行全链路
（移动/清理/审计）、冲突失败、待绑定计划（无 ops + 执行拒绝）、媒体服务器
刷新/任务清理失败不影响 done 状态、file_op=hardlink/copy 保种链路（源文件
保留、任务不删、恢复做种）。
DB 用 tests/unit/conftest.py 的 db_session；文件树用 tmp_path 真实目录。
"""

from __future__ import annotations

import asyncio
import os
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from app.models.download_notification import DownloadNotification
from app.models.download_task import DownloadTask
from app.models.downloader import DownloaderInstance
from app.models.file_resource import FileResource
from app.models.library import Library
from app.models.media_server import MediaServerInstance
from app.models.organize_audit import OrganizeAuditEntry
from app.models.organize_plan import OrganizePlan
from app.models.organize_plan_op import OrganizePlanOp
from app.models.organize_rule import OrganizeRule
from app.services import organize_service
from app.services.organize_service import (
    OrganizeError,
    classify_plan,
    execute_plan,
    execute_plans,
    plan_for_notifications,
    replan_open_plans,
)


def _uuid() -> str:
    return str(uuid.uuid4())


# ---------------------------------------------------------------- 造数据


def _series_payload(download_dir: str, torrent_name=None, files=None, task_id=""):
    payload = {
        "notification_id": "n-1",
        "agent": None,
        "task": {
            "download_task_id": task_id,
            "download_dir": download_dir,
            "torrent_name": torrent_name,
        },
        "resource": {
            "title_raw": "[Group] GITS - 04 [1080p]",
            "season": 1,
            "episode": 4,
            "is_batch": False,
            "episode_start": None,
            "episode_end": None,
            "subtitle_langs": [],
            "resolution": "1080p",
            "container": None,
            "title_year": None,
        },
        "work": {
            "type": "series",
            "series_id": "s-1",
            "title_en": "THE GHOST IN THE SHELL",
            "title_cn": "攻壳机动队",
            "original_title": "攻殻機動隊",
            "year": 2026,
            "content_type": "tv",
            "is_anime": True,
            "collection": None,
            "genre": ["Animation"],
            "seasons": [{"season_number": 1, "episode_count": 10}],
            "episodes": [{"season": 1, "episode": 4, "title": "机器人回旋曲"}],
        },
    }
    if files is not None:
        payload["files"] = files
    return payload


def _movie_payload(download_dir: str, torrent_name=None, files=None, task_id=""):
    payload = _series_payload(download_dir, torrent_name, files, task_id)
    payload["resource"].update({"season": None, "episode": None})
    payload["work"] = {
        "type": "movie",
        "movie_id": "m-1",
        "title_en": "Hamnet",
        "title_cn": "哈姆奈特",
        "original_title": "Hamnet",
        "year": 2025,
        "content_type": "movie",
        "is_anime": False,
        "collection": None,
        "genre": ["Horror", "Drama"],
        "seasons": None,
        "episodes": None,
    }
    return payload


async def _seed(db, payload: dict, *, volume=None, downloader_dir=None):
    """建 Channel/Downloader/FileResource/Task/Notification；返回 notification。

    ``volume``：StorageVolume（ORM），非空时绑定到 Downloader（卷绑定路径
    解析取代 P1 的 path_map）。
    """
    from app.models.channel import Channel

    channel = Channel(
        id=_uuid(), name="ch", type="rss_feed",
        url=f"https://example.com/rss-{_uuid()}",  # channels.url is unique
        fetch_interval=1800, status="active",
        field_mapping={
            "list_locator": {"source": "entries"},
            "field_mappings": {"torrent_url": {"source": "link"}},
        },
        metadata_agent_enabled=False,
    )
    dl_id = _uuid()
    dl = DownloaderInstance(
        id=dl_id, name=f"dl-{dl_id}", type="transmission",  # name/url are unique
        url=f"http://127.0.0.1:9091/transmission/rpc-{dl_id}",
        download_dir=downloader_dir or payload["task"]["download_dir"],
        volume_id=volume.id if volume is not None else None,
        status="disconnected",
    )
    resource = FileResource(
        id=_uuid(), channel_id=channel.id, guid=_uuid(), title_raw="raw",
        torrent_url="magnet:?xt=urn:btih:abc",
    )
    task = DownloadTask(
        id=_uuid(), file_resource_id=resource.id, downloader_id=dl.id,
        download_dir=payload["task"]["download_dir"], status="completed",
    )
    payload["task"]["download_task_id"] = task.id
    notification = DownloadNotification(
        id=_uuid(), agent_id=None, download_task_id=task.id, payload=payload,
    )
    db.add_all([channel, dl, resource, task, notification])
    await db.commit()
    return notification


async def _make_volume(db, mount_path: Path, name="vol"):
    from app.models.storage_volume import StorageVolume

    volume = StorageVolume(id=_uuid(), name=name, mount_path=str(mount_path))
    db.add(volume)
    await db.commit()
    return volume


async def _make_library(
    db, root: Path, name="TV", kind="tv", server=None, section_key=None,
    bound=True,
):
    """卷绑定形态的 Library（R2）：root 落为 StorageVolume.mount_path，
    Library 存 (volume_id, root_subpath)；bound=False 造待绑定行。"""
    from app.models.storage_volume import StorageVolume

    lib = Library(
        id=_uuid(), name=name, kind=kind,
        media_server_id=server.id if server is not None else None,
        section_key=section_key,
    )
    if bound:
        volume = StorageVolume(
            id=_uuid(), name=f"vol-{lib.id[:8]}", mount_path=str(root)
        )
        db.add(volume)
        lib.volume_id = volume.id
    db.add(lib)
    await db.commit()
    return lib


async def _make_rule(
    db, library_id, template, *, filter=None, auto_execute=False, priority=100,
    file_op="move",
):
    rule = OrganizeRule(
        id=_uuid(), name=f"rule-{template[:8]}", priority=priority, enabled=True,
        filter=filter, library_id=library_id, path_template=template,
        file_op=file_op, auto_execute=auto_execute,
    )
    db.add(rule)
    await db.commit()
    return rule


async def _plans(db):
    return (await db.execute(select(OrganizePlan))).scalars().all()


async def _audits(db, plan_id):
    return (
        await db.execute(
            select(OrganizeAuditEntry)
            .where(OrganizeAuditEntry.plan_id == plan_id)
            .order_by(OrganizeAuditEntry.created_at)
        )
    ).scalars().all()


TV_TEMPLATE = "{title}/Season {season:02d}/{title} - s{season:02d}e{episode:02d}{ext}"
MOVIE_TEMPLATE = "{category}/{title} ({year})/{title} ({year}){ext}"


# ---------------------------------------------------------------- 规划落库


async def test_plan_created_from_notification(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    payload = _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    notification = await _seed(db_session, payload)

    stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    [plan] = await _plans(db_session)
    assert plan.status == "pending"
    assert plan.library_id == lib.id
    assert plan.rule_id is not None
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert len(ops) == 1
    assert ops[0].op_type == "move"
    assert ops[0].src == str(dl_dir / "ep04.mkv")
    assert ops[0].size == 300
    assert "Season 01" in ops[0].dst and ops[0].dst.endswith(".mkv")
    assert ops[0].seq == 0
    actions = [a.action for a in await _audits(db_session, plan.id)]
    assert "plan_created" in actions


async def test_plan_idempotent_on_repeat(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["skipped"] == 1 and stats["planned"] == 0
    assert len(await _plans(db_session)) == 1


async def test_volume_binding_translation(db_session, tmp_path):
    """daemon 视角 /downloads 经卷绑定解析到本进程视角目录。"""
    local_dir = tmp_path / "dl"
    _mkfile(local_dir / "Show.S01" / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    volume = await _make_volume(db_session, local_dir)
    payload = _series_payload("/downloads", torrent_name="Show.S01")
    notification = await _seed(
        db_session, payload, volume=volume, downloader_dir="/downloads",
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    [plan] = await _plans(db_session)
    [op] = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert op.src.startswith(str(local_dir))


async def test_plan_failure_lands_failed_plan_and_recovers(db_session, tmp_path):
    """规划被确定性拒绝 → 落 failed 计划行（界面可见）；外部条件修复后
    重新触发规划（快照未变也重建 failed 计划）可恢复为 pending。"""
    dl_dir = tmp_path / "downloads"
    (dl_dir / "Show.S01").mkdir(parents=True)  # 空种子目录 → 规划失败
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), torrent_name="Show.S01")
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["failed"] == 1
    [plan] = await _plans(db_session)
    assert plan.status == "failed"
    assert plan.error_message
    assert plan.notification_id == notification.id
    actions = [a.action for a in await _audits(db_session, plan.id)]
    assert "plan_failed" in actions

    _mkfile(dl_dir / "Show.S01" / "ep04.mkv", 300)
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["rebuilt"] == 1
    [plan] = await _plans(db_session)
    assert plan.status == "pending"
    assert plan.error_message is None
    assert plan.library_id == lib.id


async def test_no_matching_rule_creates_uncategorized_plan(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["uncategorized"] == 1
    [plan] = await _plans(db_session)
    assert plan.library_id is None and plan.rule_id is None
    assert plan.status == "pending"


async def test_plan_uses_first_genre_as_category(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "hamnet.mkv", 500)
    lib = await _make_library(db_session, tmp_path / "movies", name="Movies", kind="movie")
    rule = await _make_rule(db_session, lib.id, MOVIE_TEMPLATE)
    notification = await _seed(
        db_session, _movie_payload(str(dl_dir), files=[{"name": "hamnet.mkv"}])
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    [plan] = await _plans(db_session)
    assert plan.rule_id == rule.id and plan.library_id == lib.id
    assert plan.category == "Horror"
    assert len(plan.ops) > 0


async def test_auto_execute_scheduled(db_session, tmp_path, monkeypatch):
    mock = Mock()
    monkeypatch.setattr(organize_service, "schedule_auto_execute", mock)
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE, auto_execute=True)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    mock.assert_called_once_with(plan.id)


# ---------------------------------------------------------------- 重建（regenerate 语义）


async def test_rebuild_preserves_manual_category(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "hamnet.mkv", 500)
    lib = await _make_library(db_session, tmp_path / "movies", name="Movies", kind="movie")
    await _make_rule(db_session, lib.id, MOVIE_TEMPLATE)
    notification = await _seed(
        db_session, _movie_payload(str(dl_dir), files=[{"name": "hamnet.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    # 人工指定类别（classify）
    await classify_plan(db_session, plan.id, lib.id, category="Drama")

    # 模拟 regenerate：快照变化后重跑规划 → pending 计划重建，保留人工 category
    new_payload = {**notification.payload}
    new_payload["work"] = {**new_payload["work"], "title_en": "Hamnet (Re)"}
    notification.payload = new_payload
    await db_session.commit()
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["rebuilt"] == 1
    [plan] = await _plans(db_session)
    assert plan.category == "Drama"
    assert plan.status == "pending"
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert len(ops) == 1
    assert "/Drama/" in ops[0].dst
    actions = [a.action for a in await _audits(db_session, plan.id)]
    assert "plan_rebuilt" in actions


async def test_done_plan_short_circuits(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    plan.status = "done"
    await db_session.commit()

    new_payload = {**notification.payload, "resource": {**notification.payload["resource"], "episode": 5}}
    notification.payload = new_payload
    await db_session.commit()
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["skipped"] == 1
    await db_session.refresh(plan)
    assert plan.status == "done"
    assert plan.payload["resource"]["episode"] == 4  # 快照未重建


# ---------------------------------------------------------------- 配置变更重建


async def test_replan_open_plans_reroutes_on_rule_change(db_session, tmp_path):
    """规则目标库变更 → 未执行计划按当前规则重路由，op 目标重渲染。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib_a = await _make_library(db_session, tmp_path / "lib-a", name="A")
    lib_b = await _make_library(db_session, tmp_path / "lib-b", name="B")
    rule = await _make_rule(db_session, lib_a.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    assert plan.library_id == lib_a.id

    # 用户把规则改指到库 B（快照未变，plan_for_notifications 不会触发重建）
    rule.library_id = lib_b.id
    await db_session.commit()
    stats = await replan_open_plans(db_session, reason="规则更新")
    assert stats == {"rebuilt": 1, "failed": 0}
    await db_session.refresh(plan)
    assert plan.library_id == lib_b.id
    assert plan.rule_id == rule.id
    assert plan.status == "pending"
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert len(ops) == 1
    assert ops[0].dst.startswith(str(tmp_path / "lib-b"))


async def test_replan_open_plans_categorizes_uncategorized(db_session, tmp_path):
    """新建匹配规则 → 待分类（无规则命中）计划被新规则收编。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    # 先有一条永不匹配的规则（保证规划步激活），造出待分类计划
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["uncategorized"] == 1
    [plan] = await _plans(db_session)
    assert plan.library_id is None and plan.rule_id is None

    rule = await _make_rule(db_session, lib.id, TV_TEMPLATE, priority=50)
    stats = await replan_open_plans(db_session, reason="规则创建")
    assert stats == {"rebuilt": 1, "failed": 0}
    await db_session.refresh(plan)
    assert plan.library_id == lib.id
    assert plan.rule_id == rule.id
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert len(ops) == 1


async def test_replan_open_plans_preserves_manual_and_done(db_session, tmp_path):
    """人工指定的 library/category 与 done 计划在配置重建中原样保留。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "hamnet.mkv", 500)
    lib = await _make_library(db_session, tmp_path / "movies", name="Movies", kind="movie")
    await _make_rule(db_session, lib.id, MOVIE_TEMPLATE)
    notification = await _seed(
        db_session, _movie_payload(str(dl_dir), files=[{"name": "hamnet.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    await classify_plan(db_session, plan.id, lib.id, category="Drama")

    # 第二条：done 计划
    _mkfile(dl_dir / "other.mkv", 400)
    notification2 = await _seed(
        db_session, _movie_payload(str(dl_dir), files=[{"name": "other.mkv"}])
    )
    await plan_for_notifications(db_session, [notification2])
    plans = await _plans(db_session)
    done_plan = next(p for p in plans if p.notification_id == notification2.id)
    done_plan.status = "done"
    await db_session.commit()

    stats = await replan_open_plans(db_session, reason="规则更新")
    assert stats == {"rebuilt": 1, "failed": 0}
    await db_session.refresh(plan)
    assert plan.library_id == lib.id
    assert plan.category == "Drama"
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert "/Drama/" in ops[0].dst
    await db_session.refresh(done_plan)
    assert done_plan.status == "done"


async def test_replan_open_plans_skips_without_enabled_rules(db_session, tmp_path):
    """规则全禁用时不做重建（既有计划保留，不清空）。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    rule = await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)

    rule.enabled = False
    await db_session.commit()
    stats = await replan_open_plans(db_session, reason="规则更新")
    assert stats == {"rebuilt": 0, "failed": 0}
    await db_session.refresh(plan)
    assert plan.library_id == lib.id


async def test_replan_unmatched_rule_demotes_to_uncategorized(db_session, tmp_path):
    """规则收紧后不再命中：重建必须退回「待分类」（rule_id/library_id
    置空），绝不让规则指向停留在已不匹配的旧规则上。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    rule = await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    assert plan.rule_id == rule.id and plan.library_id == lib.id

    # 收紧规则：加一条永不命中的过滤条件
    rule.filter = {"field": "series.is_anime", "operator": "eq", "value": False}
    await db_session.commit()
    stats = await replan_open_plans(db_session, reason="规则更新")
    assert stats == {"rebuilt": 1, "failed": 0}
    await db_session.refresh(plan)
    assert plan.rule_id is None
    assert plan.library_id is None
    assert plan.status == "pending"
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert ops == []
    audits = await _audits(db_session, plan.id)
    assert audits[-1].action == "plan_rebuilt"
    assert audits[-1].detail["uncategorized"] is True


# ---------------------------------------------------------------- 人工分类


async def test_classify_uncategorized_then_execute(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    assert plan.library_id is None

    plan = await classify_plan(db_session, plan.id, lib.id)
    assert plan.library_id == lib.id
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert len(ops) == 1
    assert ops[0].src == str(dl_dir / "ep04.mkv")  # src/size 不变
    assert ops[0].size == 300
    assert "Season 01" in ops[0].dst  # 预设 TV 模板渲染
    actions = [a.action for a in await _audits(db_session, plan.id)]
    assert "classify" in actions


async def test_classify_keep_seeding_defaults_to_hardlink_and_rejects_move(
    db_session, tmp_path
):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    task = await db_session.get(
        DownloadTask, notification.payload["task"]["download_task_id"]
    )
    task.keep_seeding = True
    await db_session.commit()
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)

    with pytest.raises(OrganizeError, match="只允许 hardlink 或 copy"):
        await classify_plan(db_session, plan.id, lib.id, file_op="move")

    plan = await classify_plan(db_session, plan.id, lib.id)
    assert plan.file_op == "hardlink"


async def test_classify_loads_volume_when_library_is_already_in_identity_map(
    db_session, tmp_path,
):
    """Regression for PostgreSQL MissingGreenlet from plan.library → db.get.

    The API detail loader places Library in the identity map without its
    volume; classify must explicitly execute the eager loader before resolving
    the library root.
    """
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    await db_session.execute(
        select(OrganizePlan)
        .where(OrganizePlan.id == plan.id)
        .options(selectinload(OrganizePlan.library))
    )
    classified = await classify_plan(db_session, plan.id, lib.id)
    assert classified.library_id == lib.id


async def test_classify_without_explicit_category_uses_genre(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "hamnet.mkv", 500)
    lib = await _make_library(db_session, tmp_path / "movies", name="Movies", kind="movie")
    await _make_rule(db_session, lib.id, MOVIE_TEMPLATE)
    notification = await _seed(
        db_session, _movie_payload(str(dl_dir), files=[{"name": "hamnet.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    plan = await classify_plan(db_session, plan.id, lib.id, category=None)
    assert plan.category == "Horror"


# ---------------------------------------------------------------- 执行


async def _planned_series_plan(db_session, tmp_path, **rule_kw):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Show.S01" / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE, **rule_kw)
    notification = await _seed(
        db_session,
        _series_payload(str(dl_dir), torrent_name="Show.S01",
                        files=[{"name": "ep04.mkv"}]),
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    return plan, dl_dir


async def test_planning_keep_seeding_clamps_move_rule_to_hardlink(
    db_session, tmp_path
):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Show.S01" / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE, file_op="move")
    notification = await _seed(
        db_session,
        _series_payload(str(dl_dir), torrent_name="Show.S01",
                        files=[{"name": "ep04.mkv"}]),
    )
    task = await db_session.get(
        DownloadTask, notification.payload["task"]["download_task_id"]
    )
    task.keep_seeding = True
    await db_session.commit()

    await plan_for_notifications(db_session, [notification])

    [plan] = await _plans(db_session)
    assert plan.file_op == "hardlink"
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert all(op.op_type in ("move", "keep") for op in ops)


@pytest.mark.parametrize("cancel_inner_owner", [False, True])
async def test_execute_plan_cancellation_retains_owner_until_finalize(
    db_session, db_engine, tmp_path, monkeypatch, cancel_inner_owner,
):
    plan, downloads = await _planned_series_plan(db_session, tmp_path, file_op="hardlink")
    entered = threading.Event()
    release = threading.Event()
    real_execution = organize_service.run_execution

    def paused(*args, **kwargs):
        entered.set()
        if not release.wait(20):
            raise TimeoutError("executor was not released")
        return real_execution(*args, **kwargs)

    monkeypatch.setattr(organize_service, "run_execution", paused)
    baseline_tasks = asyncio.all_tasks()
    operation = asyncio.create_task(execute_plan(db_session, plan.id))
    try:
        assert await asyncio.to_thread(entered.wait, 20)
        operation.cancel()
        if cancel_inner_owner:
            # asyncio.run shutdown cancels both the caller and its shielded
            # owner Task. Executor Futures themselves are not Tasks.
            inner = asyncio.all_tasks() - baseline_tasks - {operation}
            assert inner
            for task in inner:
                task.cancel()
        await asyncio.sleep(0)
        operation.cancel()
        await asyncio.sleep(0)
        assert not operation.done()
        factory = async_sessionmaker(db_engine, expire_on_commit=False)
        async with factory() as contender:
            with pytest.raises(OrganizeError, match="正在执行中"):
                await execute_plan(contender, plan.id)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await operation
    async with factory() as reader:
        completed = await reader.get(OrganizePlan, plan.id)
        assert completed.status == "done"
        assert all(op.status == "done" for op in completed.ops)
        source = downloads / "Show.S01/ep04.mkv"
        assert source.exists()
        assert os.path.samefile(source, completed.ops[0].dst)


async def test_execute_plan_full_flow(db_session, tmp_path):
    plan, dl_dir = await _planned_series_plan(db_session, tmp_path)
    plan = await execute_plan(db_session, plan.id)
    assert plan.status == "done"
    assert plan.executed_at is not None
    [op] = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert op.status == "done"
    assert Path(op.dst).exists() and Path(op.dst).stat().st_size == 300
    assert not Path(op.src).exists()
    # 空目录自底向上清空，下载根保留
    assert not (dl_dir / "Show.S01").exists()
    assert dl_dir.exists()
    # 审计落库
    actions = [a.action for a in await _audits(db_session, plan.id)]
    assert "move" in actions and "execute" in actions and "cleanup" in actions
    # 任务清理：status → cancelled
    task = await db_session.get(DownloadTask, plan.payload["task"]["download_task_id"])
    assert task.status == "cancelled"


async def test_execute_plan_keep_seeding_clamps_legacy_move_to_hardlink(
    db_session, tmp_path, monkeypatch
):
    plan, _ = await _planned_series_plan(db_session, tmp_path, file_op="move")
    task = await db_session.get(
        DownloadTask, plan.payload["task"]["download_task_id"]
    )
    task.transmission_torrent_id = 42
    task.keep_seeding = True
    await db_session.commit()
    wrapper = _mock_downloader_client(monkeypatch)

    plan = await execute_plan(db_session, plan.id)

    assert plan.status == "done"
    assert plan.file_op == "hardlink"
    [op] = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert Path(op.src).exists()  # preserved for seeding
    assert Path(op.dst).exists()
    assert os.path.samefile(op.src, op.dst)
    await db_session.refresh(task)
    assert task.status == "completed"
    wrapper.remove_torrent.assert_not_awaited()
    wrapper.resume_torrent.assert_not_awaited()


async def test_execute_plan_precheck_conflict_fails(db_session, tmp_path):
    plan, dl_dir = await _planned_series_plan(db_session, tmp_path)
    [op] = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    _mkfile(Path(op.dst), 999)  # 规划后目标被占且 size 不符
    plan = await execute_plan(db_session, plan.id)
    assert plan.status == "failed"
    assert "前置门禁" in plan.error_message
    assert Path(op.src).exists()  # 整体放弃，不触碰任何文件
    assert Path(op.dst).stat().st_size == 999


async def test_execute_uncategorized_plan_rejected(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    with pytest.raises(OrganizeError, match="待分类"):
        await execute_plan(db_session, plan.id)
    await db_session.refresh(plan)
    assert plan.status == "pending"  # 拒绝执行不改变状态


async def test_execute_done_is_idempotent(db_session, tmp_path):
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    plan = await execute_plan(db_session, plan.id)
    assert plan.status == "done"
    again = await execute_plan(db_session, plan.id)
    assert again.status == "done"


async def test_refresh_and_cleanup_failures_keep_done(db_session, tmp_path, monkeypatch):
    mock_cleanup = AsyncMock(side_effect=RuntimeError("rpc down"))
    mock_refresh = AsyncMock(side_effect=RuntimeError("server down"))
    monkeypatch.setattr(organize_service, "delete_task_after_organize", mock_cleanup)
    monkeypatch.setattr(organize_service, "refresh_library", mock_refresh)
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    server = MediaServerInstance(
        id=_uuid(), name="plex", type="plex",
        url="http://plex:32400", token="tok",
    )
    db_session.add(server)
    lib = await db_session.get(Library, plan.library_id)
    lib.media_server_id = server.id
    lib.section_key = "2"
    await db_session.commit()

    assert (await replan_open_plans(db_session, reason="test server binding"))["rebuilt"] == 1
    plan = await execute_plan(db_session, plan.id)
    assert plan.status == "done"  # 失败只记日志，不改写计划状态
    mock_cleanup.assert_awaited_once()
    mock_refresh.assert_awaited_once()


async def test_unbound_library_plan_pending_and_execute_rejected(db_session, tmp_path):
    """命中规则的 Library 未绑定卷 → 落「待绑定」pending 计划（无 ops），
    执行门禁拒绝。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib", bound=False)
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    [plan] = await _plans(db_session)
    assert plan.status == "pending" and plan.library_id == lib.id
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert ops == []  # 待绑定：不渲染目标路径
    with pytest.raises(OrganizeError, match="待绑定"):
        await execute_plan(db_session, plan.id)
    await db_session.refresh(plan)
    assert plan.status == "pending"  # 拒绝执行不改变状态


async def test_execute_plans_batch_isolation(db_session, tmp_path):
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    results = await execute_plans(db_session, ["missing-id", plan.id])
    assert results[0][0] == "missing-id" and "不存在" in results[0][1]
    assert results[1] == (plan.id, "done")


# ---------------------------------------------------------------- file_op: hardlink / copy（保种）


def _mock_downloader_client(monkeypatch):
    """Mock task_cleanup 的下载器客户端工厂，返回 (wrapper,) 供断言 RPC。"""
    wrapper = SimpleNamespace(
        resume_torrent=AsyncMock(return_value=True),
        remove_torrent=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "app.services.task_cleanup.get_downloader_client", lambda d: wrapper
    )
    return wrapper


async def test_execute_plan_hardlink_preserves_task_and_src(
    db_session, tmp_path, monkeypatch
):
    """hardlink 全链路：执行 done 后源文件保留、任务仍 completed（不删）、
    恢复快照时停过的做种、Plex 刷新照常。"""
    plan, dl_dir = await _planned_series_plan(
        db_session, tmp_path, file_op="hardlink"
    )
    task = await db_session.get(
        DownloadTask, plan.payload["task"]["download_task_id"]
    )
    task.transmission_torrent_id = 42
    server = MediaServerInstance(
        id=_uuid(), name="plex", type="plex",
        url="http://plex:32400", token="tok",
    )
    db_session.add(server)
    lib = await db_session.get(Library, plan.library_id)
    lib.media_server_id = server.id
    lib.section_key = "2"
    await db_session.commit()
    wrapper = _mock_downloader_client(monkeypatch)
    mock_refresh = AsyncMock()
    monkeypatch.setattr(organize_service, "refresh_library", mock_refresh)

    assert (await replan_open_plans(db_session, reason="test server binding"))["rebuilt"] == 1
    plan = await execute_plan(db_session, plan.id)
    assert plan.status == "done"
    [op] = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert op.status == "done"
    assert Path(op.dst).exists() and Path(op.dst).stat().st_size == 300
    assert Path(op.src).exists()  # 保种：源文件保留
    assert os.path.samefile(op.src, op.dst)  # 硬链接，不占双份存储
    assert (dl_dir / "Show.S01").exists()  # 源目录不清理
    # 保种：不删任务、恢复做种；Plex 刷新照常
    await db_session.refresh(task)
    assert task.status == "completed"
    wrapper.resume_torrent.assert_awaited_once_with(42)
    wrapper.remove_torrent.assert_not_awaited()
    mock_refresh.assert_awaited_once()
    actions = [a.action for a in await _audits(db_session, plan.id)]
    assert "hardlink" in actions and "cleanup" not in actions


async def test_execute_plan_copy_preserves_task_and_src(
    db_session, tmp_path, monkeypatch
):
    """copy 全链路：执行 done 后源文件保留（真复制）、任务不删、恢复做种。"""
    plan, _ = await _planned_series_plan(db_session, tmp_path, file_op="copy")
    task = await db_session.get(
        DownloadTask, plan.payload["task"]["download_task_id"]
    )
    task.transmission_torrent_id = 42
    await db_session.commit()
    wrapper = _mock_downloader_client(monkeypatch)

    plan = await execute_plan(db_session, plan.id)
    assert plan.status == "done"
    [op] = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert Path(op.dst).exists() and Path(op.dst).stat().st_size == 300
    assert Path(op.src).exists()  # 保种：源文件保留
    assert not os.path.samefile(op.src, op.dst)  # 真复制，两份 inode
    await db_session.refresh(task)
    assert task.status == "completed"
    wrapper.resume_torrent.assert_awaited_once_with(42)
    wrapper.remove_torrent.assert_not_awaited()
    actions = [a.action for a in await _audits(db_session, plan.id)]
    assert "copy" in actions and "cleanup" not in actions


async def test_execute_plan_hardlink_resume_failure_keeps_done(
    db_session, tmp_path, monkeypatch
):
    """恢复做种 RPC 失败只记日志，不改写计划 done 状态。"""
    plan, _ = await _planned_series_plan(
        db_session, tmp_path, file_op="hardlink"
    )
    task = await db_session.get(
        DownloadTask, plan.payload["task"]["download_task_id"]
    )
    task.transmission_torrent_id = 42
    await db_session.commit()
    wrapper = _mock_downloader_client(monkeypatch)
    wrapper.resume_torrent.side_effect = RuntimeError("rpc down")

    plan = await execute_plan(db_session, plan.id)
    assert plan.status == "done"
    await db_session.refresh(task)
    assert task.status == "completed"


# ---------------------------------------------------------------- 工具


def _mkfile(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


# ---------------------------------------------------------------- torrent 清单定位


def _write_torrent(path: Path, files: list[tuple[str, int]], root: str = "root") -> Path:
    """造一个最小 .torrent（多文件清单；单文件用 info/name 形式）。"""
    import bencodepy

    if len(files) == 1:
        name, size = files[0]
        info = {
            b"name": name.encode(), b"length": size,
            b"piece length": 16384, b"pieces": b"x" * 20,
        }
    else:
        info = {
            b"name": root.encode(),
            b"files": [
                {b"length": size, b"path": [p.encode() for p in name.split("/")]}
                for name, size in files
            ],
            b"piece length": 16384, b"pieces": b"x" * 20,
        }
    path.write_bytes(bencodepy.encode({b"info": info}))
    return path


async def test_plan_locates_flat_single_file_via_torrent_manifest(
    db_session, tmp_path
):
    """payload 无 files、torrent_name 为空（平铺在共享下载根的单文件种子）：
    回退 resource.torrent_file 的 torrent 清单做存在性精确匹配，照常出计划，
    且只触碰清单列出的文件。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Hamnet.2025.1080p.mkv", 300)
    _mkfile(dl_dir / "other-task.mkv", 100)  # 共享根里的其他任务文件
    lib = await _make_library(db_session, tmp_path / "lib", name="Movies", kind="movie")
    await _make_rule(db_session, lib.id, "{title} ({year})/{title} ({year}){ext}")
    notification = await _seed(db_session, _movie_payload(str(dl_dir)))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = str(
        _write_torrent(tmp_path / "r.torrent", [("Hamnet.2025.1080p.mkv", 300)])
    )
    await db_session.commit()

    stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    [plan] = await _plans(db_session)
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert len(ops) == 1
    assert ops[0].op_type == "move"
    assert ops[0].src == str(dl_dir / "Hamnet.2025.1080p.mkv")
    # 共享根里的其他文件绝不出现在计划里
    assert "other-task.mkv" not in ops[0].src


async def test_manifest_fallback_prepends_torrent_root(db_session, tmp_path):
    """多文件 .torrent：清单回退补上 info/name 根目录分量，命中
    ``download_dir/<根目录>/<文件>`` 的落盘布局（快照 torrent_name 缺失时
    独立目录扫描不可用，只能靠清单精确匹配）。"""
    dl_dir = tmp_path / "downloads"
    root = "Group.Show.S01E04.1080p"
    _mkfile(dl_dir / root / "ep04.mkv", 300)
    _mkfile(dl_dir / root / "ep04.ass", 10)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(db_session, _series_payload(str(dl_dir)))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = str(
        _write_torrent(
            tmp_path / "r.torrent",
            [("ep04.mkv", 300), ("ep04.ass", 10)],
            root=root,
        )
    )
    await db_session.commit()

    stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    [plan] = await _plans(db_session)
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    srcs = {op.src for op in ops}
    assert str(dl_dir / root / "ep04.mkv") in srcs


async def test_manifest_fallback_rejects_unsafe_paths(db_session, tmp_path):
    """torrent 清单含不安全路径时整份拒绝，不执行安全子集。"""
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _resolve_manifest

    dl_dir = tmp_path / "downloads"
    outside = _mkfile(tmp_path / "outside.mkv", 100)
    notification = await _seed(db_session, _movie_payload(str(dl_dir)))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = str(
        _write_torrent(
            tmp_path / "r.torrent",
            [("../outside.mkv", 100), ("/etc/passwd", 1)],
        )
    )
    await db_session.commit()

    payload = NotificationPayload.model_validate(notification.payload)
    with pytest.raises(organize_service.PlanError, match="路径"):
        await _resolve_manifest(db_session, payload)
    assert outside.exists()  # 未被动到（只是存在性检查，但路径必须未入选）


def test_cleanup_paths_skips_shared_root_without_torrent_name():
    """torrent_name 为空（平铺种子）：空目录清理整体跳过，绝不以共享下载根
    为清理范围。"""
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _cleanup_paths

    payload = NotificationPayload.model_validate(_movie_payload("/downloads"))
    assert _cleanup_paths(payload, None) == (None, None)


def test_cleanup_paths_skips_empty_download_dir():
    """download_dir 为空：无清理范围可推，直接跳过。"""
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _cleanup_paths

    payload = NotificationPayload.model_validate(_movie_payload(""))
    assert _cleanup_paths(payload, None) == (None, None)


# ---------------------------------------------------------------- 补缺分支


async def test_is_plan_executing(db_session):
    assert not organize_service.is_plan_executing("nope")
    organize_service._executing_plan_ids.add("plan-1")
    try:
        assert organize_service.is_plan_executing("plan-1")
    finally:
        organize_service._executing_plan_ids.discard("plan-1")


async def test_resolve_manifest_missing_task(db_session):
    """payload 无 download_task_id → 无清单可解析。"""
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _resolve_manifest

    payload = NotificationPayload.model_validate(_movie_payload("/downloads"))
    assert await _resolve_manifest(db_session, payload) is None


async def test_resolve_manifest_task_row_missing(db_session):
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _resolve_manifest

    payload = NotificationPayload.model_validate(
        _movie_payload("/downloads", task_id=_uuid())
    )
    assert await _resolve_manifest(db_session, payload) is None


async def test_resolve_manifest_empty_parse(db_session, tmp_path, monkeypatch):
    """torrent 缓存解析为空 → 无清单。"""
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _resolve_manifest

    notification = await _seed(db_session, _movie_payload(str(tmp_path / "dl")))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = str(_write_torrent(tmp_path / "r.torrent", [("a.mkv", 1)]))
    await db_session.commit()
    monkeypatch.setattr(
        "app.services.torrent_inspect.parse_torrent_files", lambda p: None
    )
    payload = NotificationPayload.model_validate(notification.payload)
    assert await _resolve_manifest(db_session, payload) is None


async def test_resolve_manifest_fetches_torrent_url(db_session, tmp_path, monkeypatch):
    """torrent_url 拉取成功 → 返回清单 + 待回写缓存路径；规划期不直接写
    resource.torrent_file（由调用方在计划提交后独立事务回写）。"""
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _resolve_manifest

    notification = await _seed(db_session, _movie_payload(str(tmp_path / "dl")))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = None
    resource.torrent_url = "https://example.com/x.torrent"
    torrent_path = _write_torrent(tmp_path / "r.torrent", [("a.mkv", 1)])
    await db_session.commit()
    monkeypatch.setattr(
        "app.services.torrent_inspect.fetch_torrent_file",
        AsyncMock(return_value=str(torrent_path)),
    )
    payload = NotificationPayload.model_validate(notification.payload)
    resolved = await _resolve_manifest(db_session, payload)
    assert resolved is not None
    manifest, pending = resolved
    assert manifest and manifest[0]["name"] == "a.mkv"
    assert pending == (resource.id, str(torrent_path))
    assert resource.torrent_file is None  # 规划主事务不携带资源行副作用写


async def test_resolve_manifest_fetch_failure_continues(db_session, tmp_path, monkeypatch):
    """torrent_url 拉取失败 → best-effort 静默，继续回退链。"""
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _resolve_manifest

    notification = await _seed(db_session, _movie_payload(str(tmp_path / "dl")))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = None
    resource.torrent_url = "https://example.com/x.torrent"
    await db_session.commit()
    monkeypatch.setattr(
        "app.services.torrent_inspect.fetch_torrent_file",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    payload = NotificationPayload.model_validate(notification.payload)
    assert await _resolve_manifest(db_session, payload) is None


async def test_resolve_manifest_from_downloader_rpc(db_session, tmp_path, monkeypatch):
    """torrent 缓存与 URL 均无 → RPC；混合清单拒绝，纯合法清单保留 length。"""
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _resolve_manifest

    notification = await _seed(db_session, _movie_payload(str(tmp_path / "dl")))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = None
    task = await db_session.get(
        DownloadTask, notification.payload["task"]["download_task_id"]
    )
    task.transmission_torrent_id = 42
    await db_session.commit()
    wrapper = SimpleNamespace(
        get_torrent_files=AsyncMock(return_value={"files": [
            {"name": "/etc/passwd", "length": 1},
            {"name": "..\\evil.mkv", "length": 2},
            {"name": "C:\\x.mkv", "length": 3},
            {"name": "safe.mkv", "length": 4},
        ]})
    )
    monkeypatch.setattr(
        "app.clients.downloader.get_downloader_client", lambda d: wrapper
    )
    payload = NotificationPayload.model_validate(notification.payload)
    with pytest.raises(organize_service.PlanError, match="路径"):
        await _resolve_manifest(db_session, payload)
    wrapper.get_torrent_files.return_value = {"files": [{"name": "safe.mkv", "length": 4}]}
    resolved = await _resolve_manifest(db_session, payload)
    assert resolved == ([{"name": "safe.mkv", "size": 4}], None)


async def test_resolve_manifest_rpc_failure_returns_none(db_session, tmp_path, monkeypatch):
    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _resolve_manifest

    notification = await _seed(db_session, _movie_payload(str(tmp_path / "dl")))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = None
    task = await db_session.get(
        DownloadTask, notification.payload["task"]["download_task_id"]
    )
    task.transmission_torrent_id = 42
    await db_session.commit()
    wrapper = SimpleNamespace(
        get_torrent_files=AsyncMock(side_effect=RuntimeError("rpc down"))
    )
    monkeypatch.setattr(
        "app.clients.downloader.get_downloader_client", lambda d: wrapper
    )
    payload = NotificationPayload.model_validate(notification.payload)
    assert await _resolve_manifest(db_session, payload) is None


async def test_plan_failed_on_volume_resolution_error(db_session, tmp_path, monkeypatch):
    """下载器卷绑定残缺 → 规划确定性拒绝落 failed 计划。"""
    from app.services.volume_service import VolumeResolutionError

    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Show.S01" / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), torrent_name="Show.S01")
    )
    monkeypatch.setattr(
        "app.services.organize_source.resolve_downloader_path",
        Mock(side_effect=VolumeResolutionError("绑定不完整")),
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["failed"] == 1


async def test_plan_single_file_torrent(db_session, tmp_path):
    """torrent_name 本身即单文件种子 → 直接以该文件为磁盘清单。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Show.S01E04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), torrent_name="Show.S01E04.mkv")
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    [plan] = await _plans(db_session)
    [op] = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert op.src == str(dl_dir / "Show.S01E04.mkv")


async def test_plan_rejects_nameless_payload_file(db_session, tmp_path):
    """payload.files 里缺 name 拒绝整份清单，不能只执行其余文件。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    payload = _series_payload(
        str(dl_dir), files=[{"name": "ep04.mkv"}, {"size": 5}]
    )
    notification = await _seed(db_session, payload)
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["failed"] == 1
    [plan] = await _plans(db_session)
    assert plan.status == "failed"
    assert "路径" in plan.error_message


async def test_plan_fails_when_files_miss_and_no_scoped_dir(db_session, tmp_path):
    """payload.files 在磁盘上均未命中且无种子独立目录 → 拒绝扫描共享下载根。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "wrong.mkv"}])
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["failed"] == 1
    [plan] = await _plans(db_session)
    assert "无法定位下载内容" in plan.error_message


async def test_resolve_downloader_missing_cases(db_session):
    """下载器解析的 None 分支：无 task_id / task 行缺失 / downloader 行不存在。"""
    from sqlalchemy import text

    from app.schemas.notification import NotificationPayload
    from app.services.organize_service import _resolve_downloader

    payload = NotificationPayload.model_validate(_movie_payload("/d"))
    assert await _resolve_downloader(db_session, payload) is None

    notif = await _seed(db_session, _movie_payload("/d"))
    p = NotificationPayload.model_validate(notif.payload)
    task = await db_session.get(DownloadTask, p.task.download_task_id)
    await db_session.execute(text("PRAGMA foreign_keys=OFF"))
    task.downloader_id = _uuid()
    await db_session.commit()
    await db_session.execute(text("PRAGMA foreign_keys=ON"))
    assert await _resolve_downloader(db_session, p) is None

    notif2 = await _seed(db_session, _movie_payload("/d"))
    p2 = NotificationPayload.model_validate(notif2.payload)
    task2 = await db_session.get(DownloadTask, p2.task.download_task_id)
    await db_session.execute(text("PRAGMA foreign_keys=OFF"))
    await db_session.delete(task2)
    await db_session.commit()
    await db_session.execute(text("PRAGMA foreign_keys=ON"))
    assert await _resolve_downloader(db_session, p2) is None


async def test_scoped_source_dir_volume_error(db_session, tmp_path, monkeypatch):
    """_scoped_source_dir 卷解析失败 → 规划失败（同收集失败一致落 failed）。"""
    from app.services.volume_service import VolumeResolutionError

    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Show.S01" / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), torrent_name="Show.S01")
    )
    monkeypatch.setattr(
        organize_service, "_collect_files",
        lambda payload, downloader: [
            SimpleNamespace(path="x", size=1, rel="x")
        ],
    )
    monkeypatch.setattr(
        "app.services.organize_source.resolve_downloader_path",
        Mock(side_effect=VolumeResolutionError("绑定不完整")),
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["failed"] == 1


async def test_plan_for_notifications_empty(db_session):
    stats = await plan_for_notifications(db_session, [])
    assert stats == {
        "planned": 0, "rebuilt": 0, "uncategorized": 0,
        "skipped": 0, "failed": 0,
    }


async def test_plan_for_notifications_skips_without_rules(db_session, tmp_path):
    """不存在 enabled 规则 → 整步跳过，对通知流水线零影响。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats == {
        "planned": 0, "rebuilt": 0, "uncategorized": 0,
        "skipped": 0, "failed": 0,
    }


async def test_plan_unexpected_exception_counts_failed(
    db_session, tmp_path, monkeypatch
):
    """单条规划的非 PlanError 异常 → 计 failed 继续本 tick 其余通知。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    monkeypatch.setattr(
        organize_service, "_plan_one",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["failed"] == 1


async def test_plan_failed_save_integrity_error_skips(
    db_session, tmp_path, monkeypatch
):
    """failed 计划落库输掉唯一约束竞争 → 视同已存在跳过。"""
    from sqlalchemy.exc import IntegrityError

    dl_dir = tmp_path / "downloads"
    (dl_dir / "Show.S01").mkdir(parents=True)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), torrent_name="Show.S01")
    )

    async def boom(*a, **k):
        raise IntegrityError("INSERT", {}, Exception("unique"))

    monkeypatch.setattr(db_session, "flush", boom)
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["skipped"] == 1
    assert not await _plans(db_session)


async def test_plan_success_save_integrity_error_skips(
    db_session, tmp_path, monkeypatch
):
    from sqlalchemy.exc import IntegrityError

    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )

    async def boom(*a, **k):
        raise IntegrityError("INSERT", {}, Exception("unique"))

    monkeypatch.setattr(db_session, "flush", boom)
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["skipped"] == 1
    assert not await _plans(db_session)


async def test_rebuild_uses_manifest_fallback(db_session, tmp_path):
    """failed 计划重建时 payload 无 files → torrent 清单回退定位磁盘文件。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Hamnet.2025.1080p.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib", name="Movies", kind="movie")
    await _make_rule(db_session, lib.id, "{title} ({year})/{title} ({year}){ext}")
    notification = await _seed(db_session, _movie_payload(str(dl_dir)))
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["failed"] == 1
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = str(
        _write_torrent(tmp_path / "r.torrent", [("Hamnet.2025.1080p.mkv", 300)])
    )
    await db_session.commit()
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["rebuilt"] == 1
    [plan] = await _plans(db_session)
    assert plan.status == "pending"


async def test_rebuild_preserves_manual_library_synthetic_rule(db_session, tmp_path):
    """人工分类（rule_id=None）的计划重建走合成规则直指目标库，不丢人工选择。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    await classify_plan(db_session, plan.id, lib.id)
    new_payload = {
        **notification.payload,
        "resource": {**notification.payload["resource"], "episode": 5},
    }
    notification.payload = new_payload
    await db_session.commit()
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["rebuilt"] == 1
    [plan] = await _plans(db_session)
    assert plan.library_id == lib.id
    assert plan.rule_id is None


async def test_rebuild_failure_keeps_old_plan(db_session, tmp_path):
    """重建失败（磁盘文件消失）→ 保留旧计划、计 failed，不抛异常。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    Path(dl_dir / "ep04.mkv").unlink()
    new_payload = {
        **notification.payload,
        "resource": {**notification.payload["resource"], "episode": 5},
    }
    notification.payload = new_payload
    await db_session.commit()
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["failed"] == 1
    [plan] = await _plans(db_session)
    assert plan.status == "pending"


async def test_replan_open_plans_skips_without_plans(db_session, tmp_path):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    stats = await replan_open_plans(db_session, reason="规则更新")
    assert stats == {"rebuilt": 0, "failed": 0}


async def test_replan_skips_plan_without_notification(db_session, tmp_path):
    """孤儿计划行（notification 已删）在配置重建中跳过。"""
    from sqlalchemy import text

    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    await db_session.execute(text("PRAGMA foreign_keys=OFF"))
    orphan = OrganizePlan(
        notification_id=_uuid(), library_id=lib.id, status="pending",
        payload=_series_payload(str(dl_dir)),
    )
    db_session.add(orphan)
    await db_session.commit()
    await db_session.execute(text("PRAGMA foreign_keys=ON"))
    stats = await replan_open_plans(db_session, reason="规则更新")
    assert stats == {"rebuilt": 0, "failed": 0}


async def test_replan_unexpected_exception_counts_failed(
    db_session, tmp_path, monkeypatch
):
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    await plan_for_notifications(db_session, [notification])
    monkeypatch.setattr(
        organize_service, "_rebuild_plan",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    stats = await replan_open_plans(db_session, reason="规则更新")
    assert stats == {"rebuilt": 0, "failed": 1}


async def test_schedule_auto_execute_runs(db_session, monkeypatch):
    """auto_execute 后台任务：独立会话内执行计划，成功路径。"""
    from app import database as db_mod

    class FakeCtx:
        def __init__(self):
            self.session = SimpleNamespace(executed=1)

        async def __aenter__(self):
            return self.session

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(db_mod, "committed_session", lambda: FakeCtx())

    async def fake_retry(factory):
        return await factory()

    monkeypatch.setattr(db_mod, "retry_on_lock", fake_retry)
    executed = AsyncMock()
    monkeypatch.setattr(organize_service, "execute_plan", executed)
    captured = {}

    def fake_create_task(coro, *, context=None):
        captured["coro"] = coro
        return Mock()

    # Restore global asyncio before DB fixture teardown can create its Tasks.
    with monkeypatch.context() as task_patch:
        task_patch.setattr(organize_service.asyncio, "create_task", fake_create_task)
        organize_service.schedule_auto_execute("plan-1")
    await captured["coro"]
    executed.assert_awaited_once()
    session, plan_id = executed.await_args.args
    assert session.executed == 1
    assert plan_id == "plan-1"


async def test_schedule_auto_execute_failure_logged(db_session, monkeypatch, caplog):
    """auto_execute 后台任务异常只记日志，不向上传播。"""
    from app import database as db_mod

    class FakeCtx:
        async def __aenter__(self):
            return SimpleNamespace()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(db_mod, "committed_session", lambda: FakeCtx())

    async def fake_retry(factory):
        return await factory()

    monkeypatch.setattr(db_mod, "retry_on_lock", fake_retry)
    monkeypatch.setattr(
        organize_service, "execute_plan",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    captured = {}

    def fake_create_task(coro, *, context=None):
        captured["coro"] = coro
        return Mock()

    # Restore global asyncio before DB fixture teardown can create its Tasks.
    with monkeypatch.context() as task_patch:
        task_patch.setattr(organize_service.asyncio, "create_task", fake_create_task)
        organize_service.schedule_auto_execute("plan-1")
    await captured["coro"]
    assert "boom" in caplog.text


async def test_execute_running_in_progress_rejected(db_session, tmp_path):
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    plan.status = "running"
    await db_session.commit()
    organize_service._executing_plan_ids.add(plan.id)
    try:
        with pytest.raises(OrganizeError, match="正在执行中"):
            await execute_plan(db_session, plan.id)
    finally:
        organize_service._executing_plan_ids.discard(plan.id)


async def test_execute_cancelled_plan_rejected(db_session, tmp_path):
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    plan.status = "cancelled"
    await db_session.commit()
    with pytest.raises(OrganizeError, match="已取消"):
        await execute_plan(db_session, plan.id)


async def test_execute_plan_requires_category(db_session, tmp_path):
    """{category} 模板规则命中但计划类别未定 → 拒绝执行，提示先分类。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "hamnet.mkv", 500)
    lib = await _make_library(
        db_session, tmp_path / "movies", name="Movies", kind="movie"
    )
    rule = await _make_rule(db_session, lib.id, MOVIE_TEMPLATE)
    notification = await _seed(
        db_session, _movie_payload(str(dl_dir), files=[{"name": "hamnet.mkv"}])
    )
    plan = OrganizePlan(
        notification_id=notification.id, rule_id=rule.id, library_id=lib.id,
        status="pending", payload=notification.payload,
        file_op="move", needs_category=True,
        config_revision=await organize_service.configuration_revision(db_session),
    )
    db_session.add(plan)
    await db_session.commit()
    with pytest.raises(OrganizeError, match="尚未指定影片类别"):
        await execute_plan(db_session, plan.id)


async def test_execute_plan_missing_library_rejected(db_session, tmp_path):
    """计划指向的 Library 行不存在 → 拒绝执行。"""
    from sqlalchemy import text

    plan, _ = await _planned_series_plan(db_session, tmp_path)
    await db_session.execute(text("PRAGMA foreign_keys=OFF"))
    plan.library_id = _uuid()
    await db_session.commit()
    await db_session.execute(text("PRAGMA foreign_keys=ON"))
    with pytest.raises(OrganizeError, match="目标库不存在"):
        await execute_plan(db_session, plan.id)


async def test_execute_plan_volume_error_rejected(db_session, tmp_path, monkeypatch):
    """执行段卷解析失败 → OrganizeError，计划保持 pending。"""
    from app.services.volume_service import VolumeResolutionError

    plan, _ = await _planned_series_plan(db_session, tmp_path)
    monkeypatch.setattr(
        "app.services.organize_source.resolve_downloader_path",
        Mock(side_effect=VolumeResolutionError("存储卷不存在")),
    )
    with pytest.raises(OrganizeError, match="存储卷不存在"):
        await execute_plan(db_session, plan.id)
    await db_session.refresh(plan)
    assert plan.status == "pending"


async def test_execute_plan_internal_error_fails_plan(
    db_session, tmp_path, monkeypatch
):
    """执行段未预期异常 → 落 failed 可重试，绝不卡在 running。"""
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    monkeypatch.setattr(
        organize_service, "run_execution", Mock(side_effect=RuntimeError("boom"))
    )
    with pytest.raises(OrganizeError, match="内部错误"):
        await execute_plan(db_session, plan.id)
    await db_session.refresh(plan)
    assert plan.status == "failed"
    assert "内部错误" in plan.error_message


def test_touched_path_no_move_ops():
    from app.services.organize_executor import ExecOp
    from app.services.organize_service import _touched_path

    assert _touched_path([]) is None
    assert _touched_path(
        [ExecOp(op_type="keep", src="a", dst=None, size=1)]
    ) is None


def test_touched_path_commonpath_error(monkeypatch):
    """跨盘不可比的 move 目标 → 退整库刷新（None）。"""
    from app.services.organize_executor import ExecOp
    from app.services.organize_service import _touched_path

    def boom(paths):
        raise ValueError("no common path")

    monkeypatch.setattr("app.services.organize_service.os.path.commonpath", boom)
    assert _touched_path([
        ExecOp(op_type="move", src="x", dst="/a/x.mkv", size=1),
        ExecOp(op_type="move", src="y", dst="/b/y.mkv", size=1),
    ]) is None


async def test_classify_missing_plan(db_session):
    with pytest.raises(OrganizeError, match="计划不存在"):
        await classify_plan(db_session, _uuid(), _uuid())


async def test_classify_invalid_status(db_session, tmp_path):
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    plan.status = "done"
    await db_session.commit()
    with pytest.raises(OrganizeError, match="不可分类"):
        await classify_plan(db_session, plan.id, plan.library_id)


async def test_classify_missing_library(db_session, tmp_path):
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    plan.library_id = None
    plan.rule_id = None
    await db_session.commit()
    with pytest.raises(OrganizeError, match="目标库不存在"):
        await classify_plan(db_session, plan.id, _uuid())


async def test_classify_uncategorized_with_manifest(db_session, tmp_path):
    """待分类计划无 op、payload 无 files → classify 经 torrent 清单定位重渲染。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Hamnet.2025.1080p.mkv", 300)
    lib = await _make_library(
        db_session, tmp_path / "lib", name="Movies", kind="movie"
    )
    await _make_rule(
        db_session, lib.id, "{title} ({year})/{title} ({year}){ext}",
        filter={"field": "series.is_anime", "operator": "eq", "value": True},
    )
    notification = await _seed(db_session, _movie_payload(str(dl_dir)))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = str(
        _write_torrent(tmp_path / "r.torrent", [("Hamnet.2025.1080p.mkv", 300)])
    )
    await db_session.commit()
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["uncategorized"] == 1
    [plan] = await _plans(db_session)
    plan = await classify_plan(db_session, plan.id, lib.id)
    ops = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    assert len(ops) == 1
    assert ops[0].src == str(dl_dir / "Hamnet.2025.1080p.mkv")


async def test_classify_collect_files_failure(db_session, tmp_path):
    """待分类计划磁盘定位失败（规划后文件消失）→ 明确 OrganizeError。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["uncategorized"] == 1
    Path(dl_dir / "ep04.mkv").unlink()
    [plan] = await _plans(db_session)
    with pytest.raises(OrganizeError, match="无法定位磁盘文件"):
        await classify_plan(db_session, plan.id, lib.id)


async def test_classify_rerender_failure(db_session, tmp_path):
    """classify 重渲染时规划失败（无正片）→ 明确 OrganizeError。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Show.S01" / "note.txt", 10)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(
        db_session, lib.id, TV_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": False},
    )
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), torrent_name="Show.S01")
    )
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    with pytest.raises(OrganizeError, match="重渲染失败"):
        await classify_plan(db_session, plan.id, lib.id)


async def test_classify_requires_category_when_template_needs(db_session, tmp_path):
    """{category} 模板 + 无类别可选（genre 空）→ 提示同时指定影片类别。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "hamnet.mkv", 500)
    lib = await _make_library(
        db_session, tmp_path / "movies", name="Movies", kind="movie"
    )
    await _make_rule(
        db_session, lib.id, MOVIE_TEMPLATE,
        filter={"field": "series.is_anime", "operator": "eq", "value": True},
    )
    notification = await _seed(
        db_session, _movie_payload(str(dl_dir), files=[{"name": "hamnet.mkv"}])
    )
    notification.payload["work"]["genre"] = []
    await db_session.commit()
    await plan_for_notifications(db_session, [notification])
    [plan] = await _plans(db_session)
    with pytest.raises(OrganizeError, match="同时指定影片类别"):
        await classify_plan(db_session, plan.id, lib.id)


@pytest.mark.parametrize("conflict", ["different_content", "duplicate_destination"])
async def test_persisted_unsafe_plan_preserves_files_and_task(db_session, tmp_path, monkeypatch, conflict):
    cleanup = AsyncMock()
    monkeypatch.setattr(organize_service, "delete_task_after_organize", cleanup)
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    [op] = (await db_session.execute(
        select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
    )).scalars().all()
    original = Path(op.src).read_bytes()
    if conflict == "different_content":
        Path(op.dst).parent.mkdir(parents=True, exist_ok=True)
        Path(op.dst).write_bytes(b"y" * len(original))
    else:
        other = Path(op.src).with_name("other.mkv")
        other.write_bytes(b"z" * len(original))
        db_session.add(OrganizePlanOp(
            plan_id=plan.id, seq=op.seq + 1, op_type="move",
            src=str(other), dst=op.dst, size=len(original),
        ))
    await db_session.commit()
    result = await execute_plan(db_session, plan.id)
    assert result.status == "failed"
    assert "前置门禁" in result.error_message
    assert Path(op.src).read_bytes() == original
    if conflict == "different_content":
        assert Path(op.dst).read_bytes() == b"y" * len(original)
    else:
        assert other.read_bytes() == b"z" * len(original)
        assert not Path(op.dst).exists()
    cleanup.assert_not_awaited()
    assert "cleanup" not in [a.action for a in await _audits(db_session, plan.id)]


# ---------------------------------------------------------------- 缺陷修复回归


async def test_execute_writes_back_op_results_by_op_id(db_session, tmp_path):
    """同 (op_type, src) 的多条 op 按 plan_ops 行 id 回写，不互相覆盖。"""
    plan, _ = await _planned_series_plan(db_session, tmp_path)
    [op] = (
        await db_session.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    dup_dst = str(Path(op.dst).with_name("dup.mkv"))
    db_session.add(
        OrganizePlanOp(
            plan_id=plan.id, seq=op.seq + 1, op_type="move",
            src=op.src, dst=dup_dst, size=op.size,
        )
    )
    await db_session.commit()
    plan = await execute_plan(db_session, plan.id)
    # 第二条 op 执行时源已被第一条移走 → failed；第一条必须是 done
    # （旧实现按 (op_type, src) 键回写，后者会覆盖前者）。
    assert plan.status == "failed"
    ops = (
        await db_session.execute(
            select(OrganizePlanOp)
            .where(OrganizePlanOp.plan_id == plan.id)
            .order_by(OrganizePlanOp.seq)
        )
    ).scalars().all()
    assert ops[0].status == "done" and ops[0].error_message is None
    assert ops[1].status == "failed" and ops[1].error_message
    assert Path(ops[0].dst).exists() and not Path(dup_dst).exists()


async def test_plan_defers_torrent_cache_writeback(db_session, tmp_path, monkeypatch):
    """torrent_url 拉取成功后：计划照常落库，缓存路径经独立事务回写资源行。"""
    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Hamnet.2025.1080p.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib", name="Movies", kind="movie")
    await _make_rule(db_session, lib.id, "{title} ({year})/{title} ({year}){ext}")
    notification = await _seed(db_session, _movie_payload(str(dl_dir)))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = None
    resource.torrent_url = "https://example.com/x.torrent"
    torrent_path = _write_torrent(tmp_path / "r.torrent", [("Hamnet.2025.1080p.mkv", 300)])
    await db_session.commit()
    monkeypatch.setattr(
        "app.services.torrent_inspect.fetch_torrent_file",
        AsyncMock(return_value=str(torrent_path)),
    )
    stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    await db_session.refresh(resource)
    assert resource.torrent_file == str(torrent_path)  # 独立事务回写，读取路径兼容


async def test_plan_torrent_cache_writeback_failure_isolated(
    db_session, tmp_path, monkeypatch, caplog
):
    """缓存回写失败只记日志，不影响规划结果与计划落库。"""
    from app import database as db_mod

    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "Hamnet.2025.1080p.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib", name="Movies", kind="movie")
    await _make_rule(db_session, lib.id, "{title} ({year})/{title} ({year}){ext}")
    notification = await _seed(db_session, _movie_payload(str(dl_dir)))
    resource = (
        await db_session.execute(select(FileResource))
    ).scalars().one()
    resource.torrent_file = None
    resource.torrent_url = "https://example.com/x.torrent"
    torrent_path = _write_torrent(tmp_path / "r.torrent", [("Hamnet.2025.1080p.mkv", 300)])
    await db_session.commit()
    monkeypatch.setattr(
        "app.services.torrent_inspect.fetch_torrent_file",
        AsyncMock(return_value=str(torrent_path)),
    )

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(db_mod, "committed_session", boom)
    with caplog.at_level("WARNING"):
        stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    assert "回写失败" in caplog.text
    await db_session.refresh(resource)
    assert resource.torrent_file is None


async def test_schedule_auto_execute_holds_strong_reference(db_session, monkeypatch):
    """后台任务由模块级集合持强引用，完成后经 done 回调移除。"""
    from app import database as db_mod

    class FakeCtx:
        async def __aenter__(self):
            return SimpleNamespace()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(db_mod, "committed_session", lambda: FakeCtx())

    async def fake_retry(factory):
        return await factory()

    monkeypatch.setattr(db_mod, "retry_on_lock", fake_retry)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def fake_execute(session, plan_id):
        started.set()
        await asyncio.wait_for(finish.wait(), 10)

    monkeypatch.setattr(organize_service, "execute_plan", fake_execute)
    organize_service.schedule_auto_execute("plan-strong-ref")
    await asyncio.wait_for(started.wait(), 5)
    running = [
        t for t in organize_service._background_tasks
        if isinstance(t, asyncio.Task) and not t.done()
    ]
    assert len(running) == 1  # 强引用持有中
    finish.set()
    await running[0]
    await asyncio.sleep(0)  # done 回调移除
    assert running[0] not in organize_service._background_tasks


async def test_schedule_replan_background_and_dedup(db_session, db_engine, monkeypatch):
    """配置重建在后台执行；运行中再次调度只置合并标记，结束后补跑一轮。"""
    organize_service._replan_task = None
    organize_service._replan_dirty = False
    entered = asyncio.Event()
    release = asyncio.Event()
    runs: list[str] = []
    real = organize_service.replan_open_plans

    async def blocking_replan(session, *, reason):
        runs.append(reason)
        if len(runs) == 1:
            entered.set()
            await asyncio.wait_for(release.wait(), 10)
        return await real(session, reason=reason)

    monkeypatch.setattr(organize_service, "replan_open_plans", blocking_replan)
    try:
        task1 = organize_service.schedule_replan(db_engine, reason="第一次")
        assert task1 is not None
        await asyncio.wait_for(entered.wait(), 5)
        task2 = organize_service.schedule_replan(db_engine, reason="第二次")
        assert task2 is None  # 并发去重：不启动第二个任务
        release.set()
        await task1
        assert runs == ["第一次", "第二次"]  # 合并标记触发补跑
        assert organize_service._replan_dirty is False
    finally:
        organize_service._replan_task = None
        organize_service._replan_dirty = False


async def test_schedule_replan_failure_logged_not_raised(
    db_session, db_engine, monkeypatch, caplog
):
    """后台重建失败只记日志（对齐原同步附带动作语义）。"""
    organize_service._replan_task = None
    organize_service._replan_dirty = False

    async def boom(session, *, reason):
        raise RuntimeError("replan down")

    monkeypatch.setattr(organize_service, "replan_open_plans", boom)
    try:
        with caplog.at_level("WARNING"):
            task = organize_service.schedule_replan(db_engine, reason="规则更新")
            assert task is not None
            await task  # 不抛出
        assert "replan down" in caplog.text
    finally:
        organize_service._replan_task = None
        organize_service._replan_dirty = False


async def test_plan_for_notifications_sweeps_stale_staging_files(
    db_session, tmp_path, monkeypatch
):
    """规划 tick 节流触发孤儿 staging 回收：超龄 .rssripple-*.tmp 删除，
    正常文件与未超龄临时文件不动。"""
    import time as _time

    dl_dir = tmp_path / "downloads"
    _mkfile(dl_dir / "ep04.mkv", 300)
    lib = await _make_library(db_session, tmp_path / "lib")
    await _make_rule(db_session, lib.id, TV_TEMPLATE)
    notification = await _seed(
        db_session, _series_payload(str(dl_dir), files=[{"name": "ep04.mkv"}])
    )
    lib_root = tmp_path / "lib"
    orphan = _mkfile(lib_root / ".rssripple-orphan.tmp", 5)
    young = _mkfile(lib_root / ".rssripple-young.tmp", 5)
    normal = _mkfile(lib_root / "keep.mkv", 5)
    old = _time.time() - 90000
    os.utime(orphan, (old, old))
    monkeypatch.setattr(organize_service, "_last_staging_sweep", None)

    stats = await plan_for_notifications(db_session, [notification])
    assert stats["planned"] == 1
    assert not orphan.exists()
    assert young.exists()
    assert normal.exists()


@pytest.mark.parametrize("mode", ["ready", "duplicate", "disk_missing", "changed_size", "crash", "undecided"])
async def test_recover_frozen_partial_plan(db_session, tmp_path, monkeypatch, mode):
    from app.models.resource_file_assignment import ResourceFileAssignment
    from app.models.series import TVSeries
    from app.services.resource_organize_refresh import recover_ready_notifications

    db = db_session
    root = tmp_path / "downloads"
    lib = await _make_library(db, tmp_path / "lib")
    await _make_rule(db, lib.id, TV_TEMPLATE, auto_execute=True)
    series = TVSeries(id=_uuid(), title_cn="剧名", season_number=1)
    db.add(series)
    auto = Mock()
    monkeypatch.setattr(organize_service, "schedule_auto_execute", auto)
    for name in ["Show - 04.mkv", "Show - 04v2.mkv"][:2 if mode == "duplicate" else 1]:
        _mkfile(root / name, 300)
        files = [{"name": name, "size": 300}]
        n = await _seed(db, _series_payload(str(root), files=files))
        task = await db.get(DownloadTask, n.download_task_id)
        resource = await db.get(FileResource, task.file_resource_id)
        n.payload = {
            **n.payload, "notification_id": n.id, "resource": {**n.payload["resource"], "id": resource.id},
            "file_associations": {"version": 1, "items": [], "status": "partial"},
        }
        if mode == "undecided":
            n.payload = {**n.payload, "work": {"type": None}}
        await db.commit()
        stats = await plan_for_notifications(db, [n])
        if mode == "undecided":
            assert stats["uncategorized"] == 1
            assert (await _plans(db))[0].mode == "undecided"
        else:
            assert stats["failed"] == 1
        resource.series_id = series.id
        resource.season, resource.episode = 1, 4
        video = ResourceFileAssignment(
            resource_id=resource.id, series_id=series.id, season=1, file_path=name,
            file_size=999, episode_start=4, episode_end=4,
        )
        db.add(video)
        await db.commit()
        if name == "Show - 04.mkv":
            assert not await recover_ready_notifications(db)
        video.file_size = 300
        await db.commit()
    if mode == "disk_missing":
        (root / name).unlink()
    if mode == "changed_size":
        (root / name).write_bytes(b"replaced")
    ready = await recover_ready_notifications(db)
    await db.commit()
    if mode == "crash":
        db.expire_all()
        ready = await recover_ready_notifications(db)
    assert len(ready) == (2 if mode == "duplicate" else 1)
    assert all(row.payload["file_associations"]["status"] == "complete" for row in ready)
    await plan_for_notifications(db, ready)
    plans = await _plans(db)
    assert all(p.payload["file_associations"]["status"] == "complete" for p in plans)
    assert not await recover_ready_notifications(db)
    if mode in ("disk_missing", "changed_size"):
        assert plans[0].status == "failed"
        assert "partial" not in plans[0].error_message
        if mode == "changed_size":
            assert "大小不符" in plans[0].error_message
    else:
        assert all(p.status == "pending" and p.error_message is None for p in plans)
    if mode in ("ready", "crash", "undecided"):
        assert plans[0].mode == "standard"
        auto.assert_called_once_with(plans[0].id)
    else:
        auto.assert_not_called()


async def _seed_unlinked(db, root, *, name="NASA's Sky [4K].mp4", files=None, seed=False):
    if files is None:
        files = [{"name": name, "size": 24}]
        _mkfile(root / name, 24)
    n = await _seed(db, _movie_payload(str(root), torrent_name=name, files=files))
    task = await db.get(DownloadTask, n.download_task_id)
    task.keep_seeding = seed
    n.payload = {
        **n.payload, "work": {"type": None}, "works": {},
        "task": {**n.payload["task"], "keep_seeding": seed},
        "resource": {"id": task.file_resource_id, "title_raw": "NASA&amp;#39;s Sky"},
        "file_associations": {"status": "partial", "items": [
            {"file_path": f["name"], "file_size": f["size"], "file_role": "episode"}
            for f in files
        ]},
    }
    await db.commit()
    return n, await db.get(FileResource, task.file_resource_id)


@pytest.mark.parametrize("operation,seed", [("move", False), ("hardlink", True), ("copy", True)])
async def test_preserve_choice_replan_execute(db_session, tmp_path, monkeypatch, operation, seed):
    from app.api.v1.dashboard import _page_pending_confirmations
    from app.services.fetch_service import _is_retry_eligible
    from app.utils.time import utcnow

    db = db_session
    lib = await _make_library(db, tmp_path / "library")
    await _make_rule(db, lib.id, MOVIE_TEMPLATE, auto_execute=True)
    schedule, delete, resume = Mock(), AsyncMock(return_value=True), AsyncMock(return_value=True)
    monkeypatch.setattr(organize_service, "schedule_auto_execute", schedule)
    monkeypatch.setattr(organize_service, "delete_task_after_organize", delete)
    monkeypatch.setattr(organize_service, "resume_task_after_organize", resume)
    root = tmp_path / "downloads"
    n, resource = await _seed_unlinked(db, root, seed=seed)
    name = n.payload["files"][0]["name"]
    src, dst = root / name, tmp_path / "library" / "天空" / "Space" / name
    assert (await plan_for_notifications(db, [n]))["uncategorized"] == 1
    plan, = await _plans(db)
    assert (plan.mode, plan.status, plan.library_id) == ("undecided", "pending", None)
    assert not plan.ops
    assert (await _page_pending_confirmations(db, 1, 10))[1] == 1
    with pytest.raises(OrganizeError, match="原样入库"):
        await classify_plan(db, plan.id, lib.id)
    if seed:
        with pytest.raises(OrganizeError, match="保种"):
            await classify_plan(db, plan.id, lib.id, mode="preserve", file_op="move")
    await classify_plan(db, plan.id, lib.id, "天空/Space", operation, mode="preserve")
    assert plan.manual_destination and not plan.rule_id
    assert not dst.exists() and src.exists()
    assert (await replan_open_plans(db, reason="check manual choice"))["rebuilt"] == 1
    assert (plan.mode, plan.file_op, plan.category) == ("preserve", operation, "天空/Space")
    schedule.assert_not_called()
    assert resource.preserved_at is None
    assert (await execute_plan(db, plan.id)).status == "done"
    assert (await execute_plan(db, plan.id)).status == "done"
    assert dst.stat().st_size == 24
    assert src.exists() is seed
    if seed:
        assert dst.samefile(src) == (operation == "hardlink")
        resume.assert_awaited_once()
        delete.assert_not_awaited()
    else:
        delete.assert_awaited_once()
    await db.refresh(resource)
    assert resource.preserved_at and not resource.movie_id and not resource.series_id
    assert not _is_retry_eligible(resource, utcnow())
    assert (await _page_pending_confirmations(db, 1, 10))[1] == 0
    assert n.payload["file_associations"]["status"] == "partial"


async def test_preserve_rules_exact_manifest_and_keep_seeding(db_session, tmp_path, monkeypatch):
    db = db_session
    root = tmp_path / "dl"
    dst = tmp_path / "library"
    lib = await _make_library(db, dst)
    rule = await _make_rule(db, lib.id, "Sky", auto_execute=True, filter={
        "combinator": "and", "conditions": [
            {"field": "title_raw", "operator": "contains", "value": "nasa"},
            {"field": "content_type", "operator": "is_empty"},
        ],
    })
    rule.mode = "preserve"
    files = [
        {"name": "Sky/1/movie.mkv", "size": 31},
        {"name": "2/movie.mkv", "size": 32},
        {"name": "Sky/1/movie.srt", "size": 12},
        {"name": "Sky/script.sh", "size": 5},
    ]
    for rel, size in [("1/movie.mkv", 31), ("2/movie.mkv", 32), ("1/movie.srt", 12),
                      ("script.sh", 5), ("unlisted.mp4", 100)]:
        _mkfile(root / "Sky" / rel, size)
    n, _ = await _seed_unlinked(db, root, name="Sky", files=files, seed=True)
    auto = Mock()
    monkeypatch.setattr(organize_service, "schedule_auto_execute", auto)
    assert (await plan_for_notifications(db, [n]))["planned"] == 1
    plan, = await _plans(db)
    assert plan.file_op == "hardlink" and plan.mode == "preserve" and plan.rule_id == rule.id
    assert sorted(str(Path(op.dst).relative_to(dst)) for op in plan.ops if op.dst) == [
        "Sky/Sky/1/movie.mkv", "Sky/Sky/1/movie.srt", "Sky/Sky/2/movie.mkv",
    ]
    assert [Path(op.src).name for op in plan.ops if op.op_type == "keep"] == ["script.sh"]
    auto.assert_called_once_with(plan.id)
    rule.filter = {"field": "title_raw", "operator": "contains", "value": "other"}
    await db.commit()
    await replan_open_plans(db, reason="rule no longer matches")
    assert not plan.rule_id and not plan.library_id and plan.mode == "undecided"
    auto.assert_called_once()


async def test_preserve_conflict_and_late_link_block_execution(db_session, tmp_path, monkeypatch):
    from app.models.movie import Movie

    db = db_session
    dest = tmp_path / "library"
    lib = await _make_library(db, dest)
    await _make_rule(db, lib.id, MOVIE_TEMPLATE)
    n, resource = await _seed_unlinked(db, tmp_path / "dl")
    await plan_for_notifications(db, [n])
    plan, = await _plans(db)
    name = n.payload["files"][0]["name"]
    target = dest / name
    _mkfile(target, 24)
    with pytest.raises(OrganizeError, match="目标已存在"):
        await classify_plan(db, plan.id, lib.id, mode="preserve")
    target.unlink()
    await classify_plan(db, plan.id, lib.id, mode="preserve")
    target.write_bytes(b"foreign")
    cleanup = AsyncMock()
    monkeypatch.setattr(organize_service, "delete_task_after_organize", cleanup)
    assert (await execute_plan(db, plan.id)).status == "failed"
    assert target.read_bytes() == b"foreign" and (tmp_path / "dl" / name).exists()
    assert resource.preserved_at is None
    target.unlink()
    movie = Movie(id=_uuid(), title_cn="天空")
    db.add(movie)
    resource.movie_id = movie.id
    await db.commit()
    with pytest.raises(OrganizeError, match="已变化"):
        await execute_plan(db, plan.id)
    cleanup.assert_not_awaited()
    assert not target.exists()
