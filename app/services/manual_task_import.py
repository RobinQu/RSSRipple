"""Manual download-task imports (raw magnet links / uploaded .torrent files).

The downloader detail page lets users add tasks directly instead of going
through an Agent. A ``DownloadTask`` always references a ``FileResource`` and
every resource belongs to a ``Channel``, so imports are parked in an internal,
inactive channel that is hidden from the channel list. The resource is marked
as confirmation-ignored: manual downloads deliberately bypass the metadata
pipeline and must not surface as Dashboard metadata todos.

Uploaded .torrent bytes are validated and cached with the same
``<resource_id>-<sha256>.torrent`` naming used by the HTTP fetch and magnet
resolution paths, so the daily cache sweep and task dispatch
(``resolve_torrent_payload``) work unchanged.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import bencodepy
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.channel import Channel
from app.models.download_task import DownloadTask
from app.models.downloader import DownloaderInstance
from app.models.file_resource import FileResource
from app.services.torrent_inspect import parse_torrent_payload
from app.utils.time import utcnow

# Internal channel for resources that only exist because a user manually
# imported a download. Hidden from GET /channels; inactive so no scheduler
# fetch is ever attempted.
MANUAL_CHANNEL_ID = "00000000-0000-4000-8000-000000000001"
MANUAL_CHANNEL_URL = "manual://downloads"
MANUAL_CHANNEL_NAME = "Manual Imports"

MAX_IMPORT_ITEMS = 50
MAX_MAGNET_LENGTH = 2048
MAX_TORRENT_BYTES = 20 * 1024 * 1024


class ImportItemError(ValueError):
    """One import item failed validation; other items in the batch continue."""


@dataclass(slots=True)
class PreparedImport:
    """A validated import entry ready to become a resource + task."""

    kind: str  # "magnet" | "torrent"
    name: str
    title: str
    magnet_url: str | None = None
    torrent_bytes: bytes | None = None
    infohash: str | None = None
    file_size: int | None = None


@dataclass(slots=True)
class ImportFailure:
    kind: str
    name: str
    message: str


@dataclass(slots=True)
class CreatedImport:
    task_id: str
    resource_id: str
    title: str
    status: str
    metadata_queued: bool = False


def _text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _valid_xt(xt: str) -> bool:
    lowered = xt.lower()
    if lowered.startswith("urn:btih:"):
        value = xt[len("urn:btih:"):]
        if len(value) == 40:
            return all(ch in "0123456789abcdefABCDEF" for ch in value)
        if len(value) == 32:
            return all(ch.isalnum() for ch in value)
        return False
    if lowered.startswith("urn:btmh:"):
        value = xt[len("urn:btmh:"):]
        return len(value) >= 8 and all(ch in "0123456789abcdefABCDEF" for ch in value)
    return False


def _extract_infohash(xt_values: list[str]) -> str | None:
    for xt in xt_values:
        lowered = xt.lower()
        if lowered.startswith("urn:btih:"):
            value = xt[len("urn:btih:"):]
            if len(value) == 40:
                return value.lower()
    return None


def _magnet_title(link: str, infohash: str | None) -> str:
    params = parse_qs(urlsplit(link).query)
    display_name = (params.get("dn") or [""])[0].strip()
    if display_name:
        return display_name[:1024]
    if infohash:
        return f"Magnet {infohash[:12]}"
    return "Magnet download"


def prepare_magnet(link: str) -> PreparedImport:
    """Validate one pasted magnet URI and extract its display name/infohash."""
    cleaned = link.strip()
    if not cleaned:
        raise ImportItemError("magnet link is empty")
    if len(cleaned) > MAX_MAGNET_LENGTH:
        raise ImportItemError("magnet link is too long")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ImportItemError("magnet link contains whitespace or control characters")
    if not cleaned.lower().startswith("magnet:?"):
        raise ImportItemError("not a magnet link")
    try:
        xt_values = parse_qs(urlsplit(cleaned).query).get("xt", [])
    except ValueError as exc:
        raise ImportItemError(f"invalid magnet link: {exc}") from exc
    if not any(_valid_xt(xt) for xt in xt_values):
        raise ImportItemError("magnet link has no valid btih/btmh info hash")
    infohash = _extract_infohash(xt_values)
    return PreparedImport(
        kind="magnet",
        name=cleaned,
        title=_magnet_title(cleaned, infohash),
        magnet_url=cleaned,
        infohash=infohash,
    )


def _decode_torrent(raw: bytes, filename: str | None) -> tuple[str, str | None, int | None]:
    """Return ``(title, v1 infohash, total size)`` for validated torrent bytes."""
    files = parse_torrent_payload(raw)
    if files is None:
        raise ImportItemError("not a usable bencoded .torrent file")
    try:
        info = bencodepy.decode(raw)[b"info"]
        infohash = hashlib.sha1(bencodepy.encode(info)).hexdigest()
        name = _text(info.get(b"name.utf-8") or info.get(b"name"))
    except Exception as exc:  # noqa: BLE001 — parse_torrent_payload already validated
        raise ImportItemError(f"could not read torrent metadata: {exc}") from exc
    title = (name or "").strip()
    if not title and filename:
        title = Path(filename).stem.strip()
    if not title:
        title = "Torrent download"
    total_size = sum(int(entry.get("size") or 0) for entry in files) or None
    return title[:1024], infohash, total_size


def prepare_torrent(filename: str | None, content_base64: str) -> PreparedImport:
    """Validate one base64-encoded .torrent upload."""
    compact = "".join(content_base64.split())
    if not compact:
        raise ImportItemError("torrent file is empty")
    try:
        raw = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImportItemError("torrent payload is not valid base64") from exc
    if not raw:
        raise ImportItemError("torrent file is empty")
    if len(raw) > MAX_TORRENT_BYTES:
        raise ImportItemError(
            f"torrent file exceeds the {MAX_TORRENT_BYTES // (1024 * 1024)}MB upload limit"
        )
    title, infohash, total_size = _decode_torrent(raw, filename)
    name = filename or title
    return PreparedImport(
        kind="torrent",
        name=name,
        title=title,
        torrent_bytes=raw,
        infohash=infohash,
        file_size=total_size,
    )


async def ensure_manual_channel(db: AsyncSession) -> Channel:
    """Return the internal manual-import channel, creating it on first use."""
    channel = await db.get(Channel, MANUAL_CHANNEL_ID)
    if channel is not None:
        if not channel.metadata_agent_enabled:
            channel.metadata_agent_enabled = True
        return channel
    channel = (
        await db.execute(select(Channel).where(Channel.url == MANUAL_CHANNEL_URL))
    ).scalar_one_or_none()
    if channel is not None:
        if not channel.metadata_agent_enabled:
            channel.metadata_agent_enabled = True
        return channel
    channel = Channel(
        id=MANUAL_CHANNEL_ID,
        name=MANUAL_CHANNEL_NAME,
        type="rss_feed",
        url=MANUAL_CHANNEL_URL,
        fetch_interval=86400,
        status="inactive",
        field_mapping={"list_locator": {"source": "entries"}, "field_mappings": {}},
        metadata_agent_enabled=True,
        auto_cleanup_unresolved_enabled=False,
        metadata_refresh_enabled=False,
        default_is_anime=False,
    )
    db.add(channel)
    try:
        await db.flush()
    except IntegrityError:
        # A concurrent import created it first; re-read the committed row.
        await db.rollback()
        channel = (
            await db.execute(select(Channel).where(Channel.url == MANUAL_CHANNEL_URL))
        ).scalar_one()
    return channel


def _cache_torrent_bytes(content: bytes, resource_id: str) -> str:
    cache_dir = Path(settings.torrent_cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / f"{resource_id}-{hashlib.sha256(content).hexdigest()}.torrent"
    temporary = dest.with_name(f".{uuid.uuid4().hex}.torrent.tmp")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, dest)
    finally:
        temporary.unlink(missing_ok=True)
    return str(dest)


async def _build_resource(db: AsyncSession, channel: Channel, entry: PreparedImport) -> FileResource:
    resource_id = str(uuid.uuid4())
    torrent_file = None
    if entry.torrent_bytes is not None:
        torrent_file = await asyncio.to_thread(
            _cache_torrent_bytes, entry.torrent_bytes, resource_id
        )
    if entry.magnet_url:
        torrent_url = entry.magnet_url
    elif entry.infohash:
        torrent_url = f"magnet:?xt=urn:btih:{entry.infohash}"
    else:
        # Cached bytes are the authoritative payload; this placeholder is only
        # reached if the cache file later becomes unreadable.
        torrent_url = f"manual://torrent/{resource_id}"
    now = utcnow()
    resource = FileResource(
        id=resource_id,
        channel_id=channel.id,
        guid=f"manual:{uuid.uuid4()}",
        title_raw=entry.title,
        search_title=entry.title,
        torrent_url=torrent_url,
        torrent_file=torrent_file,
        file_size=entry.file_size,
        published_at=now,
        parsed_at=now,
        # Manual imports never enter metadata confirmation/backfill.
        confirmation_ignored_at=now,
    )
    db.add(resource)
    return resource


async def import_manual_tasks(
    db: AsyncSession,
    downloader: DownloaderInstance,
    entries: list[PreparedImport],
    *,
    keep_seeding: bool | None,
    parse_metadata: bool,
) -> list[CreatedImport]:
    """Create one resource + download task per prepared entry.

    Items are committed one by one so a later failure cannot roll back tasks
    whose torrents were already accepted by the downloader. When
    ``parse_metadata`` is enabled, each resource also gets a durable reparse
    request (woken after commit) so the worker runs the normal metadata /
    work-link / file-assignment pipeline before the download is organized.
    """
    from app.services.agent_service import create_and_submit_task
    from app.services.resource_publication import publish_resource
    from app.services.resource_reparse_requests import create_request, wake_request

    channel = await ensure_manual_channel(db)
    created: list[CreatedImport] = []
    for entry in entries:
        resource = await _build_resource(db, channel, entry)
        task: DownloadTask = await create_and_submit_task(
            resource,
            downloader,
            db,
            agent_id=None,
            download_dir=downloader.download_dir,
            keep_seeding=keep_seeding,
        )
        # The metadata pipeline publishes a ``metadata`` event and requires the
        # initial ``created`` publication. create_and_submit_task flushed the
        # resource, so this INSERT/counter allocation is safe here (no RPC is
        # running anymore).
        await publish_resource(db, resource.id, kind="created")
        request = (
            await create_request(db, resource.id, channel.id)
            if parse_metadata
            else None
        )
        await db.commit()
        if request is not None:
            # Delivery failures are persisted on the request and retried by the
            # periodic reparse dispatcher; task creation must still succeed.
            await wake_request(request)
        created.append(
            CreatedImport(
                task_id=task.id,
                resource_id=resource.id,
                title=entry.title,
                status=task.status,
                metadata_queued=request is not None,
            )
        )
    return created
