"""Promote a resolved torrent's ``info/name`` into a magnet resource title.

Magnets pasted without a ``dn`` parameter start life as ``Magnet <hash>``.
That placeholder cannot be metadata-matched reliably; once the magnet
metadata has been resolved and the .torrent cached, the real release name is
available and should replace it. Only placeholder titles are overwritten —
user-supplied display names and RSS titles are never touched.
"""

from __future__ import annotations

import re

from app.services.channel_metadata_defaults import clear_channel_default
from app.services.resource_parser import extract_release_title, normalize_parsed_fields

# Titles produced by ``manual_task_import._magnet_title`` when no dn exists.
_PLACEHOLDER_TITLE_RE = re.compile(
    r"^Magnet(?:\s+[0-9a-fA-F]{12}|\s+download)?$",
    re.IGNORECASE,
)


def is_placeholder_magnet_title(title: str | None) -> bool:
    return bool(_PLACEHOLDER_TITLE_RE.fullmatch((title or "").strip()))


def apply_torrent_name_title(resource, name: str | None) -> bool:
    """Replace a generic magnet title with a resolved torrent name.

    Returns True when the resource title/search title changed. The full
    release name becomes ``title_raw``; ``search_title`` gets a cleaned work
    title so local/external metadata matching does not search on codec/group
    tags. Does not commit.
    """
    clean = (name or "").strip()
    if not clean or not is_placeholder_magnet_title(getattr(resource, "title_raw", None)):
        return False
    resource.title_raw = clean[:1024]
    search_title = (extract_release_title(clean) or clean).strip()
    resource.search_title = (search_title or clean)[:512]
    # The placeholder never went through the RSS field mapping. Enrich only
    # release attributes here. Placement needs a confirmed work and listing.
    fields = normalize_parsed_fields(clean, {})
    for key in ("resolution", "source", "video_codec", "audio_codec", "container",
                "subtitle_langs", "subtitle_type", "title_year"):
        defaulted = key in (getattr(resource, "channel_default_fields", None) or [])
        if fields.get(key) and (defaulted or not getattr(resource, key, None)):
            setattr(resource, key, fields[key])
            if defaulted:
                clear_channel_default(resource, key)
    return True


__all__ = ["apply_torrent_name_title", "is_placeholder_magnet_title"]
