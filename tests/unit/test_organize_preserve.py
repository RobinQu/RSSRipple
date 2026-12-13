"""Exact-manifest planning for unlinked videos, including hostile paths."""
from types import SimpleNamespace

import pytest

from app.schemas.notification import NotificationPayload
from app.services.organize_planner import PlanError, unlinked_video_candidate
from app.services.organize_service import _collect_and_plan


def _preview(tmp_path, files, *, category="", assignments=None, torrent=None):
    payload = NotificationPayload.model_validate({
        "task": {"download_task_id": "task", "download_dir": str(tmp_path / "dl"), "torrent_name": torrent},
        "resource": {"id": "r", "title_raw": "NASA"},
        "file_associations": {"status": "partial", "items": assignments or []},
        "files": files,
    })
    lib = SimpleNamespace(id="lib", root_path=str(tmp_path / "library"))
    rule = SimpleNamespace(
        mode="preserve", path_template=category, library_id="lib", file_op="move",
        enabled=True, priority=1, filter=None,
    )
    return _collect_and_plan(payload, None, [rule], {"lib": lib}, None)


@pytest.mark.parametrize("entries", [
    [], [("x.mp4", 0)], [("x.mp4", None)], [("x.mp4", "3")], [("missing.mp4", 3)],
    [("x.mp4", 3), ("z.srt", 2)], [("x.mp4", 3), ("x.mp4", 3)],
    [("x.mp4", 3), ("../z.srt", 3)], [("/x.mp4", 3)], [("X:/x.mp4", 3)], [("note.txt", 3)],
])
def test_incomplete_manifest_never_scans_directory(tmp_path, entries):
    folder = tmp_path / "dl" / "bundle"
    folder.mkdir(parents=True)
    (folder / "x.mp4").write_bytes(b"abc")
    (folder / "note.txt").write_bytes(b"def")
    with pytest.raises(PlanError):
        _preview(tmp_path, [{"name": name, "size": size} for name, size in entries], torrent="bundle")
    assert not (tmp_path / "library").exists()


def test_reject_symlinks_and_respect_exclusions(tmp_path):
    folder = tmp_path / "dl"
    folder.mkdir()
    library = tmp_path / "library"
    library.mkdir()
    (folder / "real.mp4").write_bytes(b"abc")
    (folder / "other.mp4").symlink_to(folder / "real.mp4")
    (library / "bad").symlink_to(folder, target_is_directory=True)
    with pytest.raises(PlanError):
        _preview(tmp_path, [{"name": "other.mp4", "size": 3}])
    with pytest.raises(PlanError):
        _preview(tmp_path, [{"name": "real.mp4", "size": 3}], category="bad")
    excluded = {"file_path": "other.mp4", "file_role": "excluded"}
    result = _preview(tmp_path, [
        {"name": "real.mp4", "size": 3}, {"name": "other.mp4", "size": 3},
    ], assignments=[excluded])
    assert [op.dst for op in result.ops] == [str(library / "real.mp4")]


@pytest.mark.parametrize("fields", [
    {"work": {"type": "movie"}}, {"work": {"series_id": "s"}},
    {"works": {"series:s": {"series_id": "s"}}}, {"resource": {"id": "r", "collection": "Saga"}},
    {"resource": {"id": "r", "batch_scope": "multi_season"}},
    {"file_associations": {"status": "partial", "items": [{"file_path": "a.mp4", "work_id": "w"}]}},
])
def test_no_preserve_when_partly_linked(fields):
    payload = NotificationPayload.model_validate({"resource": {"id": "r"}, **fields})
    assert not unlinked_video_candidate(payload)
