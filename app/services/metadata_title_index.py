"""S1 work-level short-circuit: a normalized-title index over TVSeries/Movie.

A new episode/release of an already-identified work links directly without an
LLM call. Extracted from ``metadata_agent`` (Phase 4) into a ``WorkTitleIndex``
class that owns the index state + TTL; the agent holds one instance and
delegates ``_find_known_work`` to it.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Iterable
from typing import Any, ClassVar

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.resource_parser import strip_season_from_title

# Normalization for the work-level short-circuit (S1). Collapses a title to
# its word characters (letters incl. CJK, digits) lowercased, dropping
# whitespace/punctuation/width variants so "名探偵プリキュア！" and
# "名探偵プリキュア" collide. Goes through ``normalize_title`` (NFKC + OpenCC
# t2s) first so Traditional and Simplified Chinese forms of the same work
# also collide - e.g. a Simplified RSS title matches a Traditional-cased
# TVSeries row. Intentionally exact-after-normalization only - no fuzzy
# matching - so a short-circuit never links to the wrong work.
_NORMALIZE_RE = re.compile(r"[^\w]+", flags=re.UNICODE)


def _normalize_title(s: str | None) -> str:
    if not s:
        return ""
    from app.services.text_normalizer import normalize_title
    return _NORMALIZE_RE.sub("", normalize_title(s))


class WorkTitleIndex:
    """Normalized-title -> (work_type, work_id) index over TVSeries/Movie
    rows, refreshed on a TTL. Lets a new episode/release of an
    already-identified work link directly without an LLM call. Ambiguous
    titles (mapping to >1 work) are skipped so the short-circuit never guesses."""

    _TITLE_INDEX_TTL: ClassVar[float] = 60.0

    def __init__(self) -> None:
        # Work-level short-circuit index state (S1). Built lazily from the DB
        # on first use and refreshed after _TITLE_INDEX_TTL. ``_ambiguous``
        # collects normalized titles that map to >1 distinct work so the
        # short-circuit skips them (no guessing).
        self._title_index: dict[str, tuple[str, str]] | None = None
        self._title_index_ambiguous: set[str] = set()
        self._title_index_at: float = 0.0
        self._title_index_lock = asyncio.Lock()

    async def _ensure_title_index(self, db: AsyncSession) -> dict[str, tuple[str, str]]:
        """Build (or reuse) the normalized-title -> (work_type, work_id) index.

        Loaded from all TVSeries + Movie rows and cached on the agent instance
        for ``_TITLE_INDEX_TTL``. Titles that normalize to the same key but map
        to different works are recorded as ambiguous and excluded.
        """
        if (
            self._title_index is not None
            and (time.monotonic() - self._title_index_at) < self._TITLE_INDEX_TTL
        ):
            return self._title_index
        async with self._title_index_lock:
            # Double-check after acquiring - another task may have rebuilt it.
            if (
                self._title_index is not None
                and (time.monotonic() - self._title_index_at) < self._TITLE_INDEX_TTL
            ):
                return self._title_index
            from sqlalchemy import select

            from app.models.file_resource import FileResource
            from app.models.movie import Movie
            from app.models.resource_work_link import ResourceWorkLink
            from app.models.series import TVSeries

            index: dict[str, tuple[str, str]] = {}
            ambiguous: set[str] = set()

            def _add(key: str | None, work_type: str, work_id: str) -> None:
                # Strip season suffix first so a season-suffixed alias ("X 第四季")
                # matches a base-title resource ("X"), and vice versa.
                n = _normalize_title(strip_season_from_title(key))
                if not n:
                    return
                existing = index.get(n)
                if existing is None:
                    index[n] = (work_type, work_id)
                elif existing != (work_type, work_id):
                    ambiguous.add(n)

            series_rows = (
                await db.execute(
                    select(
                        TVSeries.id,
                        TVSeries.title_cn,
                        TVSeries.title_en,
                        TVSeries.original_title,
                        TVSeries.canonical_name,
                        TVSeries.aliases,
                    )
                )
            ).all()
            for r in series_rows:
                for k in (r.title_cn, r.title_en, r.original_title, r.canonical_name):
                    _add(k, "tv", r.id)
                for alias in (r.aliases or []):
                    _add(alias, "tv", r.id)

            movie_rows = (
                await db.execute(
                    select(
                        Movie.id,
                        Movie.title_cn,
                        Movie.title_en,
                        Movie.original_title,
                        Movie.canonical_name,
                        Movie.aliases,
                    )
                )
            ).all()
            for r in movie_rows:
                for k in (r.title_cn, r.title_en, r.original_title, r.canonical_name):
                    _add(k, "movie", r.id)
                for alias in (r.aliases or []):
                    _add(alias, "movie", r.id)

            # Successful resource links are historical title aliases too.
            # Metadata providers often use a different Chinese translation or
            # romanisation (Zemi/Semi, localized titles, etc.) from the next
            # release.  Reusing the already-linked sibling's parsed titles is
            # deterministic and avoids asking the network to rediscover the
            # same identity for every episode.  Only successfully matched,
            # single-work rows participate; ambiguous aliases are discarded by
            # the same _add conflict rule as canonical work titles.
            linked_resources = (
                await db.execute(
                    select(
                        FileResource.series_id,
                        FileResource.movie_id,
                        FileResource.title_cn,
                        FileResource.title_en,
                        FileResource.search_title,
                    ).outerjoin(TVSeries, TVSeries.id == FileResource.series_id).distinct().where(
                        FileResource.metadata_matched_at.is_not(None),
                        FileResource.metadata_failure_type.is_(None),
                        FileResource.episode_confidence.is_distinct_from("ambiguous"),
                        FileResource.batch_scope.is_(None) | (FileResource.batch_scope == "season"),
                        # sync_resource_collection mirrors the season's collection
                        # on ordinary single-work releases too.
                        FileResource.collection_id.is_(None) | (
                            (FileResource.collection_id == TVSeries.collection_id)
                            & (FileResource.season == TVSeries.season_number)
                        ),
                        ~FileResource.work_links.any(
                            ResourceWorkLink.series_id.is_distinct_from(FileResource.series_id)
                            | ResourceWorkLink.movie_id.is_distinct_from(FileResource.movie_id)
                        ),
                        (FileResource.series_id.is_not(None))
                        | (FileResource.movie_id.is_not(None)),
                    )
                )
            ).all()
            for r in linked_resources:
                if bool(r.series_id) == bool(r.movie_id):
                    continue
                work_type = "tv" if r.series_id else "movie"
                work_id = r.series_id or r.movie_id
                for key in (r.title_cn, r.title_en, r.search_title):
                    if key and not re.search(r"★|\d+月新番|^Magnet\s|[\[\]]", key, re.IGNORECASE):
                        _add(key, work_type, work_id)

            self._title_index = index
            self._title_index_ambiguous = ambiguous
            self._title_index_at = time.monotonic()
            return index

    async def find(
        self, resource: Any, db: AsyncSession
    ) -> tuple[str, str] | None:
        """Return (work_type, work_id) if the resource's pre-parsed title
        exactly (after normalization) matches one known TVSeries/Movie, else
        None. Ambiguous titles (mapping to >1 work) return None so the agent
        runs instead of guessing.
        """
        return await self.find_titles((
            getattr(resource, "title_cn", None),
            getattr(resource, "title_en", None),
            getattr(resource, "search_title", None),
        ), db)

    async def find_titles(
        self, titles: Iterable[str | None], db: AsyncSession
    ) -> tuple[str, str] | None:
        """Require agreement across all independently identifiable aliases."""
        index = await self._ensure_title_index(db)
        keys = {_normalize_title(strip_season_from_title(title)) for title in titles}
        matches = {
            index[key] for key in keys
            if key in index and key not in self._title_index_ambiguous
        }
        return matches.pop() if len(matches) == 1 else None
