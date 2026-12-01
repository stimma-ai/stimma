import os
import shutil

import pytest

from utils import workspace_copy


@pytest.mark.parametrize("force_fallback", [False, True])
def test_workspace_bundle_independent_in_both_directions(tmp_path, monkeypatch, force_fallback):
    if force_fallback:
        monkeypatch.setattr(workspace_copy, "_try_native_copy", lambda src, dst: False)
    library = tmp_path / "library"
    library.mkdir()
    original = library / "clip"
    original.write_bytes(b"original")
    os.utime(original, (1_600_000_000, 1_600_000_000))

    workspace = tmp_path / "workspace"
    shutil.copytree(library, workspace, copy_function=workspace_copy.copy_workspace_file)
    copy = workspace / "clip"
    assert copy.stat().st_mtime_ns == original.stat().st_mtime_ns
    assert not copy.samefile(original)
    copy.write_bytes(b"edited")
    assert original.read_bytes() == b"original"
    workspace_copy.copy_workspace_file(original, copy)
    original.write_bytes(b"later")
    assert copy.read_bytes() == b"original"


def test_failed_fallback_preserves_existing_workspace_file(tmp_path, monkeypatch):
    src, dst = tmp_path / "source", tmp_path / "attachment"
    src.write_bytes(b"library")
    dst.write_bytes(b"previous")

    def fail_after_write(src, staged):
        staged.write_bytes(b"partial")
        raise OSError("copy interrupted")

    monkeypatch.setattr(workspace_copy, "_try_native_copy", lambda src, dst: False)
    monkeypatch.setattr(shutil, "copy2", fail_after_write)
    with pytest.raises(OSError, match="copy interrupted"):
        workspace_copy.copy_workspace_file(src, dst)
    assert dst.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {src, dst}


def test_successful_native_copy_skips_fallback(tmp_path, monkeypatch):
    source, destination = tmp_path / "source", tmp_path / "workspace"
    source.write_bytes(b"original")

    def native_copy(src, staged):
        shutil.copyfile(src, staged)
        return True

    monkeypatch.setattr(workspace_copy, "_try_native_copy", native_copy)
    monkeypatch.setattr(shutil, "copy2", lambda *_: pytest.fail("unexpected fallback"))
    workspace_copy.copy_workspace_file(source, destination)
    assert destination.read_bytes() == source.read_bytes()


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="requires BSD file flags")
@pytest.mark.parametrize("force_fallback", [False, True])
def test_publish_finder_locked_source(tmp_path, monkeypatch, force_fallback):
    import stat

    if force_fallback:
        monkeypatch.setattr(workspace_copy, "_try_native_copy", lambda *_: False)
    source, destination = tmp_path / "locked", tmp_path / "workspace"
    source.write_bytes(b"locked")
    os.chflags(source, stat.UF_IMMUTABLE)
    try:
        workspace_copy.copy_workspace_file(source, destination)
        assert destination.read_bytes() == b"locked"
        assert destination.stat().st_flags & stat.UF_IMMUTABLE
    finally:
        os.chflags(source, 0)
        if destination.exists():
            os.chflags(destination, 0)
