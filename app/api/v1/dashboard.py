"""Dashboard API routes."""

import asyncio

from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, and_, cast, false, func, not_, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, raiseload, selectinload

from app.clients.downloader import get_downloader_client
from app.config import settings
from app.database import get_db
from app.models.agent import Agent
from app.models.agent_work import AgentWork
from app.models.channel import Channel
from app.models.download_task import DownloadTask
from app.models.downloader import DownloaderInstance
from app.models.file_resource import FileResource
from app.models.movie import Movie
from app.models.organize_audit import OrganizeAuditEntry
from app.models.organize_plan import OrganizePlan
from app.models.pending_decision import PendingDecision
from app.models.resource_work_link import ResourceWorkLink
from app.models.series import TVSeries
from app.models.work_collection import WorkCollection
from app.schemas.common import success_response
from app.schemas.dashboard import DashboardTodoIgnoreRequest
from app.schemas.file_resource import FileResourceResponse
from app.services.decision_service import maybe_reset_agent_run_status
from app.services.decision_store import decision_reason_payload
from app.services.required_fields import (
    AUDIO,
    FRANCHISE,
    MOVIE,
    TV_MULTI_SEASON,
    TV_SEASON_BATCH,
    TV_SINGLE,
    applicable_required_fields,
    normalize_required_fields,
    ordered_work_links,
)
from app.services.resource_confirmation import (
    LEGACY_CONFIRMATION_REASON_PREFIXES,
    ResourceConfirmation,
    inspect_resource_confirmation,
)
from app.utils.time import utcnow

router = APIRouter()

_CONFIRMATION_SCAN_BATCH_SIZE = 500
_CONFIRMATION_SHAPES = (
    TV_SINGLE, TV_SEASON_BATCH, TV_MULTI_SEASON, MOVIE, AUDIO, FRANCHISE,
)
_CONFIRMATION_WORK_FIELDS = frozenset(
    {"year", "is_anime", "rating", "genre", "collection"}
)


def _blank(column):
    return or_(column.is_(None), func.trim(cast(column, String)) == "")


def _json_empty(column):
    # ``json_column`` is TEXT on Turso and JSONB on PostgreSQL; both cast to
    # the canonical empty array / null text.
    return or_(column.is_(None), cast(column, String).in_(("[]", "null")))


def _blank_collection_ids():
    return select(WorkCollection.id).where(and_(
        _blank(WorkCollection.title_cn),
        _blank(WorkCollection.title_en),
    ))


def _resource_collection_missing():
    return or_(
        FileResource.collection_id.is_(None),
        FileResource.collection_id.in_(_blank_collection_ids()),
    )


def _series_work_missing(key: str):
    if key == "year":
        return TVSeries.start_date.is_(None)
    if key == "rating":
        return TVSeries.rating.is_(None)
    if key == "is_anime":
        return TVSeries.is_anime.is_(None)
    if key == "genre":
        return _json_empty(TVSeries.genre)
    if key == "collection":
        return or_(
            TVSeries.collection_id.is_(None),
            TVSeries.collection_id.in_(_blank_collection_ids()),
        )
    return true()


def _movie_work_missing(key: str):
    if key == "year":
        return Movie.release_date.is_(None)
    if key == "rating":
        return Movie.rating.is_(None)
    if key == "is_anime":
        return Movie.is_anime.is_(None)
    if key == "genre":
        return _json_empty(Movie.genre)
    if key == "collection":
        return or_(
            Movie.collection_id.is_(None),
            Movie.collection_id.in_(_blank_collection_ids()),
        )
    return true()


def _required_field_missing(key: str, shape: str):
    """Conservative resource-local SQL predicate: true when ``key`` may be empty.

    Work-level keys are handled separately by driving the candidate scan from
    the work tables; every possible confirmation must satisfy at least one
    predicate here (or one of the non-field/work reasons), and the
    authoritative policy still runs per candidate afterwards.
    """
    if key in ("content_type", "is_batch"):
        # ``content_type`` is derived from the work FKs (never empty when a
        # work exists) and ``is_batch`` is a non-null boolean.
        return None
    if key in _CONFIRMATION_WORK_FIELDS:
        return None
    if key == "subtitle_group":
        # Legacy scalar + canonical list are coalesced by the policy; flagging
        # either empty side is a safe superset.
        return or_(_json_empty(FileResource.subtitle_groups), _blank(FileResource.subtitle_group))
    if key == "subtitle_langs":
        return _json_empty(FileResource.subtitle_langs)
    if key in ("season", "episode", "episode_start", "episode_end"):
        return getattr(FileResource, key).is_(None)
    if key == "file_size":
        return FileResource.file_size.is_(None)
    if key == "resource_collection":
        return _resource_collection_missing()
    if key in (
        "search_title", "title_cn", "title_en", "resolution", "source",
        "video_codec", "audio_codec", "subtitle_type", "container",
    ):
        return _blank(getattr(FileResource, key))
    # Unknown catalog key: hold the row for the authoritative scan.
    return true()


def _shape_predicate(shape: str):
    """Mirror :func:`resource_shape` for the cheap SQL narrowing."""
    no_audio = FileResource.audio_work_id.is_(None)
    not_franchise = FileResource.batch_scope.is_distinct_from("franchise")
    not_multi = FileResource.batch_scope.is_distinct_from("multi_season")
    if shape == AUDIO:
        return FileResource.audio_work_id.isnot(None)
    if shape == FRANCHISE:
        return and_(
            no_audio,
            or_(
                FileResource.batch_scope == "franchise",
                and_(
                    not_multi,
                    FileResource.movie_id.is_(None),
                    FileResource.series_id.is_(None),
                    FileResource.collection_id.isnot(None),
                ),
            ),
        )
    if shape == TV_MULTI_SEASON:
        return and_(no_audio, FileResource.batch_scope == "multi_season")
    if shape == MOVIE:
        return and_(no_audio, not_franchise, not_multi, FileResource.movie_id.isnot(None))
    if shape == TV_SINGLE:
        return and_(
            no_audio,
            not_franchise,
            not_multi,
            FileResource.movie_id.is_(None),
            FileResource.series_id.isnot(None),
            or_(FileResource.is_batch.is_(False), FileResource.is_batch.is_(None)),
        )
    if shape == TV_SEASON_BATCH:
        return and_(
            no_audio,
            not_franchise,
            not_multi,
            FileResource.movie_id.is_(None),
            FileResource.series_id.isnot(None),
            FileResource.is_batch.is_(True),
            FileResource.batch_scope == "season",
        )
    return false()


def _no_work_fk_predicate():
    return and_(
        FileResource.series_id.is_(None),
        FileResource.movie_id.is_(None),
        FileResource.audio_work_id.is_(None),
        FileResource.collection_id.is_(None),
    )


def _ambiguous_predicate():
    return and_(
        FileResource.episode_confidence == "ambiguous",
        or_(FileResource.is_batch.is_(False), FileResource.is_batch.is_(None)),
        FileResource.movie_id.is_(None),
    )


def _batch_coverage_unknown_predicate():
    # ``inspect_resource_confirmation`` always flags these batch shapes: the
    # declared coverage is absent regardless of any assignments.
    return and_(
        FileResource.is_batch.is_(True),
        FileResource.series_id.isnot(None),
        or_(
            FileResource.batch_scope.is_(None),
            and_(
                FileResource.batch_scope == "season",
                FileResource.season.is_(None),
            ),
            and_(
                FileResource.batch_scope == "multi_season",
                _json_empty(FileResource.batch_seasons),
            ),
        ),
    )


async def _collect_confirmation_candidates(
    db: AsyncSession, base_filters: tuple,
) -> dict[str, tuple]:
    """Return ``{resource_id: (created_at, definitely_needs_confirmation)}``.

    The candidate set must be a superset of the authoritative policy. Local
    fields are scanned without work joins; work metadata is checked by driving
    small work-table subqueries into the indexed resource FKs. Rows that are
    provably confirmations from local evidence are flagged and never hydrated.
    """
    channel_rows = (await db.execute(
        select(Channel.id, Channel.required_metadata_fields)
    )).all()
    grouped: dict[tuple[str, ...], list[str]] = {}
    for channel_id, required_fields in channel_rows:
        key = tuple(normalize_required_fields(required_fields))
        grouped.setdefault(key, []).append(channel_id)

    local_by_channel = []
    work_checks = []
    for keys, channel_ids in grouped.items():
        local_shape_clauses = []
        for shape in _CONFIRMATION_SHAPES:
            missing_clauses = [
                clause
                for clause in (
                    _required_field_missing(field, shape)
                    for field in applicable_required_fields(list(keys), shape)
                )
                if clause is not None
            ]
            if missing_clauses:
                local_shape_clauses.append(and_(
                    _shape_predicate(shape),
                    or_(*missing_clauses),
                ))
        if local_shape_clauses:
            local_by_channel.append(and_(
                FileResource.channel_id.in_(channel_ids),
                or_(*local_shape_clauses),
            ))

        series_fields: set[str] = set()
        for shape in (TV_SINGLE, TV_SEASON_BATCH, TV_MULTI_SEASON):
            series_fields.update(
                field
                for field in applicable_required_fields(list(keys), shape)
                if field in _CONFIRMATION_WORK_FIELDS
            )
        movie_fields = {
            field
            for field in applicable_required_fields(list(keys), MOVIE)
            if field in _CONFIRMATION_WORK_FIELDS
        }
        if series_fields or movie_fields:
            work_checks.append((channel_ids, series_fields, movie_fields))

    local_possible = [
        _no_work_fk_predicate(),
        _ambiguous_predicate(),
        FileResource.is_batch.is_(True),
        FileResource.batch_scope == "multi_season",
    ]
    if local_by_channel:
        local_possible.append(or_(*local_by_channel))

    local_rows = (await db.execute(
        select(
            FileResource.id,
            FileResource.created_at,
            _no_work_fk_predicate().label("no_work_fks"),
            _ambiguous_predicate().label("ambiguous"),
            _batch_coverage_unknown_predicate().label("batch_unknown"),
        )
        .where(*base_filters, or_(*local_possible))
        .order_by(FileResource.created_at.desc(), FileResource.id.desc())
    )).all()

    candidates: dict[str, tuple] = {}
    no_work_fk_ids = []
    for resource_id, created_at, no_work_fks, ambiguous, batch_unknown in local_rows:
        definite = bool(ambiguous or batch_unknown)
        if no_work_fks and not definite:
            no_work_fk_ids.append(resource_id)
        candidates[resource_id] = (created_at, definite)

    if no_work_fk_ids:
        linked: set[str] = set()
        for start in range(0, len(no_work_fk_ids), _CONFIRMATION_SCAN_BATCH_SIZE):
            chunk = no_work_fk_ids[start:start + _CONFIRMATION_SCAN_BATCH_SIZE]
            linked.update((await db.execute(
                select(ResourceWorkLink.resource_id)
                .where(ResourceWorkLink.resource_id.in_(chunk))
                .distinct()
            )).scalars().all())
        for resource_id in no_work_fk_ids:
            if resource_id not in linked:
                candidates[resource_id] = (candidates[resource_id][0], True)

    for channel_ids, series_fields, movie_fields in work_checks:
        if series_fields:
            missing = or_(*(
                _series_work_missing(field) for field in sorted(series_fields)
            ))
            missing_series = (await db.execute(
                select(TVSeries.id).where(missing).limit(1)
            )).scalar_one_or_none()
            if missing_series is not None:
                series_shapes = or_(*(
                    _shape_predicate(shape)
                    for shape in (TV_SINGLE, TV_SEASON_BATCH, TV_MULTI_SEASON)
                ))
                rows = (await db.execute(
                    select(FileResource.id, FileResource.created_at)
                    .where(
                        *base_filters,
                        FileResource.channel_id.in_(channel_ids),
                        FileResource.series_id.in_(
                            select(TVSeries.id).where(missing)
                        ),
                        series_shapes,
                    )
                )).all()
                for resource_id, created_at in rows:
                    # A missing applicable work field is itself a required-field
                    # confirmation; no relationship hydration is needed.
                    candidates[resource_id] = (created_at, True)
        if movie_fields:
            missing = or_(*(
                _movie_work_missing(field) for field in sorted(movie_fields)
            ))
            missing_movies = (await db.execute(
                select(Movie.id).where(missing).limit(1)
            )).scalar_one_or_none()
            if missing_movies is not None:
                rows = (await db.execute(
                    select(FileResource.id, FileResource.created_at)
                    .where(
                        *base_filters,
                        FileResource.channel_id.in_(channel_ids),
                        FileResource.movie_id.in_(
                            select(Movie.id).where(missing)
                        ),
                        _shape_predicate(MOVIE),
                    )
                )).all()
                for resource_id, created_at in rows:
                    candidates[resource_id] = (created_at, True)

    return candidates


def _serialize_confirmation(
    resource: FileResource, confirmation: ResourceConfirmation, download_status: str | None,
) -> dict:
    # Resources whose flat work FKs are cleared still resolve to library
    # works: parked-on-collection rows keep ``collection_id``, links-carried
    # packs carry works on the link table. Surface the best link target so
    # the UI can make the work title clickable in every linked shape.
    work_title: str | None = None
    work_ref: dict | None = None
    if resource.series_id:
        work_ref = {"kind": "series", "id": resource.series_id}
        if resource.series:
            work_title = resource.series.title_cn or resource.series.title_en
    elif resource.movie_id:
        work_ref = {"kind": "movie", "id": resource.movie_id}
        if resource.movie:
            work_title = resource.movie.title_cn or resource.movie.title_en
    elif resource.collection_id:
        work_ref = {"kind": "collection", "id": resource.collection_id}
        if resource.collection is not None:
            work_title = (
                resource.collection.title_cn or resource.collection.title_en
            )
    else:
        for link in ordered_work_links(resource):
            entity = (
                link.series if link.series_id
                else link.movie if link.movie_id
                else None
            )
            if entity is None:
                continue
            work_ref = {
                "kind": "series" if link.series_id else "movie",
                "id": link.series_id or link.movie_id,
            }
            work_title = (
                entity.title_cn or entity.title_en or entity.original_title
            )
            break
    payload = FileResourceResponse.model_validate(resource)
    payload.has_download_task = download_status is not None
    payload.download_status = download_status
    return {
        "resource": payload.model_dump(),
        "channel_name": resource.channel.name if resource.channel else None,
        "work_title": work_title,
        "work_ref": work_ref,
        "kinds": list(confirmation.kinds),
        "missing_fields": list(confirmation.missing_fields),
    }


async def _page_pending_decisions(
    db: AsyncSession, page: int, page_size: int,
) -> tuple[list[dict], int]:
    filters = (
        PendingDecision.status == "pending",
        not_(
            or_(
                *(
                    PendingDecision.reason.startswith(prefix)
                    for prefix in LEGACY_CONFIRMATION_REASON_PREFIXES
                )
            )
        ),
    )
    # Candidate cardinality is stored in a JSON column whose length function
    # differs between PostgreSQL and Turso. Select the small decision summary
    # set once and apply the canonical >=2 gate in Python for dialect parity.
    summaries = (await db.execute(
        select(PendingDecision.id, PendingDecision.candidates)
        .where(*filters)
        .order_by(PendingDecision.created_at.desc(), PendingDecision.id.desc())
    )).all()
    eligible_ids = [row.id for row in summaries if len(row.candidates or []) >= 2]
    total = len(eligible_ids)
    page_ids = eligible_ids[(page - 1) * page_size:page * page_size]
    if not page_ids:
        return [], total

    decisions = (await db.execute(
        select(PendingDecision)
        .where(PendingDecision.id.in_(page_ids))
        .options(
            selectinload(PendingDecision.series),
            selectinload(PendingDecision.movie),
            selectinload(PendingDecision.agent),
        )
    )).scalars().all()
    decisions_by_id = {decision.id: decision for decision in decisions}
    ordered_decisions = [
        decisions_by_id[decision_id]
        for decision_id in page_ids
        if decision_id in decisions_by_id
    ]

    candidate_ids = {
        resource_id
        for decision in ordered_decisions
        for resource_id in (decision.candidates or [])
    }
    candidate_rows = (await db.execute(
        select(FileResource)
        .where(FileResource.id.in_(candidate_ids))
        .options(
            selectinload(FileResource.series),
            selectinload(FileResource.movie),
            selectinload(FileResource.audio_work),
            selectinload(FileResource.collection),
        )
    )).scalars().all()
    candidates_by_id = {resource.id: resource for resource in candidate_rows}

    items: list[dict] = []
    for decision in ordered_decisions:
        candidates = [
            candidates_by_id[resource_id]
            for resource_id in (decision.candidates or [])
            if resource_id in candidates_by_id
        ]
        items.append({
            "id": decision.id,
            "agent_id": decision.agent_id,
            "agent_name": decision.agent.name if decision.agent else None,
            "agent_status": decision.agent.status if decision.agent else None,
            "series_id": decision.series_id,
            "movie_id": decision.movie_id,
            "episode": decision.episode,
            "season": decision.season,
            "reason": decision.reason,
            **decision_reason_payload(decision),
            "llm_suggestion": decision.llm_suggestion,
            "candidates": [candidate.id for candidate in candidates],
            "candidate_resources": [
                FileResourceResponse.model_validate(candidate).model_dump()
                for candidate in candidates
            ],
            "title": (
                (decision.series.title_cn or decision.series.title_en)
                if decision.series_id and decision.series
                else (decision.movie.title_cn or decision.movie.title_en)
                if decision.movie_id and decision.movie
                else "Unknown"
            ),
            "created_at": decision.created_at,
        })
    return items, total


async def _page_pending_confirmations(
    db: AsyncSession, page: int, page_size: int,
) -> tuple[list[dict], int]:
    """Page policy-derived confirmations while returning an exact total.

    The policy spans resource, channel and work fields, so the authoritative
    decision stays in :func:`inspect_resource_confirmation`. To keep the
    dashboard cheap on large libraries, :func:`_collect_confirmation_candidates`
    first narrows the scan without joining every resource to its work: local
    fields are checked on the resource table and work metadata is driven from
    the much smaller work tables. Rows that are *provably* confirmations
    (unlinked, season/episode ambiguous, missing declared batch coverage, or
    missing an applicable work field) are counted without hydration; only the
    remaining candidates are loaded with the explicit relationship graph below.
    The full resource is hydrated only for the requested page.
    """
    load_options = (
        # Channel/Agent models contain several default selectin relationships.
        # A wildcard guard prevents those unrelated graphs from being loaded
        # once per scan batch; every relation used by the confirmation policy
        # is opted in explicitly below.
        raiseload("*"),
        joinedload(FileResource.channel),
        joinedload(FileResource.series).joinedload(TVSeries.collection),
        joinedload(FileResource.movie).joinedload(Movie.collection),
        joinedload(FileResource.audio_work),
        joinedload(FileResource.collection),
        # Links-carried packs (terminal multi-season) clear the flat work FKs;
        # the confirmation policy reads works off the link table instead.
        selectinload(FileResource.work_links).selectinload(ResourceWorkLink.series),
        selectinload(FileResource.work_links).selectinload(ResourceWorkLink.movie),
        selectinload(FileResource.file_assignments),
    )
    page_start = (page - 1) * page_size
    page_end = page_start + page_size
    from app.models.app_log import AppLog
    from app.models.resource_reparse_request import ResourceReparseRequest

    # Prefetch issue resources once instead of running a correlated EXISTS
    # per candidate row: on large libraries the two per-row probes dominated
    # the scan. The candidate set is still authoritative after this exclusion.
    excluded_ids = set((await db.execute(
        select(AppLog.resource_id)
        .where(
            AppLog.resource_id.isnot(None),
            AppLog.status.in_(("failed", "retrying")),
        )
        .distinct()
    )).scalars().all())
    excluded_ids.update((await db.execute(
        select(ResourceReparseRequest.resource_id)
        .where(ResourceReparseRequest.error_message.is_(None))
        .distinct()
    )).scalars().all())
    base_filters = (
        FileResource.confirmation_ignored_at.is_(None),
        FileResource.preserved_at.is_(None),
        FileResource.metadata_failure_type.is_distinct_from("transient"),
    )
    candidates = await _collect_confirmation_candidates(db, base_filters)
    for resource_id in excluded_ids.intersection(candidates):
        del candidates[resource_id]

    definite_total = 0
    definite_top: list[tuple] = []
    uncertain_ids: list[str] = []
    for resource_id, (created_at, is_definite) in sorted(
        candidates.items(),
        key=lambda item: (item[1][0], item[0]),
        reverse=True,
    ):
        if is_definite:
            definite_total += 1
            if len(definite_top) < page_end:
                definite_top.append((created_at, resource_id))
        else:
            uncertain_ids.append(resource_id)

    matched = 0
    uncertain_top: list[tuple] = []
    for batch_start in range(0, len(uncertain_ids), _CONFIRMATION_SCAN_BATCH_SIZE):
        batch_ids = uncertain_ids[
            batch_start:batch_start + _CONFIRMATION_SCAN_BATCH_SIZE
        ]
        batch_rows = (await db.execute(
            select(FileResource)
            .where(FileResource.id.in_(batch_ids))
            .options(*load_options)
        )).scalars().all()
        rows_by_id = {resource.id: resource for resource in batch_rows}
        for resource_id in batch_ids:
            resource = rows_by_id.get(resource_id)
            if resource is None:
                continue  # deleted concurrently after the id snapshot
            required_fields = (
                resource.channel.required_metadata_fields
                if resource.channel else None
            )
            confirmation = inspect_resource_confirmation(resource, required_fields)
            if not confirmation.required:
                continue
            matched += 1
            if len(uncertain_top) < page_end:
                uncertain_top.append((resource.created_at, resource_id))

    total = definite_total + matched
    if total <= page_start:
        return [], total

    entries = [
        (created_at, resource_id) for created_at, resource_id in definite_top
    ] + uncertain_top
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    page_ids = [resource_id for _, resource_id in entries[page_start:page_end]]
    if not page_ids:
        return [], total

    from app.api.v1.resources import _latest_task_status_by_resource

    page_rows = (await db.execute(
        select(FileResource)
        .where(FileResource.id.in_(page_ids))
        .options(*load_options)
    )).scalars().all()
    # Downloading does not resolve a confirmation. Show the latest outcome
    # without adding task joins to the full candidate scan.
    statuses = await _latest_task_status_by_resource(db, page_rows)
    rows_by_id = {resource.id: resource for resource in page_rows}
    items: list[dict] = []
    for resource_id in page_ids:
        resource = rows_by_id.get(resource_id)
        if resource is None:
            continue
        required_fields = (
            resource.channel.required_metadata_fields
            if resource.channel else None
        )
        confirmation = inspect_resource_confirmation(resource, required_fields)
        if not confirmation.required:
            continue
        items.append(_serialize_confirmation(resource, confirmation, statuses.get(resource_id)))
    return items, total


async def _page_pending_plans(
    db: AsyncSession, page: int, page_size: int,
) -> tuple[list[dict], int]:
    """Organize plans that need a human decision: pending AND failed.

    Failed plans are deterministic rejections (target conflict, incomplete
    coverage, missing category, ...) that can be retried or cancelled. They
    share the dashboard's "文件操作变更确认" tab with pending plans so the
    user can act on them without opening the media-library page.
    """
    from app.api.v1.organize import _PLAN_LOAD_OPTIONS, _plan_list_item

    actionable = OrganizePlan.status.in_(("pending", "failed"))
    total = int((await db.execute(
        select(func.count()).select_from(OrganizePlan).where(actionable)
    )).scalar_one() or 0)
    plans = (await db.execute(
        select(OrganizePlan)
        .where(actionable)
        .order_by(OrganizePlan.created_at.desc(), OrganizePlan.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .options(*_PLAN_LOAD_OPTIONS)
    )).scalars().all()
    return [_plan_list_item(plan) for plan in plans], total


@router.post("/dashboard/todos/ignore")
async def ignore_dashboard_todos(
    body: DashboardTodoIgnoreRequest,
    db: AsyncSession = Depends(get_db),
):
    """Persistently dismiss one or many dashboard todos of the same kind."""
    ids = list(dict.fromkeys(body.ids))
    ignored = 0
    affected_agents: set[str] = set()
    if body.kind == "decision":
        rows = (await db.execute(
            select(PendingDecision).where(
                PendingDecision.id.in_(ids),
                PendingDecision.status == "pending",
            )
        )).scalars().all()
        for row in rows:
            if (
                len(row.candidates or []) < 2
                or (row.reason or "").startswith(LEGACY_CONFIRMATION_REASON_PREFIXES)
            ):
                continue
            row.status = "skipped"
            row.decided_at = utcnow()
            affected_agents.add(row.agent_id)
            ignored += 1
        if affected_agents:
            await db.flush()
            for agent_id in affected_agents:
                await maybe_reset_agent_run_status(db, agent_id)
    elif body.kind == "confirmation":
        rows = (await db.execute(
            select(FileResource).where(FileResource.id.in_(ids))
        )).scalars().all()
        now = utcnow()
        for row in rows:
            if row.confirmation_ignored_at is None:
                row.confirmation_ignored_at = now
                ignored += 1
    else:
        rows = (await db.execute(
            select(OrganizePlan).where(
                OrganizePlan.id.in_(ids),
                OrganizePlan.status.in_(("pending", "failed")),
            )
        )).scalars().all()
        for row in rows:
            from_status = row.status
            row.status = "cancelled"
            db.add(OrganizeAuditEntry(
                plan_id=row.id,
                action="cancelled",
                detail={"from_status": from_status, "source": "dashboard_ignore"},
            ))
            ignored += 1
    await db.commit()
    return success_response({
        "requested": len(ids),
        "ignored": ignored,
        "unchanged": len(ids) - ignored,
    })


def _agent_work_summary(work: AgentWork) -> dict:
    return {
        "id": work.id,
        "filter_overrides": work.filter_overrides,
        "display_name_override": work.display_name_override,
        "series": ({
            "id": work.series.id,
            "title_cn": work.series.title_cn,
            "title_en": work.series.title_en,
            "original_title": work.series.original_title,
            "poster_url": work.series.poster_url,
        } if work.series else None),
        "movie": ({
            "id": work.movie.id,
            "title_cn": work.movie.title_cn,
            "title_en": work.movie.title_en,
            "original_title": work.movie.original_title,
            "poster_url": work.movie.poster_url,
        } if work.movie else None),
    }


async def _top_agent_summaries(db: AsyncSession) -> list[dict]:
    active_statuses = ("pending", "queued", "downloading")
    task_counts = (
        select(
            DownloadTask.agent_id.label("agent_id"),
            func.count().label("active_task_count"),
        )
        .where(DownloadTask.status.in_(active_statuses))
        .group_by(DownloadTask.agent_id)
        .subquery()
    )
    rows = (await db.execute(
        select(Agent, func.coalesce(task_counts.c.active_task_count, 0))
        .outerjoin(task_counts, task_counts.c.agent_id == Agent.id)
        .where(Agent.status == "active")
        .order_by(
            func.coalesce(task_counts.c.active_task_count, 0).desc(),
            Agent.created_at.desc(),
        )
        .limit(4)
        .options(
            raiseload("*"),
            joinedload(Agent.channel),
            joinedload(Agent.downloader),
            selectinload(Agent.works).joinedload(AgentWork.series),
            selectinload(Agent.works).joinedload(AgentWork.movie),
        )
    )).all()
    summaries: list[dict] = []
    for agent, active_task_count in rows:
        works = [_agent_work_summary(work) for work in agent.works]
        summaries.append({
            "id": agent.id,
            "name": agent.name,
            "channel_id": agent.channel_id,
            "channel_name": agent.channel.name if agent.channel else None,
            "downloader_name": agent.downloader.name if agent.downloader else None,
            "scope_channel_wide": agent.scope_channel_wide,
            "filter_config": agent.filter_config,
            "active_task_count": int(active_task_count or 0),
            "works": works,
        })
    return summaries


async def _dashboard_overview(
    db: AsyncSession,
    decision_page: int,
    confirmation_page: int,
    plan_page: int,
    page_size: int,
) -> dict:
    active_agents_q = await db.execute(
        select(func.count()).select_from(Agent).where(Agent.status == "active")
    )
    active_agents = active_agents_q.scalar_one() or 0

    active_channels_q = await db.execute(
        select(func.count()).select_from(Channel).where(Channel.status == "active")
    )
    active_channels = active_channels_q.scalar_one() or 0

    pending_decisions, pending_decisions_total = await _page_pending_decisions(
        db, decision_page, page_size
    )
    pending_confirmations, pending_confirmations_total = (
        await _page_pending_confirmations(db, confirmation_page, page_size)
    )
    pending_plans, pending_plans_total = await _page_pending_plans(
        db, plan_page, page_size
    )
    return {
        "active_agents": active_agents,
        "active_channels": active_channels,
        "top_agents": await _top_agent_summaries(db),
        "pending_decisions": pending_decisions,
        "pending_decisions_total": pending_decisions_total,
        "pending_confirmations": pending_confirmations,
        "pending_confirmations_total": pending_confirmations_total,
        "pending_plans": pending_plans,
        "pending_plans_total": pending_plans_total,
    }


async def _dashboard_downloads(db: AsyncSession) -> dict:

    # Active download tasks
    active_statuses = ["pending", "queued", "downloading"]
    tasks_q = await db.execute(
        select(DownloadTask)
        .where(DownloadTask.status.in_(active_statuses))
        .options(
            raiseload("*"),
            joinedload(DownloadTask.agent).joinedload(Agent.channel),
            joinedload(DownloadTask.file_resource).joinedload(FileResource.series),
            joinedload(DownloadTask.file_resource).joinedload(FileResource.movie),
            joinedload(DownloadTask.file_resource).joinedload(FileResource.collection),
            joinedload(DownloadTask.file_resource)
            .joinedload(FileResource.work_links)
            .joinedload(ResourceWorkLink.series),
            joinedload(DownloadTask.file_resource)
            .joinedload(FileResource.work_links)
            .joinedload(ResourceWorkLink.movie),
        )
    )
    tasks = tasks_q.unique().scalars().all()

    groups: dict[tuple, dict] = {}
    unknown_key = ("unknown", None)
    groups[unknown_key] = {
        "type": "unknown", "id": None, "title": "未识别", "poster_url": None, "tasks": [],
    }

    for task in tasks:
        resource = task.file_resource
        agent = task.agent
        task_entry = {
            "task_id": task.id,
            "resource_title": resource.title_raw if resource else "",
            "progress": task.progress,
            "agent_id": agent.id if agent else None,
            "agent_name": agent.name if agent else None,
            "channel_id": agent.channel_id if agent else None,
            "channel_name": agent.channel.name if agent and agent.channel else None,
            "download_speed": task.download_speed or 0,
        }
        if resource and resource.series_id and resource.series:
            key = ("series", resource.series_id)
            if key not in groups:
                s = resource.series
                groups[key] = {
                    "type": "series", "id": resource.series_id,
                    "title": s.title_cn or s.title_en or s.original_title or "Unknown",
                    "poster_url": s.poster_url,
                    "tasks": [],
                }
            groups[key]["tasks"].append(task_entry)
        elif resource and resource.movie_id and resource.movie:
            key = ("movie", resource.movie_id)
            if key not in groups:
                m = resource.movie
                groups[key] = {
                    "type": "movie", "id": resource.movie_id,
                    "title": m.title_cn or m.title_en or m.original_title or "Unknown",
                    "poster_url": m.poster_url,
                    "tasks": [],
                }
            groups[key]["tasks"].append(task_entry)
        elif resource and resource.collection_id and resource.collection:
            key = ("collection", resource.collection_id)
            if key not in groups:
                c = resource.collection
                groups[key] = {
                    "type": "collection", "id": resource.collection_id,
                    "title": c.title_cn or c.title_en or "Unknown",
                    "poster_url": c.poster_url,
                    "tasks": [],
                }
            groups[key]["tasks"].append(task_entry)
        elif resource and resource.work_links:
            # Links-only pack (cross-collection): keep its tasks together under
            # a synthetic collection group instead of the unidentified bucket.
            key = ("collection", f"links:{resource.id}")
            if key not in groups:
                links = ordered_work_links(resource)
                first = next((link for link in links if link.series or link.movie), None)
                entity = (first.series or first.movie) if first else None
                groups[key] = {
                    "type": "collection", "id": None,
                    "title": (
                        entity.title_cn or entity.title_en or entity.original_title
                        if entity is not None else "多作品合集"
                    ),
                    "poster_url": entity.poster_url if entity is not None else None,
                    "tasks": [],
                }
            groups[key]["tasks"].append(task_entry)
        else:
            groups[unknown_key]["tasks"].append(task_entry)

    # Only include unknown if it has tasks
    active_download_groups = [g for g in groups.values() if g["tasks"] or g["type"] != "unknown"]

    # Untracked torrents: unfinished in a downloader but without a matching
    # non-terminal DownloadTask (e.g. added directly in Transmission).
    # Transfer state does not matter — a stopped/paused unfinished torrent is
    # still an unmanaged download the user should see. The raw torrent status
    # rides along so the UI can tell "stopped" rows apart from live ones.
    untracked_tasks: list[dict] = []
    tracked_q = await db.execute(
        select(DownloadTask.downloader_id, DownloadTask.transmission_torrent_id).where(
            DownloadTask.status.in_(["pending", "queued", "downloading", "paused"]),
            DownloadTask.transmission_torrent_id.isnot(None),
        )
    )
    tracked: dict[str, set[int]] = {}
    for dl_id, tid in tracked_q.all():
        tracked.setdefault(dl_id, set()).add(tid)

    downloaders = (await db.execute(select(DownloaderInstance))).scalars().all()

    async def _list_torrents(downloader: DownloaderInstance) -> list[dict]:
        try:
            wrapper = get_downloader_client(downloader)
            return await asyncio.wait_for(
                wrapper.list_torrents(),
                timeout=min(settings.transmission_timeout, 2),
            )
        except Exception:
            # An unreachable downloader must not break the dashboard.
            return []

    torrent_lists = await asyncio.gather(*(_list_torrents(d) for d in downloaders))

    # Prefer the live daemon rate for tracked tasks.  The scheduler persists
    # speeds periodically, but the dashboard is also polled independently and
    # should not wait for the next scheduler tick to reflect current traffic.
    task_ids_by_torrent = {
        (task.downloader_id, task.transmission_torrent_id): task.id
        for task in tasks
        if task.transmission_torrent_id is not None
    }
    live_speeds: dict[str, int] = {}
    for downloader, torrents in zip(downloaders, torrent_lists, strict=True):
        for torrent in torrents:
            task_id = task_ids_by_torrent.get((downloader.id, torrent.get("id")))
            if task_id is not None:
                live_speeds[task_id] = int(torrent.get("rate_download") or 0)
    for group in groups.values():
        for task_entry in group["tasks"]:
            if task_entry["task_id"] in live_speeds:
                task_entry["download_speed"] = live_speeds[task_entry["task_id"]]

    for downloader, torrents in zip(downloaders, torrent_lists, strict=True):
        tracked_ids = tracked.get(downloader.id, set())
        for torrent in torrents:
            # "Finished" must be derived, not trusted: Transmission reports
            # isFinished=false for *stopped* torrents even at 100%, so a
            # fully downloaded stopped torrent would otherwise leak in.
            done = torrent.get("is_finished") or (torrent.get("percent_done") or 0) >= 1
            if not done and torrent.get("id") not in tracked_ids:
                untracked_tasks.append({
                    # Synthetic id — there is no DownloadTask row for these.
                    "task_id": f"untracked-{downloader.id}-{torrent['id']}",
                    "resource_title": torrent.get("name", ""),
                    "progress": torrent.get("percent_done", 0.0),
                    "agent_id": None,
                    "agent_name": None,
                    "channel_id": None,
                    "channel_name": None,
                    "downloader_id": downloader.id,
                    "downloader_name": downloader.name,
                    "download_speed": int(torrent.get("rate_download") or 0),
                    # Raw Transmission status enum (downloading/stopped/…).
                    "status": torrent.get("status"),
                })

    if untracked_tasks:
        active_download_groups.append({
            "type": "untracked",
            "id": None,
            "title": "未跟踪",
            "poster_url": None,
            "tasks": untracked_tasks,
        })

    # The headline "downloading" count tracks only in-flight work — stopped
    # untracked torrents are listed for visibility but are not transferring.
    active_untracked = sum(
        1
        for entry in untracked_tasks
        if entry["status"] in ("downloading", "download pending")
    )

    return {
        "active_download_count": len(tasks) + active_untracked,
        "active_download_groups": active_download_groups,
    }


@router.get("/dashboard/overview")
async def get_dashboard_overview(
    decision_page: int = Query(1, ge=1),
    confirmation_page: int = Query(1, ge=1),
    plan_page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    return success_response(await _dashboard_overview(
        db, decision_page, confirmation_page, plan_page, page_size
    ))


@router.get("/dashboard/downloads")
async def get_dashboard_downloads(db: AsyncSession = Depends(get_db)):
    return success_response(await _dashboard_downloads(db))


@router.get("/dashboard")
async def get_dashboard(
    decision_page: int = Query(1, ge=1),
    confirmation_page: int = Query(1, ge=1),
    plan_page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """Backward-compatible aggregate; the SPA polls split endpoints."""
    overview = await _dashboard_overview(
        db, decision_page, confirmation_page, plan_page, page_size
    )
    downloads = await _dashboard_downloads(db)
    return success_response({**overview, **downloads})
