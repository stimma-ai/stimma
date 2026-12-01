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
