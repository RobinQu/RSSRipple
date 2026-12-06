"""Magnet placeholder title promotion tests."""

from __future__ import annotations

from types import SimpleNamespace

from app.services.resource_title import (
    apply_torrent_name_title,
    is_placeholder_magnet_title,
)


def _resource(title: str, search: str | None = None):
    return SimpleNamespace(title_raw=title, search_title=search)


def test_placeholder_variants():
    assert is_placeholder_magnet_title("Magnet abcdef123456")
    assert is_placeholder_magnet_title("Magnet download")
    assert is_placeholder_magnet_title("magnet")
    assert not is_placeholder_magnet_title("Example.Show.S01E01")
    assert not is_placeholder_magnet_title("Magnet 用户提供的名字")


def test_promotes_resolved_torrent_name():
    resource = _resource("Magnet abcdef123456", "Magnet abcdef123456")
    changed = apply_torrent_name_title(
        resource,
        "[LoliHouse] Toaru Anbu no Item - 08 [WebRip 1080p HEVC-10bit AAC].mkv",
    )
    assert changed is True
    assert resource.title_raw.startswith("[LoliHouse] Toaru Anbu no Item - 08")
    assert resource.search_title == "Toaru Anbu no Item"


def test_never_overwrites_real_title():
    resource = _resource("Example.Show.S01E01", "Example Show")
    assert apply_torrent_name_title(resource, "Different Name") is False
    assert resource.title_raw == "Example.Show.S01E01"
    assert resource.search_title == "Example Show"


def test_missing_name_is_noop():
    resource = _resource("Magnet abcdef123456")
    assert apply_torrent_name_title(resource, None) is False
    assert apply_torrent_name_title(resource, "   ") is False
    assert resource.title_raw == "Magnet abcdef123456"
