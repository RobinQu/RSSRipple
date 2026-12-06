"""Unit tests for manual download-task imports (magnet / .torrent parsing)."""

from __future__ import annotations

import base64
import hashlib

import bencodepy
import pytest

from app.services import manual_task_import as mod


def _torrent(
    *,
    name: bytes | None = b"Example.Movie.mkv",
    length: int = 1234,
    files: list[dict] | None = None,
) -> bytes:
    info: dict = {b"piece length": 16384, b"pieces": b"x" * 20}
    if name is not None:
        info[b"name"] = name
    if files is None:
        info[b"length"] = length
    else:
        info[b"files"] = files
    return bencodepy.encode({b"info": info})


def _infohash(raw: bytes) -> str:
    return hashlib.sha1(bencodepy.encode(bencodepy.decode(raw)[b"info"])).hexdigest()


class TestPrepareMagnet:
    def test_display_name_and_v1_hash(self):
        link = "magnet:?xt=urn:btih:" + "A" * 40 + "&dn=Example.Show.S01E01"
        prepared = mod.prepare_magnet(link)
        assert prepared.kind == "magnet"
        assert prepared.title == "Example.Show.S01E01"
        assert prepared.magnet_url == link
        assert prepared.infohash == "a" * 40
        assert prepared.torrent_bytes is None

    def test_missing_display_name_uses_hash_prefix(self):
        prepared = mod.prepare_magnet("magnet:?xt=urn:btih:" + "b" * 40)
        assert prepared.title == "Magnet bbbbbbbbbbbb"

    def test_btmh_only_has_no_v1_hash(self):
        prepared = mod.prepare_magnet(
            "magnet:?xt=urn:btmh:1220" + "c" * 64 + "&dn=Hash.V2"
        )
        assert prepared.title == "Hash.V2"
        assert prepared.infohash is None

    def test_btmh_without_dn_uses_generic_title(self):
        prepared = mod.prepare_magnet("magnet:?xt=urn:btmh:1220" + "c" * 64)
        assert prepared.title == "Magnet download"

    def test_base32_btih_is_accepted(self):
        prepared = mod.prepare_magnet("magnet:?xt=urn:btih:" + "A" * 32)
        assert prepared.title == "Magnet download"
        assert prepared.infohash is None

    def test_non_btih_info_hash_namespace_is_rejected(self):
        with pytest.raises(mod.ImportItemError, match="info hash"):
            mod.prepare_magnet("magnet:?xt=urn:sha1:" + "a" * 40)

    @pytest.mark.parametrize(
        "link, message",
        [
            ("   ", "empty"),
            ("https://example.com/a.torrent", "not a magnet"),
            ("magnet:?dn=no-hash", "info hash"),
            ("magnet:?xt=urn:btih:short", "info hash"),
            ("magnet:?xt=urn:btih:" + "a" * 40 + "&dn=has space", "whitespace"),
            ("magnet:?" + "x" * (mod.MAX_MAGNET_LENGTH + 1), "too long"),
        ],
    )
    def test_rejects_invalid_links(self, link, message):
        with pytest.raises(mod.ImportItemError, match=message):
            mod.prepare_magnet(link)


class TestPrepareTorrent:
    def test_single_file_torrent(self):
        raw = _torrent()
        prepared = mod.prepare_torrent("upload.torrent", base64.b64encode(raw).decode())
        assert prepared.kind == "torrent"
        assert prepared.title == "Example.Movie.mkv"
        assert prepared.torrent_bytes == raw
        assert prepared.infohash == _infohash(raw)
        assert prepared.file_size == 1234

    def test_multi_file_total_size(self):
        raw = _torrent(files=[
            {b"length": 10, b"path": [b"a.mkv"]},
            {b"length": 20, b"path": [b"b.mkv"]},
        ])
        prepared = mod.prepare_torrent("pack.torrent", base64.b64encode(raw).decode())
        assert prepared.title == "Example.Movie.mkv"
        assert prepared.file_size == 30

    def test_filename_fallback_when_torrent_has_no_name(self):
        raw = _torrent(
            name=None,
            files=[{b"length": 10, b"path": [b"a.mkv"]}],
        )
        prepared = mod.prepare_torrent("Fallback.Name.torrent", base64.b64encode(raw).decode())
        assert prepared.title == "Fallback.Name"

    def test_generic_title_without_name_or_filename(self):
        raw = _torrent(name=None, files=[{b"length": 10, b"path": [b"a.mkv"]}])
        prepared = mod.prepare_torrent(None, base64.b64encode(raw).decode())
        assert prepared.title == "Torrent download"

    def test_rejects_empty_bad_base64_and_non_torrent(self):
        with pytest.raises(mod.ImportItemError, match="empty"):
            mod.prepare_torrent("x.torrent", "   ")
        with pytest.raises(mod.ImportItemError, match="base64"):
            mod.prepare_torrent("x.torrent", "!!!!")
        with pytest.raises(mod.ImportItemError, match="usable bencoded"):
            mod.prepare_torrent("x.torrent", base64.b64encode(b"not a torrent").decode())

    def test_rejects_oversized_payload(self, monkeypatch):
        monkeypatch.setattr(mod, "MAX_TORRENT_BYTES", 8)
        with pytest.raises(mod.ImportItemError, match="upload limit"):
            mod.prepare_torrent("x.torrent", base64.b64encode(_torrent()).decode())


class TestTorrentCache:
    def test_write_uses_content_digest_name(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod.settings, "torrent_cache_dir", str(tmp_path))
        raw = _torrent()
        path = mod._cache_torrent_bytes(raw, "resource-id")
        expected = tmp_path / f"resource-id-{hashlib.sha256(raw).hexdigest()}.torrent"
        assert path == str(expected)
        assert expected.read_bytes() == raw
        assert not list(tmp_path.glob("*.tmp"))
