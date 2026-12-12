"""Batch content analysis — LLM refinement of torrent file listings.

Layered on top of the deterministic ``torrent_inspect`` classification. The
deterministic layer already resolves scope (season / multi_season /
franchise) and per-season episode ranges from path markers for free; this
module covers what paths cannot express:

- Distinguishing a pure-movie pack (``batch_scope="movies"``) from a
  TV+movie mixed pack within the franchise verdict.
- Mapping each cluster's files onto concrete works: movie clusters go
  through the channel metadata source (``process_title_only`` →
  ``create_or_update_movie_from_external``) and bind rows; TV clusters
  retain hints for collection/graph and cluster reconciliation.

Gating: LLM fires only when the deterministic layer cannot finish the job —

1. ``batch_scope == "franchise"`` (multi-work packs), or
2. ``is_batch`` and a large share of main video files have no parseable
   episode numbers, or
3. the title layer already judged the resource a batch
   (``resource.is_batch``) but the deterministic report stayed
   ``scope="unknown"`` with at least two main video files, or
4. a season pack has non-NCOP/NCED videos whose episode role is unknown.

All failures degrade silently to the deterministic result; rows marked
``source="manual"`` are never touched.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from app.clients import outbound_http
from app.models.episode import Episode
from app.models.movie import Movie
from app.models.resource_file_assignment import ResourceFileAssignment
from app.models.resource_work_link import ResourceWorkLink
from app.models.series import TVSeries
from app.services.file_roles import (
    assignment_file_role,
    is_extra_video_path,
    normalized_main_filename,
)
from app.services.resource_parser import (
    extract_season_episode_from_path,
    extract_subtitle_group_from_filename,
    season_from_title,
)
from app.services.runtime_config import runtime_config
from app.services.subtitle_groups import join_legacy_subtitle_group, normalize_subtitle_groups
from app.services.torrent_inspect import TorrentReport

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.channel import Channel
    from app.models.file_resource import FileResource

logger = logging.getLogger(__name__)

# Share of main video files without parseable episode numbers above which a
# batch qualifies for LLM refinement even outside the franchise scope.
_UNPARSED_RATIO_THRESHOLD = 0.5

# Hard cap on listing entries sent to the LLM (path + size each). Beyond
# this the prompt would be useless anyway; the deterministic layer result
# stands alone.
_MAX_LISTING_ENTRIES = 400
_ABSOLUTE_FILE_EPISODE_RE = re.compile(
    r"(?:^|[\s._-]+)(\d{1,3})(?:v\d+)?(?=\s*(?:\[|\())",
    re.IGNORECASE,
)
_STAGE_QUALIFIER_RE = re.compile(
    r"\b((?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|final|"
    r"\d+(?:st|nd|rd|th))\s+stage)\b",
    re.IGNORECASE,
)


def _season_extra_rules_apply(report: TorrentReport) -> bool:
    """Append extra-file rules only for unparsed videos outside work clusters.

    A season-scope pack can contain a nested work directory (a bundled movie,
    for example) whose main video carries no episode number. That file is a
    member of another work, not an extra, so asking the model to choose
    between "extra" and "unknown role" would misdirect it. Unknown files at
    the torrent root are the ones the extra-file rule actually targets.
    """
    return any(
        fp.get("episode") is None
        and "/" not in (fp.get("path") or "").replace("\\", "/")
        for fp in report.file_parses
    )


def llm_refinement_needed(
    report: TorrentReport,
    batch_scope: str | None,
    resource_is_batch: bool = False,
) -> bool:
    """True when the report should be refined through the LLM layer.

    ``resource_is_batch`` is the resource-level verdict from the title layer:
    a title-judged batch whose deterministic report stays ``unknown`` (paths
    carry no parseable season/episode structure, e.g. Stage-named folders
    without numbers) is exactly the case the LLM can still resolve.
    """
    if not runtime_config.llm_api_key:
        return False
    if batch_scope == "franchise":
        return True
    if (
        resource_is_batch
        and report.scope == "unknown"
        and report.video_file_count >= 2
    ):
        return True
    if (
        report.is_batch
        and report.video_file_count >= 2
        and report.unparsed_ratio >= _UNPARSED_RATIO_THRESHOLD
    ):
        return True
    if report.scope == "season" and report.is_batch:
        from app.services.resource_coverage import is_non_episode_video_path

        return any(
            fp.get("episode") is None
            and not is_non_episode_video_path(fp.get("path"))
            for fp in report.file_parses
        )
    return False


# ---------------------------------------------------------------------------
# Deterministic assignment write-backs
# ---------------------------------------------------------------------------

def _report_entries(report: TorrentReport) -> list[dict]:
    if report.file_entries:
        return report.file_entries
    return [
        {**fp, "file_role": fp.get("file_role") or "episode"}
        for fp in report.file_parses
    ]


def _subtitle_attachments(entries: list[dict]) -> dict[str, str]:
    def entry_path(entry: dict) -> str:
        return entry.get("path") or entry.get("file_path") or ""

    episodes = [entry for entry in entries if entry.get("file_role") == "episode"]
    by_stem: dict[str, list[dict]] = {}
    for entry in episodes:
        stem = normalized_main_filename(entry_path(entry))
        if stem:
            by_stem.setdefault(stem, []).append(entry)

    attachments: dict[str, str] = {}
    for subtitle in entries:
        if subtitle.get("file_role") != "subtitle":
            continue
        path = entry_path(subtitle)
        season, episode = extract_season_episode_from_path(path)
        if episode is not None:
            candidates = []
            for video in episodes:
                start = video.get("episode")
                if start is None:
                    start = video.get("episode_start")
                end = video.get("episode_end")
                if end is None:
                    end = start
                if (
                    video.get("season") == season
                    and start is not None
                    and end is not None
                    and start <= episode <= end
                ):
                    candidates.append(video)
            if len(candidates) == 1:
                attachments[path] = entry_path(candidates[0])
                continue
            if candidates:
                stem = normalized_main_filename(path)
                named = [
                    video for video in candidates
                    if normalized_main_filename(entry_path(video)) == stem
                ]
                if len(named) == 1:
                    attachments[path] = entry_path(named[0])
            continue
        stem = normalized_main_filename(path)
        named = by_stem.get(stem, []) if stem else []
        if len(named) == 1:
            attachments[path] = entry_path(named[0])
    return attachments


def build_suggestion_files(report: TorrentReport) -> list[dict]:
    """Canonical role-aware file entries shared by both suggestion APIs."""
    entries = _report_entries(report)
    attachments = _subtitle_attachments(entries)
    return [
        {
            "path": entry["path"],
            "size": entry.get("size"),
            "file_role": entry.get("file_role") or "episode",
            "attached_to_path": (
                attachments.get(entry["path"])
                if entry.get("file_role") == "subtitle" else None
            ),
            "season": entry.get("season"),
            "episode": entry.get("episode"),
        }
        for entry in entries
    ]


def apply_auto_assignments(resource: FileResource, report: TorrentReport) -> None:
    """Upsert a complete role-aware file manifest without replacing human rows."""
    entries = _report_entries(report)
    if not entries:
        return

    # Title parsing remains authoritative.  When it yielded no group, use the
    # release-name convention found in overseas filenames (``...-GROUP.mkv``).
    # Require one unambiguous group across the torrent so mixed packs cannot
    # accidentally stamp the resource with one constituent release's group.
    if not getattr(resource, "subtitle_group", None) and not getattr(resource, "subtitle_groups", None):
        filename_groups: dict[str, str] = {}
        for fp in report.file_parses:
            group = extract_subtitle_group_from_filename(fp.get("path"))
            if group:
                filename_groups.setdefault(group.casefold(), group)
        if len(filename_groups) == 1:
            group = next(iter(filename_groups.values()))
            resource.subtitle_groups = normalize_subtitle_groups(group)
            resource.subtitle_group = join_legacy_subtitle_group(resource.subtitle_groups)
            resource.subtitle_groups_source = "heuristic"

    hint_by_path: dict[str, str] = {}
    for cluster in report.clusters:
        for p in cluster.files:
            hint = cluster.title
            top = re.split(r"[/\\]+", p, maxsplit=1)[0]
            stage = _STAGE_QUALIFIER_RE.search(top)
            if stage and stage.group(1).casefold() not in hint.casefold():
                hint = f"{hint} {stage.group(1)}"
            hint_by_path[p] = hint

    attachments = _subtitle_attachments(entries)
    existing = {a.file_path: a for a in resource.file_assignments}
    seen_paths: set[str] = set()
    for fp in entries:
        path = fp["path"]
        role = fp.get("file_role") or assignment_file_role(path, fp.get("size"))
        seen_paths.add(path)
        row = existing.get(path)
        if row is not None and row.source in ("llm", "manual"):
            continue
        if row is None:
            row = ResourceFileAssignment(
                resource_id=resource.id,
                file_path=path,
                source="auto",
            )
            resource.file_assignments.append(row)
        row.file_size = fp.get("size")
        row.file_role = role
        row.attached_to_path = attachments.get(path) if role == "subtitle" else None
        row.work_title_hint = hint_by_path.get(path) if role == "episode" else None
        if role == "episode":
            season = fp.get("season")
            episode = fp.get("episode")
            row.season = row.season if season is None else season
            row.episode_start = row.episode_start if episode is None else episode
            row.episode_end = row.episode_end if episode is None else episode
        else:
            row.season = 0 if role == "extra" else None
            row.episode_start = None
            row.episode_end = None
        if role == "excluded":
            row.series_id = None
            row.movie_id = None
        row.source = "auto"

    for path, row in list(existing.items()):
        if path not in seen_paths and row.source == "auto":
            resource.file_assignments.remove(row)


def compute_season_ranges(resource: FileResource) -> list[dict] | None:
    """Recompute ``resource.season_ranges`` from the current assignments.

    Flat per-season min/max across all placements (work attribution lives on
    the assignments themselves). Seasons are only recorded when known.
    """
    by_season: dict[int, list[int]] = {}
    for a in resource.file_assignments:
        if (getattr(a, "file_role", None) or "episode") != "episode" or a.season is None:
            continue
        eps = [v for v in (a.episode_start, a.episode_end) if v is not None]
        if not eps:
            continue
        by_season.setdefault(a.season, []).extend(eps)
    ranges = [
        {"season": s, "episode_start": min(eps), "episode_end": max(eps)}
        for s, eps in sorted(by_season.items())
    ]
    return ranges or None


# ---------------------------------------------------------------------------
# LLM refinement
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """You are a media torrent content analyzer. You receive an RSS \
release title and the file listing of one torrent. Classify what the torrent \
bundles and map every main video file to its work.

Return ONLY a JSON object with this exact shape:
{
  "scope": "<see below>",
  "works": [
    {
      "candidate_key": "<exact supplied candidate_key, or null>",
      "title": "<clean work title, no release tags>",
      "content_type": "<tv | movie>",
      "files": [
        {"path": "<exact path from the listing>", "season": <int|null>, \
"episode": <int|null>, "episode_start": <int|null>, "episode_end": <int|null>}
      ]
    }
  ]
}

Rules:
- "scope" is one of: "movies" (two or more distinct MOVIES bundled together),
  "mixed" (TV episodes AND movies in one torrent), "franchise" (multiple \
distinct TV series bundled together).
- Every video file path you output MUST be copied EXACTLY from the listing and \
appear exactly once across all works' files.
- When candidate works are supplied, reuse their exact candidate_key whenever \
the file belongs to one of them. Never invent or alter a candidate_key; title \
is only a display hint and candidate_key is the identity.
- Ignore sample/trailer/extra files that were excluded from the listing.
- For tv files, set season whenever it is determinable from the file name or \
its directory; use null only when truly unknown.
- For an ordinary file containing exactly one TV episode, set "episode" and \
leave episode_start/episode_end null. This is the normal case.
- Use episode_start and episode_end only when one physical video file really \
contains a consecutive multi-episode range (for example E01-E02 burned into \
one file); then leave episode null. Never use a range merely because the \
torrent itself is a season pack.
- Clean titles: drop bracketed release tags, resolution/codec tokens, subtitle \
group names, season/episode markers."""


def _build_listing_text(files: list[dict]) -> str:
    lines = []
    for f in files[:_MAX_LISTING_ENTRIES]:
        size_mb = (f.get("size") or 0) / (1024 * 1024)
        lines.append(f"{f['name']} ({size_mb:.0f}MB)")
    return "\n".join(lines)


def _parse_llm_json(text: str) -> dict[str, Any]:
    """Parse the analyzer's JSON reply, tolerating fences and prose."""
    text = text.strip()
    if text.startswith("```"):
        first_nl = text.index("\n") if "\n" in text else 3
        text = text[first_nl + 1:]
    text = text.removesuffix("```")
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        text = match.group(0)
    return json.loads(text)


async def analyze_listing(
    resource_title: str, files: list[dict], anchor_titles: list[str],
    candidate_works: list[dict] | None = None,
    include_extra_rules: bool = False,
) -> dict[str, Any] | None:
    """One LLM call classifying the listing. Returns None on any failure.

    Budget: 120s (the shared ``call_llm`` helper's magnitude). Large
    franchise-pack listings (90+ files) legitimately need that long for a
    full mapping; the earlier 20s budget timed out on exactly those packs.
    The deterministic layer still covers the wizard when the LLM is slow or
    unreachable, and the response is non-streaming JSON, so a hung call is
    the only real cost.
    """
    if not runtime_config.llm_api_key:
        return None

    anchors = ""
    if anchor_titles:
        anchors = (
            "\nDeterministic top-level clusters detected by path analysis "
            "(hints, verify them):\n" + "\n".join(f"- {t}" for t in anchor_titles)
        )
    candidates = (
        "\nCandidate works (reuse exact candidate_key):\n"
        + json.dumps(candidate_works, ensure_ascii=False)
        if candidate_works else ""
    )
    user = (
        f"Release title: {resource_title}\n\n"
        f"File listing ({min(len(files), _MAX_LISTING_ENTRIES)} entries):\n"
        f"{_build_listing_text(files)}{anchors}{candidates}"
    )
    if include_extra_rules:
        user += (
            "\nFor a video that is clearly an extra (NCOP/NCED, music video, "
            "interview, menu or other non-episode bonus), set season=0 and "
            "leave all episode fields null. When its role is uncertain, leave "
            "season null; never invent an episode."
        )
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]
    try:
        import httpx as _httpx
        from openai import AsyncOpenAI as _AsyncOpenAI

        async with _AsyncOpenAI(
            api_key=runtime_config.llm_api_key,
            base_url=runtime_config.llm_base_url,
            timeout=_httpx.Timeout(120.0, connect=5.0),
            http_client=outbound_http.async_client(
                timeout=_httpx.Timeout(120.0, connect=5.0),
                allowed_origins=[runtime_config.llm_base_url],
            ),
        ) as client:
            response = await client.chat.completions.create(
                model=runtime_config.llm_model,
                messages=messages,
                temperature=runtime_config.llm_temperature,
                timeout=120,
                extra_body=runtime_config.llm_extra_body(),
            )
            raw = response.choices[0].message.content or ""
            data = _parse_llm_json(raw)
    except Exception as e:  # noqa: BLE001 — best-effort refinement
        logger.warning("[batch] LLM analysis failed (deterministic layer still returned): %s", e)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("works"), list):
        return None
    return data


async def analyze_listing_stream(
    resource_title: str, files: list[dict], anchor_titles: list[str],
    candidate_works: list[dict] | None = None,
):
    """Stream the optional LLM's raw output, then yield its parsed result.

    Events are ``("delta", text)``, ``("result", dict|None)`` and
    ``("error", message)``.  The caller already owns the deterministic
    report, so every LLM failure is a visible, non-fatal degradation.
    """
    if not runtime_config.llm_api_key:
        yield "result", None
        return
    anchors = ""
    if anchor_titles:
        anchors = (
            "\nDeterministic top-level clusters detected by path analysis "
            "(hints, verify them):\n" + "\n".join(f"- {t}" for t in anchor_titles)
        )
    candidates = (
        "\nCandidate works (reuse exact candidate_key):\n"
        + json.dumps(candidate_works, ensure_ascii=False)
        if candidate_works else ""
    )
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": (
            f"Release title: {resource_title}\n\n"
            f"File listing ({min(len(files), _MAX_LISTING_ENTRIES)} entries):\n"
            f"{_build_listing_text(files)}{anchors}{candidates}"
        )},
    ]
    raw_parts: list[str] = []
    try:
        import httpx as _httpx
        from openai import AsyncOpenAI as _AsyncOpenAI

        async with _AsyncOpenAI(
            api_key=runtime_config.llm_api_key,
            base_url=runtime_config.llm_base_url,
            timeout=_httpx.Timeout(120.0, connect=5.0),
            http_client=outbound_http.async_client(
                timeout=_httpx.Timeout(120.0, connect=5.0),
                allowed_origins=[runtime_config.llm_base_url],
            ),
        ) as client:
            stream = await client.chat.completions.create(
                model=runtime_config.llm_model,
                messages=messages,
                temperature=runtime_config.llm_temperature,
                stream=True,
                extra_body=runtime_config.llm_extra_body(),
            )
            async for chunk in stream:
                delta = chunk.choices[0].delta.content or ""
                if delta:
                    raw_parts.append(delta)
                    yield "delta", delta
            data = _parse_llm_json("".join(raw_parts))
        if not isinstance(data, dict) or not isinstance(data.get("works"), list):
            raise ValueError("LLM output does not contain a works list")
        yield "result", data
    except Exception as e:  # noqa: BLE001 — deterministic result remains valid
        logger.warning("[batch] streaming LLM analysis failed: %s", e)
        yield "error", str(e)
        yield "result", None


async def bind_single_work_assignments(db: AsyncSession, resource: FileResource) -> int:
    """Bind deterministic batch rows after metadata linked one concrete work.

    Torrent inspection intentionally runs before metadata matching.  This
    second pass closes that ordering gap without guessing: it acts only when
    the flat FK or exactly one work link identifies one series/movie, and never
    overwrites manual/LLM provenance. Stale ``auto`` links pointing at
    other works (left behind when the FK was re-pointed) are removed only for
    single-season shapes; multi-season/franchise rows and links are never
    flattened. The derived collection identity is settled onto the resource.
    """
    if getattr(resource, "batch_scope", None) == "franchise":
        return 0
    if vars(resource).get("file_assignments"):
        # Persist changed placements before refresh can discard them.
        await db.flush()
    if getattr(resource, "batch_scope", None) == "season" and resource.is_batch:
        from app.services.listing_identity import reconcile_explicit_batch

        await reconcile_explicit_batch(db, resource)
    work_type = "series" if resource.series_id else "movie" if resource.movie_id else None
    work_id = resource.series_id or resource.movie_id
    if work_type is None:
        resource_id = getattr(resource, "id", None)
        if resource_id is None:
            return 0
        links = (await db.execute(
            select(ResourceWorkLink).where(ResourceWorkLink.resource_id == resource_id)
        )).scalars().all()
        targets = {
            ("series", link.series_id) if link.series_id else ("movie", link.movie_id)
            for link in links if link.series_id or link.movie_id
        }
        if len(targets) != 1:
            return 0
        work_type, work_id = next(iter(targets))
    repair_existing = getattr(resource, "batch_scope", None) not in ("multi_season", "franchise")
    try:
        await db.refresh(resource, ["file_assignments"])
    except Exception:  # noqa: BLE001
        return 0
    target_season = None
    if work_type == "series":
        work = await db.get(TVSeries, work_id)
        if work is None:
            return 0
        from app.services.metadata_episode_reconcile import work_verified_season

        target_season = work_verified_season(work)
        if target_season is None and resource.season == work.season_number:
            target_season = resource.season
    parsed_seasons = {
        row.season for row in resource.file_assignments
        if row.source == "auto"
        and (getattr(row, "file_role", None) or "episode") == "episode"
        and row.season not in (None, 0)
    }
    if resource.batch_scope == "season" and len(parsed_seasons) > 1:
        return 0
    if (
        repair_existing
        and work_type == "series"
        and resource.season is not None
        and resource.season != work.season_number
    ):
        return 0
    if repair_existing and work_type == "series":
        from app.services.season_resolution import explicit_seasons

        title_seasons = {
            value for value in (
                season_from_title(title)
                for title in (
                    resource.title_raw, resource.title_cn,
                    resource.title_en, resource.search_title,
                )
            ) if value is not None
        }
        if not resource.is_batch and resource.episode_confidence != "manual":
            title_seasons.update(explicit_seasons(resource, [
                row.file_path for row in resource.file_assignments
                if (row.file_role or "episode") == "episode" and row.source == "auto"
            ]))
        if title_seasons and title_seasons != {work.season_number}:
            return 0
    special_overrides = (
        await resolve_fractional_specials(
            db, work_id, [
                row.file_path for row in resource.file_assignments
                if (getattr(row, "file_role", None) or "episode") == "episode"
            ],
        )
        if work_type == "series"
        else {}
    )
    changed = 0
    placement_changed = False
    special_changed = False
    by_path = {row.file_path: row for row in resource.file_assignments}
    single_video = not resource.is_batch and sum(
        (row.file_role or "episode") == "episode" for row in resource.file_assignments
    ) == 1
    ordered_rows = sorted(
        resource.file_assignments,
        key=lambda row: (getattr(row, "file_role", None) or "episode") == "subtitle",
    )
    for row in ordered_rows:
        if row.source != "auto":
            continue
        role = getattr(row, "file_role", None) or "episode"
        if role == "excluded":
            continue
        if role == "subtitle":
            target = by_path.get(row.attached_to_path)
            if target is None or (getattr(target, "file_role", None) or "episode") != "episode":
                continue
            target_matches = (
                (work_type == "series" and target.series_id == work_id and not target.movie_id)
                or (work_type == "movie" and target.movie_id == work_id and not target.series_id)
            )
            if not target_matches:
                continue
        if (
            role == "episode"
            and resource.batch_scope == "multi_season"
            and work_type == "series"
            and row.season not in (None, 0)
            and row.season != work.season_number
        ):
            continue
        was_bound = bool(row.series_id or row.movie_id)
        matches = (
            (work_type == "series" and row.series_id == work_id and not row.movie_id)
            or (work_type == "movie" and row.movie_id == work_id and not row.series_id)
        )
        if not matches:
            if (work_type == "series" and row.movie_id) or (
                work_type == "movie" and row.series_id
            ):
                continue
            if row.series_id or row.movie_id:
                if not repair_existing:
                    continue
                if work_type == "series" and target_season is None:
                    continue
            row.series_id = work_id if work_type == "series" else None
            row.movie_id = work_id if work_type == "movie" else None
            changed += 1
        if role == "extra":
            row.season = 0 if work_type == "series" else None
            row.episode_start = None
            row.episode_end = None
        elif role == "subtitle":
            row.season = None
            row.episode_start = None
            row.episode_end = None
        if (
            role == "episode"
            and repair_existing
            and work_type == "series"
            and row.season != 0
            and target_season is not None
            and row.season != target_season
        ):
            row.season = target_season
            placement_changed = True
        # A subsequent listing replay sees the absolute number again. Keep
        # the verified local placement in the authoritative file graph.
        if (
            single_video and role == "episode" and work_type == "series"
            and resource.episode_confidence == "reconciled"
            and resource.episode and resource.absolute_episode
            and row.season == resource.season == target_season
            and row.episode_start == resource.absolute_episode
            and row.episode_end in (None, row.episode_start)
            and row.episode_start != resource.episode
        ):
            row.episode_start = row.episode_end = resource.episode
            placement_changed = True
        if (
            role == "episode"
            and row.file_path in special_overrides
            and (repair_existing or not was_bound)
        ):
            row.season = 0
            row.episode_start = special_overrides[row.file_path]
            row.episode_end = special_overrides[row.file_path]
            special_changed = True
            placement_changed = True
    if special_changed or placement_changed:
        resource.season_ranges = compute_season_ranges(resource)
    if resource.is_batch and resource.batch_scope == "season" and target_season is not None:
        episodes = [
            (row.episode_start, row.episode_end or row.episode_start)
            for row in resource.file_assignments
            if (getattr(row, "file_role", None) or "episode") == "episode"
            and row.season == target_season and row.episode_start is not None
        ]
        if episodes:
            resource.season = target_season
            resource.batch_seasons = [target_season]
            resource.episode_start = min(start for start, _ in episodes)
            resource.episode_end = max(end for _, end in episodes)
    links = (await db.execute(
        select(ResourceWorkLink).where(ResourceWorkLink.resource_id == resource.id)
    )).scalars().all()
    referenced = {
        (row.series_id, row.movie_id)
        for row in resource.file_assignments
        if row.series_id or row.movie_id
    }
    found = False
    for link in links:
        matches = (
            (work_type == "series" and link.series_id == work_id)
            or (work_type == "movie" and link.movie_id == work_id)
        )
        if matches:
            found = True
        elif (
            repair_existing
            and link.source == "auto"
            and (link.series_id, link.movie_id) not in referenced
        ):
            await db.delete(link)
    if changed and not found:
        db.add(ResourceWorkLink(
            resource_id=resource.id,
            series_id=work_id if work_type == "series" else None,
            movie_id=work_id if work_type == "movie" else None,
            source="auto",
        ))
    await sync_resource_collection(db, resource)
    return changed


async def rebind_absolute_season_assignments(
    db: AsyncSession, resource: FileResource,
) -> int:
    """Map absolute episode runs onto graph-verified consecutive season works."""
    if resource.batch_scope not in ("franchise", "multi_season") or not resource.collection_id:
        return 0
    await db.refresh(resource, ["file_assignments"])
    works = (await db.execute(
        select(TVSeries).where(TVSeries.collection_id == resource.collection_id)
    )).scalars().all()
    by_season = {
        work.season_number: work
        for work in works
        if type(work.season_number) is int and work.season_number >= 1
    }
    if sorted(by_season) != list(range(1, len(by_season) + 1)):
        return 0
    if any(
        type(by_season[season].number_of_episodes) is not int
        or by_season[season].number_of_episodes < 1
        for season in by_season
    ):
        return 0
    seasons_map = {
        season: by_season[season].number_of_episodes for season in by_season
    }
    if not seasons_map:
        return 0

    from app.services.metadata_episode_reconcile import locate_absolute_episode

    groups: dict[str, list[ResourceFileAssignment]] = {}
    for row in resource.file_assignments:
        if (
            row.source != "auto"
            or (getattr(row, "file_role", None) or "episode") != "episode"
            or row.movie_id
            or row.season == 0
            or is_extra_video_path(row.file_path)
        ):
            continue
        if row.episode_start is None or row.episode_start != row.episode_end:
            return 0
        hint = (row.work_title_hint or row.series_id or "").strip().casefold()
        if not hint:
            return 0
        groups.setdefault(hint, []).append(row)

    from app.services.resource_parser import extract_season_episode_from_path

    def path_episode(row):
        season, episode = extract_season_episode_from_path(row.file_path)
        if episode is None:
            filename = re.split(r"[/\\]+", row.file_path)[-1]
            match = _ABSOLUTE_FILE_EPISODE_RE.search(filename)
            if match:
                episode = int(match.group(1))
        return season, episode

    changes: list[tuple[ResourceFileAssignment, TVSeries, int, int]] = []
    covered_work_ids: set[str] = set()
    for rows in groups.values():
        path_evidence = sorted(
            ((row, *path_episode(row)) for row in rows),
            key=lambda item: item[0].file_path,
        )
        absolute_numbers = None
        if all(
            parsed_season is None and type(episode) is int and episode > 0
            for _, parsed_season, episode in path_evidence
        ):
            values = [episode for _, _, episode in path_evidence]
            if (
                len(values) > 1
                and all(right > left for left, right in zip(values, values[1:]))
                and values[-1] > seasons_map[1]
            ):
                absolute_numbers = {id(row): episode for row, _, episode in path_evidence}
        if absolute_numbers is None:
            continue
        current_work_ids = {row.series_id for row in rows if row.series_id}
        needs_repair = any(not row.series_id for row in rows)
        if len(current_work_ids) == 1:
            current_work = next(iter(current_work_ids))
            current_count = next(
                work.number_of_episodes for work in by_season.values()
                if work.id == current_work
            )
            needs_repair = needs_repair or max(absolute_numbers.values()) > current_count
        if not needs_repair:
            continue
        located = []
        for row in rows:
            target = locate_absolute_episode(absolute_numbers[id(row)], seasons_map)
            if target is None:
                located = []
                break
            located.append((row, *target))
        if not located or len({season for _, season, _ in located}) < 2:
            continue
        covered_work_ids.update(by_season[season].id for _, season, _ in located)
        for row, season, episode in located:
            work = by_season[season]
            if (
                row.series_id != work.id
                or row.season != season
                or row.episode_start != episode
                or row.episode_end != episode
            ):
                changes.append((row, work, season, episode))

    if not changes:
        return 0
    for row, work, season, episode in changes:
        row.series_id = work.id
        row.movie_id = None
        row.season = season
        row.episode_start = episode
        row.episode_end = episode

    links = (await db.execute(
        select(ResourceWorkLink).where(ResourceWorkLink.resource_id == resource.id)
    )).scalars().all()
    linked_series = {link.series_id for link in links if link.series_id}
    for work in by_season.values():
        if work.id not in covered_work_ids or work.id in linked_series:
            continue
        db.add(ResourceWorkLink(
            resource_id=resource.id, series_id=work.id, source="auto",
        ))
        linked_series.add(work.id)
    resource.batch_seasons = sorted({
        row.season for row in resource.file_assignments
        if (getattr(row, "file_role", None) or "episode") == "episode"
        and row.season is not None
    })
    resource.season_ranges = compute_season_ranges(resource)
    logger.info(
        "[batch] resource %s: rebound %d absolute episode assignments across %d seasons",
        resource.id, len(changes), len(by_season),
    )
    return len(changes)


async def sync_resource_collection(db: AsyncSession, resource: FileResource) -> None:
    """Settle ``resource.collection_id`` from the associated works.

    Only season-flavored scopes carry an implicit collection identity
    (franchise packs own their collection semantics and movie packs have
    none, so both are left alone):

    - every associated work (legacy FK + work links) agrees on one non-null
      collection → write it onto the resource;
    - works disagree (spanning collections, or a null next to a non-null
      one) → clear the resource's collection;
    - no associated works at all → leave the column untouched (a parked
      resource keeps its park state).
    """
    if resource.batch_scope not in (None, "season", "multi_season"):
        return
    work_refs: set[tuple[str, str]] = set()
    if resource.series_id:
        work_refs.add(("series", resource.series_id))
    if resource.movie_id:
        work_refs.add(("movie", resource.movie_id))
    links = (await db.execute(
        select(ResourceWorkLink).where(ResourceWorkLink.resource_id == resource.id)
    )).scalars().all()
    for link in links:
        if link.series_id:
            work_refs.add(("series", link.series_id))
        elif link.movie_id:
            work_refs.add(("movie", link.movie_id))
    if not work_refs:
        return
    collection_ids: set[str | None] = set()
    for work_type, work_id in work_refs:
        work = await db.get(
            TVSeries if work_type == "series" else Movie, work_id
        )
        if work is not None:
            collection_ids.add(work.collection_id)
    if len(collection_ids) > 1:
        resource.collection_id = None
    elif collection_ids and None not in collection_ids:
        resource.collection_id = collection_ids.pop()


_FRACTIONAL_SPECIAL_RE = re.compile(
    r"(?:^|[\s._\-])(\d{1,3})\.5(?=[;\s._\-\[(]|$)", re.IGNORECASE,
)


async def resolve_fractional_specials(
    db: AsyncSession,
    series_id: str,
    paths: list[str],
) -> dict[str, int]:
    """Resolve release-style ``11.5`` labels against canonical Season 0 rows.

    A decimal label is not itself a Plex episode number.  We only map when the
    linked work supplies exactly as many Season 0 episodes as the listing has
    fractional video labels; ordering then gives a deterministic bijection.
    Ambiguous cardinalities return no mapping rather than guessing.
    """
    candidates: list[tuple[int, str]] = []
    for path in paths:
        match = _FRACTIONAL_SPECIAL_RE.search(path.rsplit("/", 1)[-1])
        if match:
            candidates.append((int(match.group(1)), path))
    if not candidates:
        return {}
    specials = (await db.execute(
        select(Episode).where(Episode.series_id == series_id, Episode.season == 0)
        .order_by(Episode.episode.asc())
    )).scalars().all()
    candidates.sort(key=lambda item: (item[0], item[1]))
    if len(specials) == len(candidates):
        return {path: special.episode for (_, path), special in zip(candidates, specials)}
    # Release-order decimals (11.5, 22.5, …) explicitly mean interstitial
    # specials.  When the metadata source has no Season 0 rows, preserve their
    # order and assign the canonical Specials sequence S00E01..N.
    if not specials:
        return {path: index for index, (_, path) in enumerate(candidates, start=1)}
    return {}


async def build_candidate_works(db: AsyncSession, resource: FileResource) -> list[dict]:
    """Build server-owned candidate identities with all useful title aliases."""
    refs: set[tuple[str, str]] = set()
    if resource.series_id:
        refs.add(("series", resource.series_id))
    if resource.movie_id:
        refs.add(("movie", resource.movie_id))
    links = (await db.execute(select(ResourceWorkLink).where(
        ResourceWorkLink.resource_id == resource.id,
    ))).scalars().all()
    for link in links:
        if link.series_id:
            refs.add(("series", link.series_id))
        elif link.movie_id:
            refs.add(("movie", link.movie_id))

    candidates = []
    for work_type, work_id in sorted(refs):
        model = TVSeries if work_type == "series" else Movie
        work = await db.get(model, work_id)
        if work is None:
            continue
        titles = []
        for value in (work.title_cn, work.title_en, work.original_title, work.canonical_name):
            if value and value not in titles:
                titles.append(value)
        candidates.append({
            "candidate_key": f"{work_type}:{work_id}",
            "work_type": work_type,
            "work_id": work_id,
            "titles": titles,
        })
    return candidates


def _valid_paths(
    data: dict[str, Any], known: set[str], candidate_works: list[dict] | None = None,
) -> list[dict]:
    """Clamp the LLM reply against the actual listing (drop hallucinations)."""
    out: list[dict] = []
    candidates = {
        candidate["candidate_key"]: candidate for candidate in (candidate_works or [])
    }
    for w in data.get("works", []):
        if not isinstance(w, dict):
            continue
        candidate_key = w.get("candidate_key")
        candidate = candidates.get(candidate_key)
        title = str(w.get("title") or "").strip()
        ctype = w.get("content_type")
        if candidate is not None:
            ctype = "tv" if candidate["work_type"] == "series" else "movie"
            title = title or next(iter(candidate["titles"]), candidate["work_id"])
        elif candidate_key is not None and candidates:
            # A model-generated or altered ID is never accepted.
            continue
        if not title or ctype not in ("tv", "movie"):
            continue
        files: list[dict] = []
        for f in w.get("files", []):
            if not isinstance(f, dict):
                continue
            path = f.get("path")
            if path not in known:
                continue
            episode = f.get("episode") if isinstance(f.get("episode"), int) else None
            episode_start = (
                f.get("episode_start") if isinstance(f.get("episode_start"), int) else None
            )
            episode_end = (
                f.get("episode_end") if isinstance(f.get("episode_end"), int) else None
            )
            # Persistence uses a normalized inclusive range. Keep the LLM
            # contract unambiguous while remaining schema-compatible.
            if episode is not None:
                episode_start = episode
                episode_end = episode
            elif (
                episode_start is None
                or episode_end is None
                or episode_start > episode_end
            ):
                episode_start = None
                episode_end = None
            files.append({
                "path": path,
                "season": f.get("season") if isinstance(f.get("season"), int) else None,
                "episode_start": episode_start,
                "episode_end": episode_end,
            })
        if files:
            out.append({
                "candidate_key": candidate_key if candidate is not None else None,
                "title": title,
                "content_type": ctype,
                "files": files,
            })
    return out


async def refine_batch_content(
    db: AsyncSession,
    resource: FileResource,
    report: TorrentReport,
    channel: Channel | None,
) -> bool:
    """LLM refinement during fetch. Returns True when movies were bound.

    Writes ``llm``-sourced assignments / work links and upgrades pure-movie
    and validated mixed packs. Failures degrade silently.
    """
    listing = [
        {"name": fp["path"], "size": fp.get("size")} for fp in report.file_parses
    ]
    if not listing:
        return False
    title = resource.search_title or resource.title_cn or resource.title_raw
    extra_options = (
        {"include_extra_rules": True}
        if report.scope == "season" and _season_extra_rules_apply(report)
        else {}
    )
    data = await analyze_listing(
        title,
        listing,
        [c.title for c in report.clusters],
        **extra_options,
    )
    if not data:
        return False

    known = {fp["path"] for fp in report.file_parses}
    works = _valid_paths(data, known)
    if not works:
        return False

    ctypes = {w["content_type"] for w in works}
    multi_work = len(works) >= 2 or len({w["title"] for w in works}) >= 2
    has_tv_evidence = "tv" in ctypes or any(
        row.series_id for row in resource.file_assignments
    )
    is_movie_pack = ctypes == {"movie"} and multi_work and not has_tv_evidence
    if is_movie_pack and resource.batch_scope == "franchise":
        resource.batch_scope = "movies"

    mixed_evidence = (
        data.get("scope") == "mixed" and ctypes == {"tv", "movie"}
    ) or (
        has_tv_evidence
        and resource.batch_scope in ("franchise", "movies")
        and any(row.movie_id for row in resource.file_assignments)
    )
    allow_movie_binding = (
        resource.batch_scope in ("franchise", "movies") or mixed_evidence
    )

    bound_any = False
    for w in works:
        if w["content_type"] != "movie" or not allow_movie_binding:
            # TV clusters inside multi-work packs stay hint-only: concrete tv
            # binding happens manually in the wizard (per confirmed design).
            _apply_hint(resource, w)
            continue
        movie = await _resolve_movie(db, resource, channel, w["title"])
        if movie is None:
            _apply_hint(resource, w)
            continue
        bound_any = True
        await _bind_work(db, resource, "movie", movie.id, w["files"])

    if bound_any:
        if mixed_evidence:
            resource.batch_scope = "franchise"
            resource.season = None
            resource.episode_start = None
            resource.episode_end = None
        logger.info(
            "[batch] LLM refinement bound movie works for resource %s (%d clusters)",
            resource.id, len(works),
        )
    return bound_any


def _apply_hint(resource: FileResource, work: dict) -> None:
    """Hint-only refinement: tag unbound rows with the suggested title."""
    by_path = {a.file_path: a for a in resource.file_assignments}
    for f in work["files"]:
        row = by_path.get(f["path"])
        if (
            row is None
            or row.source == "manual"
            or (getattr(row, "file_role", None) or "episode") != "episode"
        ):
            continue
        if (
            row.source == "auto"
            and f.get("season") == 0
            and f.get("episode_start") is None
            and f.get("episode_end") is None
        ):
            row.season = 0
            row.episode_start = None
            row.episode_end = None
            row.work_title_hint = row.work_title_hint or work["title"]
            continue
        if (row.series_id or row.movie_id) and row.source == "auto" and any(
            f.get(key) is not None
            for key in ("season", "episode_start", "episode_end")
        ):
            if f.get("season") is not None:
                row.season = f["season"]
            if f.get("episode_start") is not None:
                row.episode_start = f["episode_start"]
            if f.get("episode_end") is not None:
                row.episode_end = f["episode_end"]
            continue
        if row.series_id or row.movie_id:
            continue
        row.work_title_hint = row.work_title_hint or work["title"]
        if f.get("season") is not None:
            row.season = f["season"]
        if f.get("episode_start") is not None:
            row.episode_start = f["episode_start"]
        if f.get("episode_end") is not None:
            row.episode_end = f["episode_end"]


async def _resolve_movie(
    db: AsyncSession,
    resource: FileResource,
    channel: Channel | None,
    title: str,
):
    """Resolve one cluster title to a Movie row via the channel source."""
    from app.services.metadata_agent import get_agent
    from app.services.metadata_sources import resolve_metadata_source

    agent = get_agent()
    source = resolve_metadata_source(getattr(channel, "metadata_source", None))
    try:
        meta = await agent.process_title_only(title, source)
    except Exception as e:  # noqa: BLE001 — best-effort member match
        logger.warning("[batch] movie match failed for %r: %s", title[:80], e)
        return None
    if not meta or not meta.found or not meta.matched_entity:
        return None
    entity = dict(meta.matched_entity)
    if meta.content_type != "movie":
        return None
    from app.services.metadata_service import create_or_update_movie_from_external

    try:
        return await create_or_update_movie_from_external(db, entity)
    except Exception as e:  # noqa: BLE001
        logger.warning("[batch] movie upsert failed for %r: %s", title[:80], e)
        return None


async def _bind_work(
    db: AsyncSession,
    resource: FileResource,
    work_type: str,
    work_id: str,
    files: list[dict],
) -> None:
    """Bind assignment rows to a work and ensure the ResourceWorkLink row."""
    by_path = {a.file_path: a for a in resource.file_assignments}
    for f in files:
        row = by_path.get(f["path"])
        if row is None or row.source == "manual":
            continue
        if (
            work_type == "movie"
            and row.series_id
            and any(other.movie_id for other in by_path.values())
        ) or (
            work_type == "series"
            and row.movie_id
            and any(other.series_id for other in by_path.values())
        ):
            continue
        if work_type == "movie":
            row.movie_id = work_id
            row.series_id = None
        else:
            row.series_id = work_id
            row.movie_id = None
        if f.get("season") is not None:
            row.season = f["season"]
        if f.get("episode_start") is not None:
            row.episode_start = f["episode_start"]
        if f.get("episode_end") is not None:
            row.episode_end = f["episode_end"]
        row.source = "llm"

    link_model = ResourceWorkLink
    existing_links = (await db.execute(
        select(link_model).where(link_model.resource_id == resource.id)
    )).scalars().all()
    for link in existing_links:
        if work_type == "movie" and link.movie_id == work_id:
            return
        if work_type == "series" and link.series_id == work_id:
            return
    db.add(
        link_model(
            resource_id=resource.id,
            movie_id=work_id if work_type == "movie" else None,
            series_id=work_id if work_type == "series" else None,
            source="llm",
        )
    )


async def suggest_batch_content(
    db: AsyncSession,
    resource: FileResource,
    channel: Channel | None = None,
    files: list[dict] | None = None,
) -> dict:
    """Suggestions for the edit wizard's file-mapping step (non-persistent).

    Always returns the DETERMINISTIC layer (per-file season/episode parses +
    top-level clusters) so the wizard can prefill mappings without any LLM;
    the LLM ``works`` block is attached only when the analyzer succeeds.
    Nothing is written to the database — works are title-keyed and binding to
    concrete work rows happens client-side against the step-1 association set.
    """
    from app.services.torrent_inspect import analyze_torrent_files, parse_torrent_files

    if files is None:
        path = resource.torrent_file
        if not path:
            files = []
        else:
            try:
                files = parse_torrent_files(path)
            except Exception:  # noqa: BLE001
                files = None
            files = files or []

    report = analyze_torrent_files(files)
    deterministic = {
        "scope_hint": report.scope,
        "seasons": report.seasons,
        "season_ranges": report.season_ranges,
        "files": build_suggestion_files(report),
        "clusters": [
            {"title": c.title, "files": list(c.files)} for c in report.clusters
        ],
    }

    listing = [
        {"name": fp["path"], "size": fp.get("size")} for fp in report.file_parses
    ]
    llm_works: list[dict] = []
    if listing:
        title = resource.search_title or resource.title_cn or resource.title_raw
        data = await analyze_listing(title, listing, [c.title for c in report.clusters])
        if data:
            known = {fp["path"] for fp in report.file_parses}
            llm_works = _valid_paths(data, known)

    return {
        "deterministic": deterministic,
        "works": llm_works,
    }
