"""Runtime identity checks for duplicate work rows.

The metadata upsert can create two ``TVSeries`` rows for one show when two
workers miss each other's uncommitted collection. The daily dedup job merges
those rows, but an Agent run in the meantime would see two distinct work ids
and dispatch the same episode/pack twice. These helpers let the dispatch
layer recognise the same work by normalized titles + season + year guard
without waiting for the daily merge.

They are deliberately side-effect free and column-only: callers pass ORM rows
whose scalar columns are loaded (no relationships are touched here).
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

from app.services.text_normalizer import normalize_title


def title_keys(entity: Any) -> set[str]:
    """Normalized non-empty title/alias keys of a series or movie row."""
    if entity is None:
        return set()
    raw_titles: list[Any] = [
        getattr(entity, "title_cn", None),
        getattr(entity, "title_en", None),
        getattr(entity, "original_title", None),
    ]
    aliases = getattr(entity, "aliases", None)
    if isinstance(aliases, list):
        raw_titles.extend(aliases)
    keys: set[str] = set()
    for raw in raw_titles:
        if isinstance(raw, str):
            normalized = normalize_title(raw)
            if normalized:
                keys.add(normalized)
    return keys


def year_conflict(dates: Iterable[date | datetime | None]) -> bool:
    """True when dated rows span more than one premier year (±1 slack).

    Mirrors the daily-dedup guard: a shared normalized title is not proof of
    identity across remakes/reboots. Missing dates are no evidence either way.
    """
    years = [value.year for value in dates if value is not None]
    return bool(years) and max(years) - min(years) > 1


def _season(entity: Any) -> int:
    value = getattr(entity, "season_number", None)
    return value if isinstance(value, int) else 1


def same_series_work(
    first: Any,
    second: Any,
    *,
    first_keys: set[str] | None = None,
    second_keys: set[str] | None = None,
) -> bool:
    """Whether two TVSeries rows represent the same per-season work.

    Same id always matches. Otherwise the work must share at least one
    normalized title/alias, carry the same season number, and pass the year
    guard. This is intentionally the same equivalence the daily dedup uses.
    """
    if first is None or second is None:
        return False
    if first.id == second.id:
        return True
    if _season(first) != _season(second):
        return False
    keys_a = title_keys(first) if first_keys is None else first_keys
    keys_b = title_keys(second) if second_keys is None else second_keys
    if not keys_a or not keys_b or not (keys_a & keys_b):
        return False
    return not year_conflict([
        getattr(first, "start_date", None),
        getattr(second, "start_date", None),
    ])


def same_movie_work(
    first: Any,
    second: Any,
    *,
    first_keys: set[str] | None = None,
    second_keys: set[str] | None = None,
) -> bool:
    """Whether two Movie rows represent the same film (title + year guard)."""
    if first is None or second is None:
        return False
    if first.id == second.id:
        return True
    keys_a = title_keys(first) if first_keys is None else first_keys
    keys_b = title_keys(second) if second_keys is None else second_keys
    if not keys_a or not keys_b or not (keys_a & keys_b):
        return False
    return not year_conflict([
        getattr(first, "release_date", None),
        getattr(second, "release_date", None),
    ])


class _UnionFind:
    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def add(self, value: str) -> None:
        self._parent.setdefault(value, value)

    def find(self, value: str) -> str:
        parent = self._parent
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(self, first: str, second: str) -> None:
        root_a, root_b = self.find(first), self.find(second)
        if root_a == root_b:
            return
        # Stable root: the lexicographically smaller id wins, so the mapping
        # is deterministic across repeated runs and test orderings.
        if root_a < root_b:
            self._parent[root_b] = root_a
        else:
            self._parent[root_a] = root_b

    def roots(self) -> dict[str, str]:
        return {value: self.find(value) for value in self._parent}


def _duplicate_roots(works: Iterable[Any], *, bucket_of, date_of) -> dict[str, str]:
    unique: dict[str, Any] = {}
    for work in works:
        if work is not None and getattr(work, "id", None):
            unique[work.id] = work
    if len(unique) < 2:
        return {work_id: work_id for work_id in unique}

    uf = _UnionFind()
    buckets: dict[tuple, list[Any]] = {}
    for work in unique.values():
        uf.add(work.id)
        for key in title_keys(work):
            buckets.setdefault((bucket_of(work), key), []).append(work)
    for bucket in buckets.values():
        if len(bucket) < 2:
            continue
        for index, first in enumerate(bucket):
            for second in bucket[index + 1:]:
                if not year_conflict([date_of(first), date_of(second)]):
                    uf.union(first.id, second.id)

    roots = uf.roots()
    # Apply the whole-group year guard exactly like the daily dedup: a group
    # whose dated rows span more than one year stays split rather than being
    # folded onto one survivor.
    grouped: dict[str, list[str]] = {}
    for work_id, root in roots.items():
        grouped.setdefault(root, []).append(work_id)
    for root, member_ids in grouped.items():
        if len(member_ids) < 2:
            continue
        if year_conflict([date_of(unique[member_id]) for member_id in member_ids]):
            for member_id in member_ids:
                roots[member_id] = member_id
    return roots


def series_work_roots(works: Iterable[Any]) -> dict[str, str]:
    """Map every series id to a stable duplicate-work cluster root."""
    return _duplicate_roots(
        works,
        bucket_of=lambda work: _season(work),
        date_of=lambda work: getattr(work, "start_date", None),
    )


def movie_work_roots(works: Iterable[Any]) -> dict[str, str]:
    """Map every movie id to a stable duplicate-work cluster root."""
    return _duplicate_roots(
        works,
        bucket_of=lambda work: None,
        date_of=lambda work: getattr(work, "release_date", None),
    )
