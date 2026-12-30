"""Lineage recorded at the SDK boundary: stimma.ffmpeg and join_video note which
library media went into each file, and library save inherits them."""
import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest
from sqlalchemy import select

from database import MediaItem, MediaLineage
from storage_service import stage_managed_media
from tests.helpers.media import create_media_item

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg and ffprobe required"),
]


def _sdk(session, workspace):
    from agent.v2.code_runtime import StimmaSDK
    return StimmaSDK(session=session, chat_id=None, workspace_dir=workspace,
                     project_workspace_dir=None, interrupt_checker=None)


async def _clip(sdk, session, name, *, color="red", frames=24, library=True):
    """A small video clip in the workspace; with library=True also a library item."""
    path = sdk.workspace_dir / name
    await sdk.ffmpeg("-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:size=64x48:rate=24",
                     "-frames:v", str(frames), "-c:v", "libx264", "-pix_fmt", "yuv420p", name)
    if not library:
        return path, None
    stored = sdk.workspace_dir / "library" / name
    stored.parent.mkdir(exist_ok=True)
    shutil.copyfile(path, stored)
    media = await create_media_item(session, file_path=stored, file_format="mp4",
                                    file_hash=hashlib.sha256(stored.read_bytes()).hexdigest())
    await stage_managed_media(session, media=media, profile_id="default", remove_source=False)
    await session.commit()
    return path, media.id


async def _lineage(session, media_id):
    rows = (await session.execute(select(MediaLineage).where(MediaLineage.media_id == media_id)
                                  .order_by(MediaLineage.source_order))).scalars().all()
    return [(r.source_media_id, r.relationship_type) for r in rows]


async def _meta(session, media_id):
    return json.loads((await session.get(MediaItem, media_id)).generation_metadata)


async def test_concat_of_library_clips_saves_as_a_stitch_of_those_clips(db_session, tmp_path):
    from agent.v2.tools.library import library
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        _, a = await _clip(sdk, session, "a.mp4", color="red")
        _, b = await _clip(sdk, session, "b.mp4", color="blue")
        (tmp_path / "list.txt").write_text("file 'a.mp4'\nfile 'b.mp4'\n")
        await sdk.ffmpeg("-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", "long.mp4")

        # The agent's library tool, not the SDK: both read the same record.
        saved = json.loads(await library(action="save", path="long.mp4", session=session, workspace_dir=tmp_path))
        assert await _lineage(session, saved["media_id"]) == [(a, "derived"), (b, "derived")]
        meta = await _meta(session, saved["media_id"])
        assert meta["task_type"] == "video-stitch"
        assert [(s["media_id"], s["role"]) for s in meta["source_inputs"]] == [(a, "clip"), (b, "clip")]
        assert meta.get("tool_id") is None


async def test_chains_flatten_to_the_library_clips(db_session, tmp_path):
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        _, a = await _clip(sdk, session, "a.mp4", color="red")
        _, b = await _clip(sdk, session, "b.mp4", color="green")
        (tmp_path / "work").mkdir()
        await sdk.ffmpeg("-v", "error", "-y", "-i", "a.mp4", "-i", "b.mp4", "-filter_complex",
                         "[0:v][1:v]concat=n=2:v=1[v]", "-map", "[v]", "work/joined.mp4")
        # B is made from A, which never went to the library.
        await sdk.ffmpeg("-v", "error", "-y", "-i", "work/joined.mp4", "-vf", "hflip", "final.mp4")
        saved = await sdk.library.save("final.mp4")
        assert await _lineage(session, saved["media_id"]) == [(a, "derived"), (b, "derived")]


async def test_declared_sources_add_to_recorded_ones(db_session, tmp_path):
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        _, a = await _clip(sdk, session, "a.mp4")
        logo_path = tmp_path / "logo.png"
        from PIL import Image
        Image.new("RGB", (8, 8), "white").save(logo_path)
        logo = await create_media_item(session, file_path=logo_path, file_format="png")
        await session.commit()
        await sdk.ffmpeg("-v", "error", "-y", "-i", "a.mp4", "-vf", "negate", "edit.mp4")
        saved = await sdk.library.save("edit.mp4", sources=[logo.id])
        assert await _lineage(session, saved["media_id"]) == [(logo.id, "derived"), (a, "derived")]
        # Two sources and no word on which it is a version of: made of both.
        meta = await _meta(session, saved["media_id"])
        assert meta["task_type"] == "agent_compose"
        assert meta["lineage_trace"] == []
        based = await sdk.library.save("edit.mp4", sources=[logo.id], based_on=a)
        assert await _lineage(session, based["media_id"]) == [(a, "derived"), (logo.id, "derived")]
        assert (await _meta(session, based["media_id"]))["task_type"] == "agent_edit"
        with pytest.raises(RuntimeError, match="not found"):
            await sdk.library.save("edit.mp4", sources=[999999])


async def test_files_without_library_inputs_save_as_plain_files(db_session, tmp_path):
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        await _clip(sdk, session, "fresh.mp4", color="yellow", frames=17, library=False)
        await sdk.ffmpeg("-v", "error", "-y", "-i", "fresh.mp4", "-vf", "hflip", "out.mp4")
        saved = await sdk.library.save("out.mp4")
        assert await _lineage(session, saved["media_id"]) == []
        assert (await _meta(session, saved["media_id"]))["task_type"] == "code"


async def test_join_video_output_lists_its_clips(db_session, tmp_path):
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        _, a = await _clip(sdk, session, "a.mp4", color="red")
        _, b = await _clip(sdk, session, "b.mp4", color="blue")
        report = await sdk.join_video([{"media_id": a}, {"path": "b.mp4", "overlap": 4}], out="joined.mp4")
        saved = await sdk.library.save(report["out"])
        assert await _lineage(session, saved["media_id"]) == [(a, "derived"), (b, "derived")]


def test_ffmpeg_inputs_reads_lists_protocols_and_sequences(tmp_path):
    from agent.v2.file_sources import FfmpegTrace, ffmpeg_inputs
    (tmp_path / "x.mp4").write_bytes(b"x")
    (tmp_path / "frames").mkdir()
    for i in range(3):
        (tmp_path / "frames" / f"{i:04d}.png").write_bytes(bytes([i]))
    (tmp_path / "clips.txt").write_text("ffconcat version 1.0\nfile 'x.mp4'\nfile \"sub/y.mp4\"\n")
    got = ffmpeg_inputs(["-f", "concat", "-i", "clips.txt", "-i", "concat:x.mp4|z.ts",
                         "-i", "frames/%04d.png", "-i", "anullsrc", "out.mp4"], tmp_path)
    assert [p.relative_to(tmp_path).as_posix() for p in got] == [
        "x.mp4", "sub/y.mp4", "x.mp4", "z.ts", "frames/0000.png", "frames/0001.png", "frames/0002.png", "anullsrc"]
    trace = FfmpegTrace(["-i", "x.mp4", "-vf", "scale=64:-2", "-c:v", "libx264", "out.mp4"], tmp_path)
    (tmp_path / "out.mp4").write_bytes(b"new")
    assert trace.outputs() == [tmp_path / "out.mp4"]


async def test_a_clip_loaded_with_library_get_is_its_library_item(db_session, tmp_path):
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        path, clip = await _clip(sdk, session, "teal.mp4", color="teal", frames=13)
        path.unlink()
        record = await sdk.library.get(clip)
        await sdk.ffmpeg("-v", "error", "-y", "-i", Path(record.path).name, "-vf", "negate", "inverted.mp4")
        saved = await sdk.library.save("inverted.mp4")
        assert await _lineage(session, saved["media_id"]) == [(clip, "derived")]
        assert [s["role"] for s in (await _meta(session, saved["media_id"]))["source_inputs"]] == ["input_video"]


async def test_parallel_ffmpeg_calls_each_record_their_sources(db_session, tmp_path):
    import asyncio
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        clips = [await _clip(sdk, session, f"p{i}.mp4", color=c, frames=11) for i, c in enumerate(["navy", "olive", "maroon"])]
        await asyncio.gather(*(sdk.ffmpeg("-v", "error", "-y", "-i", p.name, "-vf", "negate", f"q{i}.mp4")
                               for i, (p, _) in enumerate(clips)))
        for i, (_, clip) in enumerate(clips):
            saved = await sdk.library.save(f"q{i}.mp4")
            assert await _lineage(session, saved["media_id"]) == [(clip, "derived")]


async def test_a_file_encoded_from_raw_frames_keeps_the_sources_code_declares(db_session, tmp_path):
    """Raw frames hide the clips from the ffmpeg trace; record_sources names them."""
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        _, a = await _clip(sdk, session, "a.mp4", color="red")
        _, b = await _clip(sdk, session, "b.mp4", color="blue")
        (tmp_path / "frames.rgb").write_bytes(bytes(64 * 48 * 3 * 12))
        await sdk.ffmpeg("-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "64x48",
                         "-framerate", "24", "-i", "frames.rgb", "-c:v", "libx264", "-pix_fmt", "yuv420p", "out.mp4")
        assert await sdk.record_sources("out.mp4", ["b.mp4", "a.mp4", "b.mp4"]) == [b, a]
        saved = await sdk.library.save("out.mp4")
        assert await _lineage(session, saved["media_id"]) == [(b, "derived"), (a, "derived")]
        assert (await _meta(session, saved["media_id"]))["task_type"] == "video-stitch"
        with pytest.raises(PermissionError):
            await sdk.record_sources("out.mp4", ["../elsewhere.mp4"])
        with pytest.raises(FileNotFoundError):
            await sdk.record_sources("missing.mp4", [a])


def _seamkit():
    """The video-production stimpack's seamkit, from STIMMA_SKILLS_DIR or a sibling checkout."""
    import importlib.util
    import os
    roots = [os.environ.get("STIMMA_SKILLS_DIR"), Path(__file__).resolve().parents[3] / "stimma-skills"]
    for root in filter(None, roots):
        path = Path(root) / "stimma-essentials/skills/video-production/lib/seamkit.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("seamkit_lineage_test", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    pytest.skip("seamkit (stimma-skills) not available")


async def test_a_seamkit_join_saves_with_its_clips_as_lineage(db_session, tmp_path, monkeypatch):
    seamkit = _seamkit()
    monkeypatch.chdir(tmp_path)  # run_code's cwd is the workspace
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        _, a = await _clip(sdk, session, "a.mp4", color="gray")
        _, b = await _clip(sdk, session, "b.mp4", color="silver")
        report = await seamkit.join(sdk, ["a.mp4", "b.mp4"], "take.mp4", repair=False)
        saved = await sdk.library.save(report["out"])
        assert await _lineage(session, saved["media_id"]) == [(a, "derived"), (b, "derived")]


async def _generated_clip(sdk, session, name):
    """A clip a tool made from a start frame, as its workspace copy and library item."""
    from PIL import Image
    from generation_metadata import dump_generation_metadata
    frame_path = sdk.workspace_dir / "library-frame.png"
    Image.new("RGB", (8, 8), "white").save(frame_path)
    frame = await create_media_item(session, file_path=frame_path, file_format="png")
    path, media_id = await _clip(sdk, session, name)
    media = await session.get(MediaItem, media_id)
    media.tool_id = "acme:video"
    media.generation_metadata = dump_generation_metadata(
        task_type="image-to-video", source="generation", tool_id="acme:video", model="Acme Video",
        prompt="a boat at dawn", parameters={"seed": 7, "duration": 5},
        source_inputs=[{"media_id": frame.id, "role": "start_frame"}])
    await session.commit()
    return path, media_id, frame.id


async def test_saving_a_renamed_copy_of_a_tool_result_keeps_how_it_was_made(db_session, tmp_path):
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        path, original, frame = await _generated_clip(sdk, session, "result.mp4")
        shutil.copyfile(path, tmp_path / "v01_boat.mp4")
        saved = await sdk.library.save("v01_boat.mp4")
        meta, source = await _meta(session, saved["media_id"]), await _meta(session, original)
        for key in ("task_type", "tool_id", "model", "prompt", "parameters", "source_inputs"):
            assert meta[key] == source[key]
        assert (await session.get(MediaItem, saved["media_id"])).tool_id == "acme:video"
        assert await _lineage(session, saved["media_id"]) == [(frame, "derived")]


async def test_a_contact_sheet_shows_the_result_a_copied_file_came_from(db_session, tmp_path):
    from sqlalchemy import func
    from agent.v2.contact_sheet_sdk import StimmaContactSheetsAPI
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        path, original, _ = await _generated_clip(sdk, session, "result.mp4")
        (tmp_path / "clips").mkdir()
        shutil.copyfile(path, tmp_path / "clips" / "v01_boat.mp4")
        before = await session.scalar(select(func.count(MediaItem.id)))
        sheet = StimmaContactSheetsAPI(sdk).new("Boats")
        # Once per publish: a second version must not import them again either.
        for _ in range(2):
            assert await sheet._resolve_ref("clips/v01_boat.mp4") == original
        assert await session.scalar(select(func.count(MediaItem.id))) == before


shell_only = pytest.mark.skipif(sys.platform == "win32", reason="bash syntax; PowerShell has a test of its own")


@shell_only
async def test_files_made_by_ffmpeg_in_a_shell_command_keep_their_sources(db_session, tmp_path):
    from agent.v2.tools.bash import bash
    async with db_session() as session:
        sdk = _sdk(session, tmp_path)
        _, a = await _clip(sdk, session, "a.mp4", color="red", frames=5)
        _, b = await _clip(sdk, session, "b.mp4", color="blue", frames=5)
        # A loop, in the background; a temporary file moved over the original;
        # and a join of those from a script in another folder.
        out = await bash(
            "set -e\n"
            "for n in a b; do ffmpeg -v error -y -i $n.mp4 -vf negate neg_$n.mp4 & done; wait\n"
            "ffmpeg -v error -y -i a.mp4 -vf hue=h=90 -f mp4 tmp && mv tmp a.mp4\n"
            "mkdir work && cd work\n"
            "printf \"file '../a.mp4'\\nfile '../neg_b.mp4'\\n\" > list.txt\n"
            "echo 'ffmpeg -v error -y -f concat -safe 0 -i list.txt -c copy joined.mp4' > join.sh; sh join.sh\n",
            workspace_dir=tmp_path)
        assert "no output" in out, out
        # The join first: once its clips are saved they are library items themselves.
        for name, sources in (("work/joined.mp4", [a, b]), ("neg_a.mp4", [a]), ("neg_b.mp4", [b]), ("a.mp4", [a])):
            saved = await sdk.library.save(name)
            assert await _lineage(session, saved["media_id"]) == [(s, "derived") for s in sources], name


@shell_only
async def test_ffmpeg_in_a_shell_command_behaves_as_if_run_directly(tmp_path):
    from agent.v2.tools.bash import bash
    # Pipes carry the video, and the exit status is ffmpeg's own.
    out = await bash("ffmpeg -v error -f lavfi -i color=c=red:size=64x48 -frames:v 1 -f image2pipe -c:v png - | head -c 4 | od -c",
                     workspace_dir=tmp_path)
    assert "P   N   G" in out
    real = shutil.which("ffmpeg")
    assert (await bash("ffmpeg -v quiet -i missing.mp4 out.mp4; echo $?", workspace_dir=tmp_path)
            == await bash(f"{real} -v quiet -i missing.mp4 out.mp4; echo $?", workspace_dir=tmp_path))
    # A signal reaches it: this source never ends by itself. 255 is ffmpeg's own status for that.
    out = await bash("ffmpeg -v quiet -re -f lavfi -i color=c=red:size=64x48 -f null - & sleep 1; kill $!; wait $!; echo $?",
                     workspace_dir=tmp_path, timeout=20)
    assert out.strip() == "255"


async def test_a_large_input_is_hashed_once_across_ffmpeg_runs(tmp_path, monkeypatch):
    from agent.v2 import source_ledger
    monkeypatch.setattr(source_ledger, "_REMEMBERED_BYTES", 1)
    hashed = []
    monkeypatch.setattr(source_ledger, "file_digest", lambda p: hashed.append(p) or f"hash-{len(hashed)}")
    video = tmp_path / "long.mp4"
    video.write_bytes(b"first")

    def run():  # What each ffmpeg started by a shell command does with its input.
        inputs, remember = source_ledger._input_digests(tmp_path, [video])
        source_ledger.write_ledger(tmp_path, {}, remember)
        return inputs

    assert run() == run() == {video: "hash-1"}
    # Another file of the same size and date, moved into its place.
    other = tmp_path / "other.mp4"
    other.write_bytes(b"other")
    shutil.copystat(video, other)
    other.replace(video)
    assert run() == {video: "hash-2"}


async def test_ffmpeg_reads_files_named_in_its_filters(tmp_path):
    from agent.v2.source_ledger import ffmpeg_inputs
    (tmp_path / "graph.txt").write_text("amovie='music bed.wav'[a]")
    got = ffmpeg_inputs(["-i", "a.mp4", "-vf", "movie=logo.png:loop=1[wm];[in][wm]overlay", "-filter_complex_script",
                         "graph.txt", "out.mp4"], tmp_path)
    assert [p.name for p in got] == ["a.mp4", "logo.png", "music bed.wav"]


def _recorded(folder):
    """name -> names of the files it was made from, for every recorded file still there."""
    from agent.v2.source_ledger import file_digest, read_ledger
    files = read_ledger(folder)["files"]
    names = {file_digest(p): p.relative_to(folder).as_posix() for p in sorted(folder.rglob("*")) if p.is_file()}
    return {names[d]: [names.get(k, "?") for k in e["sources"]] for d, e in files.items() if d in names}


@shell_only
@pytest.mark.skipif(not shutil.which("magick"), reason="ImageMagick required")
async def test_images_made_by_imagemagick_in_a_shell_command_keep_their_sources(tmp_path):
    from PIL import Image
    from agent.v2.tools.bash import bash
    for name in ("a", "b", "c", "old"):
        Image.effect_noise((40, 30), 60).save(tmp_path / f"{name}.png")
    shutil.copy(tmp_path / "c.png", tmp_path / "c_before.png")
    out = await bash(
        "set -e\n"
        "for n in a b; do magick $n.png -resize 50% small_$n.png & done; wait\n"
        "magick a.png b.png +append joined.png\n"
        "magick a.png -negate old.png\n"                       # over a file it has nothing to do with
        "mogrify -rotate 90 c.png\n"                          # in place
        "mkdir jpg && mogrify -path jpg -format jpg a.png b.png\n"
        "magick a.png b.png page.png\n"                       # writes page-0.png and page-1.png
        "magick a.png -flip png:- > flipped.png\n"
        "magick b.png -flop png:- | magick - -blur 0x1 png:- | magick - -crop 9x9+0+0 +repage piped.png\n"
        "ls *_b.png | xargs -I{} magick {} -negate {}.neg.png\n"
        "magick -size 9x9 gradient: blank.png\n"
        "magick a.png -solarize 40% -write midway.png b.png -append after.png\n"
        "magick a.png c.png -solarize 30% -write early.png b.png -append late.png\n"
        "magick a.png c.png -solarize 20% -write part-%02d.png b.png -append whole.png\n"
        "cat b.png | magick - a.png -append png:- | magick - -rotate 90 through.png\n"
        "head -c 9999999 b.png | magick - a.png +append half_known.png\n",
        workspace_dir=tmp_path)
    assert "no output" in out, out
    made = _recorded(tmp_path)
    expected = {
        "small_a.png": ["a.png"], "small_b.png": ["b.png"], "joined.png": ["a.png", "b.png"], "old.png": ["a.png"],
        "c.png": ["c_before.png"], "jpg/a.jpg": ["a.png"], "jpg/b.jpg": ["b.png"],
        "page-0.png": ["a.png", "b.png"], "page-1.png": ["a.png", "b.png"], "flipped.png": ["a.png"],
        "piped.png": ["b.png"], "small_b.png.neg.png": ["small_b.png"], "blank.png": [],
        "midway.png": ["a.png"], "after.png": ["a.png", "b.png"],
        "early-0.png": ["a.png", "c.png"], "early-1.png": ["a.png", "c.png"], "half_known.png": ["a.png"],
        "part-00.png": ["a.png", "c.png"], "part-01.png": ["a.png", "c.png"], "through.png": ["a.png"],
    }
    assert {name: made.get(name) for name in expected} == expected
    from agent.v2.source_ledger import file_digest, read_ledger
    files = read_ledger(tmp_path)["files"]
    for name in ("half_known.png", "through.png"):
        assert files[file_digest(tmp_path / name)]["incomplete"], name
    assert not files[file_digest(tmp_path / "piped.png")].get("incomplete")


@shell_only
async def test_a_video_frame_piped_from_ffmpeg_keeps_its_source(tmp_path):
    from agent.v2.tools.bash import bash
    out = await bash(
        "ffmpeg -v error -f lavfi -i testsrc=size=64x48:rate=5 -frames:v 5 clip.mp4 && "
        "ffmpeg -v error -i clip.mp4 -frames:v 1 -f image2pipe -c:v png - | ffmpeg -v error -f png_pipe -i - -vf hflip frame.png && "
        "ffmpeg -v error -i clip.mp4 -frames:v 1 -f image2pipe -c:v png - > redirected.png && "
        "echo clip.mp4 | while read f; do ffmpeg -v error -i $f -vf negate -frames:v 1 -f image2pipe -c:v png - > looped.png; done",
        workspace_dir=tmp_path)
    assert "no output" in out, out
    made = _recorded(tmp_path)
    assert (made["frame.png"], made["redirected.png"], made["clip.mp4"]) == (["clip.mp4"], ["clip.mp4"], [])
    from agent.v2.source_ledger import read_ledger
    assert not any(entry.get("incomplete") for entry in read_ledger(tmp_path)["files"].values())


@shell_only
@pytest.mark.skipif(not shutil.which("curl"), reason="curl required")
async def test_a_file_downloaded_in_a_shell_command_is_an_import(db_session, tmp_path):
    from agent.v2.tools.bash import bash
    from agent.v2.tools.library import library
    outside = tmp_path / "server"
    outside.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (outside / "a.wav").write_bytes(b"RIFF sound")
    (outside / "b.wav").write_bytes(b"RIFF other")
    (outside / "my clip.wav").write_bytes(b"RIFF spaced")
    # Nothing else written meanwhile is taken for the download.
    out = await bash(f"(sleep 0.1; echo other > made_here.wav) & sleep 0.2 | curl -sS -O file://{outside}/a.wav -K - && wait && curl -sS -O file://{outside}/my%20clip.wav && curl -sS file://{outside}/b.wav > b.wav", workspace_dir=workspace)
    assert "no output" in out, out
    async with db_session() as session:
        assert set(_recorded(workspace)) == {"a.wav", "b.wav", "my%20clip.wav"}
        for name in ("a.wav", "b.wav", "my%20clip.wav"):
            saved = json.loads(await library(action="save", path=name, session=session, workspace_dir=workspace))
            assert "note" not in saved
            assert (await _meta(session, saved["media_id"]))["task_type"] == "imported"


async def test_only_installed_programs_get_a_stand_in(tmp_path, monkeypatch):
    from agent.v2 import command_tracing
    monkeypatch.setattr(command_tracing, "_folder", None)
    folder = tmp_path / "bin"
    folder.mkdir()
    for name in ("magick", "sox"):
        (folder / name).write_text("#!/bin/sh\n")
        (folder / name).chmod(0o755)
    env = {"PATH": str(folder)}
    first = Path(command_tracing.traced_environment(tmp_path, env)["PATH"].split(":")[0])
    assert {p.name for p in first.iterdir() if not p.name.startswith(".")} == {"magick", "sox"}
    (folder / "sox").unlink()
    command_tracing.traced_environment(tmp_path, env)
    assert {p.name for p in first.iterdir() if not p.name.startswith(".")} == {"magick"}
    shutil.rmtree(first)  # as a cleaner of temporary folders does
    assert command_tracing.traced_environment(tmp_path, env)["PATH"].split(":")[0] != str(first)
