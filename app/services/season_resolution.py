"""Deterministic per-season resolution.

Season numbers are part of a per-season work's identity.  This module is the
single evidence ladder used by every metadata link path:

1. explicit season markers in titles / file paths;
2. a linked per-season work's own season identity;
3. a collection with exactly one non-special season work;
4. an episode number that fits exactly one member's episode count;
5. trusted sibling resources already linked to a concrete season;
6. an absolute episode number located across collection members.

It never guesses: conflicting evidence stays ``ambiguous`` and callers leave
the resource parked on its collection for review.  A season work with an
implausible high season number and no title/entity evidence is treated as
suspect and is not used to auto-link resources.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.file_resource import FileResource
from app.models.resource_file_assignment import ResourceFileAssignment
from app.models.series import TVSeries
from app.services.metadata_episode_reconcile import (
    is_unsplit_legacy_series,
    locate_absolute_episode,
    work_verified_season,
)
from app.services.resource_parser import (
    extract_season_episode_from_path,
    season_from_title,
)

# Still-airing shows may have a metadata episode count a little behind the
# latest release.  This tolerance is only used when checking whether an
# episode can belong to a season, never for creating a new season.
_EPISODE_COUNT_TOLERANCE = 2

# Synthetic per-season identities carry the season as ``#s{N}`` (e.g.
# ``tmdb:82684#s3``).  They are explicit evidence for that season number.
_SYNTHETIC_SEASON_ID_RE = re.compile(r"#s(\d+)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class SeasonDecision:
    season: int | None
    confidence: str
    evidence: str
    member: TVSeries | None = None
    episode: int | None = None


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _resource_titles(resource: Any) -> list[str]:
    values = (
        getattr(resource, "title_raw", None),
        getattr(resource, "search_title", None),
        getattr(resource, "title_cn", None),
        getattr(resource, "title_en", None),
        getattr(resource, "original_title", None),
    )
    return [text for value in values if (text := _text(value))]


def _work_titles(work: TVSeries | None) -> list[str]:
    if work is None:
        return []
    values = (
        getattr(work, "title_cn", None),
        getattr(work, "title_en", None),
        getattr(work, "original_title", None),
        *(getattr(work, "aliases", None) or []),
    )
    return [text for value in values if (text := _text(value))]


def _entity_titles(entity: dict | None) -> list[str]:
    if not isinstance(entity, dict):
        return []
    values = (
        entity.get("title_cn"),
        entity.get("title_en"),
        entity.get("original_title"),
        *(entity.get("alt_titles") or []),
        *(entity.get("aliases") or []),
    )
    return [text for value in values if (text := _text(value))]


def explicit_seasons(
    resource: Any,
    file_paths: Iterable[str] = (),
) -> set[int]:
    """Season numbers explicitly stated by titles or file paths."""
    found: set[int] = set()
    for title in _resource_titles(resource):
        season = season_from_title(title)
        if season is not None:
            found.add(season)
        path_season, _ = extract_season_episode_from_path(title)
        if path_season is not None:
            found.add(path_season)
    for path in file_paths:
        if not path:
            continue
        path_season, _ = extract_season_episode_from_path(str(path))
        if path_season is not None:
            found.add(path_season)
    return found


def _entity_seasons(entity: dict | None) -> set[int]:
    if not isinstance(entity, dict):
        return set()
    seasons: set[int] = set()
    subject_season = entity.get("subject_season")
    if isinstance(subject_season, int) and not isinstance(subject_season, bool):
        seasons.add(subject_season)
    for entry in entity.get("seasons") or []:
        if not isinstance(entry, dict):
            continue
        number = entry.get("season_number")
        if isinstance(number, int) and not isinstance(number, bool):
            seasons.add(number)
    return seasons


def _supported_seasons(
    resource: Any,
    members: Iterable[TVSeries] = (),
    entity: dict | None = None,
    file_paths: Iterable[str] = (),
) -> set[int]:
    supported = explicit_seasons(resource, file_paths) | _entity_seasons(entity)
    for member in members:
        for title in _work_titles(member):
            season = season_from_title(title)
            if season is not None:
                supported.add(season)
        external_id = _text(getattr(member, "external_id", None))
        if external_id:
            match = _SYNTHETIC_SEASON_ID_RE.search(external_id)
            if match:
                supported.add(int(match.group(1)))
    return supported


def _is_post_split_work(work: TVSeries | None) -> bool:
    """A real per-season row (not a legacy unsplit series row)."""
    if work is None or is_unsplit_legacy_series(work):
        return False
    count = getattr(work, "number_of_episodes", None)
    return bool(
        getattr(work, "collection_id", None)
        and isinstance(count, int)
        and not isinstance(count, bool)
        and count > 0
        and not getattr(work, "seasons", None)
        and getattr(work, "number_of_seasons", None) is None
    )


def _season_count(work: TVSeries) -> int | None:
    count = getattr(work, "number_of_episodes", None)
    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
        return count
    return None


def _suspect_season_work(
    work: TVSeries,
    *,
    members: list[TVSeries],
    supported: set[int],
) -> bool:
    """High season numbers need evidence; do not propagate a parse accident.

    A single-member collection holding an unexplained S9 is almost certainly
    an episode number that leaked into ``season_number``.  Multi-member
    collections may legitimately carry high seasons assigned by a metadata
    graph, so only the single-member shape is treated as suspect here.
    """
    season = getattr(work, "season_number", None)
    if not isinstance(season, int) or season <= 1:
        return False
    if len(members) != 1:
        return False
    return season not in supported


def collection_season_decision(
    resource: Any,
    members: list[TVSeries],
    *,
    entity: dict | None = None,
    file_paths: Iterable[str] = (),
) -> SeasonDecision:
    """Resolve a collection-owned TV resource without guessing."""
    seasons = [m for m in members if getattr(m, "season_number", None) is not None]
    if not seasons:
        return SeasonDecision(None, "ambiguous", "collection has no season works")

    supported = _supported_seasons(resource, seasons, entity=entity, file_paths=file_paths)
    explicit = explicit_seasons(resource, file_paths)
    if len(explicit) > 1:
        return SeasonDecision(
            None, "ambiguous", f"conflicting explicit seasons: {sorted(explicit)}"
        )
    if explicit:
        target = next(iter(explicit))
        matches = [m for m in seasons if m.season_number == target]
        if len(matches) == 1:
            return SeasonDecision(target, "explicit", "title/path season marker", matches[0])
        return SeasonDecision(
            None,
            "ambiguous",
            f"explicit season {target} has no unique collection member",
        )

    if len(seasons) == 1:
        member = seasons[0]
        if _suspect_season_work(member, members=seasons, supported=supported):
            return SeasonDecision(
                None,
                "suspect",
                f"single collection member has unexplained season {member.season_number}",
                member,
            )
        return SeasonDecision(
            member.season_number,
            "collection_single",
            "only season work in collection",
            member,
        )

    episode = getattr(resource, "episode", None)
    if isinstance(episode, int) and not isinstance(episode, bool) and episode > 0:
        fits = [
            member
            for member in seasons
            if (count := _season_count(member)) is not None
            and episode <= count + _EPISODE_COUNT_TOLERANCE
        ]
        if len(fits) == 1:
            member = fits[0]
            return SeasonDecision(
                member.season_number,
                "episode_range",
                f"episode {episode} fits only season {member.season_number}",
                member,
            )
        if len(fits) > 1:
            return SeasonDecision(
                None,
                "ambiguous",
                f"episode {episode} fits multiple seasons: "
                f"{sorted(m.season_number for m in fits)}",
            )

    absolute = getattr(resource, "absolute_episode", None)
    if isinstance(absolute, int) and not isinstance(absolute, bool) and absolute > 0:
        counts = {
            member.season_number: count
            for member in seasons
            if (count := _season_count(member)) is not None
            and member.season_number is not None
            and member.season_number >= 1
        }
        located = locate_absolute_episode(absolute, counts)
        if located is not None:
            located_season, located_episode = located
            member = next(
                (m for m in seasons if m.season_number == located_season), None
            )
            if member is not None:
                return SeasonDecision(
                    located_season,
                    "absolute_episode",
                    f"absolute episode {absolute} located in season {located_season}",
                    member,
                    located_episode,
                )

    return SeasonDecision(None, "ambiguous", "no unique season evidence")


async def _load_file_paths(db: AsyncSession, resource: Any) -> list[str]:
    resource_id = getattr(resource, "id", None)
    if not resource_id:
        return []
    rows = await db.scalars(
        select(ResourceFileAssignment.file_path).where(
            ResourceFileAssignment.resource_id == resource_id
        )
    )
    return [str(path) for path in rows if path]


async def _collection_members(
    db: AsyncSession, collection_id: str | None
) -> list[TVSeries]:
    if not collection_id:
        return []
    rows = await db.scalars(
        select(TVSeries)
        .where(TVSeries.collection_id == collection_id)
        .order_by(TVSeries.season_number.asc(), TVSeries.id.asc())
    )
    return list(rows)


async def _sibling_season(
    db: AsyncSession, resource: Any, collection_id: str
) -> tuple[TVSeries | None, str]:
    """Trusted sibling vote for the same collection + episode."""
    episode = getattr(resource, "episode", None)
    if not isinstance(episode, int) or isinstance(episode, bool) or episode <= 0:
        return None, "sibling vote needs an episode"
    rows = await db.execute(
        select(FileResource.series_id, FileResource.season)
        .where(
            FileResource.collection_id == collection_id,
            FileResource.id != getattr(resource, "id", None),
            FileResource.episode == episode,
            FileResource.series_id.isnot(None),
            FileResource.season.isnot(None),
            FileResource.is_batch.is_(False),
            FileResource.episode_confidence.in_(("manual", "reconciled", "raw")),
        )
        .limit(50)
    )
    pairs = {(series_id, season) for series_id, season in rows}
    if len(pairs) != 1:
        return None, "siblings disagree or none exist"
    series_id, season = next(iter(pairs))
    member = await db.get(TVSeries, series_id)
    if member is None or member.season_number != season:
        return None, "sibling work is inconsistent"
    return member, f"sibling resources agree on season {season}"


async def resolve_collection_resource(
    db: AsyncSession,
    resource: Any,
    collection: Any,
    *,
    entity: dict | None = None,
    file_paths: list[str] | None = None,
) -> SeasonDecision:
    """Resolve a resource parked on (or linked within) a collection."""
    collection_id = getattr(collection, "id", None) or getattr(
        resource, "collection_id", None
    )
    members = await _collection_members(db, collection_id)
    if not members:
        return SeasonDecision(None, "ambiguous", "collection has no season works")
    if file_paths is None:
        file_paths = await _load_file_paths(db, resource)
    decision = collection_season_decision(
        resource, members, entity=entity, file_paths=file_paths
    )
    if decision.season is not None or decision.confidence == "suspect":
        return decision

    member, reason = await _sibling_season(db, resource, collection_id)
    if member is not None:
        return SeasonDecision(
            member.season_number, "sibling", reason, member
        )
    return decision


async def resolve_linked_series_season(
    db: AsyncSession,
    resource: Any,
    series: TVSeries,
    *,
    entity: dict | None = None,
    file_paths: list[str] | None = None,
) -> SeasonDecision:
    """Resolve a resource already linked to a per-season work."""
    if getattr(resource, "season", None) is not None:
        season = resource.season
        if isinstance(season, int) and not isinstance(season, bool):
            return SeasonDecision(
                season, "existing", "resource already has a season", series
            )
    if series.collection_id:
        from types import SimpleNamespace

        collection = SimpleNamespace(id=series.collection_id)
        return await resolve_collection_resource(
            db,
            resource,
            collection,
            entity=entity,
            file_paths=file_paths,
        )
    verified = work_verified_season(series)
    if verified is not None:
        return SeasonDecision(
            verified, "work_identity", "per-season work identity", series
        )
    return SeasonDecision(None, "ambiguous", "work identity is not verified", series)


async def try_assign_collection_season(
    db: AsyncSession,
    resource: Any,
    collection: Any,
    *,
    entity: dict | None = None,
) -> bool:
    """Link a collection-parked resource to a uniquely inferred season work.

    Returns True when ``resource.series_id``/``season`` were populated.  The
    caller remains responsible for committing and binding file assignments.
    """
    decision = await resolve_collection_resource(
        db, resource, collection, entity=entity
    )
    if decision.season is None or decision.member is None:
        return False
    resource.collection_id = getattr(collection, "id", None) or resource.collection_id
    resource.series_id = decision.member.id
    resource.movie_id = None
    resource.audio_work_id = None
    resource.season = decision.season
    if decision.episode is not None and getattr(resource, "episode", None) is None:
        resource.episode = decision.episode
    if getattr(resource, "episode_confidence", None) != "manual":
        resource.episode_confidence = (
            "raw" if decision.confidence in ("explicit", "work_identity", "collection_single")
            else "reconciled"
        )
    return True


__all__ = [
    "SeasonDecision",
    "collection_season_decision",
    "explicit_seasons",
    "resolve_collection_resource",
    "resolve_linked_series_season",
    "try_assign_collection_season",
]
