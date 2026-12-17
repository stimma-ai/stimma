"""Uploaded videos record their length.

Uploads set metadata_status='completed', so the background metadata pass never
backfills a video's duration; the upload path itself must probe it. WebM
carries the length on the container rather than the stream, so it covers the
fallback.

Skipped when ffmpeg/ffprobe aren't installed.
"""

import shutil
import subprocess

import pytest

requires_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def _make_video(path, seconds: int) -> bytes:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
         "-i", f"testsrc=duration={seconds}:size=64x48:rate=10", str(path)],
        check=True, capture_output=True,
    )
    return path.read_bytes()


@requires_ffmpeg
@pytest.mark.parametrize("ext", ["mp4", "webm"])
async def test_upload_video_records_duration(generation_app, tmp_path, ext):
    from upload_service import UploadService

    content = _make_video(tmp_path / f"clip.{ext}", seconds=3)
    media_item, _path = await UploadService(profile_id="default").upload_file(content, f"clip.{ext}")

    assert (media_item.width, media_item.height) == (64, 48)
    assert media_item.duration == pytest.approx(3.0, abs=0.2)
