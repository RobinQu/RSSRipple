"""Background job handlers for the task queue.

Centralised here so both entry points register the same set:
- ``app/main.py`` lifespan (roles ``all`` and ``web``)
- ``app/worker.py`` (role ``worker``)

Every handler refreshes the process-local runtime-config override map before
doing any work: in a split web/worker deployment the worker process never
sees settings writes made through the web API, so each job reloads them from
the DB up front.
"""

import asyncio
import logging

from app.database import committed_session

logger = logging.getLogger(__name__)


async def _refresh_runtime_config() -> None:
    """Reload DB-backed runtime settings into this process.

    The override map is process-local; a worker never observes writes that
    happen in the web process, so every job refreshes it up front. Failures
    are logged and swallowed — the job runs with the last-known/env config.
    """
    from app.database import async_session_factory
    from app.services.runtime_config import load_runtime_config

    try:
        async with async_session_factory() as sess:
            await load_runtime_config(sess)
    except Exception as e:  # noqa: BLE001 — never block a job on config reload
        logger.warning("Failed to refresh runtime config: %s", e)


# ---------------------------------------------------------------------------
# Channel fetch / agent run
# ---------------------------------------------------------------------------

# Windowed runs (scan_since) select resource ids in keyset pages of this
# size, so a "no limit" (scan_since=None) full-history scan never fetches
# the whole channel in a single unbounded query.
_RUN_AGENT_SCAN_PAGE_SIZE = 1000
# The processing phase materialises the selected resources (with their
# series/movie/collection/work-link selectinload graph) and feeds them to
# ``process_resources`` in batches of this size, so a large windowed /
# backfill run never holds the entire selection in memory at once.
_RUN_AGENT_PROCESS_BATCH_SIZE = 500


async def _select_window_resource_ids(session, channel_id, scan_since):
    """Keyset-paginated id selection for windowed runs.

    Returns ``(ids, max_created_at)`` with ids ordered by
    ``(created_at, id)``. Pages of ``_RUN_AGENT_SCAN_PAGE_SIZE`` rows use a
    (created_at, id) keyset cursor; ``OFFSET`` paging would re-scan skipped
    rows on every page and a plain ``.all()`` is unbounded for a
    ``scan_since=None`` full-history scan. The id list itself is still
    collected in full — the window-retry snapshot needs it — but ids are
    small compared to the ORM object graph loaded later.
    """
    from sqlalchemy import and_, or_, select

    from app.models.file_resource import FileResource

    ids: list[str] = []
    last_created_at = None
    last_id = None
    while True:
        stmt = (
            select(FileResource.id, FileResource.created_at)
            .where(FileResource.channel_id == channel_id)
            .order_by(FileResource.created_at.asc(), FileResource.id.asc())
            .limit(_RUN_AGENT_SCAN_PAGE_SIZE)
        )
        if scan_since is not None:
            stmt = stmt.where(FileResource.created_at > scan_since)
        if last_created_at is not None:
            stmt = stmt.where(or_(
                FileResource.created_at > last_created_at,
                and_(
                    FileResource.created_at == last_created_at,
                    FileResource.id > last_id,
                ),
            ))
        rows = (await session.execute(stmt)).all()
        if not rows:
            break
        ids.extend(r.id for r in rows)
        last_created_at = rows[-1].created_at
        last_id = rows[-1].id
        if len(rows) < _RUN_AGENT_SCAN_PAGE_SIZE:
            break
    return ids, last_created_at


def _merge_run_result(total, part) -> None:
    """Fold a per-batch ``RunResult`` into the run-wide aggregate."""
    total.total_resources += part.total_resources
    total.matched += part.matched
    total.dispatched += part.dispatched
    total.pending_decisions += part.pending_decisions
    total.filter_failed += part.filter_failed
    total.duplicates_skipped += part.duplicates_skipped
    total.unrecognized += part.unrecognized
    total.suggestions.extend(part.suggestions)
    total.errors.extend(part.errors)
    total.matched_resource_ids.extend(part.matched_resource_ids)


async def _process_selected_resources(
    session, agent, selected_ids, *, consumption_snapshot, required_metadata_fields,
    required_metadata_defaults=None,
):
    """Materialise and process the run's selected resources in bounded batches.

    Previously one query loaded EVERY selected resource with its full
    selectinload graph (series/movie/collection/work-links) and one list
    fed a single ``process_resources`` call — unbounded for a "no limit"
    windowed scan over a channel's whole history. Now resources are
    materialised and processed in batches of
    ``_RUN_AGENT_PROCESS_BATCH_SIZE``, following the selection order with a
    local ``created_at`` sort inside each batch (identical to the old
    single-batch behaviour whenever the selection fits in one batch, which
    is always the case for targeted runs).

    Trade-off: same-key conflict candidates that straddle a batch boundary
    are no longer grouped into ONE in-run conflict resolution. They are
    still correctly deduplicated by the same cross-run machinery that
    already protects repeated runs (active/completed DownloadTask lookup,
    PendingDecision upsert), so no double download or duplicate decision
    can result; in the worst case an "ask"-mode conflict surfaces as a
    dispatch plus a skipped duplicate instead of one merged decision.
    """
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.models.file_resource import FileResource
    from app.models.movie import Movie
    from app.models.resource_work_link import ResourceWorkLink
    from app.models.series import TVSeries
    from app.services.agent_service import RunResult, process_resources

    async def process_batch(resources):
        return await process_resources(
            agent,
            resources,
            session,
            autocommit=True,
            consumption_snapshot=consumption_snapshot,
            required_metadata_fields=required_metadata_fields,
            required_metadata_defaults=required_metadata_defaults,
        )

    if not selected_ids:
        # Preserve the empty-run behaviour of the old single call (legacy
        # decision retirement / suggestion persistence still run).
        return await process_batch([])

    run_result = RunResult()
    for offset in range(0, len(selected_ids), _RUN_AGENT_PROCESS_BATCH_SIZE):
        batch_ids = selected_ids[offset:offset + _RUN_AGENT_PROCESS_BATCH_SIZE]
        result = await session.execute(
            select(FileResource)
            .where(FileResource.id.in_(batch_ids))
            # series/movie are read by the filter DSL (movie.rating …) and
            # the LLM pick summary — eager-load to avoid async lazy loads.
            # The work's collection feeds the series.collection /
            # movie.collection DSL fields, so chain-load it too; the
            # resource's own collection feeds the resource-level
            # ``collection`` field (franchise packs); work_links carry the
            # works of links-only multi-season packs (per-season works) —
            # chain-load the works so the DSL year fields can aggregate
            # across them.
            .options(
                selectinload(FileResource.series).selectinload(TVSeries.collection),
                selectinload(FileResource.movie).selectinload(Movie.collection),
                selectinload(FileResource.collection),
                selectinload(FileResource.work_links).selectinload(ResourceWorkLink.series),
                selectinload(FileResource.work_links).selectinload(ResourceWorkLink.movie),
            )
            .order_by(FileResource.created_at.asc())
        )
        resources = list(result.scalars().all())
        _merge_run_result(run_result, await process_batch(resources))
    return run_result


async def _handle_fetch_channel(payload: dict) -> dict:  # pragma: no cover
    from app.models.channel import Channel
    from app.services.fetch_service import fetch_channel_resources

    await _refresh_runtime_config()
    channel_id: str = payload["channel_id"]
    force: bool = bool(payload.get("force", False))
    async with committed_session() as session:
        ch = await session.get(Channel, channel_id)
        if payload.get("scheduled") and (ch is None or ch.status == "inactive"):
            return {"status": "skipped", "reason": "channel inactive or deleted"}
        if not ch:
            raise RuntimeError(f"Channel {channel_id} not found")
        return await fetch_channel_resources(ch, session, force=force)


async def _handle_run_agent(payload: dict) -> dict:  # pragma: no cover
    from datetime import datetime

    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.models.agent import Agent
    from app.models.agent_run import AgentRun
    from app.models.file_resource import FileResource
    from app.services.agent_resource_requests import snapshot_requests
    from app.services.agent_run_execution import LEASE_SECONDS, maintain_run_lease, require_agent_execution_ownership
    from app.services.agent_run_finalization import RunCompletion, fail_run, finish_run
    from app.services.agent_run_lifecycle import create_lease
    from app.services.task_queue import require_execution_ownership
    from app.utils.time import utcnow

    await _refresh_runtime_config()
    await require_execution_ownership()
    agent_id: str = payload["agent_id"]
    resource_ids: list[str] | None = payload.get("resource_ids")
    # Manual windowed run (scenario ④): the key's presence marks the run as
    # "scan from a user-chosen start time"; a null value means "no limit"
    # (full channel history). Already normalised to naive UTC by the API.
    scan_since: datetime | None = None
    scan_windowed = "scan_since" in payload
    if scan_windowed and payload["scan_since"] is not None:
        scan_since = datetime.fromisoformat(payload["scan_since"])
    # Lower bound recorded on the AgentRun for run-history display. None =
    # delta/targeted run; 1970-01-01 = explicit "no limit" full scan.
    run_scan_since: datetime | None = None

    # Phase 1 (short transaction): persist the "running" record up front and
    # pick the resources this run covers, then COMMIT. The slow processing
    # phase below must not run inside this transaction — holding the SQLite
    # write lock across LLM calls / Transmission RPCs stalls every foreground
    # write request until the retry middleware gives up.
    async with committed_session() as session:
        agent = await session.get(
            Agent, agent_id, options=[selectinload(Agent.channel)]
        )
        if not agent:
            raise RuntimeError(f"Agent {agent_id} not found")

        if agent.status != "active":
            return {"status": "skipped", "reason": "agent not active"}

        request_snapshots = await snapshot_requests(session, agent_id)

        run = AgentRun(agent_id=agent.id, status="running", started_at=utcnow())
        session.add(run)
        await session.flush()
        owner = await create_lease(session, run.id, seconds=LEASE_SECONDS)
        agent.current_run_token = owner.token
        channel_id = agent.channel_id

        advance_to = None
        publication_snapshot = None
        window_snapshot = None
        if resource_ids or payload.get("pending_requests"):
            # Targeted run (scenario ③, e.g. correct_episode): process exactly
            # the given resources against the agent's *current* rules. Bypasses
            # the watermark and does NOT advance it — the resource may be old,
            # and advancing would skip its neighbours.
            stmt = (
                select(FileResource.id)
                .where(
                    FileResource.channel_id == channel_id,
                    FileResource.id.in_(resource_ids or []),
                )
                .order_by(FileResource.created_at.asc())
            )
            selected_ids = list((await session.execute(stmt)).scalars().all())
        elif scan_windowed:
            from app.services.agent_publication_progress import initialize_first_run, snapshot_publications

            await initialize_first_run(session, agent)
            window_snapshot = await snapshot_publications(session, agent.id, channel_id)
            # Windowed run (scenario ④): scan channel resources created after
            # the user-chosen start time, or the full channel history when
            # scan_since is null ("no limit"). Only the scan range of THIS
            # run is affected — the watermark still advances past everything
            # considered (dedup makes re-processing idempotent), so the next
            # delta run resumes normal incremental behaviour. Selection is
            # keyset-paginated so the "no limit" case never issues one
            # unbounded query over the channel's entire history.
            selected_ids, advance_to = await _select_window_resource_ids(
                session, channel_id, scan_since
            )
            if selected_ids:
                from app.services.agent_publication_progress import prepare_window_retry

                window_snapshot = await prepare_window_retry(session, window_snapshot, selected_ids, scan_since)
            run_scan_since = scan_since if scan_since is not None else datetime(1970, 1, 1)
        else:
            from app.services.agent_publication_progress import initialize_first_run, snapshot_publications

            if await initialize_first_run(session, agent):
                agent.last_consumed_at = utcnow()
            publication_snapshot = await snapshot_publications(session, agent.id, channel_id)
            selected_ids = list(publication_snapshot.resource_ids)
            if selected_ids:
                from sqlalchemy import func

                advance_to = await session.scalar(select(func.max(FileResource.created_at)).where(
                    FileResource.id.in_(selected_ids)
                ))

        selected_ids = list(dict.fromkeys([*selected_ids, *(r.resource_id for r in request_snapshots)]))
        run.scan_since = run_scan_since
        await require_execution_ownership()

    # Processing commits each completed candidate before the short finalisation
    # transaction. Heartbeats never update history; external work is not replayed
    # when finalisation retries a database conflict.
    completion = RunCompletion(
        owner=owner, agent_id=agent_id, requests=request_snapshots,
        publication=publication_snapshot, window=window_snapshot,
        advance_to=advance_to, scan_since=scan_since,
    )
    try:
        async with maintain_run_lease(owner), committed_session() as session:
            agent = await session.get(
                Agent, agent_id, options=[selectinload(Agent.channel), selectinload(Agent.works)]
            )
            if not agent:
                raise RuntimeError(f"Agent {agent_id} not found")

            run_result = await _process_selected_resources(
                session,
                agent,
                selected_ids,
                consumption_snapshot=publication_snapshot or window_snapshot,
                required_metadata_fields=(
                    agent.channel.required_metadata_fields if agent.channel else None
                ),
                required_metadata_defaults=(
                    agent.channel.required_metadata_defaults if agent.channel else None
                ),
            )

            await require_agent_execution_ownership()
        return await finish_run(completion, run_result)
    except BaseException as error:
        try:
            await fail_run(completion, error)
        except Exception:
            logger.exception("Could not finalise interrupted Agent run %s", owner.run_id)
        raise


# ---------------------------------------------------------------------------
# Metadata refresh / backfill
# ---------------------------------------------------------------------------

# Per-work ceiling for the background metadata-refresh jobs. A single hung
# external search call that never returns must not stall the whole
# batch - and with it the shared task queue.
_REFRESH_WORK_TIMEOUT = 120  # seconds


def _monotonic() -> float:
    """Monotonic clock, factored out so tests can control the job budget."""
    return asyncio.get_running_loop().time()


def _refresh_batch_summary(results: list[dict], total: int) -> dict:
    """Job-result fields describing a (possibly truncated) refresh batch.

    ``processed`` counts only works that were actually attempted; entries
    skipped by the whole-job time budget carry the boolean marker
    ``skipped: True`` (note: ``refresh_work_by_source`` itself returns a
    ``skipped`` LIST of field names on success — only the boolean marks a
    budget skip) and keep ``len(results) == total``, so a partial run is
    observable without changing the existing response keys.
    """
    processed = sum(1 for r in results if r.get("skipped") is not True)
    return {
        "processed": processed,
        "total": total,
        "truncated": processed < total,
    }


async def _refresh_works_batch(
    items: list[dict], source: str, override_manual_edits: bool = False,
    trusted_sites: list[str] | None = None, strategy: str = "fill_missing",
    time_budget: float | None = None,
) -> list[dict]:
    """Shared per-work refresh loop for every metadata-refresh caller.

    The manual batch endpoint and the per-channel periodic refresh both run
    through here — there is exactly one refresh execution path underneath:
    ``refresh_work_by_source`` (which funnels into
    ``search_metadata_candidates`` → ``apply_work_metadata`` →
    ``process_title_only`` with ``source`` as the only branch parameter).
    One short transaction per work; a single hung external search cannot
    stall the whole batch.

    Besides the per-work ``_REFRESH_WORK_TIMEOUT``, the whole job has a
    wall-clock budget (``settings.refresh_job_time_budget_seconds``;
    ``time_budget`` overrides it, values <= 0 disable it). Without it a
    batch of N works could occupy one of the queue's few concurrency slots
    for up to N × the per-work timeout. When the budget is spent the
    remaining works are recorded as skipped
    (``error: "job_time_budget_exceeded"``) instead of refreshed — the job
    reports a partial result rather than running unbounded.
    """
    from app.database import retry_on_lock
    from app.models.movie import Movie
    from app.models.series import TVSeries
    from app.services.metadata_search import refresh_work_by_source
    from app.services.task_queue import ExecutionOwnershipLostError, require_execution_ownership

    if time_budget is None:
        from app.config import settings

        time_budget = settings.refresh_job_time_budget_seconds
    deadline = _monotonic() + time_budget if time_budget and time_budget > 0 else None

    async def refresh_one(work_id, content_type):
        await require_execution_ownership()
        async with committed_session() as session:
            work = await session.get(Movie if content_type == "movie" else TVSeries, work_id)
            if work is None:
                return {"found": False, "applied": [], "message": "work/title not found"}
            return await refresh_work_by_source(
                session, work, content_type, source,
                trusted_sites=trusted_sites,
                override_manual_edits=override_manual_edits,
                only_missing=strategy == "fill_missing",
            )

    results: list[dict] = []
    for index, item in enumerate(items):
        if deadline is not None and _monotonic() >= deadline:
            logger.warning(
                "[refresh_works] job time budget exhausted after %d/%d works; "
                "skipping the remaining %d",
                index, len(items), len(items) - index,
            )
            results.extend({
                "id": remaining.get("id"),
                "content_type": remaining.get("content_type"),
                "found": False,
                "skipped": True,
                "error": "job_time_budget_exceeded",
            } for remaining in items[index:])
            break
        await require_execution_ownership()
        work_id = item.get("id")
        content_type = item.get("content_type")
        try:
            r = await asyncio.wait_for(
                retry_on_lock(lambda: refresh_one(work_id, content_type)),
                timeout=_REFRESH_WORK_TIMEOUT,
            )
            results.append({"id": work_id, "content_type": content_type, **r})
        except ExecutionOwnershipLostError:
            raise
        except TimeoutError:
            logger.warning(
                "[refresh_works] timed out after %ds for %s/%s",
                _REFRESH_WORK_TIMEOUT, content_type, work_id,
            )
            results.append(
                {"id": work_id, "content_type": content_type, "found": False, "error": "timeout"}
            )
        except Exception as e:  # noqa: BLE001 — keep processing the rest
            logger.warning(
                "[refresh_works] failed for %s/%s: %s", content_type, work_id, e
            )
            results.append(
                {"id": work_id, "content_type": content_type, "found": False, "error": str(e)}
            )
    return results


async def _handle_refresh_works_metadata(payload: dict) -> dict:
    """Background job (manual batch refresh): refresh a batch of works."""
    await _refresh_runtime_config()
    items: list[dict] = payload.get("items", []) or []
    source = str(payload.get("source") or "")
    if not source:
        return {"status": "error", "processed": 0,
                "results": [{"error": "source is required"}]}
    results = await _refresh_works_batch(
        items, source, trusted_sites=payload.get("trusted_sites"),
        strategy=payload.get("strategy") or "sync_non_manual",
    )
    return {
        "status": "done",
        **_refresh_batch_summary(results, len(items)),
        "results": results,
    }


async def _handle_refresh_channel_works(payload: dict) -> dict:
    """Background job: periodic work-metadata refresh scoped to one channel.

    Parameter derivation only — the fetch itself is the shared
    ``search_metadata_candidates`` → ``apply_work_metadata`` pipeline:

    * ``source`` ← the channel's own ``metadata_source`` (resolved);
    * ``override_manual_edits`` is always False (manual edits are protected);
    * work selection ← works linked via the channel's FileResources, gated to
      those with fillable empty fields unless the channel opted into full
      scope (``metadata_refresh_full_scope``).
    """
    from app.models.channel import Channel
    from app.services.metadata_service import select_channel_works_for_refresh
    from app.services.metadata_sources import resolve_metadata_source
    from app.services.settings_service import get_setting, set_setting

    await _refresh_runtime_config()
    channel_id = payload.get("channel_id")
    async with committed_session() as session:
        channel = await session.get(Channel, channel_id)
        if channel is None:
            logger.warning("[channel_refresh] channel %s not found", channel_id)
            return {"status": "done", "processed": 0, "results": []}
        if channel.status == "inactive":
            logger.info("[channel_refresh] channel %s inactive; skipping", channel_id)
            return {"status": "done", "processed": 0, "results": []}
        if payload.get("scheduled") and not channel.metadata_refresh_enabled:
            return {"status": "skipped", "processed": 0, "results": [], "reason": "refresh disabled"}
        source = resolve_metadata_source(channel.metadata_source)
        items = await select_channel_works_for_refresh(
            session, channel_id,
            full_scope=bool(channel.metadata_refresh_full_scope),
        )
        cursor_key = f"metadata_refresh_cursor:{channel_id}"
        cursor = await get_setting(session, cursor_key)
        items = sorted(items, key=lambda item: (item["content_type"], item["id"]))
        item_keys = [f"{item['content_type']}:{item['id']}" for item in items]
        start = item_keys.index(cursor) + 1 if cursor in item_keys else 0
        items = items[start:] + items[:start]
        if not items:
            await set_setting(session, cursor_key, None)

    logger.info(
        "[channel_refresh] channel %s source=%s scope=%s works=%d",
        channel_id, source,
        "full" if channel.metadata_refresh_full_scope else "gapped",
        len(items),
    )
    results = await _refresh_works_batch(
        items, source, override_manual_edits=False,
        trusted_sites=channel.metadata_fallback_sources,
        strategy="sync_non_manual" if channel.metadata_refresh_full_scope else "fill_missing",
    )
    processed_items = [
        item for item, result in zip(items, results)
        if result.get("skipped") is not True
    ]
    async with committed_session() as session:
        next_cursor = None
        if any(result.get("skipped") is True for result in results) and processed_items:
            last = processed_items[-1]
            next_cursor = f"{last['content_type']}:{last['id']}"
        await set_setting(session, cursor_key, next_cursor)
    return {
        "status": "done",
        **_refresh_batch_summary(results, len(items)),
        "results": results,
    }


async def _handle_reprocess_resource_metadata(payload: dict) -> dict:
    """Execute and acknowledge only this durable request; preserve manual ignore."""
    from app.models.resource_reparse_request import ResourceReparseRequest
    from app.services.fetch_service import _process_resource_metadata
    from app.services.metadata_concurrency import MetadataConcurrency
    from app.services.resource_reparse_requests import finish_request
    from app.services.task_queue import require_execution_ownership

    await require_execution_ownership()
    resource_id: str = payload["resource_id"]
    request_id = payload.get("request_id")
    if request_id:
        async with committed_session() as session:
            request = await session.get(ResourceReparseRequest, request_id)
            if request is None or request.resource_id != resource_id:
                return {"status": "superseded"}
    terminal = False
    try:
        await _refresh_runtime_config()
        await require_execution_ownership()
        await _process_resource_metadata(
            resource_id, payload["channel_id"], MetadataConcurrency(1), force_refresh=True,
        )
        terminal = True
    except Exception:
        terminal = True
        raise
    finally:
        # Cancellation/other BaseException means interrupted work. RedisQueue
        # requeues its descriptor, so the durable request must survive too.
        if terminal:
            await require_execution_ownership()
            if request_id:
                async with committed_session() as session:
                    await finish_request(session, request_id, resource_id)
                    await require_execution_ownership()
            # The metadata pipeline may have completed after the download task
            # already produced a notification snapshot. Refresh that snapshot
            # and replan pending/failed organize plans from the new graph.
            from app.services.resource_organize_refresh import (
                enqueue_resource_organize_refresh,
            )

            await enqueue_resource_organize_refresh(resource_id)
    # Legacy queued payloads have no durable request. Never infer ownership
    # of a historical manual-ignore timestamp or clear it indiscriminately.
    return {"status": "done"}


async def _handle_backfill_metadata(payload: dict) -> dict:  # pragma: no cover
    """Background job: globally backfill retry-eligible unmatched resources.

    Driven by the standalone ``metadata_backfill`` scheduler job (not tied to
    fetch_channel) so metadata repair progresses even when feeds are slow or
    quiet. Processes up to ``MAX_GLOBAL_BACKFILL_PER_RUN`` resources across all
    agent-enabled channels; the scheduler re-enqueues with a stable key so the
    queue dedup runs it back-to-back while unparsed resources remain.
    """
    from app.services.bangumi_continuation import reconcile_continuations
    from app.services.fetch_service import (
        backfill_unmatched_resources_global,
        reconcile_stale_raw_episodes,
    )

    await _refresh_runtime_config()
    async with committed_session() as session:
        reconciled_ids = await reconcile_stale_raw_episodes(
            session, return_resource_ids=True
        )
        processed = await backfill_unmatched_resources_global(session)
    reconciled_ids.extend(await reconcile_continuations())
    # Reconciliation publishes inside its resource transaction. Wake consumers
    # only after commit, preserving their admission boundary and durable retry.
    if reconciled_ids:
        from app.services.publication_dispatch import dispatch_pending_publications

        await dispatch_pending_publications()
    reconciled = len(reconciled_ids)
    logger.info(
        "[backfill_metadata] processed %d resources, reconciled %d stale episodes",
        processed, reconciled,
    )
    return {"status": "done", "processed": processed, "reconciled": reconciled}


# ---------------------------------------------------------------------------
# Interactive batch-file analysis
# ---------------------------------------------------------------------------

async def _handle_analyze_batch_files(payload: dict) -> dict:
    """Resolve a torrent listing and run its file/work LLM analysis."""
    from app.api.v1.resources import _resolve_resource_files, _store_batch_analysis
    from app.models.file_resource import FileResource
    from app.services import task_queue as task_queue_module
    from app.services.batch_content_analysis import (
        _valid_paths,
        analyze_listing_stream,
        build_candidate_works,
        build_suggestion_files,
        resolve_fractional_specials,
    )
    from app.services.task_queue import require_execution_ownership
    from app.services.torrent_inspect import analyze_torrent_files

    await _refresh_runtime_config()
    await require_execution_ownership()
    resource_id: str = payload["resource_id"]
    fingerprint: str = payload["fingerprint"]
    job_key: str = payload["job_key"]
    output = ""

    async def progress(message: str, **extra) -> None:
        await require_execution_ownership()
        await task_queue_module.task_queue.update_progress(job_key, {
            "message": message, "output": output, **extra,
        })

    async with committed_session() as session:
        resource = await session.get(FileResource, resource_id)
        if resource is None:
            raise RuntimeError(f"Resource {resource_id} not found")
        files, source = await _resolve_resource_files(session, resource)
        candidate_works = await build_candidate_works(session, resource)
        await progress("正在解析 torrent 文件清单")
        if not files:
            result = {"suggestion": None, "listing_source": source}
            await require_execution_ownership()
            await _store_batch_analysis(fingerprint, result)
            return result

        report = analyze_torrent_files(files)
        if resource.series_id and resource.season is not None:
            for parsed in report.file_parses:
                if parsed["season"] is None and parsed["episode"] is not None:
                    parsed["season"] = resource.season
        if resource.series_id:
            overrides = await resolve_fractional_specials(
                session, resource.series_id, [item["name"] for item in files],
            )
            for parsed in report.file_parses:
                special_episode = overrides.get(parsed["path"])
                if special_episode is not None:
                    parsed["season"] = 0
                    parsed["episode"] = special_episode

        entries_by_path = {entry["path"]: entry for entry in report.file_entries}
        for parsed in report.file_parses:
            entry = entries_by_path.get(parsed["path"])
            if entry is not None:
                entry.update(season=parsed["season"], episode=parsed["episode"])

        grouped_episodes: dict[int, list[int]] = {}
        for parsed in report.file_parses:
            if parsed["season"] is not None and parsed["episode"] is not None:
                grouped_episodes.setdefault(parsed["season"], []).append(parsed["episode"])
        season_ranges = [
            {"season": season, "episode_start": min(episodes), "episode_end": max(episodes)}
            for season, episodes in sorted(grouped_episodes.items())
        ]

        deterministic = {
            "scope_hint": report.scope,
            "seasons": sorted({
                fp["season"] for fp in report.file_parses if fp["season"] is not None
            }),
            "season_ranges": season_ranges,
            "files": build_suggestion_files(report),
            "clusters": [
                {"title": cluster.title, "files": list(cluster.files)}
                for cluster in report.clusters
            ],
        }
        await progress(
            f"已完成确定性解析：{len(report.file_parses)} 个媒体文件",
            deterministic=deterministic,
        )
        listing = [{"name": fp["path"], "size": fp.get("size")} for fp in report.file_parses]
        llm_works = []
        if listing:
            await progress("正在请求 LLM 分析作品归属", deterministic=deterministic)
            title = resource.search_title or resource.title_cn or resource.title_raw
            async for kind, value in analyze_listing_stream(
                title, listing, [cluster.title for cluster in report.clusters],
                candidate_works,
            ):
                await require_execution_ownership()
                if kind == "delta":
                    output = f"{output}{value}"[-50_000:]
                    await progress("正在请求 LLM 分析作品归属", deterministic=deterministic)
                elif kind == "result" and value:
                    llm_works = _valid_paths(
                        value, {fp["path"] for fp in report.file_parses}, candidate_works,
                    )

        # Merge validated LLM season/episode placements back into the
        # deterministic view. This preserves one canonical file list for the
        # wizard and makes season_ranges reflect the complete analysis.
        parsed_by_path = {fp["path"]: fp for fp in deterministic["files"]}
        for work in llm_works:
            for placement in work["files"]:
                parsed = parsed_by_path.get(placement["path"])
                if parsed is None:
                    continue
                if parsed["season"] is None and placement["season"] is not None:
                    parsed["season"] = placement["season"]
                if parsed["episode"] is None:
                    start, end = placement["episode_start"], placement["episode_end"]
                    if start is not None and start == end:
                        parsed["episode"] = start
        merged: dict[int, list[int]] = {}
        for parsed in deterministic["files"]:
            if (
                parsed["file_role"] == "episode"
                and parsed["season"] is not None
                and parsed["episode"] is not None
            ):
                merged.setdefault(parsed["season"], []).append(parsed["episode"])
        deterministic["seasons"] = sorted(merged)
        deterministic["season_ranges"] = [
            {"season": season, "episode_start": min(episodes), "episode_end": max(episodes)}
            for season, episodes in sorted(merged.items())
        ]

        result = {
            "suggestion": {"deterministic": deterministic, "works": llm_works},
            "listing_source": source,
        }
        await require_execution_ownership()
        await _store_batch_analysis(fingerprint, result)
        return {**result, "output": output}


# ---------------------------------------------------------------------------
# Periodic scheduler jobs (enqueued by the scheduler's thin wrappers, executed
# here by the queue consumer)
# ---------------------------------------------------------------------------

async def _handle_sync_progress(payload: dict) -> dict:
    from app.services.scheduler import _sync_download_progress

    await _refresh_runtime_config()
    await _sync_download_progress()
    return {"status": "done"}


async def _handle_daily_cleanup(payload: dict) -> dict:
    from app.services.scheduler import _cleanup_expired

    await _refresh_runtime_config()
    await _cleanup_expired()
    return {"status": "done"}


async def _handle_daily_dedup(payload: dict) -> dict:
    from app.services.scheduler import _dedup_metadata

    await _refresh_runtime_config()
    await _dedup_metadata()
    return {"status": "done"}


async def _handle_check_downloaders(payload: dict) -> dict:
    from app.services.scheduler import _check_downloader_connections

    await _refresh_runtime_config()
    await _check_downloader_connections()
    return {"status": "done"}


async def _handle_fts_drain(payload: dict) -> dict:
    from app.services.scheduler import _drain_fts_outbox

    await _refresh_runtime_config()
    await _drain_fts_outbox()
    return {"status": "done"}


async def _handle_fts_reconcile(payload: dict) -> dict:
    from app.services.scheduler import _reconcile_fts

    await _refresh_runtime_config()
    await _reconcile_fts()
    return {"status": "done"}


async def _handle_download_notifications(payload: dict) -> dict:
    from app.services.scheduler import _process_download_notifications

    await _refresh_runtime_config()
    await _process_download_notifications()
    return {"status": "done"}


async def _handle_refresh_resource_organize(payload: dict) -> dict:
    from app.services.notify_service import regenerate_resource_notifications

    await _refresh_runtime_config()
    async with committed_session() as session:
        return await regenerate_resource_notifications(session, payload["resource_id"])


async def _handle_reconcile_resource_listing(payload: dict) -> dict:
    """Run one durable listing reconciliation attempt."""
    from app.services.resource_listing import reconcile_resource

    await _refresh_runtime_config()
    result = await reconcile_resource(payload["resource_id"])
    return {"reconciled": result.error is None, "error": result.error}


async def _handle_fetch_torrent(payload: dict) -> dict:
    """Retry one HTTP torrent fetch after its persisted due time."""
    from app.services.resource_listing import retry_resource_torrent

    await _refresh_runtime_config()
    return await retry_resource_torrent(payload["resource_id"])


async def _handle_resolve_magnet_torrent(payload: dict) -> dict:
    """Claim a magnet resource and spawn its detached resolution task.

    The queue slot is released immediately — the long metadata wait (default
    15 min) lives in the detached worker pool inside ``magnet_resolve``, so
    it never occupies one of the queue's few concurrency slots.
    """
    from app.services import magnet_resolve

    await _refresh_runtime_config()
    accepted = await magnet_resolve.launch_resolution(payload["resource_id"])
    return {"accepted": accepted}


async def _handle_magnet_resolve_sweep(payload: dict) -> dict:
    """Hourly: enqueue unresolved magnets and due retryable HTTP torrent fetches.

    Magnet, HTTP and reconcile selections have independent stable 50-row quotas;
    permanent HTTP failures have no due time and are never selected.

    Before the NULL-status scan, stale claimed rows are reclaimed: a worker
    crash/restart kills the detached resolution task but leaves the row in
    "pending"/"running" forever (the claim UPDATE and the manual-retry
    endpoint both exclude those states). The staleness bound is the
    configured attempt budget — (1 + max_attempts) * timeout +
    max_attempts * retry_seconds backoff + a 600s margin. This is a recovery policy,
    not proof of process death: semaphore waits may exceed the budget.
    Clearing the attempt identity fences subsequent old database writes.
    Reclaimed rows land on NULL and are scanned again in the same sweep.
    """
    from datetime import timedelta

    from sqlalchemy import and_, or_, select, update

    from app.config import settings
    from app.models.file_resource import FileResource
    from app.services import magnet_resolve, task_queue
    from app.services.task_queue import ExecutionOwnershipLostError, require_execution_ownership
    from app.utils.time import utcnow

    await require_execution_ownership()
    await _refresh_runtime_config()

    stale_before = utcnow() - timedelta(
        seconds=(
            (1 + settings.magnet_resolve_max_attempts)
            * settings.magnet_resolve_timeout_seconds
            + settings.magnet_resolve_max_attempts * settings.magnet_resolve_retry_seconds
            + 600
        )
    )
    async with committed_session() as session:
        await require_execution_ownership()
        reclaimed = (
            await session.execute(
                update(FileResource)
                .where(
                    or_(
                        FileResource.torrent_url.like("magnet:%"),
                        FileResource.magnet_url.like("magnet:%"),
                    ),
                    FileResource.magnet_resolve_status.in_(("pending", "running")),
                    FileResource.magnet_resolve_updated_at < stale_before,
                )
                .values(
                    magnet_resolve_status=None,
                    magnet_resolve_attempt_id=None,
                    magnet_resolve_attempts=0,
                    magnet_resolve_error=(
                        "previous attempt interrupted (worker restarted)"
                    ),
                    magnet_resolve_updated_at=utcnow(),
                )
            )
        ).rowcount or 0
        reconcile_reclaimed = (
            await session.execute(
                update(FileResource)
                .where(
                    FileResource.listing_reconcile_status == "running",
                    or_(
                        FileResource.listing_reconcile_updated_at.is_(None),
                        FileResource.listing_reconcile_updated_at < utcnow() - timedelta(hours=1),
                    ),
                )
                .values(
                    listing_reconcile_status="pending",
                    listing_reconcile_attempt_id=None,
                    listing_reconcile_error="previous reconcile interrupted; retry scheduled",
                    listing_reconcile_updated_at=utcnow(),
                    listing_reconcile_next_attempt_at=None,
                )
            )
        ).rowcount or 0
        http_reclaimed = (
            await session.execute(
                update(FileResource)
                .where(
                    or_(
                        FileResource.torrent_url.like("http://%"),
                        FileResource.torrent_url.like("https://%"),
                    ),
                    FileResource.torrent_fetch_status.in_(("pending", "running")),
                    or_(
                        FileResource.torrent_fetch_updated_at.is_(None),
                        FileResource.torrent_fetch_updated_at < utcnow() - timedelta(minutes=5),
                    ),
                )
                .values(
                    torrent_fetch_status="failed",
                    torrent_fetch_attempt_id=None,
                    torrent_fetch_error="previous HTTP fetch interrupted; retry scheduled",
                    torrent_fetch_updated_at=utcnow(),
                    torrent_fetch_next_attempt_at=utcnow(),
                )
            )
        ).rowcount or 0
        await require_execution_ownership()
    if reclaimed:
        logger.info("[magnet] sweep reclaimed %d stuck rows", reclaimed)
    if http_reclaimed:
        logger.info("[torrent] sweep reclaimed %d stuck HTTP fetches", http_reclaimed)

    async with committed_session() as session:
        http_ids = list((
            await session.scalars(
                select(FileResource.id)
                .where(
                    or_(
                        FileResource.torrent_url.like("http://%"),
                        FileResource.torrent_url.like("https://%"),
                    ),
                    FileResource.torrent_fetch_status == "failed",
                    FileResource.torrent_fetch_next_attempt_at.isnot(None),
                    FileResource.torrent_fetch_next_attempt_at <= utcnow(),
                )
                .order_by(FileResource.torrent_fetch_next_attempt_at, FileResource.id)
                .limit(50)
            )
        ).all())
        reconcile_ids = list((
            await session.scalars(
                select(FileResource.id)
                .where(or_(
                    FileResource.listing_reconcile_status == "pending",
                    and_(
                        FileResource.listing_reconcile_status == "failed",
                        FileResource.listing_reconcile_next_attempt_at.isnot(None),
                        FileResource.listing_reconcile_next_attempt_at <= utcnow(),
                    ),
                ))
                .order_by(FileResource.listing_reconcile_updated_at, FileResource.id)
                .limit(50)
            )
        ).all())
    enqueued = 0
    last_magnet_id = None
    while enqueued < 50:
        async with committed_session() as session:
            predicates = [
                or_(
                    FileResource.torrent_url.like("magnet:%"),
                    FileResource.magnet_url.like("magnet:%"),
                ),
                FileResource.magnet_resolve_status.is_(None),
            ]
            if last_magnet_id is not None:
                predicates.append(FileResource.id > last_magnet_id)
            magnet_ids = list((
                await session.scalars(
                    select(FileResource.id)
                    .where(*predicates)
                    .order_by(FileResource.id)
                    .limit(50)
                )
            ).all())
        if not magnet_ids:
            break
        last_magnet_id = magnet_ids[-1]
        for resource_id in magnet_ids:
            if enqueued >= 50:
                break
            try:
                await require_execution_ownership()
                if await magnet_resolve.enqueue_resolution(resource_id):
                    enqueued += 1
            except ExecutionOwnershipLostError:
                raise
            except Exception as e:  # noqa: BLE001 — advance past one bad row
                logger.warning("[magnet] sweep enqueue failed for %s: %s", resource_id, e)
    http_enqueued = 0
    for resource_id in http_ids:
        try:
            await require_execution_ownership()
            queued = await task_queue.task_queue.enqueue(
                "fetch_torrent", f"torrent-fetch:{resource_id}", {"resource_id": resource_id}
            )
            if queued is not None:
                http_enqueued += 1
        except ExecutionOwnershipLostError:
            raise
        except Exception as e:  # noqa: BLE001 — one bad row must not stop the sweep
            logger.warning("[torrent] sweep enqueue failed for %s: %s", resource_id, e)
    reconcile_enqueued = 0
    for resource_id in reconcile_ids:
        try:
            await require_execution_ownership()
            queued = await task_queue.task_queue.enqueue(
                "reconcile_resource_listing", f"listing-reconcile:{resource_id}",
                {"resource_id": resource_id},
            )
            if queued is not None:
                reconcile_enqueued += 1
        except ExecutionOwnershipLostError:
            raise
        except Exception as e:  # noqa: BLE001 — one bad row must not stop the sweep
            logger.warning("[listing] sweep enqueue failed for %s: %s", resource_id, e)
    if enqueued:
        logger.info("[magnet] sweep enqueued %d resolutions", enqueued)
    if http_enqueued:
        logger.info("[torrent] sweep enqueued %d retries", http_enqueued)
    if reconcile_enqueued:
        logger.info("[listing] sweep enqueued %d reconciliations", reconcile_enqueued)
    await require_execution_ownership()
    return {
        "status": "done", "enqueued": enqueued, "http_enqueued": http_enqueued,
        "reconcile_enqueued": reconcile_enqueued, "reclaimed": reclaimed,
        "http_reclaimed": http_reclaimed, "reconcile_reclaimed": reconcile_reclaimed,
    }


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register_all_handlers(queue) -> None:
    """Register every job handler on *queue*.

    Called by both entry points (web/all lifespan and the worker process) so
    job_type registration is consistent everywhere; only consumers (``all`` /
    ``worker`` roles) actually execute them.
    """
    queue.register("fetch_channel", _handle_fetch_channel)
    queue.register("run_agent", _handle_run_agent)
    queue.register("refresh_works_metadata", _handle_refresh_works_metadata)
    queue.register("refresh_channel_works", _handle_refresh_channel_works)
    queue.register("reprocess_resource_metadata", _handle_reprocess_resource_metadata)
    queue.register("backfill_metadata", _handle_backfill_metadata)
    queue.register("analyze_batch_files", _handle_analyze_batch_files)
    queue.register("sync_progress", _handle_sync_progress)
    queue.register("daily_cleanup", _handle_daily_cleanup)
    queue.register("daily_dedup", _handle_daily_dedup)
    queue.register("check_downloaders", _handle_check_downloaders)
    queue.register("fts_drain", _handle_fts_drain)
    queue.register("fts_reconcile", _handle_fts_reconcile)
    queue.register("download_notifications", _handle_download_notifications)
    queue.register("refresh_resource_organize", _handle_refresh_resource_organize)
    queue.register("fetch_torrent", _handle_fetch_torrent)
    queue.register("reconcile_resource_listing", _handle_reconcile_resource_listing)
    queue.register("resolve_magnet_torrent", _handle_resolve_magnet_torrent)
    queue.register("magnet_resolve_sweep", _handle_magnet_resolve_sweep)
