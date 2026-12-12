"""Metadata matching service for TVSeries and Movie entities.

Matching flow for a FileResource (per AGENTS.md "Metadata 匹配流程"):
1. Already linked (movie_id / series_id set) → return.
2. ChannelRawTitleMapping exact match by (channel_id, raw_title).
3. Local DB match: exact (title_cn/title_en) then fuzzy (ratio >= 70; auto-link at >=85).
4. Unified MetadataAgent (ReAct agent) — uses one selected metadata source
   (channel.metadata_agent_enabled == True).
5. Link FileResource.movie_id or FileResource.series_id.

Poster caching: poster URLs returned by LLM are downloaded to POSTER_CACHE_DIR
using a sha256-based filename, and the DB pointer is updated to /posters/<file>.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients import outbound_http
from app.config import settings
from app.models.audio_work import AudioWork
from app.models.channel_raw_title_mapping import ChannelRawTitleMapping
from app.models.episode import Episode
from app.models.movie import Movie
from app.models.series import TVSeries
from app.models.work_collection import WorkCollection
from app.models.work_external_id import WorkExternalId
from app.services import fts as fts_service
from app.services.anime_signals import apply_is_anime
from app.services.external_ids import add_external_id, find_work_by_external_id
from app.services.genre_registry import normalize_genres
from app.services.metadata_episode_reconcile import (
    _RECONCILE_TOLERANCE,
    apply_episode_reconcile,
    infer_verified_title_season,
    is_unsplit_legacy_series,
    resolve_missing_work,
    season_evidence_from_series,
    seasons_map_for_work,
    verified_season_count,
)
from app.services.metadata_source_registry import (
    REGISTRY_SOURCES,
    canonicalize_external_id,  # noqa: F401
    granularity_of,
    is_wikipedia_slug_id,
    make_season_identity,
    parse_wikipedia_id,
    qualify_wikipedia_id,
    split_season_identity,
    wikipedia_match_keys,
    wikipedia_url_lang,
)
from app.services.resource_parser import season_from_title, strip_season_from_title
from app.services.text_normalizer import normalize_title, similarity_score
from app.services.work_creation_claim import (
    claim_work_creation,
    collection_claim_key,
    get_work_creation_claim,
    release_work_creation_claim,
)
from app.utils.time import utcnow

logger = logging.getLogger(__name__)

FUZZY_THRESHOLD = 70
AUTO_LINK_THRESHOLD = 85

# Fields a human may edit through the work or resource edit forms. Everything
# else (canonical_name / wikipedia_* / seasons / collection_id / search_text /
# timestamps) is system-managed.
# A work's ``manually_edited_fields`` list holds the subset of these the user
# touched; automatic scans (upsert + refresh) must not overwrite them.
MANUAL_EDITABLE_FIELDS: frozenset[str] = frozenset({
    "title_cn", "title_en", "original_title", "aliases", "description",
    "poster_url", "rating", "genre", "status", "is_anime",
    "number_of_episodes", "start_date", "end_date",
    "release_date", "runtime",
    "content_type", "external_id", "external_source",
})


def manually_edited_fields(work: Any) -> set[str]:
    """The set of fields a user has manually edited on ``work``."""
    return set(getattr(work, "manually_edited_fields", None) or [])


def field_manually_edited(work: Any, field: str) -> bool:
    """True when ``field`` was manually edited and must not be auto-written."""
    return field in manually_edited_fields(work)


def mark_manually_edited(work: Any, fields: dict) -> None:
    """Record which of ``fields`` the user edited manually on ``work``.

    Called by the work editors and resource-association wizard: every
    manually-editable field present in the update payload (explicitly sent)
    is added to the work's ``manually_edited_fields`` list so automatic scans
    stop overwriting it.
    """
    edited = [k for k in fields if k in MANUAL_EDITABLE_FIELDS]
    if not edited:
        return
    merged = sorted(manually_edited_fields(work) | set(edited))
    work.manually_edited_fields = merged


def _record_unmatched_attempt(resource: Any, failure_type: str, error: object = None) -> None:
    """Stamp retry-state columns when a resource ends a pass still unmatched.

    Mirrors ``metadata_agent._record_metadata_attempt`` for the non-agent
    path so the fetch-time backfill can apply the same backoff/TTL policy
    regardless of which matcher ran. Only called on unmatched exits —
    matched exits set ``metadata_matched_at`` and are excluded from backfill
    by the ``series_id/movie_id IS NULL`` filter.
    """
    resource.metadata_attempts = int(getattr(resource, "metadata_attempts", 0) or 0) + 1
    resource.last_metadata_attempt_at = utcnow()
    resource.metadata_failure_type = failure_type
    if error is not None:
        resource._metadata_last_error = str(error)


async def apply_channel_default_is_anime(
    db: AsyncSession, channel: Any, resource: Any
) -> None:
    """Channel-level "默认标记为 Anime": when the channel has
    ``default_is_anime`` enabled, any work linked from one of its resources
    is marked ``is_anime=True`` (sticky — an existing True is untouched, and
    a confirmed False is upgraded, matching ``apply_is_anime`` semantics).
    Call after every successful resource→work link."""
    if not getattr(channel, "default_is_anime", False):
        return
    work = None
    if getattr(resource, "series_id", None):
        work = await db.get(TVSeries, resource.series_id)
    elif getattr(resource, "movie_id", None):
        work = await db.get(Movie, resource.movie_id)
    if work is not None and work.is_anime is not True and not field_manually_edited(work, "is_anime"):
        work.is_anime = True


async def maybe_verify_is_anime_via_bangumi(
    db: AsyncSession, channel: Any, resource: Any
) -> None:
    """Layer-1 is_anime detection for channels WITHOUT the default flag.

    When the linked work's ``is_anime`` is still undetermined (None) and a
    Bangumi token is configured, search Bangumi by the work's titles and
    apply :func:`anime_signals.bangumi_verdict` — a type-2 (anime) hit sets
    True, a type-6 (三次元) hit sets False. Runs after every successful
    resource→work link; already-determined works are skipped.
    """
    from app.services.anime_signals import bangumi_verdict
    from app.services.bangumi_client import bangumi_configured, search_subjects

    if getattr(channel, "default_is_anime", False):
        return  # the default flag already handles this channel's works
    if not bangumi_configured():
        return
    work = None
    year = None
    if getattr(resource, "series_id", None):
        work = await db.get(TVSeries, resource.series_id)
        year = work.start_date.year if work and work.start_date else None
    elif getattr(resource, "movie_id", None):
        work = await db.get(Movie, resource.movie_id)
        year = work.release_date.year if work and work.release_date else None
    if work is None or work.is_anime is not None:
        return
    if field_manually_edited(work, "is_anime"):
        return

    titles = [work.title_cn, work.original_title, work.title_en, *(work.aliases or [])]
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            for query in (work.title_cn, work.original_title, work.title_en):
                if not query:
                    continue
                subjects = await search_subjects(client, query)
                verdict, subj = bangumi_verdict(titles, year, subjects)
                if verdict is not None:
                    work.is_anime = verdict
                    logger.info(
                        "[metadata] is_anime=%s via bangumi#%s for %r",
                        verdict, subj.get("id"),
                        (work.title_cn or work.title_en or "")[:60],
                    )
                    return
                await asyncio.sleep(0.3)  # be polite between candidate queries
    except Exception as e:
        logger.warning(
            "[metadata] bangumi is_anime verification failed for %r: %s",
            (work.title_cn or work.title_en or "")[:60], e,
        )


async def classify_is_anime_post_link(
    db: AsyncSession, channel: Any, resource: Any
) -> None:
    """Post-link is_anime classification: the channel default flag first,
    then the Bangumi layer-1 verification for still-undetermined works."""
    await apply_channel_default_is_anime(db, channel, resource)
    await maybe_verify_is_anime_via_bangumi(db, channel, resource)


# ---------------------------------------------------------------------------
# external_id canonicalization — moved to ``metadata_source_registry`` (the
# single authority for external identity sites, Phase P1). Imported at the
# top of this module and re-exported here for the many existing callers
# (upsert paths, dedup, scripts).
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Title extraction helpers
# ---------------------------------------------------------------------------

_EPISODE_TAIL_RE = re.compile(r"\s*-\s*\d+\b.*$")
_SEASON_EPISODE_RE = re.compile(r"\s+S\d+E\d+\b.*$", re.IGNORECASE)
# Leading subtitle-group bracket pair: [Group] or 【Group】. Only ONE pair is
# stripped so a bracketed work name in a multi-bracket title (e.g.
# "[SweetSub][小書痴...][S04]") is preserved for the LLM agent / candidate
# queries to handle - dropping all brackets would delete it.
_LEADING_BRACKET_PAIR_RE = re.compile(r"^[\[【][^\]】]*[\]】]\s*")
# Loose S0N season token and a trailing standalone episode number, e.g.
# "Show S04 13" -> "Show".
_STRAY_SEASON_TOKEN_RE = re.compile(r"\s+S\d{1,2}\b", flags=re.IGNORECASE)
_TRAILING_EPISODE_NUM_RE = re.compile(r"\s+\d{1,3}\s*$")
# A single trailing bracket pair (quality/codec tag like "[1080p]"). Only one
# pass so an all-bracket title ("[Work][meta][meta]") keeps its content.
_TRAILING_BRACKET_PAIR_RE = re.compile(r"\s*[\[【][^\]】]*[\]】]\s*$")


def _finalize_search_title(s: str) -> str:
    """Final cleanup for an extracted search title.

    Strips a trailing season suffix (第三季 / S04 / Season 4 / 3期) so the work
    title matches its base-form entry in the local DB / title index, then trims
    decorative separators. ``strip_season_from_title`` already falls back to
    the input when stripping would empty it.
    """
    return strip_season_from_title(s).strip(" -:：·|/")


def extract_search_title(resource: Any) -> str:
    """Extract a base searchable title from a FileResource (sync, no LLM).

    Priority:
    1. ``title_cn`` or ``title_en`` (already parsed by field_mapping), with a
       trailing season suffix stripped so it matches the base work title.
    2. ``title_raw`` cleaned: drop the leading [subtitle group] bracket, take
       the segment before a `` / `` alt-title separator, strip the episode
       tail / SxxExx / stray season token / trailing episode number, then
       strip a trailing season suffix.
    3. Simple regex cleanup of ``title_raw`` as a last resort.

    Conservative by design: many fansub titles bury the work name inside
    bracket pairs (``[Group][Work][S04][13]``) where no regex can reliably
    separate it from release metadata. Those are resolved by the LLM agent
    (which sets a clean title on success) and the Wikipedia candidate-query
    builder; this function only needs to be "good enough" for local FTS
    matching and as a fallback when the agent is disabled or fails.
    """
    title = resource.title_cn or resource.title_en
    if title and title.strip():
        return _finalize_search_title(title.strip())

    raw = getattr(resource, "title_raw", None) or ""
    if not raw.strip():
        return raw

    cleaned = _LEADING_BRACKET_PAIR_RE.sub("", raw)
    # Multi-language alt titles are separated by " / "; keep only the first
    # segment as the primary work name. Per-language variants for Wikipedia
    # search are derived separately by the candidate-query builder.
    cleaned = re.split(r"\s*/\s*", cleaned, maxsplit=1)[0]
    cleaned = _EPISODE_TAIL_RE.sub("", cleaned)
    cleaned = _SEASON_EPISODE_RE.sub("", cleaned)
    cleaned = _STRAY_SEASON_TOKEN_RE.sub("", cleaned)
    cleaned = _TRAILING_EPISODE_NUM_RE.sub("", cleaned)
    cleaned = _TRAILING_BRACKET_PAIR_RE.sub("", cleaned)
    cleaned = _finalize_search_title(cleaned)
    return cleaned or raw.strip()


# ---------------------------------------------------------------------------
# Poster caching
# ---------------------------------------------------------------------------

def _sniff_image_ext(content: bytes) -> str | None:
    """Actual image format from magic bytes (``svg`` for XML/SVG markup).

    The cached file's extension must come from the content, not the URL —
    image hosts (Wikimedia among them) serve SVG logos at extension-less or
    misleading paths, and SVG bytes stored as ``.jpg`` render as a broken
    image in browsers (StaticFiles sends ``image/jpeg`` by suffix).
    Returns ``None`` for unrecognized content.
    """
    if content[:3] == b"\xff\xd8\xff":
        return "jpg"
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    if content[:4] == b"GIF8":
        return "gif"
    head = content[:512].lstrip()
    if head[:5].lower() == b"<?xml" or head[:4].lower() == b"<svg":
        return "svg"
    return None


async def download_and_cache_poster(remote_url: str | None) -> str | None:
    """Download a poster image to the local cache directory.

    Filename is ``{sha256(url)[:16]}.{ext}`` where ``ext`` is sniffed from the
    downloaded bytes (:func:`_sniff_image_ext`), never from the URL. Returns
    the local URL path ``/posters/<filename>`` on success, or None on failure
    (including unrecognized/non-image content, which is not cached).
    Cache hits require an integrity receipt; legacy entries are re-fetched.
    All disk work and HTTP run off the event loop, with atomic file publication.
    Skips URLs that are already local (``/posters/...``).
    """
    if not remote_url:
        return None
    if remote_url.startswith("/posters/"):
        return remote_url
    if not (remote_url.startswith(("http://", "https://"))):
        return None
    if not settings.poster_cache_dir:
        return None

    def _download() -> bytes | None:
        try:
            # Wikimedia upload servers (upload.wikimedia.org) 403 requests
            # without a descriptive User-Agent; harmless for TMDB image hosts.
            ua = (
                f"{settings.app_name}/0.1.0 "
                f"(https://github.com/RobinQu/RSSRipple) metadata-agent"
            )
            with outbound_http.client(
                timeout=30, headers={"User-Agent": ua}
            ) as client:
                resp = client.get(remote_url)
                resp.raise_for_status()
                return resp.content
        except Exception as e:
            logger.warning("[poster] download failed %s: %s", remote_url[:80], e)
            return None

    from app.services.poster_cache import cache_poster

    return await asyncio.to_thread(
        cache_poster, Path(settings.poster_cache_dir), remote_url, _download, _sniff_image_ext,
    )


# ---------------------------------------------------------------------------
# Local DB matching
# ---------------------------------------------------------------------------

async def _match_work_by_title(
    db: AsyncSession, title: str, model: Any, search_fts: Any
) -> tuple[Any | None, int]:
    """Shared local-title matcher for series / movies / audio works.

    Exact ``title_cn``/``title_en`` lookup first, then FTS candidate retrieval
    plus bigram Dice similarity ranking. Each ``search_*_fts`` helper owns its
    bounded LIKE recall fallback, so this never performs a full-table scan.
    """
    if not title:
        return None, 0
    norm = normalize_title(title)
    if not norm:
        return None, 0

    # 1. Exact match on original title_cn/title_en (fast SQL index lookup)
    result = await db.execute(
        select(model).where(
            or_(
                model.title_cn == title,
                model.title_en == title,
            )
        )
    )
    work = result.scalars().first()
    if work:
        return work, 100

    # 2. FTS/LIKE candidate retrieval + similarity scoring
    candidate_ids = await search_fts(db, title, limit=30)
    if not candidate_ids:
        return None, 0
    result = await db.execute(select(model).where(model.id.in_(candidate_ids)))
    candidates = result.scalars().all()

    best = None
    best_score = 0
    for candidate in candidates:
        titles = [candidate.title_cn, candidate.title_en, *(candidate.aliases or [])]
        score = max((similarity_score(norm, t) for t in titles if t), default=0)
        if score > best_score:
            best_score = score
            best = candidate

    if best_score >= FUZZY_THRESHOLD:
        return best, best_score
    return None, 0


async def match_series_by_title(db: AsyncSession, title: str) -> tuple[TVSeries | None, int]:
    """Find best matching TVSeries in local DB. Returns (entity, score 0-100).

    Exact title lookup first, then FTS candidate retrieval + bigram Dice
    similarity ranking. ``search_series_fts`` itself falls back to a bounded,
    ranked ``search_text`` LIKE pre-filter when FTS recall is empty — no
    unbounded full-table scan here (a LIKE-empty result means no local
    candidate and the caller proceeds to the metadata-source layer).
    """
    return await _match_work_by_title(db, title, TVSeries, fts_service.search_series_fts)


async def match_movie_by_title(db: AsyncSession, title: str) -> tuple[Movie | None, int]:
    """Find best matching Movie in local DB. Returns (entity, score 0-100).

    Same retrieval contract as :func:`match_series_by_title` (exact lookup,
    then FTS candidates with a bounded LIKE recall fallback inside
    ``search_movie_fts`` — no full-table scan).
    """
    return await _match_work_by_title(db, title, Movie, fts_service.search_movie_fts)


async def find_local_work_for_entity(
    db: AsyncSession, data: dict, content_type: str | None
) -> TVSeries | Movie | None:
    """Local-first reuse for member-resolution upserts (F5).

    Before a franchise member / cluster title resolution upserts its matched
    entity, the local library gets the first claim: identity-bag reverse
    lookup, then normalized exact/fuzzy title match at the shared auto-link
    threshold. Two refusal guards keep same-IP siblings distinct:

    - same-source conflict: the candidate already carries a DIFFERENT id of
      the entity's registry source (First Stage vs Final Stage are both just
      "头文字D" once the Stage suffix is stripped — provably different
      Bangumi subjects, never one work);
    - number-token agreement: the scoring title pair must carry the same
      standalone numbers ("Extra Stage 2" vs "Extra Stage" differ).

    On a hit the entity's identity is ONLY bagged onto the existing row
    (creator-wins — the primary id is never grabbed) and no new row is
    created; the caller skips the full upsert. Returns None when nothing
    local qualifies.
    """
    raw_external_id = data.get("external_id")
    raw_source = data.get("external_source")
    work: TVSeries | Movie | None = None
    work_type = "movie" if content_type == "movie" else "series"
    if raw_external_id:
        work = await find_work_by_external_id(db, work_type, raw_source, raw_external_id)
    if work is None:
        titles = [
            t for t in (
                data.get("title_cn"),
                data.get("title_en"),
                data.get("original_title"),
                *(data.get("alt_titles") or []),
            ) if t
        ]
        matcher = match_movie_by_title if content_type == "movie" else match_series_by_title
        seen: set[str] = set()
        for title in titles:
            candidate, score = await matcher(db, title)
            if (
                candidate is not None
                and score >= AUTO_LINK_THRESHOLD
                and candidate.id not in seen
            ):
                seen.add(candidate.id)
                if await _has_conflicting_identity(
                    db, work_type, candidate, raw_source, raw_external_id
                ):
                    continue
                if not _titles_number_aligned(titles, candidate):
                    continue
                work = candidate
                break
    if work is None:
        return None
    if raw_external_id:
        added = await add_external_id(db, work_type, work.id, raw_source, raw_external_id)
        if added:
            logger.info(
                "[metadata] member resolution reused %s %s by local match; "
                "bagged %s:%s (primary id kept, creator-wins)",
                work_type, work.id, raw_source, raw_external_id,
            )
    else:
        logger.info(
            "[metadata] member resolution reused %s %s by local title match",
            work_type, work.id,
        )
    return work


def _seasonless_number_tokens(title: str | None) -> set[str]:
    """Standalone numbers of a title after season-marker stripping.

    "头文字D Extra Stage 2" → {"2"}; "头文字D 第二季" → set() (the season
    suffix is stripped first). Used to keep numbered siblings (Extra Stage
    vs Extra Stage 2) from fuzzy-merging.
    """
    if not title:
        return set()
    base = strip_season_from_title(title) or title
    return set(re.findall(r"\d+", normalize_title(base)))


def _titles_number_aligned(entity_titles: list[str], work: Any) -> bool:
    """Whether any entity/work title pair matches at the auto-link threshold
    AND carries identical number tokens."""
    work_titles = [
        t for t in (
            getattr(work, "title_cn", None),
            getattr(work, "title_en", None),
            getattr(work, "original_title", None),
            *(getattr(work, "aliases", None) or []),
        ) if t
    ]
    for entity_title in entity_titles:
        for work_title in work_titles:
            if similarity_score(entity_title, work_title) < AUTO_LINK_THRESHOLD:
                continue
            if _seasonless_number_tokens(entity_title) == _seasonless_number_tokens(work_title):
                return True
    return False


async def _has_conflicting_identity(
    db: AsyncSession,
    work_type: str,
    work: Any,
    source: str | None,
    external_id: str | None,
) -> bool:
    """Whether ``work`` provably is a DIFFERENT entry of ``source`` than the
    incoming identity (a different subject id of the same registry source in
    the primary column or the identity bag). Works carrying no id of that
    source at all never conflict — the incoming id is simply bagged.
    Wikipedia is exempt: different pageids are the same work's pages in
    different language editions (langlinks), converging via the collection
    bag — never proof of a different subject. So are series-level sources
    (tmdb/imdb on tv): a re-homed or manually corrected series id of a
    title-equal work still merges (identity is then repaired via the bag).
    Only entry-level ids (season/movie granularity: bangumi/mal/anilist/
    douban — one id = one season/entry) prove a different subject."""
    if not source or not external_id or source not in REGISTRY_SOURCES:
        return False
    content_type = "movie" if work_type == "movie" else "tv"
    if granularity_of(source, content_type) not in ("season", "movie"):
        return False

    def _base(identity: str | None) -> str | None:
        if not identity:
            return None
        split = split_season_identity(identity)
        return split[0] if split else identity

    incoming = {
        _base(external_id),
        _base(canonicalize_external_id(external_id, source, content_type)),
    } - {None}
    existing: set[str] = set()
    if work.external_source == source and work.external_id:
        existing.add(_base(work.external_id))
        existing.add(_base(canonicalize_external_id(work.external_id, source, content_type)))
    rows = (
        await db.execute(
            select(WorkExternalId.external_id).where(
                WorkExternalId.work_type == work_type,
                WorkExternalId.work_id == work.id,
                WorkExternalId.source == source,
            )
        )
    ).scalars().all()
    # A series-level incoming id and the member's synthetic per-season id
    # (``{series_id}#s{N}``) are the SAME identity — compare base forms.
    existing.update(_base(row) for row in rows)
    existing.discard(None)
    return bool(existing) and incoming.isdisjoint(existing)


async def match_audio_work_by_title(db: AsyncSession, title: str) -> tuple[AudioWork | None, int]:
    """Find best matching AudioWork in local DB. Returns (entity, score 0-100).

    Uses FTS5 trigram search for candidate retrieval, then bigram Dice
    similarity for precise ranking. Mirrors :func:`match_movie_by_title`.
    """
    return await _match_work_by_title(
        db, title, AudioWork, fts_service.search_audio_work_fts
    )


# ---------------------------------------------------------------------------
# Metadata search (delegates to UnifiedMetadataAgent)
# ---------------------------------------------------------------------------


async def search_metadata_via_llm(
    title: str,
    data_source_type: str | None = None,
    fallback_sources: list[str] | None = None,
    *,
    season_hint: int | None = None,
) -> list[dict]:
    """Search for metadata using the unified metadata agent.

    Delegates to ``UnifiedMetadataAgent.process_title_only()`` for title cleaning
    and metadata search via one selected source.
    Returns a list of candidate dicts (same shape as before) so callers work unchanged.

    ``season_hint`` is the season number of the work being refreshed; it keeps
    season-granular sources (bangumi) from matching the season-1 entry for a
    season>1 work.
    """
    from app.services.metadata_agent import get_agent

    try:
        logger.info(
            "[metadata] agent search start title=%r data_source_type=%s",
            title[:160], data_source_type,
        )
        result = await get_agent().process_title_only(
            title, data_source_type,
            fallback_sources=fallback_sources, season_hint=season_hint,
        )
    except Exception as e:
        logger.warning("[metadata] Agent search failed for %r: %s", title[:60], e)
        return []

    if not result.found:
        if result.ambiguous and result.ambiguous_candidates:
            return result.ambiguous_candidates
        return []

    candidates: list[dict] = []
    if result.matched_entity:
        # Propagate a work-level ambiguity flag onto the lead candidate so
        # callers (Layer-4 auto-link) can refuse to link a match the agent
        # itself was unsure about.
        lead = dict(result.matched_entity)
        if result.ambiguous:
            lead["ambiguous"] = True
        candidates.append(lead)
    if result.ambiguous and result.ambiguous_candidates:
        candidates.extend(result.ambiguous_candidates)

    logger.info(
        "[metadata] agent search done title=%r data_source_type=%s found=%s candidates=%d error=%s",
        title[:160],
        data_source_type,
        result.found,
        len(candidates),
        result.search_error,
    )
    return candidates


# ---------------------------------------------------------------------------
# Entity upsert helpers
# ---------------------------------------------------------------------------

def _parse_date(val: Any) -> date | None:
    if not val:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    # Try full date/time formats first so a YYYY-MM-DD string isn't interpreted as YYYY.
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            # %Y-%m-%d consumes 10 characters (4+2+2 + 2 dashes) even though the
            # format string itself is 8 characters. Use the full input slice.
            if len(s) >= len(fmt):
                candidate = s
                # If the string is longer than needed, take only a prefix of the
                # appropriate length for the format.
                candidate = s[:10] if fmt == "%Y-%m-%d" else s[:19]
                return datetime.strptime(candidate, fmt).date()
        except (ValueError, TypeError):
            continue
    # Year-only: 4-digit string that isn't a longer date
    try:
        if len(s) == 4 and s.isdigit():
            return date(int(s), 1, 1)
    except (ValueError, TypeError):
        pass
    return None


class MetadataIdentityConflictError(ValueError):
    """An entity's external identities resolve to different existing works."""


def _external_identity_pairs(data: dict) -> list[tuple[str | None, str | None]]:
    pairs = [(data.get("external_source"), data.get("external_id"))]
    pairs.extend(
        (alt.get("source"), alt.get("id"))
        for alt in data.get("alt_external_ids") or []
        if isinstance(alt, dict)
    )
    return list(dict.fromkeys(pairs))


async def _find_external_identity_owners(
    db: AsyncSession,
    model: type[TVSeries] | type[Movie],
    work_type: str,
    data: dict,
) -> dict[str, TVSeries | Movie]:
    owners: dict[str, TVSeries | Movie] = {}
    for raw_source, raw_external_id in _external_identity_pairs(data):
        canonical_id = canonicalize_external_id(
            raw_external_id, raw_source, data.get("content_type")
        )
        lookup_ids = {i for i in (canonical_id, raw_external_id) if i}
        if lookup_ids:
            stmt = select(model).where(_external_id_match(model.external_id, lookup_ids))
            lookup_sources = {s for s in (raw_source, "llm_search") if s}
            if lookup_sources:
                stmt = stmt.where(model.external_source.in_(lookup_sources))
            for owner in (await db.execute(stmt)).scalars().all():
                owners[owner.id] = owner
        owner = await find_work_by_external_id(db, work_type, raw_source, raw_external_id)
        if owner is not None:
            owners[owner.id] = owner
    return owners


async def _find_single_external_identity_owner(
    db: AsyncSession,
    model: type[TVSeries] | type[Movie],
    work_type: str,
    data: dict,
) -> TVSeries | Movie | None:
    owners = await _find_external_identity_owners(db, model, work_type, data)
    if len(owners) > 1:
        raise MetadataIdentityConflictError("External identities belong to different works")
    return next(iter(owners.values()), None)


async def find_series_by_external_id(db: AsyncSession, data: dict) -> TVSeries | None:
    """Look up a series through every primary and alternate external identity."""
    _qualify_incoming_wikipedia_id(data)
    return await _find_single_external_identity_owner(db, TVSeries, "series", data)


async def find_movie_by_external_id(db: AsyncSession, data: dict) -> Movie | None:
    """Look up a movie through every primary and alternate external identity."""
    _qualify_incoming_wikipedia_id(data)
    return await _find_single_external_identity_owner(db, Movie, "movie", data)


def _qualify_incoming_wikipedia_id(data: dict) -> str | None:
    """Upgrade a bare ``wikipedia:{pageid}`` to ``wikipedia:{lang}:{pageid}``.

    The lang is taken from the matched page's ``wikipedia_url`` host — this
    covers paths (ReAct, cache replays) where the finalize JSON carries the
    pageid but not the edition. Non-wikipedia / already-qualified / slug ids
    pass through unchanged.
    """
    raw = data.get("external_id")
    if raw and (data.get("external_source") or "").strip().lower() == "wikipedia":
        qualified = qualify_wikipedia_id(raw, wikipedia_url=data.get("wikipedia_url"))
        if qualified != raw:
            data["external_id"] = qualified
        return qualified
    return raw


async def resolve_wikipedia_slug_id(
    external_id: str | None, wikipedia_url: str | None = None
) -> str | None:
    """Resolve a slug-form wikipedia id (``wikipedia:Some_Title``) to the
    qualified numeric form via the MediaWiki API.

    Slug ids are page titles extracted from URLs; offline they never converge
    with the numeric ``wikipedia:{lang}:{pageid}`` forms of the same page.
    When online, one ``action=query&prop=info`` call per candidate edition
    (the URL's edition first, then zh/en/ja) pins the pageid. Returns
    ``wikipedia:{lang}:{pageid}``, or None for non-slug ids / resolution
    failure — best-effort, callers keep the slug row either way. The slug's
    original case is used for the lookup (bag canonicalization lowercases,
    but MediaWiki titles are case-sensitive beyond the first letter).
    """
    if not is_wikipedia_slug_id(external_id):
        return None
    slug = str(external_id).strip().split(":", 1)[1].strip()
    if not slug:
        return None
    langs = list(dict.fromkeys([wikipedia_url_lang(wikipedia_url) or "zh", "zh", "en", "ja"]))
    from app.services.metadata_wikipedia_client import _fetch_langlink_pageids

    resolved = await _fetch_langlink_pageids(dict.fromkeys(langs, slug))
    for lang in langs:
        pid = resolved.get(lang)
        if pid:
            return f"wikipedia:{lang}:{pid}"
    return None


def _external_id_match(column, lookup_ids: set[str]):
    """Column filter honoring both wikipedia id storage forms.

    A qualified incoming id also matches legacy bare ``wikipedia:{pid}``
    rows exactly; a bare incoming id additionally LIKE-matches any qualified
    ``wikipedia:{lang}:{pid}`` row (pageids are digits-only, so the LIKE
    pattern holds no user-controlled wildcards).
    """
    ids: set[str] = set()
    likes: list[str] = []
    for i in lookup_ids:
        keys, like = wikipedia_match_keys(i)
        ids.update(keys)
        if like:
            likes.append(like)
    conds = [column.in_(ids)]
    conds.extend(column.like(p) for p in likes)
    return or_(*conds)


def _merge_primary_external_id(existing: str | None, incoming: str) -> str:
    """Resolve the primary external_id when an upsert re-matches a work.

    Default: the incoming canonical form wins (migrates legacy id shapes).
    Exception: two wikipedia numeric ids with DIFFERENT pageids are the same
    work's pages in different language editions — flipping the primary
    between them on alternate upserts would destabilize the display link, so
    the creator's primary is kept (the incoming id still joins the identity
    bag). The same pageid upgrades the legacy bare form to the qualified one.

    A synthetic per-season primary (``{series_id}#s{N}``) keeps its season:
    a series-level or different-season incoming id never replaces it (the
    series-level id lives on the collection's bag instead).
    """
    ex_split = split_season_identity(existing)
    if ex_split is not None:
        in_split = split_season_identity(incoming)
        if in_split is None or in_split[1] != ex_split[1]:
            return existing
        return incoming
    ex_lang, ex_pid = parse_wikipedia_id(existing)
    in_lang, in_pid = parse_wikipedia_id(incoming)
    if ex_pid and in_pid:
        if ex_pid != in_pid:
            return existing
        return incoming if in_lang else existing
    return incoming


async def upsert_episodes(
    db: AsyncSession,
    series: TVSeries,
    episode_list: list[dict],
    *,
    entity_granularity: str = "series",
) -> int:
    """Idempotently upsert Episode rows from a parsed Wikipedia episode_list.

    Keyed by (series_id, season, episode); existing rows get their title /
    air_date refreshed (when the incoming value is non-null), missing rows
    are inserted. Additive only - extra rows (e.g. manually curated or from
    a source no longer listing them) are never deleted this phase. Returns
    the number of episode entries processed.

    Per-season model (作品单季化): an unsplit legacy row (multi-season
    ``seasons`` evidence on the inert columns) still absorbs every season's
    entries; a per-season work only takes its own season's entries from a
    series-level entity, and re-tags a season-granularity entity's entries to
    its ``season_number`` (a Bangumi subject IS one season; its entries may
    carry the resource's parsed marker or a default 1). For a per-season
    work, a list that does not start at episode 1 (continuation numbering
    from earlier seasons) is clamped to ``number_of_episodes`` +
    reconcile tolerance; lists starting at 1 are trusted whole.
    """
    items = [
        e for e in (episode_list or [])
        if e.get("season") is not None and e.get("episode") is not None
    ]
    if not items:
        return 0
    if not is_unsplit_legacy_series(series):
        # None-aware: season 0 (specials) is a legitimate work season and must
        # not be rewritten to 1 (Episode.season 恒等于作品的 season_number).
        season = getattr(series, "season_number", None)
        if season is None:
            season = 1
        if entity_granularity == "season":
            items = [{**e, "season": season} for e in items]
        else:
            items = [e for e in items if int(e["season"]) == season]
        # Continuation-numbering guard: a per-season work's Episode rows must
        # stay season-local. A list that starts at episode 1 is season-local
        # by construction and is trusted whole (even past a stale
        # ``number_of_episodes`` for still-airing shows); a list that does
        # NOT start at 1 (e.g. a Bangumi later-season subject continuing the
        # previous seasons' numbering) is clamped to the known episode count
        # (+ the usual airing-lag tolerance) instead of polluting the season
        # with absolute-across-seasons numbers.
        count = getattr(series, "number_of_episodes", None)
        if (
            items
            and isinstance(count, int)
            and not isinstance(count, bool)
            and count > 0
            and min(int(e["episode"]) for e in items) > 1
        ):
            ceiling = count + _RECONCILE_TOLERANCE
            kept = [e for e in items if int(e["episode"]) <= ceiling]
            dropped = len(items) - len(kept)
            if dropped:
                logger.warning(
                    "[upsert_episodes] dropped %d out-of-range episode entr%s for "
                    "series %s (season %s, count %s): looks like continuation "
                    "numbering (min episode %s)",
                    dropped, "y" if dropped == 1 else "ies",
                    series.id, season, count,
                    min(int(e["episode"]) for e in items),
                )
            items = kept
    if not items:
        return 0
    result = await db.execute(select(Episode).where(Episode.series_id == series.id))
    existing = {(r.season, r.episode): r for r in result.scalars().all()}
    for e in items:
        key = (int(e["season"]), int(e["episode"]))
        air_date = _parse_date(e.get("air_date"))
        row = existing.get(key)
        if row is None:
            db.add(Episode(
                series_id=series.id,
                season=key[0],
                episode=key[1],
                title=e.get("title"),
                air_date=air_date,
            ))
        else:
            if e.get("title"):
                row.title = e["title"]
            if air_date:
                row.air_date = air_date
    await db.flush()
    return len(items)


async def _bag_matched_entity_ids(
    db: AsyncSession, work_type: str, work_id: str, data: dict
) -> None:
    """P3: write every external id a matched_entity carries into the identity bag.

    The incoming primary id (``external_source``/``external_id``) plus any
    ``alt_external_ids: [{source, id}]`` (e.g. wikipedia langlink pageids) are
    bagged. The work's PRIMARY ``external_id`` column is never touched here —
    creator-wins; later-discovered ids only enter the bag. Non-registry
    sources (e.g. ``llm_search``) are skipped by ``add_external_id``.
    """
    await add_external_id(
        db, work_type, work_id, data.get("external_source"), data.get("external_id")
    )
    # Slug-form wikipedia ids never converge with pageid forms offline —
    # resolve the pageid via the MediaWiki API (best-effort) and bag it too.
    if (data.get("external_source") or "").strip().lower() == "wikipedia":
        resolved = await resolve_wikipedia_slug_id(
            data.get("external_id"), data.get("wikipedia_url") or data.get("url")
        )
        if resolved:
            await add_external_id(db, work_type, work_id, "wikipedia", resolved)
    for alt in data.get("alt_external_ids") or []:
        if not isinstance(alt, dict):
            continue
        await add_external_id(db, work_type, work_id, alt.get("source"), alt.get("id"))


# ---------------------------------------------------------------------------
# Per-season work upsert helpers (作品单季化 P3)
# ---------------------------------------------------------------------------


def _identity_granularity(
    raw_source: str | None, canonical_id: str | None
) -> tuple[str, str | None, int | None]:
    """Classify an incoming TV identity by registry granularity.

    Returns ``(granularity, series_level_id, synthetic_season)``:
    a synthetic ``{id}#s{N}`` form is a per-season identity wrapping a
    series-level id; otherwise the canonical registry prefix decides (a
    non-registry source — ``exa``/``llm_search``/``exa_web`` — defaults to
    ``"series"``: open-web pages are series-level in practice).
    """
    if canonical_id:
        split = split_season_identity(canonical_id)
        if split is not None:
            return "season", split[0], split[1]
        if ":" in canonical_id:
            prefix = canonical_id.split(":", 1)[0]
            gran = granularity_of(prefix, "tv")
            if gran is not None:
                # A season-granularity id IS the per-season identity — no
                # series-level id to derive a synthetic form from.
                if gran == "season":
                    return "season", None, None
                return "series", canonical_id, None
    gran = granularity_of(raw_source, "tv")
    if gran == "season":
        return "season", None, None
    return "series", canonical_id, None


def _has_unresolved_title_qualifier(data: dict) -> bool:
    """Whether an entity title carries a qualifier beyond known season
    markers — "頭文字D Final Stage" ("Final Stage" strips via the suffix
    table but maps to no number) or a bare trailing sequel number ("Initial
    D Battle Stage 2") — vs a true base entry ("頭文字D").

    A qualified-but-unmarked subject is ONE season of *some* series, but
    which season is genuinely unknowable from the title: defaulting it to
    season 1 would seize the collection's season-1 slot from the real first
    season (order-dependent). Such entities skip the single-season default
    and park on the collection for the Bangumi series graph to place
    deterministically.
    """
    from app.services.metadata_episode_reconcile import _trailing_sequel_number

    for t in (
        data.get("title_cn"),
        data.get("title_en"),
        data.get("original_title"),
    ):
        if not t:
            continue
        if normalize_title(t) != normalize_title(strip_season_from_title(t)):
            return True
        if _trailing_sequel_number(t) is not None:
            return True
    return False


def _title_season_from_entity(data: dict) -> int | None:
    """Season marker from the matched entity's own titles, if any.

    Direct suffixes (``第N季`` / ``Season N`` / ``S04``) are trusted as-is.
    Sequel-number forms (``X 3`` / ``無職転生Ⅲ``) are only trusted when the
    entity's own season structure confirms that season exists — a trailing
    number alone is too ambiguous (年份 / 标题本身含数字).
    """
    titles = [
        t for t in (
            data.get("title_cn"),
            data.get("title_en"),
            data.get("original_title"),
            *(data.get("alt_titles") or []),
        ) if t
    ]
    for t in titles:
        n = season_from_title(t)
        if n is not None:
            return n
    from app.services.metadata_episode_reconcile import _trailing_sequel_number

    available = {
        s["season_number"]
        for s in data.get("seasons") or []
        if isinstance(s, dict) and isinstance(s.get("season_number"), int)
    }
    if not available:
        count = data.get("number_of_seasons")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 1:
            available = set(range(1, count + 1))
    if not available:
        return None
    candidates = {_trailing_sequel_number(t) for t in titles} - {None}
    if len(candidates) == 1:
        n = next(iter(candidates))
        if n in available:
            return n
    return None


def _season_entry(data: dict, season: int | None) -> dict | None:
    """The entity's ``seasons`` entry for one season number, if present."""
    if season is None:
        return None
    for s in data.get("seasons") or []:
        if isinstance(s, dict) and s.get("season_number") == season:
            return s
    return None


def _season_episode_subset(data: dict, season: int | None) -> list[dict]:
    """The entity's ``episode_list`` entries belonging to one season."""
    if season is None:
        return []
    return [
        e
        for e in data.get("episode_list") or []
        if isinstance(e, dict) and e.get("season") == season
    ]


def _work_episode_count(data: dict, season: int, granularity: str) -> int | None:
    """Season-scoped episode count for a per-season work.

    Never the series total: season-granularity entities (bangumi …) carry the
    season's own count; series-level entities contribute the season's
    ``seasons`` entry / ``episode_list`` subset; a verified single-season
    entity's total is the season count by definition.
    """
    if granularity == "season":
        return data.get("number_of_episodes")
    entry = _season_entry(data, season)
    if entry and isinstance(entry.get("episode_count"), int):
        return entry["episode_count"]
    subset = _season_episode_subset(data, season)
    if subset:
        return len(subset)
    if verified_season_count(data) == 1:
        return data.get("number_of_episodes")
    return None


def _work_start_date(data: dict, season: int, granularity: str):
    """Season premiere: the parent entry's per-season data, else None."""
    if granularity == "season":
        return _parse_date(data.get("start_date"))
    entry = _season_entry(data, season)
    if entry:
        d = _parse_date(entry.get("air_date"))
        if d:
            return d
    dates = sorted(
        e["air_date"] for e in _season_episode_subset(data, season) if e.get("air_date")
    )
    if dates:
        return _parse_date(dates[0])
    if season == 1 or verified_season_count(data) == 1:
        return _parse_date(data.get("start_date"))
    return None


def _work_end_date(data: dict, season: int, granularity: str):
    """Season finale: per-season evidence only (series end-date is S-last's)."""
    if granularity == "season":
        return _parse_date(data.get("end_date"))
    entry = _season_entry(data, season)
    if entry:
        d = _parse_date(entry.get("end_date"))
        if d:
            return d
    dates = sorted(
        e["air_date"] for e in _season_episode_subset(data, season) if e.get("air_date")
    )
    if dates:
        return _parse_date(dates[-1])
    if verified_season_count(data) == 1:
        return _parse_date(data.get("end_date"))
    return None


async def _collection_members(db: AsyncSession, collection_id: str) -> list[TVSeries]:
    """Season works of a collection, ordered by season number."""
    return list(
        (
            await db.execute(
                select(TVSeries)
                .where(TVSeries.collection_id == collection_id)
                .order_by(TVSeries.season_number, TVSeries.created_at)
            )
        )
        .scalars()
        .all()
    )


async def _collection_fallback_start_date(
    db: AsyncSession, collection_id: str, exclude_series_id: str | None
) -> date | None:
    """Earliest premiere among the collection's NON-specials members.

    Fallback for season works whose own start_date cannot be derived from any
    source (season-0 specials never carry one): they borrow the earliest
    start_date of the collection's regular seasons (season_number != 0).
    ``exclude_series_id`` keeps a work from borrowing from itself.
    """
    members = await _collection_members(db, collection_id)
    dates = [
        m.start_date
        for m in members
        if m.season_number != 0 and m.id != exclude_series_id and m.start_date
    ]
    return min(dates) if dates else None


async def _find_collection_by_titles(
    db: AsyncSession, titles: list[str]
) -> WorkCollection | None:
    """Two-level title fallback, level 1: base title → collection match.

    Normalized comparison over the collection's titles and aliases (same
    Python-side scan pattern as the franchise-pack get-or-create — the
    collection table is small).

    Several collections can match at once — e.g. the qualified-name shell
    ("头文字D Final Stage", created to reserve an unmarked qualifier title)
    and the populated main IP collection both carry the base title. An
    unordered SELECT returns them in backend-dependent row order (Turso rowid
    vs PostgreSQL heap), which once shipped a Fifth Stage work into the Final
    Stage shell on PG while Turso picked the main collection. Rule: an empty
    reservation shell never steals a title match from a populated collection
    — prefer the match with the most member works, then the oldest row, then
    id, so the choice is deterministic across backends.
    """
    norms = {n for t in titles if t for n in [normalize_title(t)] if n}
    if not norms:
        return None
    rows = (await db.execute(select(WorkCollection))).scalars().all()
    matches = []
    for coll in rows:
        candidates = [coll.title_cn, coll.title_en, *(coll.aliases or [])]
        if any(normalize_title(c) in norms for c in candidates if c):
            matches.append(coll)
    if len(matches) <= 1:
        return matches[0] if matches else None
    match_ids = [c.id for c in matches]
    series_counts = dict((await db.execute(
        select(TVSeries.collection_id, func.count())
        .where(TVSeries.collection_id.in_(match_ids))
        .group_by(TVSeries.collection_id)
    )).all())
    movie_counts = dict((await db.execute(
        select(Movie.collection_id, func.count())
        .where(Movie.collection_id.in_(match_ids))
        .group_by(Movie.collection_id)
    )).all())
    matches.sort(key=lambda c: (
        -(series_counts.get(c.id, 0) + movie_counts.get(c.id, 0)),
        str(c.created_at or ""),
        c.id,
    ))
    return matches[0]


def _merge_collection_aliases(collection: WorkCollection, data: dict) -> None:
    """Merge a matched entity's titles (raw + base forms) into collection aliases."""
    if field_manually_edited(collection, "aliases"):
        return
    existing = {
        t for t in [collection.title_cn, collection.title_en, *(collection.aliases or [])] if t
    }
    new_aliases = list(collection.aliases or [])
    for t in (
        data.get("title_cn"),
        data.get("title_en"),
        data.get("original_title"),
        *(data.get("alt_titles") or []),
    ):
        for cand in (t, strip_season_from_title(t)):
            if cand and cand not in existing and cand not in new_aliases:
                new_aliases.append(cand)
                existing.add(cand)
    collection.aliases = new_aliases or None


async def _apply_collection_poster(collection: WorkCollection, data: dict) -> None:
    """Cache a matched entity's remote poster onto an existing collection.

    Collections are display-only grouping rows. Keep the same failure policy
    as work posters: fall back to the remote URL and let the backfill/sweep
    retry. Never overwrite a user-edited or already-local poster.
    """
    if field_manually_edited(collection, "poster_url"):
        return
    remote_poster = data.get("poster_url")
    if not remote_poster or (collection.poster_url or "").startswith("/posters/"):
        return
    local_url = await download_and_cache_poster(remote_poster)
    collection.poster_url = local_url or remote_poster


def _series_collection_title(
    data: dict, *, preserve_full_title: bool = False
) -> str:
    """Collection title produced by ``_create_series_collection``.

    Kept as one helper so the creation claim key is computed from exactly the
    title the row will carry.
    """
    raw_cn = data.get("title_cn")
    raw_en = data.get("title_en") or data.get("original_title")
    base_cn = strip_season_from_title(raw_cn)
    base_en = strip_season_from_title(raw_en)
    if preserve_full_title:
        base_cn = raw_cn or base_cn
        base_en = raw_en or base_en
    return (base_cn or base_en or data.get("original_title") or "未命名系列")[:512]


def _collection_claim_matches(collection: WorkCollection, claim_title: str) -> bool:
    """Whether a claimed collection still owns the claim's normalized title."""
    normalized = normalize_title(claim_title)
    if not normalized:
        return True
    candidates = [
        collection.title_cn,
        collection.title_en,
        *(collection.aliases or []),
    ]
    return any(
        normalize_title(candidate) == normalized
        for candidate in candidates
        if candidate
    )


async def _find_existing_series_collection(
    db: AsyncSession, data: dict
) -> WorkCollection | None:
    """Collection identity-bag lookup, then the two-level title fallback."""
    raw_external_id = data.get("external_id")
    raw_source = data.get("external_source")
    canonical_id = canonicalize_external_id(
        raw_external_id, raw_source, data.get("content_type")
    )
    if canonical_id:
        granularity, series_level_id, _ = _identity_granularity(
            raw_source, canonical_id
        )
        if granularity != "season" and series_level_id:
            collection = await find_work_by_external_id(
                db, "collection", raw_source, raw_external_id
            )
            if collection is not None:
                return collection
    titles = [
        title for title in (
            data.get("title_cn"),
            data.get("title_en"),
            data.get("original_title"),
            *(data.get("alt_titles") or []),
        )
        if title
    ]
    return await _find_collection_by_titles(db, titles)


async def _create_series_collection(
    db: AsyncSession,
    data: dict,
    *,
    preserve_full_title: bool = False,
    collection_id: str | None = None,
) -> WorkCollection:
    """Create the shell collection for a freshly-matched series-level entity.

    ``preserve_full_title`` keeps the qualified entity title ("頭文字D Final
    Stage") as the collection name instead of the season-stripped base — a
    qualified-but-unmarked subject must not squat on the base IP name
    ("頭文字D"), which the real first season's collection needs for the
    two-level title fallback.
    """
    raw_cn = data.get("title_cn")
    raw_en = data.get("title_en") or data.get("original_title")
    base_cn = strip_season_from_title(raw_cn)
    base_en = strip_season_from_title(raw_en)
    if preserve_full_title:
        base_cn = raw_cn or base_cn
        base_en = raw_en or base_en
    aliases: list[str] = []
    for t in (
        raw_cn,
        raw_en,
        data.get("original_title"),
        base_cn,
        base_en,
        *(data.get("alt_titles") or []),
    ):
        if t and t not in aliases:
            aliases.append(t)
    remote_poster = data.get("poster_url")
    local_poster = await download_and_cache_poster(remote_poster)
    collection = WorkCollection(
        id=collection_id or str(uuid.uuid4()),
        title_cn=_series_collection_title(
            data, preserve_full_title=preserve_full_title
        ),
        title_en=base_en,
        aliases=aliases or None,
        external_id=None,
        external_source="series_group",
        poster_url=local_poster or remote_poster,
        description=data.get("description"),
    )
    db.add(collection)
    await db.flush()
    return collection


async def _get_or_create_series_collection(
    db: AsyncSession,
    data: dict,
    *,
    preserve_full_title: bool = False,
) -> tuple[WorkCollection, bool]:
    """Find or claim-create the auto collection for one matched series entity.

    Returns ``(collection, created)``. The claim closes the cross-process
    race where two metadata workers both miss each other's uncommitted
    collection: the first transaction claims the normalized title and creates
    the row, later transactions reuse the committed claim target.

    The claim row is inserted in the same transaction as the collection, so a
    failed metadata savepoint rolls both back. Stale claims (collection
    deleted/absorbed) are dropped and retried.
    """
    existing = await _find_existing_series_collection(db, data)
    if existing is not None:
        return existing, False

    claim_title = _series_collection_title(
        data, preserve_full_title=preserve_full_title
    )
    claim_key = (
        None
        if claim_title == "未命名系列"
        else collection_claim_key(claim_title)
    )
    if claim_key is None:
        # No usable normalized title: keep the legacy claim-free path.
        collection = await _create_series_collection(
            db, data, preserve_full_title=preserve_full_title
        )
        return collection, True

    for _attempt in range(3):
        collection_id = str(uuid.uuid4())
        if await claim_work_creation(
            db,
            claim_key=claim_key,
            work_type="collection",
            work_id=collection_id,
        ):
            # Rolling upgrades may still have an old worker that created an
            # unclaimed shell between our first lookup and the claim. Re-check
            # before inserting; release the claim back when we reuse it.
            existing = await _find_existing_series_collection(db, data)
            if existing is not None:
                await release_work_creation_claim(db, claim_key)
                await db.flush()
                return existing, False
            collection = await _create_series_collection(
                db,
                data,
                preserve_full_title=preserve_full_title,
                collection_id=collection_id,
            )
            return collection, True

        claim = await get_work_creation_claim(db, claim_key)
        if claim is not None:
            collection = await db.get(
                WorkCollection, claim.work_id, populate_existing=True
            )
            if collection is not None and _collection_claim_matches(
                collection, claim_title
            ):
                return collection, False
            # The target was deleted/absorbed or renamed away: release the
            # stale claim and try to claim again.
            await release_work_creation_claim(db, claim_key)
            await db.flush()

        existing = await _find_existing_series_collection(db, data)
        if existing is not None:
            return existing, False

    logger.warning(
        "[metadata] collection claim %r kept changing; creating without "
        "claim (title=%r)", claim_key, claim_title,
    )
    collection = await _create_series_collection(
        db, data, preserve_full_title=preserve_full_title
    )
    return collection, True


async def _bag_entity_ids_by_granularity(
    db: AsyncSession,
    *,
    work: TVSeries | None,
    collection: WorkCollection | None,
    data: dict,
    series_level_id: str | None,
) -> None:
    """Bag every id a matched entity carries at its registry granularity.

    Season-granularity ids (bangumi/mal/anilist/douban + synthetic
    ``{id}#s{N}``) go to the season work's bag; series-level ids
    (wikipedia/tmdb/imdb) go to the COLLECTION's bag. The season work
    additionally bags the synthetic ``{series_level_id}#s{season_number}``
    identity so a repeat match of the same series+season hits the bag
    directly. ``work=None`` (season-indeterminate parking) bags only the
    collection-level ids.
    """
    pairs = [(data.get("external_source"), data.get("external_id"))]
    pairs.extend(
        (alt.get("source"), alt.get("id"))
        for alt in data.get("alt_external_ids") or []
        if isinstance(alt, dict)
    )
    # Slug-form wikipedia ids never converge with pageid forms offline —
    # resolve the pageid via the MediaWiki API (best-effort) and bag it too.
    if (data.get("external_source") or "").strip().lower() == "wikipedia":
        resolved = await resolve_wikipedia_slug_id(
            data.get("external_id"), data.get("wikipedia_url") or data.get("url")
        )
        if resolved:
            pairs.append(("wikipedia", resolved))
    for source, eid in pairs:
        canon = canonicalize_external_id(eid, source)
        if not canon:
            continue
        if split_season_identity(canon) is not None:
            gran = "season"
        else:
            prefix = canon.split(":", 1)[0] if ":" in canon else None
            gran = granularity_of(prefix, "tv") or granularity_of(source, "tv") or "series"
        if gran == "season" or collection is None:
            if work is not None:
                await add_external_id(db, "series", work.id, source, eid)
        else:
            await add_external_id(db, "collection", collection.id, source, eid)
    if work is not None and collection is not None and series_level_id:
        prefix = series_level_id.split(":", 1)[0] if ":" in series_level_id else None
        if prefix in REGISTRY_SOURCES:
            await add_external_id(
                db,
                "series",
                work.id,
                prefix,
                make_season_identity(series_level_id, work.season_number),
            )


async def _update_series_from_entity(
    db: AsyncSession,
    series: TVSeries,
    data: dict,
    *,
    raw_source: str | None,
    canonical_id: str | None,
    granularity: str,
) -> None:
    """Apply a matched entity onto an existing TVSeries work.

    Same field semantics as the pre-split upsert (manual-edit protection,
    creator-wins primary, alias merge, poster caching, genre clamp,
    ``apply_is_anime``) with the per-season changes: the inert-orphan
    ``seasons``/``number_of_seasons`` columns are never written, and
    ``number_of_episodes``/``start_date``/``end_date``/``episode_list`` are
    season-scoped for per-season works (legacy unsplit rows keep the old
    series-total semantics until the season-split migration).
    """
    # Migrate legacy/inconsistent identifiers to the canonical form so the
    # next upsert converges even faster. Wikipedia primaries are the
    # exception: different pageids are per-edition pages of the same work,
    # so the creator's primary is kept (incoming ids join the bag).
    if canonical_id and not field_manually_edited(series, "external_id"):
        series.external_id = _merge_primary_external_id(series.external_id, canonical_id)
    if raw_source and raw_source != "llm_search" and not field_manually_edited(series, "external_source"):
        series.external_source = raw_source
    if not series.wikipedia_url and data.get("wikipedia_url"):
        series.wikipedia_url = data["wikipedia_url"]
    if not field_manually_edited(series, "description"):
        series.description = data.get("description") or series.description
    if not field_manually_edited(series, "rating") and data.get("rating") is not None:
        series.rating = data.get("rating")
    if not field_manually_edited(series, "original_title"):
        series.original_title = data.get("original_title") or series.original_title
    if not field_manually_edited(series, "status"):
        series.status = data.get("status") or series.status
    if is_unsplit_legacy_series(series):
        # Legacy series-level row: keep the pre-split series-total semantics.
        episode_count = data.get("number_of_episodes")
        start = _parse_date(data.get("start_date"))
        end = _parse_date(data.get("end_date"))
    else:
        episode_count = _work_episode_count(data, series.season_number, granularity)
        start = _work_start_date(data, series.season_number, granularity)
        end = _work_end_date(data, series.season_number, granularity)
    if episode_count is not None and not field_manually_edited(series, "number_of_episodes"):
        series.number_of_episodes = episode_count
    if not field_manually_edited(series, "start_date"):
        if start:
            series.start_date = start
        elif series.start_date is None and series.collection_id:
            # No season date of its own (specials never carry one) — borrow
            # the earliest premiere of the collection's regular seasons.
            fallback = await _collection_fallback_start_date(
                db, series.collection_id, series.id
            )
            if fallback:
                series.start_date = fallback
    if not field_manually_edited(series, "end_date") and end:
        series.end_date = end
    if not field_manually_edited(series, "genre"):
        genres = normalize_genres(data.get("genre"))
        if genres:
            series.genre = genres
    if not field_manually_edited(series, "title_cn") and data.get("title_cn"):
        series.title_cn = series.title_cn or strip_season_from_title(data.get("title_cn"))
    if not field_manually_edited(series, "title_en") and data.get("title_en"):
        series.title_en = series.title_en or strip_season_from_title(data.get("title_en"))

    if not field_manually_edited(series, "aliases"):
        existing_titles = {t for t in [series.title_cn, series.title_en, *(series.aliases or [])] if t}
        new_aliases = list(series.aliases or [])
        for t in (
            data.get("title_cn"),
            data.get("title_en"),
            data.get("original_title"),
            *(data.get("alt_titles") or []),
        ):
            if t and t not in existing_titles and t not in new_aliases:
                new_aliases.append(t)
                existing_titles.add(t)
        series.aliases = new_aliases or None

    if not field_manually_edited(series, "poster_url"):
        remote_poster = data.get("poster_url")
        if remote_poster and not (series.poster_url or "").startswith("/posters/"):
            local_url = await download_and_cache_poster(remote_poster)
            series.poster_url = local_url or remote_poster
    if not field_manually_edited(series, "content_type"):
        series.content_type = "tv"
    apply_is_anime(series, data)
    if data.get("episode_list"):
        await upsert_episodes(db, series, data["episode_list"], entity_granularity=granularity)


async def _create_season_work(
    db: AsyncSession,
    data: dict,
    collection: WorkCollection,
    season: int,
    *,
    raw_source: str | None,
    raw_external_id: str | None,
    canonical_id: str | None,
    granularity: str,
    series_level_id: str | None,
    preserve_full_title: bool = False,
) -> TVSeries:
    """Lazily create the per-season work for one collection member.

    Only the season the match asked for is materialized. Titles keep the
    base (season-stripped) convention with the season-qualified variants in
    ``aliases``; ``preserve_full_title`` (qualified-but-unmarked subjects
    like "頭文字D Final Stage") keeps the qualified title so the bare base
    name stays exclusive to the real first season's work — otherwise the
    work-title fallback would merge the true base entry into this row. The
    primary id is the season-granularity canonical id or — for series-level
    entities — the synthetic ``{series_id}#s{N}`` identity
    (when the id has a registry prefix; unregistry-shaped ids stay as-is).
    """
    remote_poster = data.get("poster_url")
    local_url = await download_and_cache_poster(remote_poster)
    raw_cn = data.get("title_cn")
    raw_en = data.get("title_en") or data.get("original_title")
    title_cn = strip_season_from_title(raw_cn)
    title_en = strip_season_from_title(raw_en)
    if preserve_full_title:
        title_cn = raw_cn or title_cn
        title_en = raw_en or title_en
    aliases: list[str] = []
    # Keep the original (season-suffixed) forms as aliases too, so resources
    # whose title still carries the season can still match via the title index.
    # alt_titles carries the cross-language Wikipedia page titles.
    for t in (
        raw_cn,
        raw_en,
        data.get("original_title"),
        title_cn,
        title_en,
        *(data.get("alt_titles") or []),
    ):
        if t and t not in aliases:
            aliases.append(t)
    if granularity == "season":
        primary_id = canonical_id or raw_external_id
    elif (
        series_level_id
        and ":" in series_level_id
        and series_level_id.split(":", 1)[0] in REGISTRY_SOURCES
    ):
        primary_id = make_season_identity(series_level_id, season)
    else:
        primary_id = canonical_id or raw_external_id
    start = _work_start_date(data, season, granularity)
    if start is None:
        # No season date of its own (specials never carry one) — borrow the
        # earliest premiere of the collection's regular seasons.
        start = await _collection_fallback_start_date(db, collection.id, None)
    work = TVSeries(
        title_cn=title_cn,
        title_en=title_en,
        original_title=data.get("original_title"),
        aliases=aliases or None,
        external_id=primary_id,
        external_source=data.get("external_source", "llm_search"),
        wikipedia_url=data.get("wikipedia_url"),
        description=data.get("description"),
        poster_url=local_url or remote_poster,
        rating=data.get("rating"),
        genre=normalize_genres(data.get("genre")),
        status=data.get("status"),
        number_of_episodes=_work_episode_count(data, season, granularity),
        start_date=start,
        end_date=_work_end_date(data, season, granularity),
        content_type="tv",
        season_number=season,
        collection_id=collection.id,
    )
    apply_is_anime(work, data)
    db.add(work)
    await db.flush()
    if data.get("episode_list"):
        await upsert_episodes(db, work, data["episode_list"], entity_granularity=granularity)
    await _bag_entity_ids_by_granularity(
        db, work=work, collection=collection, data=data, series_level_id=series_level_id,
    )
    return work


class MetadataTargetMismatchError(ValueError):
    """An automatic candidate would change an explicitly selected work."""


def _require_series_target(expected_id: str | None, work: TVSeries | None) -> None:
    if expected_id is not None and (work is None or work.id != expected_id):
        raise MetadataTargetMismatchError("Metadata candidate conflicts with selected season work")


async def _resolve_collection_member(
    db: AsyncSession,
    data: dict,
    collection: WorkCollection,
    season: int | None,
    *,
    raw_source: str | None,
    canonical_id: str | None,
    granularity: str,
    series_level_id: str | None,
    expected_series_id: str | None = None,
    preserve_full_title: bool = False,
) -> TVSeries | None:
    """Resolve an evidenced season; collection size never determines a season.

    An explicit manual target can supply its own season identity. Otherwise
    unknown-season candidates keep their identity on the collection.
    """
    # Serialize member discovery and lazy creation on the existing parent.
    # Refresh after waiting so a second matcher sees the first transaction's
    # member instead of failing the collection/season unique constraint.
    await db.refresh(collection, with_for_update=True)
    members = await _collection_members(db, collection.id)
    if expected_series_id is not None:
        selected = next((m for m in members if m.id == expected_series_id
                         and (season is None or m.season_number == season)), None)
        if season is None and _has_unresolved_title_qualifier(data):
            selected = None
        _require_series_target(expected_series_id, selected)
        if await _has_conflicting_identity(db, "series", selected, raw_source, data.get("external_id")):
            raise MetadataTargetMismatchError("Metadata identity conflicts with selected season work")
        season = selected.season_number
    _merge_collection_aliases(collection, data)
    await _apply_collection_poster(collection, data)
    work: TVSeries | None = None
    if season is None:
        await _bag_entity_ids_by_granularity(
            db, work=None, collection=collection, data=data,
            series_level_id=series_level_id,
        )
        return None
    if work is None:
        work = next((m for m in members if m.season_number == season), None)
    if work is not None and await _has_conflicting_identity(
        db, "series", work, raw_source, data.get("external_id")
    ):
        # The season slot's member provably is a DIFFERENT subject of the
        # same source (e.g. a no-marker "Final Stage" defaulted onto the
        # season-1 slot that "First Stage" owns) — merging would bag the
        # incoming identity onto the wrong work. Park the ids on the
        # collection instead; the Bangumi series graph assigns the correct
        # season deterministically.
        logger.warning(
            "[metadata] collection %s season-%s member %s carries a conflicting "
            "%s identity; incoming %s parked on the collection, not merged",
            collection.id, season, work.id, raw_source, data.get("external_id"),
        )
        await _bag_entity_ids_by_granularity(
            db, work=None, collection=collection, data=data,
            series_level_id=series_level_id,
        )
        return None
    if work is None:
        return await _create_season_work(
            db, data, collection, season,
            raw_source=raw_source,
            raw_external_id=data.get("external_id"),
            canonical_id=canonical_id,
            granularity=granularity,
            series_level_id=series_level_id,
            preserve_full_title=preserve_full_title,
        )
    await _update_series_from_entity(
        db, work, data,
        raw_source=raw_source, canonical_id=canonical_id, granularity=granularity,
    )
    await _bag_entity_ids_by_granularity(
        db, work=work, collection=collection, data=data, series_level_id=series_level_id,
    )
    return work


async def create_or_update_series_from_external(
    db: AsyncSession, data: dict, *, season_hint: int | None = None,
    season_ambiguous: bool = False,
    expected_series_id: str | None = None,
) -> TVSeries | None:
    """Upsert a per-season TVSeries work from a matched entity (作品单季化 P3).

    Lookup order:
      1. Per-season identity (synthetic ``{id}#s{N}`` or a season-granularity
         source id: bangumi/mal/anilist/douban) → work identity bag.
      2. Series-level identity (wikipedia/tmdb/imdb) → COLLECTION identity
         bag → member selection by ``(collection_id, season_number)``; a
         missing member is lazily created from the entity's per-season data
         (``seasons``/``episode_list``). Seasons the match did not ask for
         are never materialized.
      3. Legacy compat: ids still bagged on / listed as the primary of a
         pre-split TVSeries row converge on that row unchanged (the
         season-split migration re-homes them).
      4. Two-level title fallback: base title (season-stripped) → collection
         (normalized titles + aliases) → member by season; then a
         season-aware work-title match (a season-known match never lands on
         a different season's work — the pre-split fallback's bug); only
         when both miss, create a fresh collection + season work.

    The target season comes from ``season_hint`` (resource parse context),
    then a synthetic id's ``#s{N}``, then a season marker in the entity
    titles, then verified single-season entity evidence. When the identity /
    title resolves to a collection whose season cannot be determined, the
    ids are bagged on the collection and None is returned — the caller parks
    the resource on the collection for Channel confirmation (挂合集待确认)
    instead of guessing a season.

    ``season_ambiguous`` preserves a rejected model inference through this
    boundary: unresolved entities park even if a legacy default could select S1.

    On every successful upsert the incoming id(s) are written into the bag
    at their registry granularity; the primary column keeps its creator-wins
    semantics.
    """
    raw_external_id = _qualify_incoming_wikipedia_id(data)
    raw_source = data.get("external_source")
    content_type = data.get("content_type")
    canonical_id = canonicalize_external_id(raw_external_id, raw_source, content_type)
    granularity, series_level_id, synth_season = _identity_granularity(
        raw_source, canonical_id
    )

    # None-aware chain: season 0 (specials/OVA works) is a legitimate hint and
    # must survive — a truthiness chain would silently re-derive it.
    if season_hint is not None:
        season = season_hint
    elif synth_season is not None:
        season = synth_season
    else:
        season = _title_season_from_entity(data)
    # Single-season-entry evidence proves the subject is ONE season, not WHICH
    # one: a qualified-but-unmarked title ("頭文字D Final Stage") must not
    # default onto season 1 and seize the real first season's slot — it stays
    # unpinned (parked on the collection / fresh shell).
    if (
        season is None
        and verified_season_count(data) == 1
        and not _has_unresolved_title_qualifier(data)
    ):
        season = 1

    # An explicitly rejected model season must not be resurrected by legacy
    # single-member/title/fresh-work defaults further below. A real parsed or
    # entity season above can still resolve ambiguity without guessing.
    if season is None and season_ambiguous:
        _require_series_target(expected_series_id, None)
        collection, _created = await _get_or_create_series_collection(
            db,
            data,
            preserve_full_title=_has_unresolved_title_qualifier(data),
        )
        await _bag_entity_ids_by_granularity(
            db, work=None, collection=collection, data=data,
            series_level_id=series_level_id,
        )
        return None

    # (1) Per-season identity → work identity bag.
    series: TVSeries | None = None
    if canonical_id and granularity == "season":
        series = await find_work_by_external_id(db, "series", raw_source, raw_external_id)

    # (2) Series-level identity → collection bag → member selection; falling
    # that, the synthetic per-season identity may already be bagged on a work
    # (repeat match of the same series+season).
    if series is None and granularity != "season" and series_level_id:
        collection = await find_work_by_external_id(
            db, "collection", raw_source, raw_external_id
        )
        if collection is not None:
            return await _resolve_collection_member(
                db, data, collection, season,
                raw_source=raw_source, canonical_id=canonical_id,
                granularity=granularity, series_level_id=series_level_id,
                expected_series_id=expected_series_id,
            )
        if season is not None:
            series = await find_work_by_external_id(
                db, "series", raw_source, make_season_identity(series_level_id, season)
            )

    # (3) Legacy compat: canonical + raw id shapes against the TVSeries
    # primary column (and ids bagged on pre-split rows). ``llm_search`` is a
    # legacy source label kept for compatibility.
    lookup_ids = {i for i in (canonical_id, series_level_id, raw_external_id) if i}
    lookup_sources = {s for s in (raw_source, "llm_search") if s}

    if series is None and lookup_ids:
        stmt = select(TVSeries).where(_external_id_match(TVSeries.external_id, lookup_ids))
        if lookup_sources:
            stmt = stmt.where(TVSeries.external_source.in_(lookup_sources))
        result = await db.execute(stmt)
        series = result.scalars().first()

    if series is not None:
        _require_series_target(expected_series_id, series)
        await _update_series_from_entity(
            db, series, data,
            raw_source=raw_source, canonical_id=canonical_id, granularity=granularity,
        )
        coll = (
            await db.get(WorkCollection, series.collection_id)
            if series.collection_id
            else None
        )
        await _bag_entity_ids_by_granularity(
            db, work=series, collection=coll, data=data, series_level_id=series_level_id,
        )
        return series

    # (4) Two-level title fallback: base (season-stripped) titles match a
    # collection first, then — season-aware — individual works.
    raw_candidates = [
        t for t in (
            data.get("title_cn"),
            data.get("title_en"),
            data.get("original_title"),
            # Cross-language page titles from Wikipedia langlinks - the
            # same work's zh/en pages must converge on one row.
            *(data.get("alt_titles") or []),
        ) if t
    ]
    base_titles = list({
        b for c in raw_candidates for b in [strip_season_from_title(c)] if b
    })
    collection = await _find_collection_by_titles(db, [*base_titles, *raw_candidates])
    if collection is not None:
        return await _resolve_collection_member(
            db, data, collection, season,
            raw_source=raw_source, canonical_id=canonical_id,
            granularity=granularity, series_level_id=series_level_id,
            expected_series_id=expected_series_id,
        )

    title_candidates = list({
        t for c in raw_candidates for t in (c, strip_season_from_title(c)) if t
    })
    candidates: list[TVSeries] = []
    if title_candidates:
        title_result = await db.execute(
            select(TVSeries)
            .where(
                or_(
                    TVSeries.title_cn.in_(title_candidates),
                    TVSeries.title_en.in_(title_candidates),
                    TVSeries.original_title.in_(title_candidates),
                )
            )
            .order_by(TVSeries.created_at)
        )
        candidates = list(title_result.scalars().all())
    if candidates and raw_external_id and raw_source:
        # A title-equal work that provably carries a DIFFERENT subject id of
        # the same source ("頭文字D Final Stage" vs the "頭文字D" base entry)
        # is never a merge target — filter it out so the fallback creates a
        # distinct work instead of bagging the incoming id onto it.
        kept: list[TVSeries] = []
        for candidate in candidates:
            if await _has_conflicting_identity(
                db, "series", candidate, raw_source, raw_external_id
            ):
                logger.warning(
                    "[metadata] title-fallback candidate %s carries a conflicting "
                    "%s identity; not merging incoming %s into it",
                    candidate.id, raw_source, raw_external_id,
                )
                continue
            kept.append(candidate)
        candidates = kept
    if candidates and season is None and expected_series_id is None:
        # Title similarity and source identity granularity supply no ordinal.
        coll_ids = {candidate.collection_id for candidate in candidates if candidate.collection_id}
        collection = await db.get(WorkCollection, next(iter(coll_ids))) if len(coll_ids) == 1 else None
        if collection is None:
            collection, _created = await _get_or_create_series_collection(db, data)
        _merge_collection_aliases(collection, data)
        await _apply_collection_poster(collection, data)
        await _bag_entity_ids_by_granularity(
            db, work=None, collection=collection, data=data,
            series_level_id=series_level_id,
        )
        return None
    if candidates:
        if season is not None:
            exact = [c for c in candidates if (c.season_number or 1) == season]
            if exact:
                series = exact[0]
                _require_series_target(expected_series_id, series)
                await _update_series_from_entity(
                    db, series, data,
                    raw_source=raw_source, canonical_id=canonical_id,
                    granularity=granularity,
                )
                coll = (
                    await db.get(WorkCollection, series.collection_id)
                    if series.collection_id
                    else None
                )
                await _bag_entity_ids_by_granularity(
                    db, work=series, collection=coll, data=data,
                    series_level_id=series_level_id,
                )
                return series
            # Season-known but no member with that season: create it under
            # the candidates' collection (never collapse onto another
            # season's work — the pre-split fallback's bug).
            _require_series_target(expected_series_id, None)
            coll_id = next((c.collection_id for c in candidates if c.collection_id), None)
            if coll_id:
                collection = await db.get(WorkCollection, coll_id)
            else:
                collection, _created = await _get_or_create_series_collection(db, data)
            return await _resolve_collection_member(
                db, data, collection, season,
                raw_source=raw_source, canonical_id=canonical_id,
                granularity=granularity, series_level_id=series_level_id,
                expected_series_id=expected_series_id,
            )
        # Season unknown: single candidate (or all-season-1 legacy rows)
        # keeps the old behavior; a multi-season candidate set parks on its
        # shared collection for Channel confirmation instead of guessing.
        seasons_present = {c.season_number or 1 for c in candidates}
        if len(candidates) == 1 or seasons_present == {1}:
            series = candidates[0]
            _require_series_target(expected_series_id, series)
            await _update_series_from_entity(
                db, series, data,
                raw_source=raw_source, canonical_id=canonical_id,
                granularity=granularity,
            )
            coll = (
                await db.get(WorkCollection, series.collection_id)
                if series.collection_id
                else None
            )
            await _bag_entity_ids_by_granularity(
                db, work=series, collection=coll, data=data,
                series_level_id=series_level_id,
            )
            return series
        _require_series_target(expected_series_id, None)
        coll_ids = {c.collection_id for c in candidates if c.collection_id}
        if len(coll_ids) == 1:
            collection = await db.get(WorkCollection, next(iter(coll_ids)))
            if collection is not None:
                _merge_collection_aliases(collection, data)
                await _apply_collection_poster(collection, data)
                await _bag_entity_ids_by_granularity(
                    db, work=None, collection=collection, data=data,
                    series_level_id=series_level_id,
                )
                return None
        return candidates[0]

    # (5) Fresh match: create the shell collection + the season work. A
    # multi-season entity whose season cannot be determined is parked on the
    # new collection (ids bagged) without materializing a guessed season. A
    # qualified-but-unmarked subject gets a shell named by its FULL title so
    # the base IP name stays available for the real first season.
    _require_series_target(expected_series_id, None)
    qualified = season is None and _has_unresolved_title_qualifier(data)
    collection, created = await _get_or_create_series_collection(
        db, data, preserve_full_title=qualified
    )
    if season is None:
        await _bag_entity_ids_by_granularity(
            db, work=None, collection=collection, data=data,
            series_level_id=series_level_id,
        )
        return None
    if not created:
        # A concurrent matcher created the collection after our initial
        # lookup. Reuse its season member (or lazily create it under the
        # collection row lock) instead of inserting a duplicate work.
        return await _resolve_collection_member(
            db, data, collection, season,
            raw_source=raw_source, canonical_id=canonical_id,
            granularity=granularity, series_level_id=series_level_id,
            expected_series_id=expected_series_id,
            preserve_full_title=qualified,
        )
    return await _create_season_work(
        db, data, collection, season,
        raw_source=raw_source, raw_external_id=raw_external_id,
        canonical_id=canonical_id, granularity=granularity,
        series_level_id=series_level_id,
        preserve_full_title=qualified,
    )


async def find_collection_for_entity(db: AsyncSession, data: dict) -> WorkCollection | None:
    """Re-resolve the collection a matched entity belongs to (never creates).

    Used when :func:`create_or_update_series_from_external` returned None
    (season indeterminate): the upsert already bagged the series-level ids on
    the collection, so this is a deterministic re-lookup — collection bag
    first, then the two-level title fallback's collection level.
    """
    raw_external_id = data.get("external_id")
    raw_source = data.get("external_source")
    canonical_id = canonicalize_external_id(raw_external_id, raw_source, data.get("content_type"))
    if canonical_id and split_season_identity(canonical_id) is None:
        collection = await find_work_by_external_id(db, "collection", raw_source, raw_external_id)
        if collection is not None:
            return collection
    titles = [
        t for t in (
            data.get("title_cn"),
            data.get("title_en"),
            data.get("original_title"),
            *(data.get("alt_titles") or []),
        ) if t
    ]
    return await _find_collection_by_titles(db, titles)


async def locate_absolute_episode_in_collection(
    db: AsyncSession, collection_id: str, absolute: int | None
) -> tuple[TVSeries, int] | None:
    """Locate an absolute-across-seasons episode along the collection members.

    Replaces the pre-split cross-season arithmetic: members are walked in
    ``season_number`` order accumulating ``number_of_episodes``; the walk
    aborts (None) when a member's count is unknown — cumulative arithmetic is
    impossible without it. The final member gets the reconcile tolerance
    headroom. Returns ``(member_work, per_season_episode)``.
    """
    if absolute is None or absolute < 1:
        return None
    members = [
        m for m in await _collection_members(db, collection_id)
        if isinstance(m.season_number, int) and m.season_number >= 1
    ]
    remaining = absolute
    for index, member in enumerate(members):
        count = member.number_of_episodes
        if not count:
            return None
        if remaining <= count:
            return member, remaining
        if index == len(members) - 1 and remaining <= count + _RECONCILE_TOLERANCE:
            return member, remaining
        remaining -= count
    return None


def pre_reconcile_with_entity(resource: Any, entity: dict | None) -> None:
    """Derive season/episode from a season-less absolute number using the
    matched entity's own per-season counts, BEFORE the upsert — the derived
    season then becomes the upsert's season hint, so an absolute-numbered
    release ("第四季 - 89") still lands on the right per-season work even
    though new works no longer persist a multi-season ``seasons`` column.
    Manual rows are never touched."""
    from app.services.metadata_episode_reconcile import _seasons_map_from

    seasons_map = _seasons_map_from(entity)
    if seasons_map and getattr(resource, "episode_confidence", None) != "manual":
        apply_episode_reconcile(resource, seasons_map)


async def _repoint_explicit_season_work(
    db: AsyncSession,
    resource: Any,
    series: TVSeries,
    entity: dict | None = None,
) -> TVSeries:
    season = getattr(resource, "season", None)
    if (
        season is None
        or not series.collection_id
        or getattr(resource, "batch_scope", None) not in (None, "season")
        or getattr(resource, "episode_confidence", None) == "manual"
    ):
        return series
    title_seasons = {
        value for value in (
            season_from_title(title)
            for title in (
                getattr(resource, "title_raw", None),
                getattr(resource, "title_cn", None),
                getattr(resource, "title_en", None),
                getattr(resource, "search_title", None),
            )
        ) if value is not None
    }
    if len(title_seasons) > 1:
        return series
    if (
        series.season_number == season
        and title_seasons in (set(), {season})
        and infer_verified_title_season(resource, entity) in (None, season)
    ):
        return series
    from app.services.filter_engine import loaded_relation

    assignments = loaded_relation(resource, "file_assignments") or []
    links = loaded_relation(resource, "work_links") or []
    auto_association = (
        any(link.source == "auto" and link.series_id for link in links)
        or any(row.source == "auto" and row.series_id for row in assignments)
        or (
            not any(link.series_id for link in links)
            and not any(row.series_id for row in assignments)
        )
    )
    if (
        not auto_association
        or any(link.source in ("manual", "llm") for link in links)
        or any(row.source in ("manual", "llm") for row in assignments)
    ):
        return series

    explicit_season = bool(title_seasons)
    target_season = next(iter(title_seasons)) if explicit_season else season
    collection_members = await _collection_members(db, series.collection_id)
    if not explicit_season:
        if season != 1:
            return series
        target_season = infer_verified_title_season(resource, entity)
        if target_season is None:
            target_season = infer_verified_title_season(resource, {
                "seasons": [
                    {"season_number": member.season_number}
                    for member in collection_members
                    if isinstance(member.season_number, int)
                    and member.season_number >= 1
                ],
            })
        if target_season is None:
            return series

    parsed_seasons = {
        row.season for row in assignments
        if row.source == "auto" and row.season not in (None, 0)
    }
    if parsed_seasons and parsed_seasons != {target_season}:
        return series
    members = [
        member for member in collection_members
        if member.season_number == target_season
    ]
    if len(members) != 1:
        return series
    if explicit_season:
        resource.series_id = members[0].id
        resource.season = members[0].season_number
        return members[0]
    resource.series_id = members[0].id
    resource.season = target_season
    if (
        not getattr(resource, "is_batch", False)
        and getattr(resource, "episode_confidence", None) in (None, "ambiguous")
    ):
        resource.episode_confidence = "raw"
    return members[0]


async def reconcile_linked_series_resource(
    db: AsyncSession,
    resource: Any,
    *,
    series: TVSeries | None = None,
    entity: dict | None = None,
    repair_season_identity: bool = True,
    reconcile_single_season: bool = True,
) -> None:
    """Post-link season/episode reconciliation for a TV-linked resource (P3).

    Shared by every link path (known-work short-circuit, mapping/fuzzy
    auto-link, manual link, repository write-back). Order:

      1. an explicit, file-consistent season marker re-points a stale FK to
         the unique matching member of the same collection, or verified
         bilingual sequel titles correct a default season 1 on the linked work;
      2. history-backed sibling convention (DB evidence);
      3. a season-less resource with an ``absolute_episode`` is located along
         the linked work's collection members (per-season model) and
         re-pointed at the located member;
      4. single-season arithmetic via the work's own episode counts
         (legacy rows: the inert ``seasons`` column);
      5. the verified-season default (:func:`resolve_missing_work` with the
         linked work's identity as evidence).
    """
    if not getattr(resource, "series_id", None):
        return
    if series is None:
        series = await db.get(TVSeries, resource.series_id)
    if series is None:
        return
    # Inspection can run before TV identity is available. Recover a missing
    # single-episode number only after linking and before season arithmetic.
    if (
        getattr(resource, "episode", None) is None
        and not getattr(resource, "is_batch", False)
        and getattr(resource, "episode_confidence", None) != "manual"
    ):
        videos = [
            row for row in vars(resource).get("file_assignments") or []
            if (row.file_role or "episode") == "episode"
        ]
        if len(videos) == 1:
            from app.services.resource_parser import extract_season_episode_from_path

            row = videos[0]
            title_season, title_episode = extract_season_episode_from_path(
                getattr(resource, "title_raw", "") or ""
            )
            if (
                row.source == "auto" and row.episode_start
                and row.episode_end in (None, row.episode_start)
                and row.season in (None, series.season_number)
                and row.series_id in (None, series.id) and not row.movie_id
                and title_season in (None, series.season_number)
                and title_episode in (None, row.episode_start)
            ):
                resource.episode = row.episode_start
    # Link writes must reach the database before collection/history queries;
    # otherwise their implicit autoflush can expire ORM objects mid-reconcile.
    await db.flush()
    if repair_season_identity:
        series = await _repoint_explicit_season_work(
            db, resource, series, entity=entity
        )
    if getattr(resource, "season", None) is None and series.collection_id:
        from app.services.season_resolution import resolve_linked_series_season

        decision = await resolve_linked_series_season(
            db, resource, series, entity=entity
        )
        if decision.confidence == "suspect":
            # A high season number with no supporting title/entity evidence
            # (e.g. episode 9 leaking into season_number) must not be
            # propagated. Keep the resource on the collection for review.
            from app.services.metadata_episode_reconcile import (
                park_resource_on_collection,
            )

            collection = await db.get(WorkCollection, series.collection_id)
            if collection is not None:
                park_resource_on_collection(resource, collection)
            elif getattr(resource, "episode_confidence", None) != "manual":
                resource.episode_confidence = "ambiguous"
            return
        if decision.member is not None and decision.season is not None:
            resource.series_id = decision.member.id
            resource.season = decision.season
            if decision.episode is not None and getattr(resource, "episode", None) is None:
                resource.episode = decision.episode
            series = decision.member
            if getattr(resource, "episode_confidence", None) != "manual":
                resource.episode_confidence = (
                    "raw"
                    if decision.confidence
                    in ("explicit", "work_identity", "collection_single", "external")
                    else "reconciled"
                )
    from app.services.episode_history import (
        apply_episode_history_reconcile,
        apply_per_season_history_default,
    )

    resolved = False
    if getattr(resource, "channel_id", None) and getattr(resource, "id", None):
        # History needs channel + id context; attribute-light stand-ins skip it.
        resolved = await apply_per_season_history_default(db, resource)
        if not resolved:
            resolved = await apply_episode_history_reconcile(
                db, resource, seasons_map=seasons_map_for_work(series)
            )
    absolute = getattr(resource, "absolute_episode", None)
    if (
        not resolved
        and absolute is not None
        and series.collection_id
        and getattr(resource, "episode_confidence", None) == "ambiguous"
    ):
        located = await locate_absolute_episode_in_collection(
            db, series.collection_id, absolute
        )
        if located is not None:
            member, episode = located
            title_seasons = {
                value for value in (
                    season_from_title(title)
                    for title in (
                        getattr(resource, "title_raw", None),
                        getattr(resource, "title_cn", None),
                        getattr(resource, "title_en", None),
                    )
                ) if value is not None
            }
            if len(title_seasons) <= 1 and title_seasons in (set(), {member.season_number}):
                resource.series_id = member.id
                resource.season = member.season_number
                resource.episode = episode
                resource.episode_confidence = "reconciled"
                series = member
                resolved = True
    if (
        not resolved
        and getattr(resource, "season", None) is None
        and getattr(resource, "absolute_episode", None) is not None
        and series.collection_id
    ):
        located = await locate_absolute_episode_in_collection(
            db, series.collection_id, resource.absolute_episode
        )
        if located is not None:
            member, episode = located
            resource.series_id = member.id
            resource.season = member.season_number
            resource.episode = episode
            resource.episode_confidence = "reconciled"
            series = member
            resolved = True
    if not resolved and reconcile_single_season:
        seasons_map = seasons_map_for_work(series)
        if seasons_map:
            apply_episode_reconcile(resource, seasons_map)
    resolve_missing_work(
        resource,
        entity if entity is not None else season_evidence_from_series(series),
        work=series,
    )


async def find_existing_movie_for_external(db: AsyncSession, data: dict) -> Movie | None:
    """Resolve the movie an upsert would select, without changing its fields or identity bag."""
    _qualify_incoming_wikipedia_id(data)
    movie = await _find_single_external_identity_owner(db, Movie, "movie", data)

    if movie is None:
        title_candidates = [
            t for t in (
                data.get("title_cn"),
                data.get("title_en"),
                data.get("original_title"),
                *(data.get("alt_titles") or []),
            ) if t
        ]
        # Normalized comparison (NFKC + t2s + lowercase) over a full-table
        # Python scan — the movies table is small and an indexed pre-filter
        # would miss rows whose stored title differs from the candidate in
        # BOTH raw and normalized form (e.g. stored 測試電影 vs incoming
        # 测试电影). Same pattern as ``_find_collection_by_titles``.
        norms = {n for t in title_candidates for n in (normalize_title(t),) if n}
        if norms:
            rows = list((await db.execute(select(Movie))).scalars().all())
            matches = [
                row for row in rows
                if {
                    normalize_title(row.title_cn),
                    normalize_title(row.title_en),
                    normalize_title(row.original_title),
                } & norms
            ]
            # Year guard: a same-title remake whose year conflicts with the
            # entity's (beyond ±1) is not the same work — exclude it rather
            # than binding blindly. Missing dates are no evidence either way.
            entity_year = _data_year(data)
            matches = [
                row for row in matches
                if not _year_mismatch(entity_year, row.release_date)
            ]
            if len(matches) == 1:
                movie = matches[0]
            elif matches:
                # Ambiguous top-N: never auto-bind an arbitrary row.
                logger.warning(
                    "[metadata] movie title fallback ambiguous: %d rows share "
                    "the normalized title of %r — not auto-binding",
                    len(matches), title_candidates[0] if title_candidates else None,
                )
    return movie


def _data_year(data: dict) -> int | None:
    """Best-effort year of an incoming matched entity (release/start date or
    bare year), for the movie title-fallback year guard."""
    for key in ("release_date", "start_date", "year"):
        d = _parse_date(data.get(key))
        if d:
            return d.year
    return None


async def create_or_update_movie_from_external(db: AsyncSession, data: dict) -> Movie:
    """Upsert a Movie using the shared identity-bag, legacy-ID and exact-title lookup."""
    raw_external_id = _qualify_incoming_wikipedia_id(data)
    raw_source = data.get("external_source")
    canonical_id = canonicalize_external_id(raw_external_id, raw_source, data.get("content_type"))
    movie = await find_existing_movie_for_external(db, data)

    if movie:
        if canonical_id and not field_manually_edited(movie, "external_id"):
            movie.external_id = _merge_primary_external_id(movie.external_id, canonical_id)
        if raw_source and raw_source != "llm_search" and not field_manually_edited(movie, "external_source"):
            movie.external_source = raw_source
        if not movie.wikipedia_url and data.get("wikipedia_url"):
            movie.wikipedia_url = data["wikipedia_url"]
        if not field_manually_edited(movie, "description"):
            movie.description = data.get("description") or movie.description
        if not field_manually_edited(movie, "rating") and data.get("rating") is not None:
            movie.rating = data.get("rating")
        if not field_manually_edited(movie, "original_title"):
            movie.original_title = data.get("original_title") or movie.original_title
        if not field_manually_edited(movie, "status"):
            movie.status = data.get("status") or movie.status
        if not field_manually_edited(movie, "release_date"):
            rd = _parse_date(data.get("release_date"))
            if rd:
                movie.release_date = rd
        if not field_manually_edited(movie, "runtime") and data.get("runtime") is not None:
            movie.runtime = data.get("runtime")
        if not field_manually_edited(movie, "genre"):
            genres = normalize_genres(data.get("genre"))
            if genres:
                movie.genre = genres
        if not field_manually_edited(movie, "title_cn") and data.get("title_cn"):
            movie.title_cn = movie.title_cn or data.get("title_cn")
        if not field_manually_edited(movie, "title_en") and data.get("title_en"):
            movie.title_en = movie.title_en or data.get("title_en")

        if not field_manually_edited(movie, "aliases"):
            existing_titles = {t for t in [movie.title_cn, movie.title_en, *(movie.aliases or [])] if t}
            new_aliases = list(movie.aliases or [])
            for t in (
                data.get("title_cn"),
                data.get("title_en"),
                data.get("original_title"),
                *(data.get("alt_titles") or []),
            ):
                if t and t not in existing_titles and t not in new_aliases:
                    new_aliases.append(t)
                    existing_titles.add(t)
            movie.aliases = new_aliases or None

        if not field_manually_edited(movie, "poster_url"):
            remote_poster = data.get("poster_url")
            if remote_poster and not (movie.poster_url or "").startswith("/posters/"):
                local_url = await download_and_cache_poster(remote_poster)
                movie.poster_url = local_url or remote_poster
        if not field_manually_edited(movie, "content_type"):
            movie.content_type = "movie"
        apply_is_anime(movie, data)
        # P3: bag every id this entity carries (primary + alt_external_ids).
        await _bag_matched_entity_ids(db, "movie", movie.id, data)
        return movie

    remote_poster = data.get("poster_url")
    local_url = await download_and_cache_poster(remote_poster)
    title_cn = data.get("title_cn")
    title_en = data.get("title_en") or data.get("original_title")
    aliases: list[str] = []
    for t in (title_cn, title_en, data.get("original_title"), *(data.get("alt_titles") or [])):
        if t and t not in aliases:
            aliases.append(t)
    movie = Movie(
        title_cn=title_cn,
        title_en=title_en,
        original_title=data.get("original_title"),
        aliases=aliases or None,
        external_id=canonical_id or raw_external_id,
        external_source=data.get("external_source", "llm_search"),
        wikipedia_url=data.get("wikipedia_url"),
        description=data.get("description"),
        poster_url=local_url or remote_poster,
        rating=data.get("rating"),
        genre=normalize_genres(data.get("genre")),
        status=data.get("status"),
        release_date=_parse_date(data.get("release_date")),
        runtime=data.get("runtime"),
        content_type="movie",
    )
    apply_is_anime(movie, data)
    db.add(movie)
    await db.flush()
    # P3: bag every id this entity carries (primary + alt_external_ids).
    await _bag_matched_entity_ids(db, "movie", movie.id, data)
    return movie


async def create_or_update_audio_work_from_external(db: AsyncSession, data: dict) -> AudioWork | None:
    """Upsert an AudioWork by canonicalized external_id, then by exact title.

    Mirrors :func:`create_or_update_movie_from_external`. ``data["content_type"]``
    carries the sub-kind (asmr / music / drama_cd / radio / other) and is
    preserved on the entity.

    Returns ``None`` when a *new* row would have no title at all — an AudioWork
    without any of title_cn/title_en/original_title is a useless shell, so
    creation is refused (updates of existing rows are unaffected).
    """
    raw_external_id = _qualify_incoming_wikipedia_id(data)
    raw_source = data.get("external_source")
    content_type = data.get("content_type") or "other"
    canonical_id = canonicalize_external_id(raw_external_id, raw_source, content_type)

    lookup_ids = {i for i in (canonical_id, raw_external_id) if i}
    lookup_sources = {s for s in (raw_source, "llm_search") if s}

    audio: AudioWork | None = None
    if lookup_ids:
        stmt = select(AudioWork).where(_external_id_match(AudioWork.external_id, lookup_ids))
        if lookup_sources:
            stmt = stmt.where(AudioWork.external_source.in_(lookup_sources))
        result = await db.execute(stmt)
        audio = result.scalars().first()

    if audio is None:
        title_candidates = [
            t for t in (
                data.get("title_cn"),
                data.get("title_en"),
                data.get("original_title"),
            ) if t
        ]
        if title_candidates:
            title_result = await db.execute(
                select(AudioWork).where(
                    or_(
                        AudioWork.title_cn.in_(title_candidates),
                        AudioWork.title_en.in_(title_candidates),
                        AudioWork.original_title.in_(title_candidates),
                    )
                )
            )
            audio = title_result.scalars().first()

    if audio:
        if canonical_id:
            audio.external_id = _merge_primary_external_id(audio.external_id, canonical_id)
        if raw_source and raw_source != "llm_search":
            audio.external_source = raw_source
        audio.description = data.get("description") or audio.description
        if data.get("rating") is not None:
            audio.rating = data.get("rating")
        audio.original_title = data.get("original_title") or audio.original_title
        audio.status = data.get("status") or audio.status
        rd = _parse_date(data.get("release_date"))
        if rd:
            audio.release_date = rd
        if data.get("runtime") is not None:
            audio.runtime = data.get("runtime")
        genres = normalize_genres(data.get("genre"))
        if genres:
            audio.genre = genres
        if data.get("title_cn"):
            audio.title_cn = audio.title_cn or data.get("title_cn")
        if data.get("title_en"):
            audio.title_en = audio.title_en or data.get("title_en")
        if data.get("content_type"):
            audio.content_type = data.get("content_type")

        existing_titles = {t for t in [audio.title_cn, audio.title_en, *(audio.aliases or [])] if t}
        new_aliases = list(audio.aliases or [])
        for t in (data.get("title_cn"), data.get("title_en"), data.get("original_title")):
            if t and t not in existing_titles and t not in new_aliases:
                new_aliases.append(t)
                existing_titles.add(t)
        audio.aliases = new_aliases or None

        remote_poster = data.get("poster_url")
        if remote_poster and not (audio.poster_url or "").startswith("/posters/"):
            local_url = await download_and_cache_poster(remote_poster)
            audio.poster_url = local_url or remote_poster
        return audio

    remote_poster = data.get("poster_url")
    title_cn = data.get("title_cn")
    title_en = data.get("title_en") or data.get("original_title")
    if not any((title_cn, data.get("title_en"), data.get("original_title"))):
        logger.warning(
            "[metadata] refusing to create an AudioWork without any title "
            "(external_id=%r, external_source=%r)",
            raw_external_id,
            raw_source,
        )
        return None
    local_url = await download_and_cache_poster(remote_poster)
    aliases: list[str] = []
    for t in (title_cn, title_en, data.get("original_title")):
        if t and t not in aliases:
            aliases.append(t)
    audio = AudioWork(
        title_cn=title_cn,
        title_en=title_en,
        original_title=data.get("original_title"),
        aliases=aliases or None,
        external_id=canonical_id or raw_external_id,
        external_source=data.get("external_source", "llm_search"),
        description=data.get("description"),
        poster_url=local_url or remote_poster,
        rating=data.get("rating"),
        genre=normalize_genres(data.get("genre")),
        status=data.get("status"),
        release_date=_parse_date(data.get("release_date")),
        runtime=data.get("runtime"),
        content_type=content_type,
    )
    db.add(audio)
    await db.flush()
    return audio


# ---------------------------------------------------------------------------
# Channel-scoped refresh work selection
# ---------------------------------------------------------------------------

# The fillable-field predicates mirror the refresh pipeline's fill list
# (``metadata_search._COMMON_FIELDS/_TV_FIELDS/_MOVIE_FIELDS``, plus the
# poster/external-id fills): a work matching NONE of them has nothing the
# pipeline could write and is skipped by the periodic channel-refresh gate.
# This is a *selection* filter only — the refresh pipeline itself is shared
# with the manual actions.
_SERIES_HAS_GAP = or_(
    TVSeries.title_cn.is_(None), TVSeries.title_cn == "",
    TVSeries.title_en.is_(None), TVSeries.title_en == "",
    TVSeries.original_title.is_(None), TVSeries.original_title == "",
    TVSeries.description.is_(None), TVSeries.description == "",
    TVSeries.rating.is_(None),
    TVSeries.status.is_(None), TVSeries.status == "",
    TVSeries.genre.is_(None),
    TVSeries.poster_url.is_(None), TVSeries.poster_url == "",
    TVSeries.number_of_episodes.is_(None),
    # number_of_seasons 是作品单季化的惰性孤儿列（per-season 作品恒 NULL），
    # 不再是可填充缺口——留在判定里会让每部季作品永远命中门控。
    TVSeries.start_date.is_(None),
    TVSeries.end_date.is_(None),
    TVSeries.external_id.is_(None), TVSeries.external_id == "",
    TVSeries.external_source.is_(None), TVSeries.external_source == "",
)
_MOVIE_HAS_GAP = or_(
    Movie.title_cn.is_(None), Movie.title_cn == "",
    Movie.title_en.is_(None), Movie.title_en == "",
    Movie.original_title.is_(None), Movie.original_title == "",
    Movie.description.is_(None), Movie.description == "",
    Movie.rating.is_(None),
    Movie.status.is_(None), Movie.status == "",
    Movie.genre.is_(None),
    Movie.poster_url.is_(None), Movie.poster_url == "",
    Movie.release_date.is_(None),
    Movie.runtime.is_(None),
    Movie.external_id.is_(None), Movie.external_id == "",
    Movie.external_source.is_(None), Movie.external_source == "",
)


async def select_channel_works_for_refresh(
    db: AsyncSession, channel_id: str, full_scope: bool = False
) -> list[dict]:
    """Works linked to a channel's resources, for the periodic refresh.

    Returns ``[{id, content_type}, ...]``. With ``full_scope=False`` (the
    default gate) only works carrying at least one fillable empty field are
    returned; ``full_scope=True`` returns every linked work.
    """
    from app.models.file_resource import FileResource

    async def _ids(model, fk_attr, gap_clause):
        stmt = (
            select(getattr(model, "id"))
            .join(FileResource, getattr(FileResource, fk_attr) == model.id)
            .where(FileResource.channel_id == channel_id)
            .distinct()
        )
        if not full_scope:
            stmt = stmt.where(gap_clause)
        return (await db.execute(stmt)).scalars().all()

    series_ids = await _ids(TVSeries, "series_id", _SERIES_HAS_GAP)
    movie_ids = await _ids(Movie, "movie_id", _MOVIE_HAS_GAP)
    return (
        [{"id": sid, "content_type": "tv"} for sid in series_ids]
        + [{"id": mid, "content_type": "movie"} for mid in movie_ids]
    )


# ---------------------------------------------------------------------------
# Layer-3 auto-link guards
# ---------------------------------------------------------------------------


def _year_mismatch(title_year: int | None, work_date: Any) -> bool:
    """True when the title-parsed year conflicts with the work's year.

    ``work_date`` may be a ``date``/``datetime`` or an ISO string (or None —
    no evidence either way → not a mismatch). A ±1 year slack absorbs
    broadcast-year vs production-year differences.
    """
    if not title_year or not work_date:
        return False
    if isinstance(work_date, (date, datetime)):
        work_year = work_date.year
    else:
        m = re.match(r"\s*(\d{4})", str(work_date))
        work_year = int(m.group(1)) if m else None
    if work_year is None:
        return False
    return abs(title_year - work_year) > 1


async def _find_same_title_works(db: AsyncSession, search_title: str) -> list[dict]:
    """Local works sharing the normalized search title exactly (>1 = collision).

    Same-title works (remakes, reboots like 攻壳机动队 vs 攻壳机动队 2026) must
    not be top-1 auto-linked on similarity alone, and the metadata agent needs
    the list injected into its prompt to pick the right one. Cheap exact-match
    query (no fuzzy scan): fetch rows whose title_cn/title_en equals the raw
    search title or its normalized form, then compare normalized titles in
    Python.

    Returns a list of ``{id, title_cn, title_en, year, content_type,
    number_of_seasons}`` dicts — empty unless MORE THAN ONE work collides, so
    truthiness matches the old bool semantics for the Layer-3 caller.
    """
    norm = normalize_title(search_title)
    if not norm:
        return []
    candidates = {search_title, norm}
    works: list[dict] = []
    seen: set[str] = set()
    for model, date_attr, ctype in (
        (TVSeries, "start_date", "tv"),
        (Movie, "release_date", "movie"),
    ):
        result = await db.execute(
            select(model).where(
                or_(
                    model.title_cn.in_(candidates),
                    model.title_en.in_(candidates),
                )
            )
        )
        for row in result.scalars().all():
            if row.id in seen:
                continue
            if normalize_title(row.title_cn) == norm or normalize_title(row.title_en) == norm:
                seen.add(row.id)
                d = getattr(row, date_attr, None)
                works.append({
                    "id": row.id,
                    "title_cn": row.title_cn,
                    "title_en": row.title_en,
                    "year": d.year if d else None,
                    "content_type": ctype,
                    "number_of_seasons": getattr(row, "number_of_seasons", None),
                })
    return works if len(works) > 1 else []


def format_same_title_works_context(works: list[dict]) -> str:
    """Prompt fragment listing local same-title works for the metadata agent.

    Injected when ≥2 local works collide on the search title — the actual
    error mode is linking to the wrong EXISTING local work, so the agent is
    told the candidates and asked to use the title's year to pick correctly.
    """
    items = []
    for w in works:
        title = w.get("title_cn") or w.get("title_en") or "?"
        bits = [str(w["year"]) if w.get("year") else "年份未知", w["content_type"]]
        if w["content_type"] == "tv" and w.get("number_of_seasons"):
            bits.append(f"{w['number_of_seasons']} seasons")
        items.append(f"{title} ({', '.join(bits)})")
    return (
        f"本地库存在同名作品: [{'; '.join(items)}]; 结合标题年份选择正确作品"
    )


# ---------------------------------------------------------------------------
# Main entry points
# ---------------------------------------------------------------------------

async def find_manual_title_mapping(
    db: AsyncSession, resource: Any, channel: Any, *, refresh: bool = False
) -> ChannelRawTitleMapping | None:
    """Resolve channel mapping precedence without applying its work identity."""
    # Primary lookup: by normalized search_title_key (handles episode/resolution variations)
    search_key = normalize_title(extract_search_title(resource))
    mapping = None
    if search_key:
        mapping_result = await db.execute(
            select(ChannelRawTitleMapping).execution_options(populate_existing=refresh).where(
                ChannelRawTitleMapping.channel_id == channel.id,
                ChannelRawTitleMapping.search_title_key == search_key,
            )
        )
        mapping = mapping_result.scalars().first()
    # Fallback: by exact raw_title (compatibility with pre-search_key mappings)
    if not mapping:
        mapping_result = await db.execute(
            select(ChannelRawTitleMapping).execution_options(populate_existing=refresh).where(
                ChannelRawTitleMapping.channel_id == channel.id,
                ChannelRawTitleMapping.raw_title == resource.title_raw,
            )
        )
        mapping = mapping_result.scalars().first()
    return mapping


async def apply_manual_title_mapping(db: AsyncSession, resource: Any, channel: Any) -> bool:
    """Apply a valid channel mapping without committing the caller transaction."""
    from app.services.franchise_service import enforce_franchise_resource_invariant, is_franchise_resource

    if is_franchise_resource(resource):
        enforce_franchise_resource_invariant(resource)
        return False

    mapping = await find_manual_title_mapping(db, resource, channel)
    if mapping and (mapping.series_id or mapping.movie_id):
        # Existing resource links take precedence over a conflicting title mapping.
        if (resource.series_id or resource.movie_id) and (
            resource.series_id, resource.movie_id
        ) != (mapping.series_id, mapping.movie_id):
            return False
        if mapping.series_id:
            resource.series_id = mapping.series_id
            resource.movie_id = None
        elif mapping.movie_id:
            resource.movie_id = mapping.movie_id
            resource.series_id = None
        if mapping.search_title_override:
            resource.search_title = mapping.search_title_override
        resource.metadata_matched_at = utcnow()
        await reconcile_linked_series_resource(db, resource)
        await classify_is_anime_post_link(db, channel, resource)
        return True
    return False


def _has_work_association(resource: Any) -> bool:
    """Whether ``resource`` already carries a work association.

    Multi-work packs and collection-only resources have no flat work FK; their
    association lives in ``collection_id`` / ``resource_work_links``. Treating
    those as "unmatched" causes an opened detail drawer to re-run matching and
    overwrite the resource's failure state without changing the links.

    Only already-loaded relationships are consulted (callers eager-load
    ``work_links``); this stays synchronous so it never triggers an implicit
    autoflush from inside the matching pipeline.
    """
    if (
        getattr(resource, "series_id", None)
        or getattr(resource, "movie_id", None)
        or getattr(resource, "audio_work_id", None)
        or getattr(resource, "collection_id", None)
    ):
        return True
    # Read the loaded value directly from ``__dict__`` so an unloaded async
    # relationship never triggers a lazy load (which would raise
    # MissingGreenlet and poison the caller's session).
    return bool(getattr(resource, "__dict__", {}).get("work_links"))


async def fetch_and_link_metadata(db: AsyncSession, resource: Any, channel: Any) -> None:
    """Match metadata for a newly-created FileResource and set its FKs.

    Implements the 4-layer matching strategy from AGENTS.md.
    """
    from app.services.franchise_service import enforce_franchise_resource_invariant, is_franchise_resource

    if is_franchise_resource(resource):
        enforce_franchise_resource_invariant(resource)
        return

    # Layer 1: already linked.  Reconciliation still has work to do here:
    # older linked rows may gain a trusted sibling correction later.
    if _has_work_association(resource):
        if resource.series_id or resource.movie_id:
            await reconcile_linked_series_resource(db, resource)
        # A previous unmatched attempt may have stamped a stale failure marker
        # before the association was created. Keep the persisted state coherent.
        if getattr(resource, "metadata_failure_type", None) is not None:
            resource.metadata_failure_type = None
        if getattr(resource, "metadata_matched_at", None) is None:
            resource.metadata_matched_at = utcnow()
        return

    if await apply_manual_title_mapping(db, resource, channel):
        return

    # Layer 3: local match
    search_title = resource.search_title or extract_search_title(resource)
    if not search_title:
        _record_unmatched_attempt(resource, "not_found")
        return

    series, s_ratio = await match_series_by_title(db, search_title)
    movie, m_ratio = await match_movie_by_title(db, search_title)

    # Auto-link only at >=85 ratio — guarded:
    #  * resource.title_year conflicts with the work's start/release year
    #    (beyond ±1) → likely a same-title remake (攻壳机动队 2026), don't
    #    auto-link;
    #  * the normalized search title exactly matches MORE THAN ONE local work
    #    → ambiguous top-1, don't auto-link.
    # Blocked matches fall through to Layer 4 (metadata-source search).
    title_year = getattr(resource, "title_year", None)
    collision: list | None = None  # lazy — only queried when a candidate qualifies

    async def _auto_link_blocked(work_date: Any) -> bool:
        nonlocal collision
        if _year_mismatch(title_year, work_date):
            return True
        if collision is None:
            collision = await _find_same_title_works(db, search_title)
        return bool(collision)

    if (
        series
        and s_ratio >= AUTO_LINK_THRESHOLD
        and (movie is None or s_ratio >= m_ratio)
        and not await _auto_link_blocked(getattr(series, "start_date", None))
    ):
        resource.series_id = series.id
        resource.metadata_matched_at = utcnow()
        await reconcile_linked_series_resource(db, resource)
        await classify_is_anime_post_link(db, channel, resource)
        return
    if (
        movie
        and m_ratio >= AUTO_LINK_THRESHOLD
        and (series is None or m_ratio > s_ratio)
        and not await _auto_link_blocked(getattr(movie, "release_date", None))
    ):
        resource.movie_id = movie.id
        resource.metadata_matched_at = utcnow()
        await classify_is_anime_post_link(db, channel, resource)
        return

    # NOTE: 70-84 matches (and ≥85 matches blocked by the guards above) are
    # skipped and fall through to the LLM layer.

    # Layer 4: selected-source metadata search
    if not channel.metadata_agent_enabled:
        _record_unmatched_attempt(resource, "not_found")
        return

    try:
        from app.services.metadata_agent import resolve_metadata_source

        # Respect the channel's configured primary source instead of
        # hardcoding the default - otherwise a Jina channel's per-resource
        # refresh would silently run the Exa agent.
        data_source_type = resolve_metadata_source(getattr(channel, "metadata_source", None))
        results = await search_metadata_via_llm(search_title, data_source_type)
    except Exception as e:
        logger.warning("[metadata] LLM search failed for %r: %s", search_title[:60], e)
        _record_unmatched_attempt(resource, "transient", e)
        return

    if not results:
        _record_unmatched_attempt(resource, "not_found")
        return
    best = results[0]
    # Work-level ambiguous verdict (the agent itself flagged the match as
    # uncertain): never auto-link — record not_found so the resource stays
    # manually linkable instead of binding to a guessed work.
    if best.get("ambiguous"):
        _record_unmatched_attempt(resource, "not_found")
        return
    try:
        if best.get("content_type") == "movie":
            from app.services.movie_release_evidence import movie_year_conflicts

            if await movie_year_conflicts(db, resource, best):
                _record_unmatched_attempt(resource, "not_found")
                return
            movie_entity = await create_or_update_movie_from_external(db, best)
            resource.movie_id = movie_entity.id
            resource.series_id = None
            from app.services.collection_service import link_movie_collection
            await link_movie_collection(db, movie_entity)
            resource.metadata_matched_at = utcnow()
        else:
            # Derive the season from a season-less absolute number using the
            # entity's own per-season counts before the upsert (the derived
            # season becomes the season hint).
            pre_reconcile_with_entity(resource, best)
            from app.services.metadata_episode_reconcile import resource_season_hint
            series_entity = await create_or_update_series_from_external(
                db, best, season_hint=resource_season_hint(resource, best)
            )
            if series_entity is not None:
                resource.series_id = series_entity.id
                resource.movie_id = None
                resource.metadata_matched_at = utcnow()
            else:
                # Season indeterminate over a collection: try deterministic
                # collection resolution first; only park when no unique season
                # work can be inferred.
                from app.services.metadata_episode_reconcile import (
                    park_resource_on_collection,
                )
                from app.services.season_resolution import (
                    try_assign_collection_season,
                )

                collection = await find_collection_for_entity(db, best)
                if collection is not None and not await try_assign_collection_season(
                    db, resource, collection, entity=best
                ):
                    park_resource_on_collection(resource, collection)
                if collection is not None:
                    resource.metadata_matched_at = utcnow()
                else:
                    _record_unmatched_attempt(resource, "not_found")
                    return
        await reconcile_linked_series_resource(db, resource)
        await classify_is_anime_post_link(db, channel, resource)
    except Exception as e:
        logger.warning("[metadata] Failed to link via LLM for %r: %s", search_title[:60], e)
        _record_unmatched_attempt(resource, "transient", e)


async def manual_search_metadata(
    db: AsyncSession,
    search_title: str,
    content_type: str,
    data_source_type: str | None = None,
    fallback_sources: list[str] | None = None,
    *,
    season_hint: int | None = None,
) -> list[dict]:
    """Search for metadata candidates. No persistence.

    When ``data_source_type == "local"``, searches the local TVSeries/Movie
    library via FTS5 instead of calling the LLM agent. This allows users to
    match resources against already-known works without external API calls.

    ``season_hint`` is the season number of the work being refreshed — it
    keeps season-granular sources (bangumi) from matching the season-1 entry
    for a season>1 work.
    """
    logger.info(
        "[metadata] manual_search start title=%r content_type=%s data_source_type=%s",
        search_title[:160], content_type, data_source_type,
    )

    # Local library data source — search existing TVSeries/Movie via FTS5
    if data_source_type == "local":
        results = await _search_local_library(db, search_title, content_type)
        logger.info(
            "[metadata] manual_search (local) done title=%r candidates=%d",
            search_title[:160], len(results),
        )
        return results

    results = await search_metadata_via_llm(
        search_title, data_source_type, fallback_sources, season_hint=season_hint
    )
    normalized: list[dict] = []
    for result in results:
        # LLM variance: the candidates list may carry season-ambiguity dicts
        # ({"season": n}) or stray non-dict items — neither is a work
        # candidate; skip them instead of 500ing.
        if not isinstance(result, dict):
            continue
        item = dict(result)
        if item.get("content_type") not in ("tv", "movie"):
            item["content_type"] = content_type if content_type in ("tv", "movie") else "tv"
        normalized.append(item)
    results = normalized
    if content_type in ("tv", "movie"):
        # Prefer content type but don't strictly filter — return all candidates
        preferred = [r for r in results if r.get("content_type") == content_type]
        if preferred:
            logger.info(
                "[metadata] manual_search done title=%r preferred_candidates=%d total_candidates=%d",
                search_title[:160], len(preferred), len(results),
            )
            return preferred
    logger.info(
        "[metadata] manual_search done title=%r candidates=%d",
        search_title[:160], len(results),
    )
    return results


async def _search_local_library(
    db: AsyncSession,
    search_title: str,
    content_type: str,
) -> list[dict]:
    """Search the local TVSeries/Movie library via FTS5.

    Returns candidates in the same dict shape as LLM search results so the
    frontend can reuse the same selection UI.
    """
    results: list[dict] = []
    norm = normalize_title(search_title)

    if content_type != "movie":
        # Search TV series
        candidate_ids = await fts_service.search_series_fts(db, search_title, limit=20)
        if candidate_ids:
            from sqlalchemy import select as sa_select
            res = await db.execute(sa_select(TVSeries).where(TVSeries.id.in_(candidate_ids)))
            for s in res.scalars().all():
                titles = [s.title_cn, s.title_en, *(s.aliases or [])]
                score = max((similarity_score(norm, t) for t in titles if t), default=0)
                if score < FUZZY_THRESHOLD:
                    continue
                results.append({
                    "content_type": "tv",
                    "title_cn": s.title_cn,
                    "title_en": s.title_en,
                    "original_title": s.original_title,
                    "external_id": s.external_id,
                    "external_source": s.external_source or "local_match",
                    "description": s.description,
                    "poster_url": s.poster_url,
                    "rating": s.rating,
                    "genre": s.genre,
                    "status": s.status,
                    "content_type_detail": "tv",
                    "_local_id": s.id,
                    "_score": score,
                })

    if content_type != "tv":
        # Search movies
        candidate_ids = await fts_service.search_movie_fts(db, search_title, limit=20)
        if candidate_ids:
            from sqlalchemy import select as sa_select
            res = await db.execute(sa_select(Movie).where(Movie.id.in_(candidate_ids)))
            for m in res.scalars().all():
                titles = [m.title_cn, m.title_en, *(m.aliases or [])]
                score = max((similarity_score(norm, t) for t in titles if t), default=0)
                if score < FUZZY_THRESHOLD:
                    continue
                results.append({
                    "content_type": "movie",
                    "title_cn": m.title_cn,
                    "title_en": m.title_en,
                    "original_title": m.original_title,
                    "external_id": m.external_id,
                    "external_source": m.external_source or "local_match",
                    "description": m.description,
                    "poster_url": m.poster_url,
                    "rating": m.rating,
                    "genre": m.genre,
                    "status": m.status,
                    "content_type_detail": "movie",
                    "_local_id": m.id,
                    "_score": score,
                })

    # Sort by score descending
    results.sort(key=lambda r: r.get("_score", 0), reverse=True)
    return results


async def invalidate_metadata_cache_for_external_id(
    db: AsyncSession, external_id: str | None
) -> int:
    """Drop MetadataCache verdicts whose matched entity is ``external_id``.

    Called after a manual (re)link: the user has just overruled the automatic
    classification, so any cached verdict pointing at the same external
    entity - e.g. a stale "movie" verdict for a work the user re-linked as a
    series - must not be served to future resources. The cache table is small
    by design, so a full scan beats dialect-specific JSON-path queries.
    """
    if not external_id:
        return 0
    from app.models.metadata_cache import MetadataCache

    rows = (await db.execute(select(MetadataCache))).scalars().all()
    removed = 0
    for row in rows:
        me = (row.metadata_json or {}).get("matched_entity") or {}
        if me.get("external_id") == external_id:
            await db.delete(row)
            removed += 1
    if removed:
        logger.info(
            "[metadata] invalidated %d cached verdict(s) for external_id=%r after manual link",
            removed, external_id,
        )
    return removed


async def manual_link_metadata(
    db: AsyncSession,
    resource: Any,
    channel: Any,
    selected_result: dict,
) -> TVSeries | Movie | None:
    """Manually link a resource to user-selected metadata.

    Creates/updates the entity, sets resource FKs, upserts the
    ChannelRawTitleMapping so future identical titles auto-link.
    Returns None when a tv selection resolves to a collection whose season
    cannot be determined — the resource is parked on the collection for
    Channel confirmation instead of being bound to a guessed season work.
    """
    if selected_result.get("content_type") == "movie":
        entity = await create_or_update_movie_from_external(db, selected_result)
        resource.movie_id = entity.id
        resource.series_id = None
        series_id = None
        movie_id = entity.id
        content_type = "movie"
        from app.services.collection_service import link_movie_collection
        await link_movie_collection(db, entity)
        # A movie carries no episode/season question: relinking to a movie
        # settles any stale "ambiguous" flag left over from a previous tv link.
        if getattr(resource, "episode_confidence", None) == "ambiguous":
            resource.episode_confidence = None
    else:
        # Derive the season from a season-less absolute number using the
        # selected entity's own per-season counts before the upsert — the
        # derived season selects/creates the right per-season work.
        pre_reconcile_with_entity(resource, selected_result)
        from app.services.metadata_episode_reconcile import resource_season_hint
        entity = await create_or_update_series_from_external(
            db, selected_result, season_hint=resource_season_hint(resource, selected_result)
        )
        content_type = "tv"
        movie_id = None
        if entity is None:
            # Season indeterminate over a collection: deterministic
            # collection resolution first; park only when no unique season
            # work can be inferred.
            from app.services.metadata_episode_reconcile import (
                park_resource_on_collection,
            )
            from app.services.season_resolution import (
                try_assign_collection_season,
            )

            collection = await find_collection_for_entity(db, selected_result)
            if collection is not None and not await try_assign_collection_season(
                db, resource, collection, entity=selected_result
            ):
                park_resource_on_collection(resource, collection)
            series_id = resource.series_id
            if series_id:
                series = await db.get(TVSeries, series_id)
                if series is not None:
                    await reconcile_linked_series_resource(
                        db, resource, series=series, entity=selected_result,
                        repair_season_identity=False,
                    )
        else:
            resource.series_id = entity.id
            resource.movie_id = None
            series_id = entity.id
            # Manual relink bypasses _apply_to_resource: run the same episode
            # reconciliation + verified season rule (resolve_missing_work)
            # against the freshly-upserted work, so a season-less resource
            # doesn't keep a guessed/empty season.
            await reconcile_linked_series_resource(
                db, resource, series=entity, entity=selected_result,
                repair_season_identity=False,
            )

    resource.metadata_matched_at = utcnow()

    # Upsert ChannelRawTitleMapping
    # Use search_title_key so future resources from the same work (different
    # episode/resolution) also auto-link. Skipped when the link parked on a
    # collection without a work (a mapping needs a work FK).
    search_key = (
        normalize_title(extract_search_title(resource))
        if series_id or movie_id
        else None
    )
    if search_key:
        existing = await db.execute(
            select(ChannelRawTitleMapping).where(
                ChannelRawTitleMapping.channel_id == channel.id,
                ChannelRawTitleMapping.search_title_key == search_key,
            )
        )
        mapping = existing.scalars().first()
        if mapping:
            mapping.series_id = series_id
            mapping.movie_id = movie_id
            mapping.content_type = content_type
        else:
            mapping = ChannelRawTitleMapping(
                channel_id=channel.id,
                raw_title=resource.title_raw,
                search_title_key=search_key,
                content_type=content_type,
                series_id=series_id,
                movie_id=movie_id,
            )
            db.add(mapping)
    else:
        # Fallback: use raw_title as key when extraction yields nothing
        existing = await db.execute(
            select(ChannelRawTitleMapping).where(
                ChannelRawTitleMapping.channel_id == channel.id,
                ChannelRawTitleMapping.raw_title == resource.title_raw,
            )
        )
        mapping = existing.scalars().first()
        if mapping:
            mapping.series_id = series_id
            mapping.movie_id = movie_id
            mapping.content_type = content_type
        else:
            mapping = ChannelRawTitleMapping(
                channel_id=channel.id,
                raw_title=resource.title_raw,
                search_title_key=resource.title_raw,
                content_type=content_type,
                series_id=series_id,
                movie_id=movie_id,
            )
            db.add(mapping)

    await db.flush()

    # The user just overruled the automatic classification for this work;
    # purge any cached verdicts for the same external entity so future
    # resources don't inherit the overruled (e.g. wrong-type) result.
    await invalidate_metadata_cache_for_external_id(db, selected_result.get("external_id"))
    return entity
