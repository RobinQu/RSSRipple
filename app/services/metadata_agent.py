"""Unified ReAct metadata agent for RSS resource identification.

Replaces the old two-phase (title_cleaner → metadata_search_agent) pipeline
with a single LangGraph ReAct agent that:

1. Cleans the raw RSS title
2. Infers episode, season, and other resource fields
3. Searches exactly one selected metadata source: TMDB, Bangumi, or Wikipedia
4. Uses the LLM to interpret that source's evidence
5. Returns a complete ``ResourceMetadata`` result

The agent builds one tool-restricted LangGraph graph per source, so source
selection is enforced by code rather than prompt wording alone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, ClassVar

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from langgraph.prebuilt import create_react_agent  # noqa: F401 — kept for compat; deprecation warning is harmless
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients import outbound_http
from app.services import metadata_audio_resolver as _resolver
from app.services import metadata_repository as _repo
from app.services import metadata_wiki_judge as _wiki_judge
from app.services.genre_registry import genre_inference_system_prompt, normalize_genres
from app.services.metadata_audio import _detect_audio_work_type, _is_non_media
from app.services.metadata_episode_reconcile import (
    _seasons_map_from,
    reconcile_episode,
    verified_season_count,
)
from app.services.metadata_failure import _classify_failure, _record_metadata_attempt
from app.services.metadata_prompts import _SYSTEM_PROMPT
from app.services.metadata_repository import _cache_source_key
from app.services.metadata_resource_meta import ResourceMetadata
from app.services.metadata_source_io import (
    _execute_find_tmdb_movie_by_imdb,
    _execute_get_tmdb_details,
    _execute_search_tmdb,
    fetch_tmdb_episode_list,
)
from app.services.metadata_sources import (
    DEFAULT_METADATA_SOURCE,
    SUPPORTED_METADATA_SOURCES,
    get_metadata_source_catalog,
    is_metadata_source_available,
    normalize_metadata_source_type,
    resolve_metadata_source,
)
from app.services.metadata_title_index import WorkTitleIndex, _normalize_title
from app.services.metadata_web_fallback import web_fallback_judge
from app.services.metadata_wiki_classify import (
    _classify_wikipedia_page,
    _validate_matched_entity_kind,
)
from app.services.metadata_wiki_query import _candidate_queries, _clean_query, _work_name_prefix
from app.services.metadata_wikipedia_client import (
    _WIKIPEDIA_USER_AGENT,
    _execute_get_wikipedia_page,
    _execute_search_wikipedia,
    _fetch_wikipedia_page_image,
    _is_disambiguation_category,
    _wikipedia_client,
)
from app.services.resource_parser import extract_title_year
from app.services.runtime_config import runtime_config
from app.utils.time import utcnow

# Names re-exported from extracted leaf modules (Phase 0). Listing them here
# keeps ruff F401 from pruning symbols that metadata_agent no longer uses
# locally but still exposes to legacy callers (`from app.services.metadata_agent
# import SUPPORTED_METADATA_SOURCES`, etc.).
__all__ = [
    "DEFAULT_METADATA_SOURCE",
    "SUPPORTED_METADATA_SOURCES",
    "get_metadata_source_catalog",
    "is_metadata_source_available",
    "normalize_metadata_source_type",
    "resolve_metadata_source",
    # episode_reconcile: used by metadata_repository; re-exported for tests.
    "_seasons_map_from",
    "reconcile_episode",
    # wiki_query / wiki_classify: re-exported for tests (judge path moved to
    # metadata_wiki_judge in Phase 5; these are no longer used locally).
    "_candidate_queries",
    "_classify_wikipedia_page",
    "_clean_query",
    "_work_name_prefix",
    # wikipedia_client: the two _execute_* back the wikipedia @tool wrappers
    # below; these four are re-exported only for tests (ma.X).
    "_WIKIPEDIA_USER_AGENT",
    "_fetch_wikipedia_page_image",
    "_is_disambiguation_category",
    "_wikipedia_client",
    "_cache_source_key",
    "_normalize_title",
]

logger = logging.getLogger(__name__)

_RESOURCE_MATCH_SCOPE_FIELDS = (
    "series_id", "movie_id", "collection_id", "search_title", "is_batch", "batch_scope",
)


# ---------------------------------------------------------------------------
# LangChain tools
# ---------------------------------------------------------------------------


@tool
async def search_tmdb(query: str) -> str:
    """Search TMDB API for TV shows and movies.

    Use this in TMDB source mode to find candidate works. Returns candidates sorted by rating.
    For anime, try Japanese romanized title. For Western shows, use English.

    Args:
        query: Search query string (optimize for TMDB: English or romanized Japanese)

    Returns:
        JSON: {"success": true, "data": [{tmdb_id, media_type, title_cn, title_en,
        original_title, year, overview, rating, poster_path, genre}]}
    """
    result = await _execute_search_tmdb(query)
    return json.dumps(result, ensure_ascii=False)


@tool
async def get_tmdb_details(tmdb_id: str, media_type: str) -> str:
    """Get full TMDB details including episode/season structure.

    Use when you need to verify season numbers, episode counts, or status.
    Essential for resolving which season an episode belongs to.

    Args:
        tmdb_id: TMDB ID (integer as string, e.g. "85937")
        media_type: "tv" or "movie"

    Returns:
        JSON: {success, data: {number_of_episodes, number_of_seasons, status, genre,
        seasons: [{season_number, episode_count, name}], poster_url, first_air_date, ...}}
    """
    result = await _execute_get_tmdb_details(tmdb_id, media_type)
    return json.dumps(result, ensure_ascii=False)


@tool
async def search_wikipedia(query: str, lang: str = "en") -> str:
    """Search Wikipedia for pages matching the query.

    Use this in Wikipedia source mode to search Wikipedia directly.
    Use lang="zh" for Chinese titles, "ja" for Japanese.

    Args:
        query: Search query
        lang: Language code: "en", "zh", "ja" (default "en")

    Returns:
        JSON: {"success": true, "data": [{title, page_id, url, summary}]}
    """
    result = await _execute_search_wikipedia(query, lang)
    return json.dumps(result, ensure_ascii=False)


@tool
async def get_wikipedia_page(title: str, lang: str = "en") -> str:
    """Get full Wikipedia page content with categories.

    Use to extract the canonical name of a work and verify its type.
    Categories help determine if something is a TV series vs film vs anime.

    Args:
        title: Exact Wikipedia page title (from search_wikipedia results)
        lang: Language code: "en", "zh", "ja" (default "en")

    Returns:
        JSON: {success, data: {title, page_id, url, summary, categories}}
    """
    result = await _execute_get_wikipedia_page(title, lang)
    return json.dumps(result, ensure_ascii=False)


@tool
def finalize(result_json: str) -> str:
    """Submit the final metadata result. ALWAYS call this to end the task.

    Call when you have identified the work OR confirmed no match exists.

    Args:
        result_json: JSON string matching this schema:
          Required: found(bool), clean_title(str), content_type("tv"|"movie")
          When found=true: matched_entity with at minimum external_id, title_cn, title_en
          When found=false: reason(str)
          Optional: inferred_episode(int), inferred_season(int), inferred_fields,
            ambiguous(bool), ambiguous_candidates(list), confidence(float)
          Season rule: when the title carries NO season marker, never guess —
            verify against the tool results' number_of_seasons/seasons: a
            single-season work → inferred_season=1; a multi-season work (or
            missing seasons data) → leave inferred_season null and return
            ambiguous=true with the plausible seasons in ambiguous_candidates.
          Year rule: when the input includes a title_year hint, prefer
            candidates whose year matches; a conflicting year (beyond ±1) is
            strong evidence AGAINST a candidate.

    Returns:
        "FINALIZED"
    """
    return "FINALIZED"


def _title_year_hint(year: int) -> str:
    """Explicit title-year hint line for the agent's user message."""
    return (
        f"\nRelease year parsed from the title: {year}. Prefer candidates "
        "whose year matches; a conflicting year (beyond ±1) is strong evidence "
        "AGAINST a candidate (likely a same-title remake or a different "
        "franchise entry)."
    )


def _validate_inferred_season(meta: ResourceMetadata) -> None:
    """Deterministic backstop for the "season is never guessed" invariant.

    The LLM's ``inferred_season`` is only trusted when the matched entity's
    season evidence actually supports it. Without evidence a guess cannot be
    verified, so it is dropped and the resource is marked ``season_ambiguous``
    (routed to the "季号不确定" human decision) instead of creating/linking a
    potentially wrong season work.

    Season 0 (specials, the Plex convention emitted by the parser) is a
    structural marker rather than a guess and is left untouched.
    """
    if meta.content_type != "tv" or not meta.found or meta.season is None:
        return
    if meta.season == 0:
        return
    entity = meta.matched_entity or {}
    if meta.season == entity.get("subject_season"):
        return
    seasons_map = _seasons_map_from(entity)
    if meta.season in seasons_map:
        return
    count = verified_season_count(entity)
    if count is not None and 1 <= meta.season <= count:
        return
    logger.warning(
        "[metadata_agent] dropped unverified inferred_season=%s for %r "
        "(seasons=%s, number_of_seasons=%s)",
        meta.season,
        (meta.clean_title or "")[:80],
        sorted(seasons_map),
        entity.get("number_of_seasons"),
    )
    meta.season = None
    meta.season_ambiguous = True


def _apply_verified_season_default(meta: ResourceMetadata) -> None:
    """Verified season default: the season number is never guessed.

    A TV result whose title carries no season marker (``meta.season is None``)
    uses a season-granular subject's own verified title marker first, then
    defaults to season 1 ONLY when the matched entity's seasons evidence
    (``number_of_seasons`` / ``seasons``) proves the work has exactly one
    season. Multi-season works — or works with no usable seasons data — stay
    season-less and are marked ``season_ambiguous`` so the apply layer routes
    the resource to a "季号不确定" human decision instead.
    """
    if meta.content_type != "tv" or meta.season is not None or not meta.found:
        return
    entity = meta.matched_entity or {}
    subject_season = entity.get("subject_season")
    if type(subject_season) is int and subject_season >= 1:
        meta.season = subject_season
        meta.season_ambiguous = False
    elif verified_season_count(entity) == 1:
        meta.season = 1
        # A season pinned by evidence is no longer ambiguous, even if the
        # validation step had flagged an unsupported inferred season earlier.
        meta.season_ambiguous = False
    else:
        meta.season_ambiguous = True


def _clamp_finalize_genre(finalize_dict: dict) -> None:
    """Clamp any producer-emitted genres to the closed TMDB set.

    LLM paths (ReAct finalize, wiki/web-fallback judge) are steered toward the
    canonical set by the injected genre prompt block; this is the
    deterministic exit gate applied at the unified finalize-consumption
    point — unknown values are dropped and an empty result becomes None
    ("not provided"), so genre never blocks or pollutes a match.
    """
    me = finalize_dict.get("matched_entity") or {}
    if not me:
        return
    me["genre"] = normalize_genres(me.get("genre")) or None
    finalize_dict["matched_entity"] = me


def _normalize_finalize_dates(finalize_dict: dict) -> None:
    """Deterministic date-key normalization at the finalize-consumption point.

    Producers disagree on date key names — TMDB tool results carry
    ``first_air_date`` while the upserts only read ``start_date`` (series) /
    ``release_date`` (movie), and the LLM does not always copy the value
    under the key the upsert expects. Copies the value across when the
    upsert's key is missing; never overwrites an existing value.
    """
    me = finalize_dict.get("matched_entity") or {}
    if not me:
        return
    if finalize_dict.get("content_type") == "movie":
        target, fallbacks = "release_date", ("first_air_date", "start_date")
    else:
        target, fallbacks = "start_date", ("first_air_date", "release_date")
    if me.get(target):
        return
    for key in fallbacks:
        if me.get(key):
            me[target] = me[key]
            break


async def _hydrate_tmdb_movie_fallback(finalize_dict: dict) -> None:
    """Backfill a grounded IMDb movie fallback from its exact TMDB identity."""
    if not finalize_dict.get("found") or finalize_dict.get("content_type") != "movie":
        return
    entity = finalize_dict.get("matched_entity")
    if not isinstance(entity, dict) or entity.get("external_source") != "imdb":
        return
    external_id = entity.get("external_id")
    if not isinstance(external_id, str) or re.fullmatch(r"imdb:tt[0-9]+", external_id) is None:
        return

    found = await _execute_find_tmdb_movie_by_imdb(external_id)
    results = found.get("data") or []
    if not found.get("success") or len(results) != 1 or not isinstance(results[0], dict):
        return
    tmdb_id = results[0].get("id")
    if isinstance(tmdb_id, bool) or not isinstance(tmdb_id, int) or tmdb_id < 1:
        return
    detail_result = await _execute_get_tmdb_details(str(tmdb_id), "movie")
    details = detail_result.get("data") or {}
    if not detail_result.get("success") or details.get("tmdb_id") != tmdb_id:
        return

    alt_titles = []
    for value in [
        *(entity.get("alt_titles") or []),
        entity.get("title_cn"), entity.get("title_en"), entity.get("original_title"),
    ]:
        if isinstance(value, str) and value and value not in alt_titles:
            alt_titles.append(value)
    alt_external_ids = []
    seen_ids = set()
    for value in [
        *(entity.get("alt_external_ids") or []),
        {"source": "imdb", "id": external_id},
    ]:
        if not isinstance(value, dict):
            continue
        key = (value.get("source"), value.get("id"))
        if all(key) and key not in seen_ids:
            seen_ids.add(key)
            alt_external_ids.append(value)

    hydrated = {
        **entity,
        "external_source": "tmdb",
        "external_id": f"tmdb:{tmdb_id}",
        "alt_external_ids": alt_external_ids,
        "alt_titles": alt_titles,
    }
    for source, target in (
        ("title_cn", "title_cn"),
        ("title_en", "title_en"),
        ("original_title", "original_title"),
        ("overview", "description"),
        ("poster_url", "poster_url"),
        ("vote_average", "rating"),
        ("genre", "genre"),
        ("status", "status"),
        ("release_date", "release_date"),
        ("runtime", "runtime"),
        ("is_anime", "is_anime"),
    ):
        value = details.get(source)
        if value is not None:
            hydrated[target] = value
    finalize_dict["matched_entity"] = hydrated


def _parse_genre_array(text: str) -> list[str]:
    """Extract the first JSON array from an LLM reply and clamp it."""
    m = re.search(r"\[.*\]", text or "", flags=re.DOTALL)
    if not m:
        return []
    try:
        return normalize_genres(json.loads(m.group(0)))
    except (json.JSONDecodeError, TypeError):
        return []


# Synopsis→genre inference is content-addressed (same title + synopsis excerpt
# always yields the same verdict), yet the same fresh work is re-finalized once
# per resource (batch pack + episodes in one fetch cycle), so repeat calls buy
# nothing. Memoize successful non-empty verdicts process-locally, bounded by a
# clear-at-cap; failures and unparseable replies stay uncached so the next
# finalization retries them (best-effort semantics unchanged).
_GENRE_INFERENCE_CACHE: dict[str, list[str]] = {}
_GENRE_INFERENCE_CACHE_MAX = 512


def _genre_inference_cache_key(title: str, excerpt: str) -> str:
    return hashlib.sha256(f"{title}\n{excerpt}".encode()).hexdigest()


async def _attach_tmdb_episode_list(finalize_dict: dict) -> None:
    """P4: fill ``episode_list`` for a tmdb-primary TV match (wikipedia symmetry).

    TMDB series details carry ``seasons[]`` but no per-episode data, so Episode
    rows need one ``GET /tv/{id}/season/{n}`` per season
    (``fetch_tmdb_episode_list``). The merged ``episode_list`` flows through
    the existing P2 consumption path (``create_or_update_series_from_external``
    → ``upsert_episodes``) exactly like the wikipedia attach. Single-source
    rule: only fires for a found TV result whose matched entity carries a tmdb
    id plus a seasons list (web-fallback entities are identity-only and have
    their seasons stripped, so they never reach the fetch). Best-effort: any
    failure leaves the entity untouched.
    """
    if not finalize_dict.get("found") or finalize_dict.get("content_type") != "tv":
        return
    me = finalize_dict.get("matched_entity") or {}
    if not me or me.get("episode_list"):
        return
    ext = str(me.get("external_id") or "")
    source = str(me.get("external_source") or "").lower()
    m = re.search(r"tmdb[^0-9]*(\d+)", ext, flags=re.IGNORECASE)
    tmdb_id = m.group(1) if m else (ext if source == "tmdb" and ext.isdigit() else None)
    seasons = me.get("seasons") or []
    if not tmdb_id or not seasons:
        return
    episodes = await fetch_tmdb_episode_list(tmdb_id, seasons)
    if episodes:
        me["episode_list"] = episodes
        finalize_dict["matched_entity"] = me
        logger.info(
            "[metadata_agent] tmdb episode fill for %s: %d episodes across %d seasons",
            ext, len(episodes), len(seasons),
        )


# ---------------------------------------------------------------------------
# Main agent class
# ---------------------------------------------------------------------------


def _llm_config_signature() -> tuple[str, str, str, float, bool]:
    """The runtime LLM settings baked into a constructed agent's client.

    ``ChatOpenAI`` (base URL / key / model / temperature) and the per-source
    graph caches are fixed at construction, so a config change must rebuild the
    singleton. The signature is process-local but computed from
    ``runtime_config``, which every worker job refreshes from the DB first.
    """
    return (
        runtime_config.llm_model,
        runtime_config.llm_base_url,
        runtime_config.llm_api_key,
        runtime_config.llm_temperature,
        runtime_config.llm_enable_thinking,
    )


class UnifiedMetadataAgent:
    """ReAct metadata agent backed by LangGraph.

    Usage:
        agent = UnifiedMetadataAgent()

        # Production: process a FileResource (writes to DB)
        await agent.process(resource, channel, db)

        # Eval/testing: stateless title-only extraction
        result: ResourceMetadata = await agent.process_title_only(raw_title)
    """

    # Cap the ReAct loop well below the default. A focused run needs ~3-5
    # tool calls (search + 1-2 page/details + finalize); 25 steps allows that
    # with headroom while preventing the runaway case where the agent chases
    # irrelevant pages for 20+ calls until it hits the limit. Hitting the cap
    # raises "Recursion limit..." which _classify_failure treats as transient
    # (retried with backoff), so legitimate-but-long runs get another shot.
    MAX_LANGGRAPH_RECURSION_LIMIT: ClassVar[int] = 25

    def __init__(self) -> None:
        # Snapshot of the LLM settings baked into ``self._model``/``_agents``.
        # ``get_agent`` compares it against the current runtime config and
        # rebuilds when it drifts (e.g. a worker job refreshed DeepSeek creds).
        self._llm_config_signature = _llm_config_signature()
        self._model = ChatOpenAI(
            model=runtime_config.llm_model,
            api_key=runtime_config.llm_api_key,
            base_url=runtime_config.llm_base_url,
            # Config resets can retire a model while old runs still use it.
            # Do not keep idle sockets attached to retired client instances.
            http_client=outbound_http.client(
                timeout=60, allowed_origins=[runtime_config.llm_base_url], keepalive_connections=0,
            ),
            http_async_client=outbound_http.async_client(
                timeout=60, allowed_origins=[runtime_config.llm_base_url], keepalive_connections=0,
            ),
            # The default stays at 0.1, not lowered to 0: the metadata-corpus
            # cassettes fingerprint the full request body
            # (tests/metadata_corpus/replay.py `request_key`) and pin exact call
            # counts, so changing non-Kimi models would invalidate all recorded
            # LLM evidence. Test determinism comes from those recordings, not
            # from sampling. runtime_config only deviates for provider-mandated
            # values such as Kimi for Coding's required temperature=1.
            temperature=runtime_config.llm_temperature,
            # The upstream relay (LLM_BASE_URL) fails two ways, tuned
            # separately because they want opposite handling:
            #   - TLS drops (APIConnectionError): fast-fail, so retries are
            #     cheap. max_retries=3 (4 attempts, SDK exponential backoff)
            #     absorbs the bulk in-process instead of deferring each dropped
            #     resource to the next fetch cycle.
            #   - Slow-but-successful calls (APITimeoutError): a ReAct step
            #     with full prompt + history can exceed 30s. The SDK retries
            #     timeouts too, so such a call is killed 4x under timeout=30
            #     and never completes; timeout=60 lets that tail succeed on
            #     the first attempt. Worst case (a truly hung call) is
            #     ~4x60s + backoff ≈ 4 min per resource, acceptable for a
            #     background fetch.
            # A total failure is still classified transient (not cached) by
            # _classify_failure, so this only tightens the in-process budget.
            timeout=60,
            max_retries=3,
            # F6: forward the thinking switch in both spellings — sglang/vLLM
            # only honor ``chat_template_kwargs.enable_thinking``; without it
            # the judge/ReAct calls pay full chain-of-thought latency (a
            # 216s judge blew the 60s call budget via retries).
            extra_body=runtime_config.llm_extra_body(),
        )
        self._agents: dict[str, Any] = {}
        # Work-level short-circuit index (S1) - encapsulated in WorkTitleIndex.
        self._title_index_store = WorkTitleIndex()

    def _tools_for_source(self, data_source_type: str) -> list[Any]:
        """Return the exact tool surface for one metadata data source.

        ``normalize_metadata_source_type`` already collapses every legacy
        value onto wikipedia, and bangumi runs search-then-judge instead of
        ReAct, so only tmdb needs a distinct tool set here.
        """
        source = normalize_metadata_source_type(data_source_type)
        if source == "tmdb":
            return [search_tmdb, get_tmdb_details, finalize]
        return [search_wikipedia, get_wikipedia_page, finalize]

    def _agent_for_source(self, data_source_type: str) -> Any:
        """Lazily build a ReAct graph whose tools are limited to one source."""
        source = normalize_metadata_source_type(data_source_type)
        if source not in self._agents:
            self._agents[source] = create_react_agent(
                model=self._model,
                tools=self._tools_for_source(source),
                prompt=_SYSTEM_PROMPT,
            )
        return self._agents[source]

    async def _ensure_genre(self, finalize_dict: dict) -> None:
        """Genre fallback: infer from the synopsis when nothing else yielded one.

        Runs after ``_clamp_finalize_genre`` at the unified finalize-consumption
        point. Fires only when the matched entity has no genre but carries a
        description — one cheap LLM call classifies the synopsis into the
        closed TMDB set (result clamped again). Repeat finalizations of the same
        title+synopsis hit the process-local ``_GENRE_INFERENCE_CACHE`` instead
        of re-calling. Any failure leaves genre unset; it never blocks or
        invalidates the match.
        """
        me = finalize_dict.get("matched_entity") or {}
        if not me or me.get("genre"):
            return
        desc = (me.get("description") or "").strip()
        if not desc:
            return
        title = (
            me.get("title_cn") or me.get("title_en")
            or me.get("original_title") or me.get("canonical_name") or ""
        )
        excerpt = desc[:1000]
        genres = _GENRE_INFERENCE_CACHE.get(_genre_inference_cache_key(title, excerpt))
        if genres is None:
            try:
                resp = await self._model.ainvoke([
                    SystemMessage(content=genre_inference_system_prompt()),
                    HumanMessage(content=f"{title}\n\n{excerpt}"),
                ])
                content = resp.content
                if not isinstance(content, str):
                    content = json.dumps(content, ensure_ascii=False)
                genres = _parse_genre_array(content)
            except Exception as e:  # noqa: BLE001 — best-effort fallback
                logger.debug("[metadata_agent] genre inference failed: %s", e)
                return
            if genres:
                if len(_GENRE_INFERENCE_CACHE) >= _GENRE_INFERENCE_CACHE_MAX:
                    _GENRE_INFERENCE_CACHE.clear()
                _GENRE_INFERENCE_CACHE[_genre_inference_cache_key(title, excerpt)] = genres
        if genres:
            me["genre"] = list(genres)
            finalize_dict["matched_entity"] = me
            logger.info(
                "[metadata_agent] genre inferred from synopsis for %r: %s",
                title[:60], genres,
            )

    # ── Work-level short-circuit (S1) ──

    async def _find_known_work(
        self, resource: Any, db: AsyncSession
    ) -> tuple[str, str] | None:
        """Return (work_type, work_id) if the resource's pre-parsed title
        exactly (after normalization) matches one known TVSeries/Movie, else
        None. Ambiguous titles (mapping to >1 work) return None so the agent
        runs instead of guessing.
        """
        return await self._title_index_store.find(resource, db)

    async def recover_listing_identity(self, resource: Any, db: AsyncSession) -> bool:
        """Resolve a late numbered listing using the same exact title index."""
        from app.services.listing_identity import recover_tv_from_listing

        return await recover_tv_from_listing(db, resource, self._title_index_store)

    # ── AudioWork resolution (ASMR / music / drama CD / radio) ──

    async def _resolve_audio_work(
        self,
        resource: Any,
        channel: Any,
        db: AsyncSession,
        audio_type: str,
        force_refresh: bool,  # noqa: ARG002 - kept for signature parity
    ) -> ResourceMetadata | None:
        """Resolve an audio-marked resource into an AudioWork entity."""
        return await _resolver._resolve_audio_work(
            resource, channel, db, audio_type, force_refresh
        )

    async def _build_series_history_context(
        self, resource: Any, db: AsyncSession
    ) -> str | None:
        """Few-shot context for the production prompt: when the title likely
        belongs to an already-known series (local fuzzy match), include that
        series' numbering convention and a few past sibling parses, so the
        model assigns season/episode consistently with previous runs (e.g.
        absolute-across-seasons vs per-season numbering).
        """
        from app.services.metadata_service import (  # lazy: import cycle
            extract_search_title,
            match_series_by_title,
        )

        search_title = getattr(resource, "search_title", None)
        if not search_title and hasattr(resource, "title_cn"):
            search_title = extract_search_title(resource)
        if not search_title:
            return None
        series, ratio = await match_series_by_title(db, search_title)
        if series is None or ratio < 70:
            return None

        from sqlalchemy import select

        from app.models.file_resource import FileResource
        from app.services.metadata_episode_reconcile import seasons_map_for_work

        siblings = (await db.execute(
            select(FileResource).where(
                FileResource.series_id == series.id,
                FileResource.is_batch.is_(False),
                FileResource.episode.isnot(None),
                FileResource.episode_confidence.in_(["reconciled", "manual"]),
            ).order_by(FileResource.created_at.desc()).limit(5)
        )).scalars().all()

        title = series.title_cn or series.title_en or series.original_title or "?"
        parts = [
            f"\nPossible same-work series in the local library: {title} "
            f"(title similarity {ratio}%).",
        ]
        seasons = seasons_map_for_work(series)
        if seasons:
            parts.append(f"Per-season episode counts: {seasons}")
        if siblings:
            parts.append("Past parsed releases of this work (title -> numbering):")
            for r in siblings:
                num = f"S{r.season}E{r.episode}"
                if r.absolute_episode:
                    num += f" (absolute {r.absolute_episode}, {r.episode_confidence})"
                parts.append(f"  {r.title_raw[:90]} -> {num}")
        parts.append(
            "If this title belongs to that work, keep season/episode consistent "
            "with the examples above; when the title only gives an "
            "absolute-across-seasons number, convert it to the per-season "
            "number using the counts above."
        )
        return "\n".join(parts)

    async def _build_same_title_context(
        self, resource: Any, db: AsyncSession
    ) -> str | None:
        """Local same-title works list for the production prompt.

        Only local-DB info exists when the message is built (before the ReAct
        loop), so instead of collection-based injection we list the local
        works that collide on the search title — the actual error mode is
        linking to the wrong EXISTING local work (攻壳机动队 1995 movie vs
        攻壳机动队 2026 series). Injected only when ≥2 works collide.
        """
        from app.services.metadata_service import (  # lazy: import cycle
            _find_same_title_works,
            extract_search_title,
            format_same_title_works_context,
        )

        search_title = getattr(resource, "search_title", None)
        if not search_title and hasattr(resource, "title_cn"):
            search_title = extract_search_title(resource)
        if not search_title:
            return None
        works = await _find_same_title_works(db, search_title)
        if len(works) < 2:
            return None
        return format_same_title_works_context(works)

    # ── Production entry ──

    async def process(
        self,
        resource: Any,
        channel: Any,
        db: AsyncSession,
        force_refresh: bool = False,
    ) -> ResourceMetadata | None:
        """Process a FileResource: extract metadata and persist to DB.

        Writes search_title, episode, season, series_id/movie_id to the
        FileResource. Upserts TVSeries or Movie as needed. Caches result
        in MetadataCache.

        ``force_refresh`` skips the cache *read* so retry-eligible resources
        re-run the agent live even when a (possibly stale or transient-failure)
        cache entry exists. Transient failures are never written to the cache,
        so a timeout/LLM-format error can no longer poison future runs.
        """
        raw_title = getattr(resource, "title_raw", "") or ""
        if not raw_title.strip():
            return None

        from app.services.franchise_service import enforce_franchise_resource_invariant, is_franchise_resource

        if is_franchise_resource(resource):
            enforce_franchise_resource_invariant(resource)
            return None

        # A *previously matched* collection-only / multi-work pack is already
        # associated through ``collection_id`` or ``resource_work_links`` even
        # though it carries no flat work FK. Re-running work matching would
        # guess a single season, overwrite the failure state, and still leave
        # the links untouched. Treat the existing association as successful.
        # A fresh resource can also carry a deterministic collection hint from
        # torrent inspection before its first metadata pass; that must still
        # run matching to enrich the work details.
        already_matched = getattr(resource, "metadata_matched_at", None) is not None
        if not (
            getattr(resource, "series_id", None)
            or getattr(resource, "movie_id", None)
            or getattr(resource, "audio_work_id", None)
        ):
            from app.services.metadata_service import _has_work_association

            if (force_refresh or already_matched) and _has_work_association(resource):
                resource.metadata_matched_at = resource.metadata_matched_at or utcnow()
                resource.metadata_attempts = int(
                    getattr(resource, "metadata_attempts", 0) or 0
                ) + 1
                resource.last_metadata_attempt_at = utcnow()
                resource.metadata_failure_type = None
                return ResourceMetadata(
                    clean_title=resource.search_title or raw_title,
                    found=True,
                    content_type="tv",
                )

        if (resource.series_id or resource.movie_id) and not force_refresh:
            from app.services.metadata_service import reconcile_linked_series_resource

            await reconcile_linked_series_resource(db, resource)
            resource.metadata_matched_at = utcnow()
            return ResourceMetadata(
                clean_title=resource.search_title or raw_title,
                content_type="movie" if resource.movie_id else "tv",
                found=True,
                season=resource.season,
                episode=resource.episode,
                season_ambiguous=resource.episode_confidence == "ambiguous",
            )

        # Forced lookup must not flush a manual link before external I/O.
        if not force_refresh and await self._apply_manual_mapping(resource, channel, db):
            return ResourceMetadata(
                clean_title=resource.search_title or raw_title,
                content_type="movie" if resource.movie_id else "tv",
                found=True,
                season=resource.season,
                episode=resource.episode,
                season_ambiguous=resource.episode_confidence == "ambiguous",
            )

        mapping_scope = await self._manual_mapping_scope(resource, channel, db)
        resource_scope = tuple(getattr(resource, field, None) for field in _RESOURCE_MATCH_SCOPE_FIELDS)

        # Resolve the channel's data source up front so the cache lookup is
        # source-scoped (a bangumi channel must not hit a stale wikipedia cache entry).
        data_source_type = resolve_metadata_source(getattr(channel, "metadata_source", None))

        from app.services.movie_release_evidence import check_movie_candidate

        # 0. Cache check — skipped on force_refresh. Legacy cache rows that
        # recorded a *transient* failure (timeout / "did not call finalize")
        # are also ignored and re-run live, since the cached outcome is not
        # trustworthy. Definitive results (found / not_found / non_work) are
        # applied directly without spending another LLM call.
        cached: ResourceMetadata | None = None
        cached_failure: str | None = None
        if not force_refresh:
            cached = await self._get_cache(raw_title, data_source_type, db)
            if cached is not None:
                cached = await check_movie_candidate(db, resource, cached)
            cached_failure = _classify_failure(cached) if cached is not None else None
            # Successful and definite non-work verdicts remain immediate.
            # A plain not_found is deferred until after the local historical
            # title index: a sibling linked since the miss was cached is newer,
            # stronger evidence and must be allowed to repair the resource.
            if cached is not None and cached_failure in (None, "non_work"):
                resource_season = getattr(resource, "season", None)
                cached_season_conflict = (
                    cached.found
                    and cached.content_type == "tv"
                    and resource_season is not None
                    and cached.season is not None
                    and cached.season != resource_season
                )
                if not cached_season_conflict:
                    if not await self._lookup_scope_is_current(resource, channel, db, resource_scope, mapping_scope):
                        return None
                    _repo._fill_subtitle_group(cached, resource)
                    await self._apply_to_resource(cached, resource, channel, db)
                    _record_metadata_attempt(resource, cached)
                    return cached

        # 0b. Work-level short-circuit (S1): if the pre-parser's title already
        # matches a known TVSeries/Movie (exact after normalization), link
        # directly without an LLM call. New episodes/releases of an
        # already-identified work skip the agent entirely. Ambiguous titles
        # fall through to the agent. Not cached in MetadataCache (the cache is
        # keyed by raw_title; this index IS the cross-title cache) - the
        # resource is marked matched so the backfill won't revisit it.
        #
        # A user-requested force refresh must also bypass this live title
        # index. Otherwise an already-linked work with missing metadata (for
        # example start_date/release_date, which supplies the required year)
        # would be relinked locally without ever querying the metadata source.
        known = None if force_refresh else await self._find_known_work(resource, db)
        resource_season = getattr(resource, "season", None)
        title_year = getattr(resource, "title_year", None)
        if known is not None and (title_year or resource_season is not None):
            from app.models.movie import Movie
            from app.models.series import TVSeries
            from app.services.metadata_service import _year_mismatch

            tv = known[0] == "tv"
            work = await db.get(TVSeries if tv else Movie, known[1])
            if work is None or (
                tv and resource_season is not None and work.season_number != resource_season
            ) or _year_mismatch(
                title_year, work.start_date if tv else work.release_date
            ):
                known = None
        if known is not None:
            if not await self._lookup_scope_is_current(resource, channel, db, resource_scope, mapping_scope):
                return None
            if cached is not None:
                _repo._fill_subtitle_group(cached, resource)
            work_type, work_id = known
            if work_type == "movie":
                resource.movie_id = work_id
                resource.series_id = None
            else:
                resource.series_id = work_id
                resource.movie_id = None
                # The short-circuit bypasses _apply_to_resource, so episode
                # reconciliation must run here: a new release of an already
                # known work that numbers episodes absolutely across seasons
                # ("... 第四季 - 89") would otherwise keep the absolute number
                # forever. Uses the shared post-link reconcile (history
                # convention → collection-member absolute locate → per-season
                # arithmetic → verified season default from the work's own
                # identity).
                from app.models.series import TVSeries
                from app.services.metadata_service import (
                    reconcile_linked_series_resource,
                )
                series_row = await db.get(TVSeries, work_id)
                if series_row is not None:
                    before = (resource.season, resource.episode)
                    await reconcile_linked_series_resource(
                        db, resource, series=series_row
                    )
                    if (resource.season, resource.episode) != before:
                        logger.info(
                            "[metadata_agent] short-circuit reconciled %r -> S%sE%s (abs %s)",
                            raw_title[:60], resource.season, resource.episode,
                            resource.absolute_episode,
                        )
            resource.metadata_matched_at = utcnow()
            resource.metadata_attempts = int(
                getattr(resource, "metadata_attempts", 0) or 0
            ) + 1
            resource.last_metadata_attempt_at = utcnow()
            resource.metadata_failure_type = None  # success
            if not resource.search_title:
                resource.search_title = (
                    resource.title_cn or resource.title_en or raw_title
                )[:200]
            logger.info(
                "[metadata_agent] short-circuit matched %r -> %s %s (no LLM)",
                raw_title[:80], work_type, work_id,
            )
            return ResourceMetadata(
                clean_title=resource.search_title or "",
                found=True,
                content_type=work_type,
            )

        # No historical work alias superseded the definitive cached miss.
        # Apply it now without spending another network/LLM call.
        if cached is not None and cached_failure == "not_found":
            if not await self._lookup_scope_is_current(resource, channel, db, resource_scope, mapping_scope):
                return None
            _repo._fill_subtitle_group(cached, resource)
            await self._apply_to_resource(cached, resource, channel, db)
            _record_metadata_attempt(resource, cached)
            return cached

        # 0c. Non-media (software / cracked tools) -> non_work, never retried.
        if _is_non_media(raw_title):
            if not await self._lookup_scope_is_current(resource, channel, db, resource_scope, mapping_scope):
                return None
            if cached is not None:
                _repo._fill_subtitle_group(cached, resource)
            meta = ResourceMetadata(
                clean_title=raw_title[:200],
                found=False,
                content_type="tv",
                reason="non-media release (software / tool), not a TV/movie work",
            )
            await self._apply_to_resource(meta, resource, channel, db)
            _record_metadata_attempt(resource, meta)
            if _classify_failure(meta) != "transient":
                await self._set_cache(raw_title, data_source_type, meta, db)
            return meta

        # 0d. AudioWork detection: a title with strong audio-only markers
        # (ASMR / FLAC / soundtrack / drama CD / radio) is not a TV/movie work.
        # Resolve it into an AudioWork entity via a general-purpose source
        # (Wikipedia / wigolo fallback; TMDB falls back to Wikipedia) with a title-stub
        # fallback, so these resources stop cycling as non_work/not_found.
        # Runs AFTER the TV/movie short-circuit so an OP/ED theme whose title
        # already matches a known series still links to that series.
        audio_type = _detect_audio_work_type(raw_title)
        has_manual_work_target = mapping_scope is not None and any(mapping_scope[1:3])
        if audio_type is not None and not has_manual_work_target:
            meta = await self._resolve_audio_work(
                resource, channel, db, audio_type, force_refresh
            )
            if meta is not None:
                _record_metadata_attempt(resource, meta)
                if _classify_failure(meta) != "transient":
                    await self._set_cache(raw_title, data_source_type, meta, db)
                return meta

        # 1. Build context - if the chosen source's credentials are
        # missing/disabled, we still run its graph (the per-source search helper
        # no-ops on missing keys) but log a warning so it is debuggable.
        if not is_metadata_source_available(data_source_type):
            logger.warning(
                "[metadata_agent] channel %s source=%r is not available (disabled or "
                "missing credentials); search will return no external candidates",
                getattr(channel, "id", "?"), data_source_type,
            )
        message = self._build_production_message(
            resource, channel, data_source_type,
            series_context=await self._build_series_history_context(resource, db),
            same_title_context=await self._build_same_title_context(resource, db),
        )

        # 2. Run metadata: search-first + single-LLM-judge for wikipedia (S3,
        # 1 LLM call + parallel searches); bangumi runs the same shape against
        # the Bangumi subject API; ReAct for other sources.
        if normalize_metadata_source_type(data_source_type) == "wikipedia":
            finalize_dict, search_info = await self._run_search_then_judge(
                raw_title, data_source_type, resource=resource,
                fallback_sources=getattr(channel, "metadata_fallback_sources", None),
            )
        elif normalize_metadata_source_type(data_source_type) == "bangumi":
            from app.services.metadata_bangumi import run_bangumi_search_then_judge

            finalize_dict, search_info = await run_bangumi_search_then_judge(
                self._model, raw_title, resource=resource,
            )
            # Same ordered web-search fallback as the other sources (identity only).
            finalize_dict, search_info = await self._maybe_web_fallback(
                finalize_dict, search_info, raw_title, resource=resource,
                fallback_sources=getattr(channel, "metadata_fallback_sources", None),
            )
        else:
            finalize_dict, search_info = await self._run_react(message, data_source_type)
            if normalize_metadata_source_type(data_source_type) == "tmdb":
                # P4: same ordered web-search fallback as the wikipedia path, then the
                # symmetric per-episode fill for tmdb-primary TV works.
                finalize_dict, search_info = await self._maybe_web_fallback(
                    finalize_dict, search_info, raw_title, resource=resource,
                    fallback_sources=getattr(channel, "metadata_fallback_sources", None),
                )
                await _hydrate_tmdb_movie_fallback(finalize_dict)
                await _attach_tmdb_episode_list(finalize_dict)
        finalize_dict["search_method"] = search_info.get("method")
        finalize_dict["data_sources_used"] = search_info.get("data_sources_used") or []
        finalize_dict["source_errors"] = search_info.get("source_errors") or {}
        finalize_dict["search_error"] = search_info.get("error")
        _clamp_finalize_genre(finalize_dict)
        _normalize_finalize_dates(finalize_dict)
        await self._ensure_genre(finalize_dict)

        # 3. Parse
        meta = ResourceMetadata.from_dict(finalize_dict)

        # B3: defense-in-depth - decline a Wikipedia match whose page is a
        # non-work entity (station/company/person/disambiguation). B1 (auto-link
        # gate) and B2 (judge prompt) already steer away from these, but a judge
        # slip or thin-categories fallthrough could still surface one; never
        # upsert a bogus TVSeries from a non-work page. Strips the carried
        # `categories` (a B3-only transport key) from matched_entity afterwards
        # so it never reaches the upsert/cache.
        meta = _validate_matched_entity_kind(meta)
        if meta.matched_entity:
            meta.matched_entity.pop("categories", None)

        # Deterministic season validation before the verified default: drop an
        # inferred season the entity's evidence cannot support.
        _validate_inferred_season(meta)

        # Verified season default (never guess; see helper docstring).
        _apply_verified_season_default(meta)

        # 4. Persist — record the attempt (success or failure) and cache only
        # definitive outcomes. Transient failures are intentionally NOT cached
        # so the next fetch's backfill retries them.
        if not await self._lookup_scope_is_current(resource, channel, db, resource_scope, mapping_scope):
            return None
        from sqlalchemy.exc import IntegrityError

        try:
            async with db.begin_nested():
                if cached is not None:
                    _repo._fill_subtitle_group(cached, resource)
                manual_choice = None
                manual_movie_id = None
                manual_series_id = None
                if force_refresh and await self._apply_manual_mapping(resource, channel, db):
                    manual_choice = ResourceMetadata(
                        clean_title=resource.search_title or raw_title,
                        content_type="movie" if resource.movie_id else "tv",
                        found=True,
                    )
                    manual_movie_id = resource.movie_id
                    manual_series_id = resource.series_id
                if manual_choice is not None and (
                    not meta.found or meta.content_type != manual_choice.content_type
                ):
                    logger.warning("Metadata refresh type conflicts with manual mapping for %s", resource.id)
                    return manual_choice
                if manual_movie_id is not None:
                    from app.services.metadata_service import find_existing_movie_for_external

                    target = None
                    if meta.found and meta.content_type == "movie" and meta.matched_entity:
                        with db.no_autoflush:
                            target = await find_existing_movie_for_external(db, meta.matched_entity)
                    if target is None or target.id != manual_movie_id:
                        logger.warning("Metadata refresh candidate conflicts with manual movie mapping for %s", resource.id)
                        return manual_choice
                if manual_choice is None:
                    checked = await check_movie_candidate(db, resource, meta)
                    if checked is not meta:
                        # The conflict depends on this torrent's video file.
                        # Never store it as a source-wide title cache miss.
                        _record_metadata_attempt(resource, checked)
                        return checked
                if manual_series_id is not None:
                    from app.services.metadata_service import MetadataTargetMismatchError

                    try:
                        async with db.begin_nested():
                            await self._apply_to_resource(
                                meta, resource, channel, db, expected_series_id=manual_series_id,
                            )
                    except MetadataTargetMismatchError:
                        # Undo candidate parsing fields as well as any pending writes.
                        # The manual link was established before this savepoint.
                        await db.refresh(resource)
                        return manual_choice
                else:
                    await self._apply_to_resource(meta, resource, channel, db)
                _record_metadata_attempt(resource, meta)
                if _classify_failure(meta) != "transient":
                    await self._set_cache(raw_title, data_source_type, meta, db)

                return meta
        except IntegrityError as exc:
            if (
                getattr(exc.orig, "sqlstate", None) != "23503"
                and "foreign key constraint failed" not in str(exc.orig).lower()
            ):
                raise
            # A concurrent merge can remove a pending manual target before
            # autoflush. Roll back only this candidate, then verify that the
            # mapping actually changed; unrelated integrity errors still fail.
            await db.refresh(resource)
            if await self._manual_mapping_scope(resource, channel, db) == mapping_scope:
                raise
            return None


    # ── Eval/testing entry ──

    async def process_title_only(
        self,
        raw_title: str,
        data_source_type: str | None = None,
        *,
        fallback_sources: list[str] | None = None,
        season_hint: int | None = None,
    ) -> ResourceMetadata:
        """Stateless, DB-free extraction for evaluation/testing.

        Does NOT read/write any DB entity. Returns ResourceMetadata directly.

        ``season_hint`` carries the season number of the work being refreshed
        (per-season works): the bangumi path uses it to keep its season-aware
        auto-link / judge from pinning a season>1 work to the season-1 entry.
        """
        if not raw_title.strip():
            return ResourceMetadata(clean_title="", found=False, reason="Empty title")

        if not runtime_config.llm_api_key:
            return ResourceMetadata(
                clean_title=raw_title.strip()[:100],
                found=False,
                reason="LLM API key not configured",
            )

        source = normalize_metadata_source_type(data_source_type)
        logger.info("[metadata_agent] process_title_only source=%s title=%r", source, raw_title[:200])
        # S3: search-first + single-LLM-judge for wikipedia; bangumi runs the
        # same shape against the Bangumi subject API; ReAct otherwise.
        if source == "wikipedia":
            finalize_dict, search_info = await self._run_search_then_judge(
                raw_title, source, fallback_sources=fallback_sources
            )
        elif source == "bangumi":
            from app.services.metadata_bangumi import run_bangumi_search_then_judge

            hint_resource = None
            if season_hint:
                # Lightweight stand-in carrying only the season context — the
                # bangumi flow reads every other attribute via getattr with a
                # None default, so this matches passing no resource at all.
                from types import SimpleNamespace

                hint_resource = SimpleNamespace(season=season_hint)
            finalize_dict, search_info = await run_bangumi_search_then_judge(
                self._model, raw_title, resource=hint_resource,
            )
            finalize_dict, search_info = await self._maybe_web_fallback(
                finalize_dict, search_info, raw_title,
                fallback_sources=fallback_sources,
            )
        else:
            message = self._build_title_only_message(raw_title, source)
            finalize_dict, search_info = await self._run_react(message, source)
            if source == "tmdb":
                # P4: same fallback as the wikipedia path (default order here,
                # parity with _run_search_then_judge's title-only call).
                finalize_dict, search_info = await self._maybe_web_fallback(
                    finalize_dict, search_info, raw_title,
                    fallback_sources=fallback_sources,
                )
                await _hydrate_tmdb_movie_fallback(finalize_dict)
                await _attach_tmdb_episode_list(finalize_dict)
        finalize_dict["search_method"] = search_info.get("method")
        finalize_dict["data_sources_used"] = search_info.get("data_sources_used") or []
        finalize_dict["source_errors"] = search_info.get("source_errors") or {}
        finalize_dict["search_error"] = search_info.get("error")
        _clamp_finalize_genre(finalize_dict)
        _normalize_finalize_dates(finalize_dict)
        await self._ensure_genre(finalize_dict)
        meta = ResourceMetadata.from_dict(finalize_dict)

        # Same deterministic season validation as the production path.
        _validate_inferred_season(meta)

        # Verified season default (never guess; see helper docstring).
        _apply_verified_season_default(meta)

        return meta

    # ── Message builders ──

    def _build_title_only_message(
        self,
        raw_title: str,
        data_source_type: str | None = None,
    ) -> str:
        # Only the ReAct sources reach this builder (tmdb via
        # process_title_only, wikipedia via the judge's ReAct fallback);
        # bangumi runs search-then-judge and never builds a ReAct message.
        source = normalize_metadata_source_type(data_source_type)
        source_guidance = {
            "tmdb": (
                "Source mode: TMDB Search. Use TMDB metadata only."
            ),
            "wikipedia": (
                "Source mode: Wikipedia Search. Use Wikipedia metadata only."
            ),
        }[source if source in ("tmdb", "wikipedia") else "wikipedia"]
        message = f"{source_guidance}\n\nAnalyze this RSS entry title:\n\n{raw_title}"
        year = extract_title_year(raw_title)
        if year is not None:
            message += _title_year_hint(year)
        return message

    def _build_production_message(
        self,
        resource: Any,
        channel: Any,
        data_source_type: str = DEFAULT_METADATA_SOURCE,
        series_context: str | None = None,
        same_title_context: str | None = None,
    ) -> str:
        raw = getattr(resource, "title_raw", "")
        source = normalize_metadata_source_type(data_source_type)
        parts = [
            f"Source mode: {source}. Use only this selected metadata source.",
            f"Analyze this RSS entry title:\n\n{raw}",
        ]

        # Add pre-parsed fields as hints
        hints = []
        for attr in (
            "title_cn", "title_en", "subtitle_groups", "subtitle_group", "episode", "season",
            "resolution", "source", "video_codec", "audio_codec",
            "subtitle_type", "container",
        ):
            val = getattr(resource, attr, None)
            if val is not None:
                hints.append(f"  {attr}: {val}")
        if hints:
            parts.append("\nPre-parsed fields (from field_mapping, may be unreliable):")
            parts.extend(hints)

        title_year = getattr(resource, "title_year", None)
        if title_year is not None:
            parts.append(_title_year_hint(title_year))

        if series_context:
            parts.append(series_context)

        if same_title_context:
            parts.append(same_title_context)

        parts.append(
            f"\nChannel: {getattr(channel, 'name', 'unknown')}"
        )

        return "\n".join(parts)

    # ── ReAct execution ──

    async def _run_react(
        self,
        user_message: str,
        data_source_type: str | None = None,
    ) -> tuple[dict, dict]:
        """Execute the ReAct loop and return (finalize_dict, search_info)."""
        config = {"recursion_limit": self.MAX_LANGGRAPH_RECURSION_LIMIT}
        source = normalize_metadata_source_type(data_source_type)
        try:
            logger.info("[metadata_agent] ReAct start source=%s", source)
            result = await self._agent_for_source(source).ainvoke(
                {"messages": [HumanMessage(content=user_message)]},
                config=config,
            )
            logger.info("[metadata_agent] ReAct done source=%s messages=%d", source, len(result.get("messages", [])))
        except Exception as e:
            logger.error("[metadata_agent] ReAct invocation failed: %s", e, exc_info=True)
            return (
                {
                    "found": False,
                    "clean_title": "",
                    "content_type": "tv",
                    "reason": f"Agent error: {e}",
                },
                {"method": None, "data_sources_used": [source], "error": str(e)},
            )

        messages = result.get("messages", [])
        finalize = self._extract_finalize_result(messages)
        if source == "tmdb":
            from app.services.metadata_identity_evidence import ground_tmdb_identity

            finalize = ground_tmdb_identity(finalize, messages)
        elif source == "wikipedia":
            from app.services.metadata_identity_evidence import ground_wikipedia_react_identity

            finalize = ground_wikipedia_react_identity(finalize, messages)
        return finalize, self._extract_search_info(messages)

    async def _run_search_then_judge(
        self,
        raw_title: str,
        data_source_type: str | None = None,
        resource: Any | None = None,
        *,
        web_searcher=None,
        fallback_sources: list[str] | None = None,
    ) -> tuple[dict, dict]:
        """Search-first + single-LLM-judge path (S3) for the wikipedia source.

        Delegates to ``metadata_wiki_judge.run_search_then_judge``; see that
        module for the full search + judge + ReAct-fallback logic.
        """
        return await _wiki_judge.run_search_then_judge(
            self._model,
            raw_title,
            data_source_type,
            resource,
            react_runner=self._run_react,
            msg_builder=self._build_title_only_message,
            web_searcher=web_searcher,
            fallback_sources=fallback_sources,
        )

    async def _maybe_web_fallback(
        self,
        finalize_dict: dict,
        search_info: dict,
        raw_title: str,
        resource: Any | None = None,
        *,
        fallback_sources: list[str] | None = None,
    ) -> tuple[dict, dict]:
        """P4: shared web-search fallback (wigolo) after a TMDB ReAct miss.

        Mirrors the wikipedia path's trigger (``run_search_then_judge`` fires
        the same fallback on found=False): a TMDB coverage gap (work not on
        TMDB, or a mis-titled entry) is closed by a web search over the
        channel's ordered identity-site whitelist (None = default order, [] =
        disabled). The fallback supplies identity/links only - content fields
        are stripped inside ``web_fallback_judge`` so seasons/episodes always
        follow the primary source. A transient ReAct outcome (agent error,
        timeout) is NOT rerouted: masking an infra failure with a definitive
        fallback verdict would cache a wrong not_found.
        """
        if finalize_dict.get("found"):
            return finalize_dict, search_info
        probe = ResourceMetadata.from_dict({
            **finalize_dict, "search_error": search_info.get("error"),
        })
        if _classify_failure(probe) == "transient":
            return finalize_dict, search_info
        fb = await web_fallback_judge(
            self._model, raw_title, resource=resource,
            fallback_sources=fallback_sources,
        )
        if fb is None:  # fallback disabled/unconfigured or empty whitelist
            return finalize_dict, search_info
        fb_finalize, fb_info = fb
        search_info["source_errors"] = {
            **(search_info.get("source_errors") or {}),
            **(fb_info.get("source_errors") or {}),
        }
        search_info["data_sources_used"] = sorted(
            set(search_info.get("data_sources_used") or [])
            | set(fb_info.get("data_sources_used") or [])
        )
        search_info["method"] = "react_then_web_fallback"
        if fb_info.get("error"):
            # The search itself failed (network/rate/API) - transient. Keep
            # the transient marker on search_info so _classify_failure does
            # not cache this as a definitive not_found.
            search_info["error"] = fb_info["error"]
            logger.warning(
                "[metadata_agent] tmdb found=False and web fallback failed for %r (%s); "
                "treating as transient",
                raw_title[:80], fb_info["error"],
            )
            return (
                {
                    "found": False,
                    "clean_title": raw_title,
                    "content_type": finalize_dict.get("content_type", "tv"),
                    "reason": fb_info["error"],
                },
                search_info,
            )
        logger.info(
            "[metadata_agent] tmdb found=False, web fallback %s for %r",
            "found" if fb_finalize.get("found") else "not_found",
            raw_title[:80],
        )
        fb_finalize.setdefault("clean_title", raw_title)
        fb_finalize.setdefault("content_type", "tv")
        return fb_finalize, search_info

    def _extract_finalize_result(self, messages: list) -> dict:
        """Extract the JSON payload from the finalize tool call."""
        from langchain_core.messages import AIMessage, ToolMessage

        # Walk backwards to find the last finalize call
        for msg in reversed(messages):
            if isinstance(msg, AIMessage) and hasattr(msg, "tool_calls") and msg.tool_calls:
                for tc in msg.tool_calls:
                    if tc.get("name") == "finalize":
                        try:
                            return json.loads(tc["args"].get("result_json", "{}"))
                        except json.JSONDecodeError:
                            pass

        # Fallback: check ToolMessages
        for msg in reversed(messages):
            if isinstance(msg, ToolMessage) and msg.name == "finalize":
                try:
                    inner = json.loads(msg.content)
                    if isinstance(inner, dict):
                        return inner
                except json.JSONDecodeError:
                    pass

        logger.warning("[metadata_agent] No finalize call found in agent messages")
        return {"found": False, "clean_title": "", "content_type": "tv", "reason": "Agent did not call finalize"}

    @staticmethod
    def _extract_search_info(messages: list) -> dict:
        """Inspect ReAct messages to determine which search tools were used and their outcome."""
        from langchain_core.messages import AIMessage, ToolMessage

        methods_used: set[str] = set()
        source_errors: dict[str, str] = {}
        search_error: str | None = None

        for msg in messages:
            if isinstance(msg, AIMessage) and hasattr(msg, "tool_calls") and msg.tool_calls:
                for tc in msg.tool_calls:
                    name = tc.get("name", "")
                    if name == "search_tmdb" or name == "get_tmdb_details":
                        methods_used.add("tmdb")
                    elif name == "search_wikipedia" or name == "get_wikipedia_page":
                        methods_used.add("wikipedia")
            elif isinstance(msg, ToolMessage):
                if msg.name == "search_tmdb":
                    try:
                        content = json.loads(msg.content) if isinstance(msg.content, str) else msg.content
                        if isinstance(content, dict):
                            if not content.get("success"):
                                source_errors.setdefault("tmdb", content.get("error", "no results"))
                                search_error = search_error or f"TMDB: {content.get('error', 'no results')}"
                            elif not content.get("data"):
                                source_errors.setdefault("tmdb", "no results")
                                search_error = search_error or "TMDB: no results"
                    except (json.JSONDecodeError, TypeError):
                        pass
                elif msg.name == "get_tmdb_details":
                    try:
                        content = json.loads(msg.content) if isinstance(msg.content, str) else msg.content
                        if isinstance(content, dict) and not content.get("success"):
                            source_errors.setdefault("tmdb", content.get("error", "details failed"))
                            search_error = search_error or f"TMDB details: {content.get('error', 'failed')}"
                    except (json.JSONDecodeError, TypeError):
                        pass
                elif msg.name in ("search_wikipedia", "get_wikipedia_page"):
                    try:
                        content = json.loads(msg.content) if isinstance(msg.content, str) else msg.content
                        if isinstance(content, dict):
                            if not content.get("success"):
                                err = content.get("error", "no results")
                                source_errors.setdefault("wikipedia", err)
                                # Surface infra failures ("Wikipedia request
                                # failed: ...") on search_error so
                                # _classify_failure treats them as transient
                                # and they are retried, not cached as a
                                # permanent not_found. A PageError ("Page not
                                # found") carries no transient marker, so it
                                # still classifies as not_found.
                                search_error = search_error or f"Wikipedia: {err}"
                            elif msg.name == "search_wikipedia" and not content.get("data"):
                                source_errors.setdefault("wikipedia", "no results")
                    except (json.JSONDecodeError, TypeError):
                        pass
        return {
            "method": "|".join(sorted(methods_used)) if methods_used else None,
            "data_sources_used": sorted(methods_used),
            "source_errors": source_errors,
            "error": search_error,
        }

    # ── Persistence ──

    async def _lookup_scope_is_current(self, resource, channel, db, resource_scope, mapping_scope):
        if not await self._resource_scope_is_current(resource, db, resource_scope):
            return False
        if await self._manual_mapping_scope(resource, channel, db) != mapping_scope:
            await db.refresh(resource)
            return False
        return True

    async def _manual_mapping_scope(self, resource, channel, db):
        """Snapshot mapping identity; refresh ORM state after external lookup."""
        from app.services.metadata_service import find_manual_title_mapping

        with db.no_autoflush:
            mapping = await find_manual_title_mapping(db, resource, channel, refresh=True)
        if mapping is None:
            return None
        return (mapping.id, mapping.series_id, mapping.movie_id, mapping.search_title_override)

    async def _resource_scope_is_current(self, resource, db, expected) -> bool:
        """Lock after lookup; never overwrite a committed user binding."""
        from sqlalchemy import select

        from app.models.file_resource import FileResource

        with db.no_autoflush:
            current = (await db.execute(
                select(*(getattr(FileResource, field) for field in _RESOURCE_MATCH_SCOPE_FIELDS))
                .where(FileResource.id == resource.id)
                .with_for_update()
            )).one_or_none()
        if current is None:
            return False
        if tuple(current) != expected:
            await db.refresh(resource)
            return False
        return True

    async def _apply_manual_mapping(self, resource: Any, channel: Any, db: AsyncSession) -> bool:
        from app.services.metadata_service import apply_manual_title_mapping

        return await apply_manual_title_mapping(db, resource, channel)

    async def _apply_to_resource(
        self,
        meta: ResourceMetadata,
        resource: Any,
        channel: Any,
        db: AsyncSession,
        *,
        expected_series_id: str | None = None,
    ) -> None:
        """Write metadata results back to the FileResource and DB."""
        return await _repo._apply_to_resource(
            meta, resource, channel, db, expected_series_id=expected_series_id,
        )

    # ── Cache ──

    async def _get_cache(
        self, raw_title: str, data_source_type: str | None, db: AsyncSession
    ) -> ResourceMetadata | None:
        return await _repo._get_cache(raw_title, data_source_type, db)

    async def _set_cache(
        self, raw_title: str, data_source_type: str | None, meta: ResourceMetadata, db: AsyncSession
    ) -> None:
        return await _repo._set_cache(raw_title, data_source_type, meta, db)


# Module-level lazy singleton
_agent_instance: UnifiedMetadataAgent | None = None


def get_agent() -> UnifiedMetadataAgent:
    global _agent_instance
    signature = _llm_config_signature()
    # Workers refresh ``runtime_config`` per job but never call the settings
    # API that used to be the only rebuild trigger. Rebuild whenever the LLM
    # settings drift from the snapshot taken at construction, so a config
    # change in the web process reaches every worker without a restart.
    if (
        _agent_instance is None
        or getattr(_agent_instance, "_llm_config_signature", None) != signature
    ):
        _agent_instance = UnifiedMetadataAgent()
    return _agent_instance


def reset_metadata_agent() -> None:
    """Drop the cached agent so the next :func:`get_agent` call rebuilds it.

    Call after LLM config (model / api key / base url) changes via the system
    settings UI so the new values take effect without an app restart.
    """
    global _agent_instance
    _agent_instance = None
