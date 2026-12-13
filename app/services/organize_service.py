"""内置整理子系统（organize）的持久化与触发服务。

职责（docs/design/file-organization.md「触发与执行链路」）：

- 规划（:func:`plan_for_notifications`）：消费 notify tick 新建/重建的通知，
  以及 tick 补扫到的无任何计划的存量通知（兜底：意外异常中断的规划在
  后续 tick 重试），以 ``notification_id`` 唯一约束为幂等键落
  OrganizePlan + ops。规划被确定性拒绝（缺集/缺季号/文件定位不到等
  PlanError）落 ``status=failed`` 的计划行（无 ops，``error_message``
  记原因）——拒绝在变更计划界面可见、可人工处置；payload 未变时
  短路不重复规划，payload 变化（regenerate）或配置变更
  （:func:`replan_open_plans`）时自动重建。无规则匹配落
  ``library_id=null`` 的「待分类」pending 计划。规则
  ``auto_execute=true`` 时落库后调度后台执行（两阶段持久化边界不变）。
  整理常开，无开关；不存在 enabled 规则时整步跳过。
- 重建：通知 regenerate 后，pending/failed 计划随新快照重建（沿用已人工
  指定的 library/category，op 目标重渲染）；done/running 短路不重建。
  规则/媒体库配置变更（规则增删改、库更新）由配置 API 调度后台任务
  （:func:`schedule_replan`，进程内去重合并、失败只记日志）经
  :func:`replan_open_plans` 对全部未执行计划做同样的重建。
- 执行（:func:`execute_plan` / :func:`execute_plans`）：状态门禁 +
  单 ``asyncio.Lock`` 进程内串行（对齐 vault-organizer），阻塞文件 IO 经
  ``asyncio.to_thread``；执行器本体在 :mod:`app.services.organize_executor`。
  完成后（done）按实际生效的 ``file_op`` 分流清理：普通 ``move`` = 内部任务
  清理并移除种子（best-effort）；``hardlink``/``copy`` = 保种（不删任务，
  普通任务恢复做种，best-effort）。保种任务（``keep_seeding=true``）在规划/
  重建/预览/人工分类阶段把 move 钳制为 hardlink，不删种子且不恢复（从未
  暂停）；随后媒体服务器刷新（best-effort，经 Library →
  MediaServerInstance 寻址）。
- 人工分类（:func:`classify_plan`）：待分类计划指定 library/category 后
  重渲染全部 op 的 dst（保持 src/size 不变）。
- 待绑定（R2）：命中规则的 Library ``volume_id`` 为 NULL（卷未绑定）→
  规划照常落 pending 计划（无 ops），执行门禁拒绝；补绑定后重建/重执行。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.models.download_notification import DownloadNotification
from app.models.download_task import DownloadTask
from app.models.downloader import DownloaderInstance
from app.models.file_resource import FileResource
from app.models.library import Library
from app.models.organize_audit import OrganizeAuditEntry
from app.models.organize_plan import OrganizePlan
from app.models.organize_plan_op import OrganizePlanOp
from app.models.organize_rule import OrganizeRule
from app.models.resource_file_assignment import ResourceFileAssignment
from app.schemas.notification import NotificationPayload
from app.services.media_server_service import refresh_library
from app.services.organize_executor import (
    ExecOp,
    run_execution,
    sweep_stale_staging_files,
)
from app.services.organize_ownership import owned_thread
from app.services.organize_plan_state import configuration_revision, reserve_revision
from app.services.organize_planner import (
    DiskFile,
    OrganizePlanResult,
    PlanError,
    build_plan,
    unlinked_video_candidate,
)
from app.services.organize_source import (
    cleanup_paths as _cleanup_paths,
)
from app.services.organize_source import (
    collect_files as _collect_files,
)
from app.services.organize_source import (
    collect_originals,
    relative_name,
    validate_execution_destinations,
    validate_execution_sources,
    validate_manifest,
)
from app.services.organize_source import (
    scoped_source_dir as _scoped_source_dir,
)
from app.services.organize_template import PRESET_MOVIE, PRESET_TV
from app.services.task_cleanup import (
    delete_task_after_organize,
    resume_task_after_organize,
)
from app.services.volume_service import (
    VolumeResolutionError,
    resolve_library_recycle,
    resolve_library_root,
)
from app.utils.time import utcnow

logger = logging.getLogger(__name__)

# 单锁串行化规划外全部执行段（对齐 vault-organizer 的并发模型）。
_executor_lock = asyncio.Lock()
# 本进程正在执行的计划 id：区分「真正执行中」与「崩溃遗留的 running」
# （后者可重放，由执行器幂等状态表收敛）。
_executing_plan_ids: set[str] = set()
# 后台任务强引用表（asyncio 官方推荐模式：create_task 结果必须持有到
# 完成，否则任务可能被 GC 提前回收）。
_background_tasks: set[asyncio.Task] = set()
# 配置重建（schedule_replan）的进程内去重：运行中的任务与合并重跑标记。
_replan_task: asyncio.Task | None = None
_replan_dirty = False
_replan_reason = ""
# staging 孤儿文件回收的节流（每次规划 tick 至多检查一次间隔）。
# None 表示本进程尚未扫描；不能用 0.0，因为 monotonic 在刚启动的机器上
# 可能小于节流间隔，会把首次扫描错误地推迟一小时。
_last_staging_sweep: float | None = None
_STAGING_SWEEP_INTERVAL_SECONDS = 3600.0


def _spawn_background(coro) -> asyncio.Task:
    """以独立队列上下文创建后台任务，并持强引用到完成。"""
    from app.services.task_queue import independent_execution_context

    task = asyncio.create_task(coro, context=independent_execution_context())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def is_plan_executing(plan_id: str) -> bool:
    """该计划是否正在本进程内执行（区分崩溃遗留的 stale running）。"""
    return plan_id in _executing_plan_ids


class OrganizeError(Exception):
    """整理服务层错误（计划不存在/状态不允许执行/待分类未指定目标等）。"""


# ---------------------------------------------------------------- 视图转换


def _rule_ns(rule: OrganizeRule) -> SimpleNamespace:
    """提取规则为 plain namespace：build_plan 在线程中运行，不能触碰会话。"""
    return SimpleNamespace(
        id=rule.id,
        name=rule.name,
        priority=rule.priority,
        enabled=rule.enabled,
        filter=rule.filter,
        library_id=rule.library_id,
        path_template=rule.path_template,
        mode=rule.mode,
        file_op=rule.file_op,
        auto_execute=rule.auto_execute,
    )


def _task_keep_seeding(payload: NotificationPayload) -> bool:
    task = payload.task
    return bool(task is not None and task.keep_seeding)


async def _resolve_keep_seeding(db, payload: NotificationPayload) -> bool:
    """Resolve the task's frozen keep-seeding mode (live row authoritative)."""
    task_id = payload.task.download_task_id if payload.task else None
    if task_id:
        task = await db.get(DownloadTask, task_id)
        if task is not None:
            return bool(task.keep_seeding)
    return _task_keep_seeding(payload)


def _restrict_rules_for_keep_seeding(
    rules: list[Any], *, keep_seeding: bool
) -> list[Any]:
    """Clamp move rules to hardlink for keep-seeding tasks.

    PT tasks must leave the seeded source files in place. Hardlink is the
    closest preserving operation (no duplicated storage); an explicit ``copy``
    rule is kept as-is. Cross-device hardlink failures stay fatal and are never
    silently downgraded to copy.
    """
    if not keep_seeding:
        return rules
    restricted: list[Any] = []
    for rule in rules:
        if getattr(rule, "file_op", None) == "move":
            cloned = SimpleNamespace(**vars(rule))
            cloned.file_op = "hardlink"
            restricted.append(cloned)
        else:
            restricted.append(rule)
    return restricted


def _library_ns(lib: Library) -> SimpleNamespace:
    """提取 Library 为 plain namespace；root_path 由卷引用动态解析
    （``volume.mount_path + root_subpath``），未绑定卷 → None（待绑定）。
    调用方须已 selectinload ``Library.volume``。"""
    path_error = None
    try:
        root_path = resolve_library_root(lib)
        recycle_path = resolve_library_recycle(lib)
    except VolumeResolutionError as exc:
        root_path = recycle_path = None
        path_error = str(exc)
    return SimpleNamespace(
        id=lib.id,
        name=lib.name,
        root_path=root_path,
        path_error=path_error,
        kind=lib.kind,
        subtitle_lang_map=lib.subtitle_lang_map,
        recycle_path=recycle_path,
    )


def _synthetic_rule(library_id: str, template: str, mode: str = "standard") -> SimpleNamespace:
    """人工分类/重建时绕开规则匹配、直指目标库的合成规则（first-match 即中）。"""
    return SimpleNamespace(
        id=None,
        name="manual",
        priority=0,
        enabled=True,
        filter=None,
        library_id=library_id,
        path_template=template,
        mode=mode,
        file_op="move",
        auto_execute=False,
    )


def _preset_template(payload: NotificationPayload) -> str:
    """无命中规则时按作品类型选内置 Plex 兼容预设模板。"""
    work_type = payload.work.type if payload.work else None
    return PRESET_TV if work_type == "series" else PRESET_MOVIE


# ---------------------------------------------------------------- 磁盘文件收集


async def _resolve_manifest(
    db, payload: NotificationPayload
) -> tuple[list[dict], tuple[str, str] | None] | None:
    """``payload.files`` 缺失时回退获取 torrent 文件清单。

    清单用于按 ``download_dir/<清单路径>`` **精确匹配**磁盘文件（单文件
    种子平铺在共享下载根、或快照生成时 RPC 不可用导致 files 缺失的场景），
    从而把「绝不扫描共享下载根」细化为「只触碰 torrent 清单列出的文件」。
    来源顺序：``resource.torrent_file`` 缓存 → ``torrent_url`` 拉取 →
    下载器 RPC。拉取成功**不在规划主事务回写** ``resource.torrent_file``
    （规划只落计划行）：返回 ``(清单, (resource_id, 缓存路径) | None)``，
    由调用方在计划提交后经 :func:`_persist_torrent_cache` 独立事务
    best-effort 回写。全部不可用返回 None（调用方维持原报错）。
    """
    from app.services.torrent_inspect import (
        fetch_torrent_file,
        parse_torrent_files,
        read_torrent_root_name,
    )

    def _from_torrent(path: str) -> list[dict] | None:
        """解析 .torrent 清单；多文件种子补上 info/name 根目录分量——
        parse_torrent_files 的路径相对于种子根，而下载客户端落盘为
        ``download_dir/<info/name>/<文件>``（RPC 来源的清单已含根目录，
        不需要这一步）。不安全的根名导致整份清单拒绝。"""
        entries = parse_torrent_files(path)
        if not entries:
            return None
        entries = validate_manifest(entries)
        root = read_torrent_root_name(path) or ""
        if root:
            root = relative_name(root)
            if "/" in root:
                raise PlanError(f"种子根路径不能包含目录分隔符：{root!r}")
        if root and "/" not in root and "\\" not in root and root not in (".", ".."):
            return [
                {"name": f"{root}/{e['name']}", "size": e.get("size", 0)}
                for e in entries
            ]
        return entries

    task_id = payload.task.download_task_id if payload.task else None
    if not task_id:
        return None
    task = await db.get(DownloadTask, task_id)
    if task is None:
        return None

    files: list[dict] | None = None
    pending_cache: tuple[str, str] | None = None
    if task.file_resource_id:
        resource = await db.get(FileResource, task.file_resource_id)
        if resource is not None:
            path = resource.torrent_file
            if path and Path(path).exists():
                files = _from_torrent(path)
            if files is None:
                url = resource.torrent_url or ""
                if url.startswith(("http://", "https://")):
                    try:
                        new_path = await fetch_torrent_file(url, resource.id)
                    except Exception:  # noqa: BLE001 — best-effort
                        new_path = None
                    if new_path:
                        parsed = _from_torrent(new_path)
                        if parsed is not None:
                            files = parsed
                            pending_cache = (resource.id, new_path)
    if files is None and task.transmission_torrent_id and task.downloader_id:
        downloader = await db.get(DownloaderInstance, task.downloader_id)
        if downloader is not None:
            from app.clients.downloader import get_downloader_client

            try:
                info = await get_downloader_client(downloader).get_torrent_files(
                    task.transmission_torrent_id
                )
            except Exception:  # noqa: BLE001 — best-effort
                info = None
            if info and info.get("files"):
                files = info["files"]
    if not files:
        return None

    return validate_manifest(files), pending_cache


async def _persist_torrent_cache(pending: tuple[str, str] | None) -> None:
    """规划期解析到的 .torrent 缓存路径在计划提交后独立事务回写（best-effort）。

    规划/重建/分类主事务不再写 FileResource 行（两阶段边界：规划只落计划
    行）；回写失败只记日志——这只是缓存暖场，下次规划会重新拉取。
    """
    if pending is None:
        return
    resource_id, path = pending
    try:
        from app.database import committed_session

        async with committed_session() as session:
            resource = await session.get(FileResource, resource_id)
            if resource is not None and resource.torrent_file != path:
                resource.torrent_file = path
    except Exception as e:  # noqa: BLE001 — best-effort
        logger.warning("[organize] torrent 缓存路径回写失败（resource %s）：%s", resource_id, e)


async def _resolve_downloader(db, payload: NotificationPayload) -> Any | None:
    """经 payload 的 download_task_id 找到 DownloaderInstance（含卷绑定）。

    返回 plain namespace 快照（含 volume 的 id/mount_path）：随后的文件
    收集在线程中运行，不能触碰会话。
    """
    task_id = payload.task.download_task_id if payload.task else None
    if not task_id:
        return None
    task = await db.get(DownloadTask, task_id)
    if task is None or not task.downloader_id:
        return None
    downloader = (
        await db.execute(
            select(DownloaderInstance).execution_options(populate_existing=True)
            .where(DownloaderInstance.id == task.downloader_id)
            .options(selectinload(DownloaderInstance.volume))
        )
    ).scalar_one_or_none()
    if downloader is None:
        return None
    volume = downloader.volume
    return SimpleNamespace(
        id=downloader.id,
        name=downloader.name,
        download_dir=downloader.download_dir,
        volume_id=downloader.volume_id,
        volume_subpath=downloader.volume_subpath,
        volume=(
            SimpleNamespace(id=volume.id, mount_path=volume.mount_path)
            if volume is not None
            else None
        ),
    )


def _collect_and_plan(
    payload: NotificationPayload,
    downloader: Any | None,
    rules: list[Any],
    libraries: dict[str, Any],
    category: str | None,
    *,
    recovered: bool = False,
) -> OrganizePlanResult:
    """收集磁盘文件 + 调 build_plan（同步段，线程中运行）。

    文件路径已在收集时过卷绑定解析，build_plan 不再重复翻译。
    ``source_dir`` 为种子独立目录（平铺/单文件种子为 None），供合集
    回收站 movedir 判定。
    """
    if unlinked_video_candidate(payload):
        return build_plan(payload, collect_originals(payload, downloader), rules, libraries)
    disk_files = _collect_files(payload, downloader)
    if recovered:
        # Never interpret a partial directory or changed download as the
        # frozen task's complete manifest. Padding may be absent on disk.
        sizes = {f["name"]: f["size"] for f in validate_manifest(payload.files or [])}
        actual = {file.rel: file.size for file in disk_files}
        required = {
            item.file_path for item in payload.file_associations.items
            if item.file_role != "excluded"
        }
        if not required <= actual.keys() or any(sizes.get(k) != v for k, v in actual.items()):
            raise PlanError("磁盘文件与原下载清单的路径或大小不符，无法自动恢复整理")
    result = build_plan(
        payload, disk_files, rules, libraries,
        category=category, source_dir=_scoped_source_dir(payload, downloader),
    )
    if recovered and any(op.dst and os.path.lexists(op.dst) for op in result.ops):
        raise PlanError("目标已存在，无法自动恢复整理")
    return result



# ---------------------------------------------------------------- 审计


def _audit(db, plan_id: str, action: str, detail: dict | None = None) -> None:
    db.add(OrganizeAuditEntry(plan_id=plan_id, action=action, detail=detail))


# ---------------------------------------------------------------- 规划


async def _maybe_sweep_staging_files(libraries: dict[str, Any]) -> None:
    """定期回收库根/回收站范围内崩溃遗留的 ``.rssripple-*.tmp`` 孤儿文件。

    随规划 tick 节流触发（进程内每小时至多一次）；只扫 organize 目标库根
    与回收站目录，宽限年龄内的文件不动（可能仍在被使用），best-effort。
    """
    global _last_staging_sweep
    now = time.monotonic()
    if (
        _last_staging_sweep is not None
        and now - _last_staging_sweep < _STAGING_SWEEP_INTERVAL_SECONDS
    ):
        return
    _last_staging_sweep = now
    roots = sorted(
        {p for lib in libraries.values() for p in (lib.root_path, lib.recycle_path) if p}
    )
    for root in roots:
        try:
            removed = await asyncio.to_thread(sweep_stale_staging_files, root)
        except Exception as e:  # noqa: BLE001 — best-effort
            logger.warning("[organize] 孤儿临时文件回收失败（%s）：%s", root, e)
            continue
        if removed:
            logger.info("[organize] 回收崩溃遗留临时文件 %d 个（%s）", len(removed), root)


async def plan_for_notifications(
    db, notifications: list[DownloadNotification]
) -> dict:
    """对一批通知做整理规划（幂等）。返回统计 dict。

    常开：不存在 enabled 规则时整步跳过（对通知流水线零影响）。
    已有计划：done/running 短路；pending/failed 且 payload 未变（快照
    一致）短路；payload 已 regenerate（与计划冻结快照不一致）→ 重建
    （沿用人工指定的 library/category）。确定性拒绝（PlanError）落
    failed 计划行（详见 :func:`_plan_one`）。
    """
    stats = {"planned": 0, "rebuilt": 0, "uncategorized": 0, "skipped": 0, "failed": 0}
    if not notifications:
        return stats
    config_revision = await configuration_revision(db)
    rules = (
        await db.execute(
            select(OrganizeRule).execution_options(populate_existing=True)
            .where(OrganizeRule.enabled.is_(True))
            .order_by(OrganizeRule.priority, OrganizeRule.created_at)
        )
    ).scalars().all()
    if not rules:
        return stats
    libraries = (
        await db.execute(select(Library).execution_options(populate_existing=True).options(
            selectinload(Library.volume)
        ))
    ).scalars().all()
    rule_ns = [_rule_ns(r) for r in rules]
    lib_ns = {lib.id: await asyncio.to_thread(_library_ns, lib) for lib in libraries}
    await _maybe_sweep_staging_files(lib_ns)

    for notification in notifications:
        try:
            outcome = await _plan_one(db, notification, rule_ns, lib_ns, config_revision)
        except Exception as e:  # noqa: BLE001 — 单条失败不影响本 tick 其余通知
            logger.error("[organize] 通知 %s 规划失败：%s", notification.id, e)
            stats["failed"] += 1
            continue
        stats[outcome] += 1
    return stats


async def _plan_one(
    db,
    notification: DownloadNotification,
    rules: list[Any],
    libraries: dict[str, Any],
    config_revision: int,
) -> str:
    existing = (
        await db.execute(
            select(OrganizePlan).where(
                OrganizePlan.notification_id == notification.id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.status in ("done", "running", "cancelled"):
            return "skipped"
        # 快照未变：pending 无重建必要；failed 则仍重建——本函数只在被显式
        # 触发（tick 新建/补扫、regenerate、配置变更 replan）时拿到通知，
        # failed 计划多因磁盘状态等外部条件失败，快照不变也值得重试。
        if (
            existing.payload == notification.payload and existing.status != "failed"
            and existing.config_revision == config_revision
        ):
            return "skipped"
        return await _rebuild_plan(db, existing, notification, rules, libraries, config_revision)

    payload = NotificationPayload.model_validate(notification.payload)
    keep_seeding = await _resolve_keep_seeding(db, payload)
    planning_rules = _restrict_rules_for_keep_seeding(
        rules, keep_seeding=keep_seeding
    )
    pending_cache: tuple[str, str] | None = None
    try:
        if not payload.files and not unlinked_video_candidate(payload):
            # 快照缺 files（生成时 RPC 不可用等）：回退 torrent 文件清单做
            # 精确匹配，让平铺在共享下载根的单文件种子也能定位。
            resolved = await _resolve_manifest(db, payload)
            if resolved:
                manifest, pending_cache = resolved
                payload = payload.model_copy(update={"files": manifest})
        downloader = await _resolve_downloader(db, payload)
        result = await asyncio.to_thread(
            _collect_and_plan, payload, downloader, planning_rules, libraries, None
        )
    except PlanError as e:
        # 规划被确定性拒绝（缺集/缺季号/文件缺失等）：落 failed 计划行
        # 而不是什么都不留——拒绝在变更计划界面可见、可人工处置（重试/
        # 取消/分类），不再依赖"下 tick 重试"的空口承诺。payload 未变时
        # 后续 tick / regenerate 短路（快照一致 skipped），payload 变化或
        # 配置变更（replan_open_plans）时自动重建。
        logger.error(
            "[organize] 通知 %s 规划失败（落 failed 计划）：%s",
            notification.id, e,
        )
        plan = OrganizePlan(
            notification_id=notification.id,
            rule_id=None,
            library_id=None,
            category=None,
            status="failed",
            payload=notification.payload,
            error_message=str(e)[:2048],
        )
        try:
            async with db.begin_nested():  # SAVEPOINT：吸收并发规划竞争
                db.add(plan)
                await db.flush()
        except IntegrityError:
            return "skipped"  # 输掉唯一约束竞争：计划已存在
        _audit(
            db, plan.id, "plan_failed",
            {"notification_id": notification.id, "error": str(e)},
        )
        await db.commit()
        await _persist_torrent_cache(pending_cache)
        return "failed"

    plan = OrganizePlan(
        notification_id=notification.id,
        rule_id=result.rule.id if result.rule else None,
        library_id=result.library.id if result.library else None,
        category=result.category,
        status="pending",
        payload=notification.payload,
        file_op=result.rule.file_op if result.rule else None,
        config_revision=config_revision,
        needs_category=result.needs_category, mode=result.mode,
    )
    for i, op in enumerate(result.ops):
        plan.ops.append(
            OrganizePlanOp(
                seq=i, op_type=op.op_type, src=op.src, dst=op.dst, size=op.size
            )
        )
    try:
        async with db.begin_nested():  # SAVEPOINT：吸收并发规划竞争
            db.add(plan)
            await db.flush()
    except IntegrityError:
        return "skipped"  # 输掉唯一约束竞争：计划已存在
    _audit(
        db, plan.id, "plan_created",
        {"notification_id": notification.id, "ops": len(result.ops),
         "uncategorized": result.uncategorized,
         "needs_category": result.needs_category, "mode": result.mode},
    )
    await db.commit()
    await _persist_torrent_cache(pending_cache)
    _maybe_auto_execute(plan.id, result)
    return "uncategorized" if result.uncategorized else "planned"


async def _competing_episode(db, payload: NotificationPayload) -> bool:
    """Two releases can render to the same path before either one moves."""
    from app.models.file_resource import FileResource

    resource = payload.resource
    if not resource or resource.is_batch or not resource.episode or not payload.work or not payload.work.series_id:
        return False
    other = await db.scalar(
        select(OrganizePlan.id)
        .join(DownloadNotification, DownloadNotification.id == OrganizePlan.notification_id)
        .join(DownloadTask, DownloadTask.id == DownloadNotification.download_task_id)
        .join(FileResource, FileResource.id == DownloadTask.file_resource_id)
        .where(
            OrganizePlan.status.in_(("pending", "failed", "running")),
            DownloadNotification.id != payload.notification_id,
            DownloadTask.status == "completed",
            FileResource.series_id == payload.work.series_id,
            FileResource.season == resource.season,
            FileResource.episode == resource.episode,
        ).limit(1)
    )
    return other is not None


async def _rebuild_plan(
    db,
    plan: OrganizePlan,
    notification: DownloadNotification,
    rules: list[Any],
    libraries: dict[str, Any],
    config_revision: int,
) -> str:
    """通知 regenerate 后重建 pending/failed 计划。

    沿用已人工指定的 library/category：library_id 已人工指定（rule_id 为
    null）时按预设模板直指该库重渲染；否则按当前规则 first-match 重算，
    category 沿用计划现值；当前规则无一命中时退回「待分类」（rule_id /
    library_id 置空，绝不让规则指向停留在已不再匹配的旧规则上）。重建
    失败保留旧计划（下 tick 重试）。
    """
    expected_revision = plan.revision
    payload = NotificationPayload.model_validate(notification.payload)
    recovered = (
        (plan.status == "failed" or plan.mode == "undecided")
        and (plan.payload.get("file_associations") or {}).get("status") in ("partial", "unavailable")
        and payload.file_associations is not None and payload.file_associations.status == "complete"
    )
    keep_seeding = await _resolve_keep_seeding(db, payload)
    planning_rules = _restrict_rules_for_keep_seeding(
        rules, keep_seeding=keep_seeding
    )
    pending_cache: tuple[str, str] | None = None
    try:
        if not payload.files and not unlinked_video_candidate(payload):
            resolved = await _resolve_manifest(db, payload)
            if resolved:
                manifest, pending_cache = resolved
                payload = payload.model_copy(update={"files": manifest})
        downloader = await _resolve_downloader(db, payload)
        # A preserve subdirectory must never leak into a movie category on relinking.
        category = None if plan.mode == "preserve" else plan.category
        if plan.library_id and plan.manual_destination and plan.library_id in libraries:
            if plan.mode == "preserve" and unlinked_video_candidate(payload):
                synthetic = _synthetic_rule(plan.library_id, plan.category or "", "preserve")
            else:
                synthetic = _synthetic_rule(plan.library_id, _preset_template(payload))
            if keep_seeding:
                synthetic.file_op = (
                    plan.file_op if plan.file_op in ("hardlink", "copy") else "hardlink"
                )
            elif plan.file_op in ("move", "hardlink", "copy"):
                synthetic.file_op = plan.file_op
            use_rules = [synthetic]
        else:
            use_rules = planning_rules
        result = await asyncio.to_thread(
            _collect_and_plan, payload, downloader, use_rules, libraries, category,
            recovered=recovered,
        )
    except PlanError as e:
        # A rejected association-only plan never had operations. Record the
        # actual remaining blocker instead of retrying a stale error forever.
        if recovered and not await db.scalar(
            select(OrganizePlanOp.id).where(OrganizePlanOp.plan_id == plan.id).limit(1)
        ) and await reserve_revision(
            db, plan, expected_revision=expected_revision, config_revision=config_revision,
            states=("failed", "pending"), status="failed", mode="standard",
            payload=notification.payload, error_message=str(e)[:2048],
        ):
            _audit(db, plan.id, "plan_failed", {"notification_id": notification.id, "error": str(e)})
            await db.commit()
            return "failed"
        logger.error(
            "[organize] 计划 %s 重建失败（保留旧计划）：%s", plan.id, e
        )
        await _persist_torrent_cache(pending_cache)
        return "failed"

    if not await reserve_revision(
        db, plan, expected_revision=expected_revision, config_revision=config_revision,
        states=("pending", "failed"), status="pending", owner_token=None,
        file_op=result.rule.file_op if result.rule else None,
        needs_category=result.needs_category, mode=result.mode,
    ):
        return "skipped"
    plan.config_revision = config_revision
    old_ops = (
        await db.execute(
            select(OrganizePlanOp).where(OrganizePlanOp.plan_id == plan.id)
        )
    ).scalars().all()
    for op in old_ops:
        await db.delete(op)
    await db.flush()
    for i, op in enumerate(result.ops):
        db.add(
            OrganizePlanOp(
                plan_id=plan.id, seq=i, op_type=op.op_type,
                src=op.src, dst=op.dst, size=op.size,
            )
        )
    if not result.uncategorized:
        plan.rule_id = result.rule.id if result.rule and result.rule.id else plan.rule_id
        plan.library_id = result.library.id if result.library else plan.library_id
        plan.category = result.category
    else:
        # 当前规则无一命中（规则被收紧/改指/删除）：退回「待分类」——清掉
        # 不再有效的规则/库指向，而不是让 rule_id 停留在已不匹配的旧规则
        # 上（界面会误显示为该规则命中）。人工分类（rule_id 本就为 None
        # 且 library 已指定）走合成规则分支，不会落到这里。
        plan.rule_id = None
        plan.library_id = None
        plan.category = None
    plan.payload = notification.payload
    plan.status = "pending"
    plan.error_message = None
    competing = bool(getattr(result.rule, "auto_execute", False)) and await _competing_episode(db, payload)
    _audit(
        db, plan.id, "plan_rebuilt",
        {
            "notification_id": notification.id,
            "ops": len(result.ops),
            "uncategorized": result.uncategorized,
            "competing_episode": competing,
            "mode": result.mode,
        },
    )
    await db.commit()
    await _persist_torrent_cache(pending_cache)
    if not competing:
        _maybe_auto_execute(plan.id, result)
    return "rebuilt"


async def replan_open_plans(db, *, reason: str) -> dict:
    """规则/媒体库配置变更后，重建全部未执行（pending/failed）计划。

    与通知 regenerate 共用 :func:`_rebuild_plan` 的重建语义：人工指定的
    library/category 沿用，其余按当前规则 first-match 重路由、op 目标按
    当前库绑定重渲染；done/running 不动。不存在 enabled 规则时整步跳过
    （与规划一致：规则全禁用不清空既有计划）。单条失败不影响其余计划；
    调用方（配置变更 API）应把它当附带动作——失败只记日志。返回统计
    dict ``{"rebuilt", "failed"}``。
    """
    stats = {"rebuilt": 0, "failed": 0}
    config_revision = await configuration_revision(db)
    rules = (
        await db.execute(
            select(OrganizeRule).execution_options(populate_existing=True)
            .where(OrganizeRule.enabled.is_(True))
            .order_by(OrganizeRule.priority, OrganizeRule.created_at)
        )
    ).scalars().all()
    if not rules:
        return stats
    plans = (
        await db.execute(
            select(OrganizePlan)
            .where(OrganizePlan.status.in_(("pending", "failed")))
            .options(selectinload(OrganizePlan.notification))
        )
    ).scalars().all()
    if not plans:
        return stats
    libraries = (
        await db.execute(select(Library).execution_options(populate_existing=True).options(
            selectinload(Library.volume)
        ))
    ).scalars().all()
    rule_ns = [_rule_ns(r) for r in rules]
    lib_ns = {lib.id: await asyncio.to_thread(_library_ns, lib) for lib in libraries}
    for plan in plans:
        notification = plan.notification
        if notification is None:
            continue
        try:
            outcome = await _rebuild_plan(db, plan, notification, rule_ns, lib_ns, config_revision)
        except Exception as e:  # noqa: BLE001 — 单条失败不影响其余计划
            logger.error("[organize] 计划 %s 配置重建失败：%s", plan.id, e)
            stats["failed"] += 1
            continue
        stats["rebuilt" if outcome == "rebuilt" else "failed"] += 1
    logger.info("[organize] %s：重建未执行计划 %s", reason, stats)
    return stats


def _maybe_auto_execute(plan_id: str, result: OrganizePlanResult) -> None:
    """规则 auto_execute=true → 落库后调度后台执行（两阶段持久化不变）。"""
    rule = result.rule
    if (
        rule is not None
        and getattr(rule, "auto_execute", False)
        and result.ops
        and not result.needs_category
    ):
        schedule_auto_execute(plan_id)


def schedule_auto_execute(plan_id: str) -> None:
    """后台执行计划：独立会话，异常只记日志（计划状态由 execute_plan 落库）。

    与 notify tick 并发写库时可能撞 Turso 锁/写冲突：经 ``retry_on_lock``
    整体重放——execute_plan 幂等（执行器幂等状态表收敛），重放安全。
    任务经 :func:`_spawn_background` 持强引用，不会被 GC 提前回收。
    """

    async def _run() -> None:
        from app.database import committed_session, retry_on_lock

        async def _attempt() -> None:
            async with committed_session() as session:
                await execute_plan(session, plan_id)

        try:
            await retry_on_lock(_attempt)
        except Exception as e:  # noqa: BLE001 — 后台任务，失败只记日志
            logger.error("[organize] 自动执行计划 %s 失败：%s", plan_id, e)

    _spawn_background(_run())


def schedule_replan(engine, *, reason: str) -> asyncio.Task | None:
    """配置变更后**后台**重建全部未执行计划；调用方（配置 API）立即返回。

    进程内并发去重：已有重建在跑时只置合并标记，运行中的循环结束后以
    最新配置补跑一轮（中途的多次变更天然合并）。与执行器的并发安全由
    plan 级 revision/owner_token CAS 与共享文件锁保证——running 计划不在
    重建状态集内，执行前的过期检查会自行重建。失败只记日志（对齐原同步
    调用的附带动作语义）。返回后台任务（已在跑则返回 None）。
    """
    global _replan_task, _replan_dirty, _replan_reason
    _replan_dirty = True
    _replan_reason = reason
    if _replan_task is not None and not _replan_task.done():
        return None

    async def _run() -> None:
        global _replan_dirty
        from sqlalchemy.ext.asyncio import AsyncSession

        while _replan_dirty:
            _replan_dirty = False
            try:
                # 配置已提交；独立会话避免重建的刷新/回滚影响调用方会话。
                async with AsyncSession(bind=engine, expire_on_commit=False) as session:
                    await replan_open_plans(session, reason=_replan_reason)
                    await session.commit()
            except Exception as e:  # noqa: BLE001 — 附带动作，失败只记日志
                logger.warning("[organize] %s 后重建计划失败：%s", _replan_reason, e)
                break

    _replan_task = _spawn_background(_run())
    return _replan_task


# ---------------------------------------------------------------- 执行


async def execute_plan(db, plan_id: str) -> OrganizePlan:
    from app.config import settings
    from app.services.organize_ownership import (
        OwnershipBusyError,
        OwnershipDomainError,
        async_plan_lock,
        finish_before_cancel,
        registered_domain,
    )

    async def owned():
        try:
            directory = Path(settings.organize_lock_dir)
            domain = await registered_domain(db, directory)
            async with async_plan_lock(directory, plan_id, domain):
                return await _execute_plan_owned(db, plan_id)
        except OwnershipBusyError as exc:
            raise OrganizeError(f"计划 {plan_id} 正在执行中") from exc
        except OwnershipDomainError as exc:
            raise OrganizeError(str(exc)) from exc

    return await finish_before_cancel(owned())


def _still_unlinked():
    return (
        FileResource.series_id.is_(None), FileResource.movie_id.is_(None),
        FileResource.collection_id.is_(None), FileResource.audio_work_id.is_(None),
        ~FileResource.work_links.any(),
        ~FileResource.file_assignments.any(
            ResourceFileAssignment.series_id.is_not(None) | ResourceFileAssignment.movie_id.is_not(None)
        ),
    )


async def _check_preserve_task(db, plan: OrganizePlan, payload: NotificationPayload) -> None:
    """A delayed, unlinked notification cannot supersede a newer work association."""
    if not unlinked_video_candidate(payload) or not payload.task:
        raise OrganizeError("原样入库缺少有效的下载快照")
    resource_id = await db.scalar(
        select(FileResource.id)
        .join(DownloadTask, DownloadTask.file_resource_id == FileResource.id)
        .join(DownloadNotification, DownloadNotification.download_task_id == DownloadTask.id)
        .where(
            DownloadNotification.id == plan.notification_id,
            DownloadTask.id == payload.task.download_task_id,
            FileResource.id == payload.resource.id,
            *_still_unlinked(),
        )
    )
    if resource_id is None:
        raise OrganizeError("下载任务或作品关联已变化，请刷新整理计划")


async def _execute_plan_owned(db, plan_id: str) -> OrganizePlan:
    """执行单个计划（幂等）。返回执行后的计划。

    状态门禁：done 幂等短路；running 且本进程正在执行 → 拒绝；崩溃遗留的
    running 可重放；cancelled / 待分类（library 未定或模板类别未定）→ 拒绝。
    执行失败（前置门禁/冲突/校验）计划落 failed + error_message，不抛异常
    ——failed 是可重试的正常终态。
    """
    from app.services.task_queue import require_execution_ownership

    async with _executor_lock:
        await require_execution_ownership()
        plan = await db.get(OrganizePlan, plan_id, populate_existing=True)
        if plan is None:
            raise OrganizeError(f"计划不存在：{plan_id}")
        if plan.status == "done":
            return plan
        if plan.status == "running" and plan_id in _executing_plan_ids:
            raise OrganizeError(f"计划 {plan_id} 正在执行中")
        if plan.status == "cancelled":
            raise OrganizeError(f"计划 {plan_id} 已取消")
        current_revision = await configuration_revision(db)
        if plan.status in ("pending", "failed") and (
            plan.config_revision != current_revision or plan.file_op is None
        ):
            rules = (await db.execute(select(OrganizeRule).where(
                OrganizeRule.enabled.is_(True)
            ).order_by(OrganizeRule.priority, OrganizeRule.created_at).execution_options(
                populate_existing=True
            ))).scalars().all()
            libraries = (await db.execute(select(Library).options(
                selectinload(Library.volume)
            ).execution_options(populate_existing=True))).scalars().all()
            notification = await db.get(DownloadNotification, plan.notification_id, populate_existing=True)
            if notification is None:
                raise OrganizeError("计划通知不存在，无法重建")
            result = await _rebuild_plan(
                db, plan, notification, [_rule_ns(rule) for rule in rules],
                {lib.id: await asyncio.to_thread(_library_ns, lib) for lib in libraries},
                current_revision,
            )
            if result != "rebuilt":
                raise OrganizeError("计划或配置已变更且重建未完成，请刷新后重试")
            plan = await db.get(OrganizePlan, plan_id, populate_existing=True)
        if plan.library_id is None:
            raise OrganizeError(f"计划 {plan_id} 为待分类计划，请先指定目标库")
        file_op = plan.file_op
        if file_op not in ("move", "hardlink", "copy"):
            raise OrganizeError("旧计划缺少执行方式快照，请先重建计划")
        if plan.needs_category:
            raise OrganizeError(f"计划 {plan_id} 尚未指定影片类别，请先分类")
        if plan.status != "running" and plan.config_revision != await configuration_revision(db):
            raise OrganizeError("整理配置已变更，请先重建计划")

        library = (await db.execute(
            select(Library).execution_options(populate_existing=True).where(Library.id == plan.library_id).options(
                selectinload(Library.media_server), selectinload(Library.volume)
            )
        )).scalar_one_or_none()
        if library is None:
            raise OrganizeError(f"计划 {plan_id} 的目标库不存在：{plan.library_id}")
        if library.volume_id is None:
            raise OrganizeError(
                f"计划 {plan_id} 的目标库未绑定存储卷（待绑定），请先补绑定"
            )
        library_view = await asyncio.to_thread(_library_ns, library)
        if library_view.path_error:
            raise OrganizeError(f"媒体库路径无效：{library_view.path_error}")
        payload = NotificationPayload.model_validate(plan.payload)
        if plan.mode == "preserve":
            await _check_preserve_task(db, plan, payload)
        download_task_id = payload.task.download_task_id if payload.task else None
        keep_seeding = await _resolve_keep_seeding(db, payload)
        if keep_seeding and file_op == "move":
            # Legacy pending move plan for a preserved torrent: keep the
            # source files and execute the same op graph as a hardlink.
            file_op = "hardlink"

        ops = (
            await db.execute(
                select(OrganizePlanOp)
                .where(OrganizePlanOp.plan_id == plan.id)
                .order_by(OrganizePlanOp.seq)
            )
        ).scalars().all()
        exec_ops = [
            ExecOp(
                op_type=op.op_type, src=op.src, dst=op.dst, size=op.size,
                reason=op.error_message or "", op_id=op.id,
            )
            for op in ops
        ]
        if plan.mode == "preserve" and not any(op.op_type == "move" for op in exec_ops):
            raise OrganizeError("原样入库缺少文件操作，请重新生成计划")
        downloader = await _resolve_downloader(db, payload)
        try:
            await asyncio.to_thread(
                validate_execution_sources, payload, downloader, exec_ops
            )
            await asyncio.to_thread(
                validate_execution_destinations, library_view, exec_ops
            )
            cleanup_root, preserve = await asyncio.to_thread(
                _cleanup_paths, payload, downloader
            )
        except (VolumeResolutionError, PlanError) as e:
            raise OrganizeError(str(e)) from e

        await require_execution_ownership()
        if not await reserve_revision(
            db, plan, expected_revision=plan.revision,
            config_revision=None if plan.status == "running" else plan.config_revision,
            states=("pending", "failed", "running"), status="running",
            owner_token=str(uuid.uuid4()), error_message=None,
            file_op=file_op,
        ):
            raise OrganizeError("计划或整理配置已变更，请刷新后重试")
        execution_revision, execution_owner = plan.revision, plan.owner_token
        _audit(db, plan.id, "execute_started", {
            "revision": execution_revision, "owner_token": execution_owner,
            "file_op": file_op, "keep_seeding": keep_seeding,
        })
        await db.commit()

        _executing_plan_ids.add(plan_id)
        try:
            outcome = await owned_thread(
                run_execution, exec_ops, file_op=file_op,
                cleanup_root=cleanup_root, preserve=preserve,
            )
        except Exception as e:
            # 执行段未预期异常（如非 EXDEV 的 OSError）：落 failed 可重试，
            # 绝不让计划卡在 running。
            if not await reserve_revision(
                db, plan, expected_revision=execution_revision, expected_owner=execution_owner,
                config_revision=None, states=("running",), status="failed", owner_token=None,
                error_message=f"内部错误：{e}"[:2000],
            ):
                raise OrganizeError("执行所有权已变化，拒绝回写旧结果") from e
            _audit(db, plan.id, "execute",
                   {"status": "failed", "error": plan.error_message})
            await db.commit()
            raise OrganizeError(f"内部错误：{e}") from e
        finally:
            _executing_plan_ids.discard(plan_id)

        # Reserve result ownership before modifying any op or audit row.
        if not await reserve_revision(
            db, plan, expected_revision=execution_revision, expected_owner=execution_owner,
            config_revision=None, states=("running",),
            status="done" if outcome.ok else "failed", owner_token=None,
        ):
            raise OrganizeError("执行所有权已变化，拒绝回写旧结果")
        # 回写 op 结果与审计：按 plan_ops 行 id 对齐（同 (op_type, src) 的
        # 多条 op 不互相覆盖）。
        result_by_op_id = {
            r.op.op_id: (r.status, r.error)
            for r in outcome.op_results
            if r.op.op_id is not None
        }
        for op in ops:
            result = result_by_op_id.get(op.id)
            if result is not None:
                op.status, op.error_message = result
        for entry in outcome.audits:
            _audit(db, plan.id, entry["action"], entry["detail"])

        if outcome.ok:
            plan.status = "done"
            plan.executed_at = utcnow()
            plan.error_message = None
            if plan.mode == "preserve" and payload.resource and payload.resource.id:
                await db.execute(update(FileResource).where(
                    FileResource.id == payload.resource.id,
                    *_still_unlinked(),
                ).values(preserved_at=plan.executed_at).execution_options(synchronize_session=False))
            _audit(db, plan.id, "execute", {"status": "done", "mode": plan.mode})
        else:
            plan.status = "failed"
            plan.error_message = (outcome.error or "")[:2000]
            _audit(db, plan.id, "execute",
                   {"status": "failed", "error": outcome.error})
        await db.commit()

    # 进程内执行锁已释放；execute_plan 的计划文件锁仍覆盖以下收尾。
    # 任务清理/恢复做种与媒体服务器刷新为 best-effort，不改写计划状态。
    if outcome.ok:
        if download_task_id:
            try:
                if file_op == "move":
                    ok = await delete_task_after_organize(
                        db, download_task_id, respect_keep_seeding=True
                    )
                    action = "任务清理"
                else:
                    # hardlink/copy 保种：不删任务、不清源目录，恢复快照时停
                    # 过的做种（RPC 幂等）
                    ok = await resume_task_after_organize(db, download_task_id)
                    action = "恢复做种"
                await db.commit()
                if not ok:
                    logger.error(
                        "[organize] 计划 %s 执行成功但%s失败：%s",
                        plan_id, action, download_task_id,
                    )
            except Exception as e:  # noqa: BLE001
                logger.error(
                    "[organize] 计划 %s 执行成功但任务清理异常：%s", plan_id, e
                )
        # 刷新改址（R2）：Library → MediaServerInstance → adapter；无服务器
        # 关联（手工/旧数据行）或服务器停用 → refresh_library 内部跳过。
        if library.media_server_id and library.section_key:
            try:
                await refresh_library(library, path=_touched_path(exec_ops))
            except Exception as e:  # noqa: BLE001
                logger.warning("[organize] 计划 %s 媒体服务器刷新异常：%s", plan_id, e)
    return plan


def _touched_path(ops: list[ExecOp]) -> str | None:
    """本次执行触及的公共目录（move op 目标父目录的公共前缀），供 Plex
    partial refresh；无 move 目标或路径不可比 → None（退整库刷新）。"""
    dirs = sorted(
        {os.path.dirname(op.dst) for op in ops if op.op_type == "move" and op.dst}
    )
    if not dirs:
        return None
    try:
        return os.path.commonpath(dirs)
    except ValueError:
        return None


async def execute_plans(db, plan_ids: list[str]) -> list[tuple[str, str]]:
    """批量执行：锁内逐计划顺序执行，单个失败不影响其余。

    返回 ``(plan_id, "done" | 错误描述)`` 列表。
    """
    results: list[tuple[str, str]] = []
    for plan_id in plan_ids:
        try:
            plan = await execute_plan(db, plan_id)
            results.append((plan_id, plan.status))
        except OrganizeError as e:
            results.append((plan_id, str(e)))
    return results


# ---------------------------------------------------------------- 人工分类


async def classify_plan(
    db,
    plan_id: str,
    library_id: str,
    category: str | None = None,
    file_op: str | None = None,
    mode: str | None = None,
) -> OrganizePlan:
    """待分类计划人工指定 library（和/或 category）后重渲染全部 op 的 dst。

    保持 op 的 src/size 不变：以现有 op 为磁盘文件清单重调 build_plan。
    模板：命中规则的 ``path_template``；无规则（待分类）按作品类型用内置
    预设。仅 pending/failed 计划可分类。
    """
    plan = await db.get(OrganizePlan, plan_id)
    if plan is None:
        raise OrganizeError(f"计划不存在：{plan_id}")
    if plan.status not in ("pending", "failed"):
        raise OrganizeError(f"计划 {plan_id} 当前状态（{plan.status}）不可分类")
    expected_revision = plan.revision
    config_revision = await configuration_revision(db)
    # The API may already have put this Library in the identity map through
    # ``plan.library`` without loading ``volume``. ``Session.get(options=...)``
    # then returns that instance unchanged and resolve_library_root triggers
    # forbidden async lazy IO (MissingGreenlet). An explicit SELECT always
    # executes the selectin loader for the existing identity too.
    library = (
        await db.execute(
            select(Library).execution_options(populate_existing=True)
            .where(Library.id == library_id)
            .options(selectinload(Library.volume))
        )
    ).scalar_one_or_none()
    if library is None:
        raise OrganizeError(f"目标库不存在：{library_id}")

    rule = await db.get(OrganizeRule, plan.rule_id, populate_existing=True) if plan.rule_id else None
    payload = NotificationPayload.model_validate(plan.payload)
    preserve = (mode or plan.mode) == "preserve"
    if preserve != unlinked_video_candidate(payload):
        raise OrganizeError("原样入库仅适用于未关联作品的视频，请选择对应整理方式或补全作品关联")
    template = (category or "") if preserve else (rule.path_template if rule else _preset_template(payload))

    ops = (
        await db.execute(
            select(OrganizePlanOp)
            .where(OrganizePlanOp.plan_id == plan.id)
            .order_by(OrganizePlanOp.seq)
        )
    ).scalars().all()
    # 保持 src/size 不变：以现有文件 op 为磁盘清单重渲染 dst。待分类计划
    # （无规则匹配）从未生成过 op，回退重新收集磁盘文件（唯一渲染途径）。
    disk_files = [
        DiskFile(path=op.src, size=op.size, rel=os.path.basename(op.src))
        for op in ops
        if op.op_type in ("move", "keep")
    ]
    pending_cache: tuple[str, str] | None = None
    if preserve:
        await _check_preserve_task(db, plan, payload)
        try:
            downloader = await _resolve_downloader(db, payload)
            disk_files = await asyncio.to_thread(collect_originals, payload, downloader)
        except PlanError as e:
            raise OrganizeError(str(e)) from e
    elif not disk_files:
        try:
            if not payload.files:
                # 与规划/重建同一回退：torrent 清单精确匹配（平铺单文件种子、
                # 快照 torrent_name 缺失的多文件种子根目录布局）。
                resolved = await _resolve_manifest(db, payload)
                if resolved:
                    manifest, pending_cache = resolved
                    payload = payload.model_copy(update={"files": manifest})
            downloader = await _resolve_downloader(db, payload)
            disk_files = await asyncio.to_thread(
                _collect_files, payload, downloader
            )
        except PlanError as e:
            raise OrganizeError(f"无法定位磁盘文件：{e}") from e
    lib_ns = await asyncio.to_thread(_library_ns, library)
    keep_seeding = await _resolve_keep_seeding(db, payload)
    if keep_seeding:
        if file_op is not None and file_op not in ("hardlink", "copy"):
            raise OrganizeError("保种任务只允许 hardlink 或 copy 整理")
        if file_op is None:
            file_op = rule.file_op if rule and rule.file_op in ("hardlink", "copy") else "hardlink"
    elif file_op is not None and file_op not in ("move", "hardlink", "copy"):
        raise OrganizeError("无效的整理方式")
    syn_rule = _synthetic_rule(library.id, template, "preserve" if preserve else "standard")
    default_op = plan.file_op if preserve and plan.mode == "preserve" else None
    syn_rule.file_op = file_op or default_op or (rule.file_op if rule else "move")
    # 旧计划的 movedir（合集回收站）op 携带着种子目录信息，重渲染时保留
    # 语义：目标按新库的回收站配置重算；新库未配置回收站则自然消失。
    source_dir = next((op.src for op in ops if op.op_type == "movedir"), None)
    try:
        result = await asyncio.to_thread(
            build_plan, payload, disk_files, [syn_rule],
            {library.id: lib_ns},
            category=category, source_dir=source_dir,
        )
    except PlanError as e:
        raise OrganizeError(f"重渲染失败：{e}") from e
    if result.needs_category:
        raise OrganizeError("模板包含 {category}，请同时指定影片类别")

    if not await reserve_revision(
        db, plan, expected_revision=expected_revision, config_revision=config_revision,
        states=("pending", "failed"), status="pending", owner_token=None,
        file_op=syn_rule.file_op, needs_category=False, mode=result.mode,
    ):
        raise OrganizeError("计划或整理配置已变更，请刷新后重试")
    plan.config_revision = config_revision
    if preserve:
        plan.rule_id = None
    plan.manual_destination = plan.rule_id is None
    for op in ops:
        await db.delete(op)
    await db.flush()
    for i, op in enumerate(result.ops):
        db.add(
            OrganizePlanOp(
                plan_id=plan.id, seq=i, op_type=op.op_type,
                src=op.src, dst=op.dst, size=op.size,
            )
        )
    plan.library_id = library.id
    plan.category = result.category
    plan.status = "pending"
    plan.error_message = None
    _audit(
        db, plan.id, "classify",
        {"library_id": library.id, "category": result.category,
         "file_op": syn_rule.file_op, "mode": result.mode, "ops": len(result.ops)},
    )
    await db.commit()
    await _persist_torrent_cache(pending_cache)
    return plan
