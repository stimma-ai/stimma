"""``stimma.video`` through the agent's code runner: check, save + show, save(base=) + show(revises=), fetch."""

from __future__ import annotations

import json
import subprocess
import textwrap

import pytest
from sqlalchemy import select

from database import Asset, AssetRevision, Chat, ChatItem, MediaItem, MediaLineage, MediaOwner, UserPreference
from productions import bundle as B
from productions.help import video_help
from productions.tests.app_support import (  # noqa: F401  (fixtures)
    PROGRAM,
    clip_media,
    client,
    db_session,
    delete_worker_test_lifetime,
    event_loop,
    fake_render,
    fresh_plan_pacing,
    has_real_renderer,
    make_clip,
    switch_on,
    temp_appdata_dir,
    test_app,
)


async def _run(db_session, code: str, workspace, chat_id: int) -> str:
    from agent.v2.tools.run_code import run_code

    async with db_session() as session:
        return await run_code(code=code, session=session, chat_id=chat_id, workspace_dir=workspace)


def _payload(receipt: str) -> dict:
    payload, _ = json.JSONDecoder().raw_decode(receipt.lstrip())
    return payload


async def _setup(db_session, tmp_path, name: str):
    workspace = tmp_path / f"ws-{name}"
    workspace.mkdir()
    (workspace / "video.py").write_text(PROGRAM, encoding="utf-8")
    async with db_session() as session:
        chat = Chat(name=f"Video {name}")
        session.add(chat)
        clips = [await clip_media(session, tmp_path, f"{name}-{i}", color=c)
                 for i, c in enumerate(("red", "blue", "green"))]
        await session.commit()
        return workspace, chat.id, [c.id for c in clips]


def test_video_help_is_small_and_topics_share_the_reference(tmp_path):
    from types import SimpleNamespace

    from productions.sdk import StimmaVideoAPI

    api = StimmaVideoAPI(SimpleNamespace(workspace_dir=tmp_path))
    folder = tmp_path / ".stimma" / "tools" / "text-to-video"
    folder.mkdir(parents=True)
    (folder / "maker.py").write_text("async def make_scene(*, prompt, duration=4): pass")
    start = api.help()
    assert len(start) < 2500 and "stimma.state" in start and "stimma.show" in start
    assert "make_scene" not in start and "make_scene" in api.help("tools")
    assert api.help("stimma.video.tools") == api.help("tools")
    assert api.help("music") == api.help("p.beats") == api.help("stimma.video.beats")
    assert "loop_beats=16" in api.help("music") and "p.template" not in api.help("music")
    assert "p.shot(id" in api.help("shot") and "p.music(" not in api.help("shot")
    assert 'help("music")' in api.help("unknown")
    full = api.help("all")
    assert all(api.help(t) in full for t in ("tools", "montage", "music", "shot", "program", "text", "revisions", "example"))


@pytest.mark.asyncio
async def test_first_cut_in_help_runs_across_calls(db_session, tmp_path, switch_on):
    from productions.tests.test_beats import drum_track

    workspace, chat_id, (a, b, c) = await _setup(db_session, tmp_path, "guide")
    drum_track(workspace / "song.wav")
    guide = video_help()
    source = textwrap.dedent(guide[guide.index("  @production"):].split("\n\n")[0])
    (workspace / "video.py").write_text(source)
    slots = {"gate": [a], "crowd": [b, c], "song": ["song.wav"]}
    await _run(db_session, f"stimma.state['slots'] = {slots!r}", workspace, chat_id)
    code = textwrap.dedent(guide[guide.index("  print(await stimma.video.check"):].split("\n\n")[0])
    receipt = await _run(db_session, "slots = stimma.state['slots']\n" + code, workspace, chat_id)
    assert "Timeline: length" in receipt and "items to user via stimma.show()" in receipt
    assert (workspace / "Night_market.mp4").is_file()


@pytest.mark.asyncio
async def test_montage_guide_cuts_ready_shots_and_loops_music_in_one_call(db_session, tmp_path, switch_on):
    from productions.tests.test_beats import drum_track

    workspace, chat_id, ids = await _setup(db_session, tmp_path, "montage")
    drum_track(workspace / "song.wav")
    shots = [{"slot": f"part-{i}", "media_id": mid, "line": f"We're here! Take {i}"}
             for i, mid in enumerate(ids * 2)]
    shots[0]["src"] = [0.2, 1.8]
    shots.insert(2, {"slot": "unwanted", "media_id": ids[1], "reject": True})
    shots.append({"slot": "waiting", "source": 10})
    await _run(db_session, f"stimma.state['shots'] = {shots!r}\nstimma.state['song'] = 'song.wav'", workspace, chat_id)
    guide = video_help("montage")
    code = textwrap.dedent(guide[guide.index("  ready = "):].split("\n\n")[0])
    receipt = await _run(db_session, code, workspace, chat_id)
    assert "items to user via stimma.show()" in receipt and "'beats': 16" in receipt, receipt
    assert (workspace / "Night_market.mp4").is_file()
    async with db_session() as session:
        revision = await session.scalar(select(AssetRevision).join(Asset, Asset.id == AssetRevision.asset_id)
                                        .where(Asset.title == "Night market").order_by(AssetRevision.id.desc()))
        stored = await B.load_production_source(session, revision.primary_media_id, "default")
    assert set(stored["slots"]) == {"song", *(f"part-{n}" for n in range(6))}
    assert "stimma.state" not in stored["program_source"]
    from productions.runner import run_program

    timeline = await run_program(program_source=stored["program_source"], slots=stored["slots"], rules=stored["rules"])
    items = next(track["items"] for track in timeline["tracks"] if track["id"] == "V1")
    assert [i["media_id"] for i in items] == ids * 2
    assert items[0]["label"] == shots[0]["line"] and items[0]["src_in"] == pytest.approx(0.2, abs=1/24)
    assert timeline["duration"] == pytest.approx(11.6, abs=1/24) and timeline["music_loops"][0]["passes"] == 2


@pytest.mark.asyncio
async def test_beat_probe_agrees_with_checked_loop_and_video_cuts(db_session, tmp_path, switch_on):
    from productions.tests.test_beats import drum_track

    workspace, chat_id, _ = await _setup(db_session, tmp_path, "grid")
    drum_track(workspace / "song.wav")
    (workspace / "beat.py").write_text("""\
@production(width=320, height=180, fps=24)
def build(p):
    grid = p.beats("song", loop_beats=16, at=1)
    p.card("before", until=grid[160])
    p.card("after", until=155)
    p.music("bed", "song", loop_beats=16, at=1)
""")
    result = _payload(await _run(db_session, """\
song = {"media": "song.wav", "label": "Groove"}
g = await stimma.video.beats(song, loop_beats=16, at=1, until=155)
s = await stimma.video.check("beat.py", slots={"song": [song]})
print(json.dumps([g["bpm"], g["measured"], g["beats"][160], g["period"], g["loop_beats"], g["crossfade"],
                  s["music_loops"][0], next(i["start"] for i in s["items"] if i["id"] == "after"), str(s)[:180]]))
""", workspace, chat_id))
    bpm, measured, beat, period, length, overlap, loop, cut, text = result
    assert measured and bpm == pytest.approx(108, abs=1)
    assert length == 16 and loop == {"id": "bed", "passes": 18, "beats": 16, "period": period, "crossfade": overlap}
    assert beat == pytest.approx(cut, abs=1/24) and "every 16 beats" in text


def test_printed_loops_show_bookends_and_every_hand_edit():
    from productions.sdk import format_summary

    summary = {
        "music_loops": [{"id": "bed", "passes": 18, "beats": 16, "period": 8.9, "crossfade": 0.8}],
        "items": [{"id": "bed" if n == 1 else f"bed~{n}", "track": "audio", "edited": ["gain_db"] if n == 3 else []}
                  for n in range(1, 19)],
    }
    text = "\n".join(format_summary(summary))
    assert text.count("[audio]") == 3 and "bed [audio]" in text and "bed~18 [audio]" in text
    assert "bed~3 [audio]" in text and "gain_db" in text and len(summary["items"]) == 18


@pytest.mark.asyncio
async def test_look_and_frames_accept_slot_takes_and_explain_lists(db_session, tmp_path, switch_on):
    workspace, chat_id, (a, b, _) = await _setup(db_session, tmp_path, "shapes")
    out = await _run(db_session, f"""\
print(await stimma.video.look([{{"media": {a}}}, {{"media_id": {b}}}]))
print(await stimma.video.frames([{{"media_id": {a}}}], count=1))
""", workspace, chat_id)
    assert f"media {a}:" in out and f"media {b}:" in out and f"frames_{a}_" in out
    out = await _run(db_session, f"await stimma.video.frames([{a}, {b}])", workspace, chat_id)
    assert "stimma.video.look" in out
    out = await _run(db_session, "await stimma.video.frames({'id': 3})", workspace, chat_id)
    assert "'media_id'" in out and "workspace path" in out


@pytest.mark.asyncio
async def test_review_inventory_as_stills_then_resume_from_saved_ids(db_session, tmp_path, switch_on):
    from PIL import Image
    from tests.helpers.media import create_media_item, generate_test_image

    workspace, chat_id, _ = await _setup(db_session, tmp_path, "shortlist")
    ids = []
    async with db_session() as session:
        for i, color in enumerate(((240, 0, 0), (0, 0, 240))):
            path = tmp_path / f"candidate-{i}.png"
            digest = generate_test_image(path, width=80, height=130, color=color)
            image = await create_media_item(session, file_path=path, file_hash=digest, file_format="png",
                                            extracted_prompt=["lanterns", "market"][i], materialize_asset=True)
            ids.append(image.id)
        await session.commit()
    receipt = await _run(db_session, f"""\
page = await stimma.library.inventory(["market", "lantern"], filters={{"media_ids": {ids}}})
rows = sorted(page["items"], key=lambda row: row.media_id)
stimma.state["choices"] = rows
print(await stimma.video.look(rows))
""", workspace, chat_id)
    assert receipt.index(f"media {ids[0]}") < receipt.index(f"media {ids[1]}")
    name = receipt.split("view_image '")[1].split("'")[0]
    with Image.open(workspace / name) as sheet:
        assert sheet.size == (1024, 512)
        assert sheet.getpixel((256, 256))[0] > 200
        assert sheet.getpixel((768, 256))[2] > 200
    out = await _run(db_session, """\
rows = stimma.state["choices"]
print([(r["media_id"], r["snippet"]) for r in rows])
""", workspace, chat_id)
    assert out == repr([(ids[0], "lanterns"), (ids[1], "market")])
    out = await _run(db_session, "await stimma.video.look(stimma.state['choices'] * 21)", workspace, chat_id)
    assert "Split these 42" in out


def test_review_pages_stay_legible_and_upright(tmp_path):
    import io

    from PIL import Image

    from productions.sdk import _still_sheets

    path = tmp_path / "portrait.jpg"
    img = Image.new("RGB", (350, 100), "red")
    img.paste("blue", (175, 0, 350, 100))
    exif = img.getexif()
    exif[274] = 6
    img.save(path, exif=exif)
    pages = _still_sheets([(f"media {i}", path) for i in range(33)])
    assert len(pages) == 3
    for page in pages:
        with Image.open(io.BytesIO(page)) as sheet:
            assert max(sheet.size) <= 1024
            x = min(sheet.width // 2, 128) if sheet.width > 512 else 256
            y = 144 if sheet.width > 512 else 266
            assert sheet.getpixel((x, y - 80))[0] > 200 and sheet.getpixel((x, y + 80))[2] > 200


@pytest.mark.asyncio
async def test_check_save_show_then_revise_with_hand_edits_and_new_takes(db_session, tmp_path, switch_on, fake_render):
    workspace, chat_id, (a, b, b2) = await _setup(db_session, tmp_path, "flow")

    receipt = await _run(db_session, f"""\
summary = await stimma.video.check("video.py", slots={{"a": [{a}], "b": [{{"media": {b}, "label": "Blue"}}]}})
r = await stimma.video.save("video.py", slots={{"a": [{a}], "b": [{{"media": {b}, "label": "Blue"}}]}}, title="Test reel")
stimma.show(r, role="final", artifact=True, title="Test reel")
print(json.dumps({{"items": [i["id"] for i in summary["items"]], "duration": summary["duration"],
                  "media_id": r.media_id, "path": str(r.path), "text": str(r), "check": str(summary)}}))
""", workspace, chat_id)
    first = _payload(receipt)
    assert first["items"][:2] == ["intro", "title"] and {"a", "b", "cap-b"} <= set(first["items"])
    assert first["path"] == "Test_reel.mp4" and (workspace / "Test_reel.mp4").is_file()
    assert "Timeline: length" in first["text"] and "artifact=True, title='Test reel'" in first["text"]
    assert "b [V1 clip]" in first["text"] and "take t1 'Blue'" in first["text"]
    assert "title [text]" in first["check"] and "a [V1 clip]" in first["check"]

    async with db_session() as session:
        revision = await session.scalar(select(AssetRevision).where(AssetRevision.primary_media_id == first["media_id"]))
        assert revision is not None and revision.revision_number == 1
        asset_id = revision.asset_id
        assert (await session.get(Asset, asset_id)).title == "Test reel"
        # The library can tell which chat made it.
        made = await session.get(MediaItem, first["media_id"])
        assert (await session.get(ChatItem, made.chat_item_id)).chat_id == chat_id
        stored = await B.load_production_source(session, first["media_id"], "default")
        assert stored["program_source"] == PROGRAM and stored["filename"] == "video.py"
        assert [t["media_id"] for t in stored["slots"]["b"]["takes"]] == [b]
        lineage = set(await session.scalars(select(MediaLineage.source_media_id).where(
            MediaLineage.media_id == first["media_id"])))
        assert {a, b} <= lineage
        pins = set(await session.scalars(select(MediaOwner.media_id).where(
            MediaOwner.root_id == str(first["media_id"]), MediaOwner.role == "take")))
        assert pins == {a, b}
        # The person trims shot "b" by hand and leaves it unsaved.
        # The person trims shot "b" by hand, moves it before "a", and leaves it unsaved.
        await B.put_draft(session, asset_id, {"overrides": {"b": {"out_delta": -0.5}}, "params": {"pace": 1.5},
                                              "order": ["b", "a"]})
        await session.commit()

    receipt = await _run(db_session, f"""\
r = await stimma.video.save("video.py", base={asset_id}, slots={{"b": [{b2}]}}, choose={{"b": "t2"}})
stimma.show(r, role="final", revises={asset_id}, revision_note="Green take for b")
print(json.dumps({{"media_id": r.media_id, "text": str(r)}}))
""", workspace, chat_id)
    second = _payload(receipt)
    assert f"revises={asset_id}" in second["text"]
    assert "Shot order set by hand: intro, b, a." in second["text"]

    async with db_session() as session:
        asset = await session.get(Asset, asset_id)
        current = await session.get(AssetRevision, asset.current_revision_id)
        assert current.primary_media_id == second["media_id"] and current.revision_number == 2
        stored = await B.load_production_source(session, second["media_id"], "default")
        assert [(t["id"], t["media_id"]) for t in stored["slots"]["b"]["takes"]] == [("t1", b), ("t2", b2)]
        assert stored["slots"]["a"]["takes"][0]["media_id"] == a
        assert stored["edits"] == {"overrides": {"b": {"out_delta": -0.5}}, "takes": {"b": "t2"},
                                   "params": {"pace": 1.5}, "order": ["b", "a"]}
        # The draft row stays until it is read against the new version, which already holds it.
        kept = await B.get_draft(session, asset_id)
        assert kept is not None and not B.has_edits(B.prune_draft(stored["edits"], kept))
        pins = set(await session.scalars(select(MediaOwner.media_id).where(
            MediaOwner.root_id == str(second["media_id"]), MediaOwner.role == "take")))
        assert pins == {a, b, b2}

    (workspace / "video.py").unlink()
    receipt = await _run(db_session, f"""\
info = await stimma.video.fetch(asset_id={asset_id})
print(json.dumps({{"path": info.path, "slots": info["slots"], "edits": info["edits"], "draft": info["draft"],
                  "items": [i["id"] for i in info["timeline"]["items"]]}}))
""", workspace, chat_id)
    fetched = _payload(receipt)
    assert fetched["path"] == "video.py" and (workspace / "video.py").read_text() == PROGRAM
    assert fetched["slots"]["b"]["chosen"] == "t2"
    assert [t["id"] for t in fetched["slots"]["b"]["takes"]] == ["t1", "t2"]
    assert fetched["slots"]["b"]["takes"][0]["label"] == "Blue"
    assert fetched["edits"]["params"] == {"pace": 1.5} and fetched["draft"] is None
    assert fetched["edits"]["order"] == ["b", "a"]
    assert fetched["items"].index("b") < fetched["items"].index("a")


@pytest.mark.asyncio
async def test_program_errors_name_the_line_and_the_switch_gates_the_api(db_session, tmp_path, switch_on, fake_render):
    workspace, chat_id, (a, _, _) = await _setup(db_session, tmp_path, "errors")
    (workspace / "broken.py").write_text(
        '@production(width=320, height=180, fps=24)\ndef build(p):\n    p.shot("a", "a")\n    p.shot("a", "a")\n',
        encoding="utf-8",
    )
    out = await _run(db_session, f'await stimma.video.check("broken.py", slots={{"a": [{a}]}})', workspace, chat_id)
    assert "VideoProgramError" in out and "broken.py line 4" in out

    out = await _run(db_session, f'await stimma.video.check("missing.py", slots={{"a": [{a}]}})', workspace, chat_id)
    assert "FileNotFoundError" in out

    async with db_session() as session:
        await session.delete(await session.get(UserPreference, "experimental_productions"))
        await session.commit()
    out = await _run(db_session, f'await stimma.video.check("video.py", slots={{"a": [{a}]}})', workspace, chat_id)
    assert "turned off" in out
    out = await _run(db_session, 'print(stimma.video.help("program")[:40])', workspace, chat_id)
    assert "The program" in out


@pytest.mark.asyncio
@pytest.mark.skipif(not has_real_renderer(), reason="the renderer has not landed")
async def test_end_to_end_through_the_real_renderer(db_session, tmp_path, switch_on):
    workspace, chat_id, (a, b, _) = await _setup(db_session, tmp_path, "real")
    receipt = await _run(db_session, f"""\
r = await stimma.video.save("video.py", slots={{"a": [{a}], "b": [{b}]}})
stimma.show(r, role="final", artifact=True)
print(json.dumps({{"media_id": r.media_id, "path": str(r.path), "duration": r.duration}}))
""", workspace, chat_id)
    result = _payload(receipt)
    out = workspace / result["path"]
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out)],
        check=True, capture_output=True, text=True).stdout)
    video = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"], video["codec_name"]) == (320, 180, "h264")
    assert any(s["codec_type"] == "audio" for s in probe["streams"])
    # intro 0.5 + a 2.0 + b 1.0 - 0.25 dissolve overlap
    assert float(probe["format"]["duration"]) == pytest.approx(3.25, abs=0.15)
    assert result["duration"] == pytest.approx(3.25, abs=0.05)



@pytest.mark.asyncio
async def test_the_agent_is_told_what_video_is_open_and_can_look_at_frames(db_session, tmp_path, switch_on):
    from types import SimpleNamespace

    from asset_service import create_asset_from_media
    from productions import help as H

    workspace, chat_id, (a, b, _) = await _setup(db_session, tmp_path, "open")
    async with db_session() as session:
        asset = await create_asset_from_media(session, media_id=a, title="Red wall")
        await session.commit()
        asset_id, revision_id = asset.id, asset.current_revision_id
        shown = {"asset_id": asset_id, "revision_id": revision_id, "revision_number": 1}
        chat = SimpleNamespace(flow_id=None)
        text = await H.video_reminder(session, chat, shown)
        assert text.startswith(H.REMINDER)
        assert f'asset {asset_id} "Red wall", version 1' in text and "plain clip" in text and 'p.shot("clip", "clip")' in text
        assert "not saved yet" not in text
        await B.put_draft(session, asset_id, {
            "added": {"end": {"kind": "shot", "slot": "end", "after": "clip"}}, "clips": {"end": [b]}})
        await session.commit()
        text = await H.video_reminder(session, chat, shown)
        assert "changed it by hand and not saved yet" in text and "added by hand" in text and "length 4" in text
        assert "selected in the editor" not in text
        assert "right now: end (" in await H.video_reminder(session, chat, {**shown, "video_selected": "end"})
        assert await H.video_reminder(session, chat, {"asset_id": 999999, "revision_id": 1}) == H.REMINDER

    receipt = await _run(db_session, f"""\
path = await stimma.video.frames({a}, times=[0.5, 1.5])
print("AT", path)
""", workspace, chat_id)
    name = receipt.split("AT ")[1].split(".jpg")[0].strip() + ".jpg"
    from PIL import Image

    with Image.open(workspace / name) as img:
        assert img.format == "JPEG" and img.width > 900
        r, g, blue = img.convert("RGB").getpixel((100, 150))
        assert r > 180 and g < 60 and blue < 60


@pytest.mark.asyncio
async def test_look_and_check_say_how_the_clips_sound(db_session, tmp_path, switch_on, fake_render):
    """One call tells the agent what it would otherwise measure in a shell, and check says when levels jump."""
    workspace, chat_id, (a, _, _) = await _setup(db_session, tmp_path, "look")
    async with db_session() as session:
        mute = (await clip_media(session, tmp_path, "look-mute", audio=False)).id
        await session.commit()
    (workspace / "two.py").write_text("""\
@production(width=320, height=180, fps=24)
def build(p):
    p.shot("loud", "a")
    p.shot("soft", "a", volume_db=-20)
""", encoding="utf-8")
    receipt = await _run(db_session, f"""\
print(await stimma.video.look([{a}, {mute}]))
print(await stimma.video.check("two.py", slots={{"a": [{a}]}}))
""", workspace, chat_id)
    assert f"media {a}: clip, 2.00 s, 320x180, 24 fps, sound -" in receipt
    assert f"media {mute}: clip, 2.00 s, 320x180, 24 fps, no sound" in receipt
    assert "own sound jumps in level: soft at" in receipt
    name = receipt.split("view_image '")[1].split("'")[0]
    from PIL import Image

    with Image.open(workspace / name) as img:
        assert img.format == "JPEG" and img.height > 250  # a row for each clip


def test_when_a_sound_is_heard():
    from productions.probe import sound_from_log

    log = ("silence_start: 0\nsilence_end: 0.61 | silence_duration: 0.61\nsilence_start: 3.2\n"
           "  Integrated loudness:\n    I:         -21.4 LUFS\n  Sample peak:\n    Peak:       -6.2 dBFS\n")
    assert sound_from_log(log, 4.0) == {"lufs": -21.4, "peak": -6.2, "from": 0.61, "to": 3.2}
    assert sound_from_log("    I:         -70.0 LUFS\n", 4.0)["lufs"] is None


def test_a_voice_that_skips_words_or_is_cut_off_shows():
    from productions.sdk import add_sound

    item = {"id": "say", "kind": "audio", "media_id": 7, "label": "The medium box. A classic. Comfortable. Honest.",
            "start": 1.0, "duration": 1.2, "src_in": 0.0, "media_duration": 3.0, "gain_db": 0.0}
    timeline = {"tracks": [{"id": "audio", "items": [item]}]}
    summary = {"items": [{"id": "say", "track": "audio"}]}
    add_sound(summary, timeline, {7: {"lufs": -18.0, "peak": -3.0, "from": 0.0, "to": 2.7}})
    assert summary["items"][0]["sound"] == "sound -18 LUFS, 7 words in 1.2 s, cut off: it goes on for 1.5 s more"


def test_a_new_take_that_nothing_plays_is_said():
    from productions.sdk import format_summary

    said = "\n".join(format_summary({"slots": {"quiz": {"chosen": "t1", "takes": 2}}, "not_playing": {"quiz": ["t2"]}}))
    assert "new take t2 of slot 'quiz'" in said and "choose={'quiz': 't2'}" in said


@pytest.mark.asyncio
async def test_a_new_video_like_another_keeps_its_look(db_session, tmp_path, switch_on, fake_render):
    """like=: new clips in the old one's places, its hand-made look, and nothing of its timing; the old one stays."""
    workspace, chat_id, (a, b, c) = await _setup(db_session, tmp_path, "like")
    first = _payload(await _run(db_session, f"""\
r = await stimma.video.save("video.py", slots={{"a": [{a}], "b": [{b}]}}, title="One")
stimma.show(r, role="final", artifact=True, title="One")
print(json.dumps({{"media_id": r.media_id}}))
""", workspace, chat_id))
    async with db_session() as session:
        asset_id = (await session.scalar(select(AssetRevision).where(
            AssetRevision.primary_media_id == first["media_id"]))).asset_id
        await B.put_draft(session, asset_id, {
            "overrides": {"cap-b": {"look": "box", "color": "#FFE14D", "out_delta": -0.2}, "b": {"out_delta": -0.5}},
            "params": {"@shape": [180, 320]}})
        await session.commit()
    second = _payload(await _run(db_session, f"""\
r = await stimma.video.save("video.py", like={asset_id}, slots={{"b": [{c}]}}, title="Two")
stimma.show(r.media_id, role="final", artifact=True)
print(json.dumps({{"media_id": r.media_id, "text": str(r)}}))
""", workspace, chat_id))
    assert "artifact=True" in second["text"] and "180x320" in second["text"]
    async with db_session() as session:
        stored = await B.load_production_source(session, second["media_id"], "default")
        assert stored["edits"]["overrides"] == {"cap-b": {"look": "box", "color": "#FFE14D"}}
        assert [t["media_id"] for t in stored["slots"]["b"]["takes"]] == [c]
        assert [t["media_id"] for t in stored["slots"]["a"]["takes"]] == [a]
        old = await session.get(Asset, asset_id)
        assert (await session.get(AssetRevision, old.current_revision_id)).primary_media_id == first["media_id"]
        made = await session.get(MediaItem, second["media_id"])
        assert made.width and made.height and made.duration
        # Shown without a title, it has the one it was saved under.
        revision = await session.scalar(select(AssetRevision).where(AssetRevision.primary_media_id == second["media_id"]))
        assert (await session.get(Asset, revision.asset_id)).title == "Two"


def test_a_look_at_many_clips_is_split_so_each_can_be_seen(tmp_path):
    import io

    from PIL import Image

    from productions.sdk import LOOK_SIDE, _look_sheets, _row_height

    rows = []
    for i, (w, h) in enumerate([(1536, 896)] * 9 + [(896, 1536)] * 5):
        height = _row_height({"width": w, "height": h}, 5)
        path = tmp_path / f"{i}.jpg"
        Image.new("RGB", (round(height * w / h) * 5, height), "gray").save(path)
        rows.append((f"media {i}", path, [0.5, 1.5, 2.5, 3.5, 4.5]))
    sheets = [Image.open(io.BytesIO(d)) for d in _look_sheets(rows)]
    assert 2 < len(sheets) <= 5 and all(max(s.size) <= LOOK_SIDE + 5 for s in sheets)
