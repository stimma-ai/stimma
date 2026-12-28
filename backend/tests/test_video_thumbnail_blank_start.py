"""A video that opens on a blank frame is pictured by its first frame with something on it."""

import subprocess

import pytest
from PIL import Image


@pytest.mark.parametrize("first,later", [("black", "testsrc"), ("testsrc", "black")])
def test_blank_first_frame(tmp_path, first, later):
    from routes.media_files import _generate_thumbnail_sync, _is_blank

    source = {"black": "color=c=black:s=320x180:r=24:d=1.2", "testsrc": "testsrc=s=320x180:r=24:d=1.2"}
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source[first], "-f", "lavfi", "-i", source[later],
                    "-filter_complex", "[0:v][1:v]concat=n=2,format=yuv420p", str(video)], check=True)
    out = tmp_path / "t.webp"
    assert _generate_thumbnail_sync(str(video), "mp4", out, 256)
    with Image.open(out) as img:
        assert not _is_blank(img)
