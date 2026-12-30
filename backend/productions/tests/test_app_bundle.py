"""Storage of a video built from clips: the sidecar, takes, ownership, the internal-format firewall, the switch."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from productions.program import RULES
from database import MediaOwner, MediaSidecar, UserPreference
from productions import bundle as B
from productions.tests.app_support import (  # noqa: F401  (fixtures)
    PROGRAM,
    clip_media,
    client,
    db_session,
    delete_worker_test_lifetime,
    event_loop,
    fresh_plan_pacing,
    make_video,
    temp_appdata_dir,
    test_app,
)


@pytest.mark.asyncio
async def test_attach_load_round_trip_and_summary_has_no_program(db_session, tmp_path):
    async with db_session() as session:
        media_id, _, slots, timeline = await make_video(session, tmp_path, edits={"params": {"pace": 1.5}})
        stored = await B.load_production_source(session, media_id, "default")
        assert stored["version"] == 1
        assert stored["program_source"] == PROGRAM
        assert stored["filename"] == "video.py"
        assert stored["meta"] == {"width": 320, "height": 180, "fps": 24}
        assert stored["edits"] == {"overrides": {}, "takes": {}, "params": {"pace": 1.5}}
        assert stored["slots"] == slots and stored["rules"] == timeline["rules"] == RULES
        take = stored["slots"]["a"]["takes"][0]
        assert take["id"] == "t1" and take["label"] == "Take 1" and take["kind"] == "clip"
        assert take["has_audio"] is True and abs(take["duration"] - 2.0) < 0.1
        assert (take["width"], take["height"]) == (320, 180)
        assert stored["slots"]["b"]["takes"][0]["label"] == "Blue"

        summary = await B.production_summary(session, media_id, "default")
        assert summary["display_label"] == "Video timeline"
        assert summary["duration"] == timeline["duration"]
        assert (summary["width"], summary["height"], summary["fps"]) == (320, 180, 24)
        assert summary["item_count"] == B.timeline_item_count(timeline) > 0
        assert summary["pinned_media"] == {"a": [take["media_id"]], "b": [stored["slots"]["b"]["takes"][0]["media_id"]]}
        row = await session.scalar(select(MediaSidecar).where(
            MediaSidecar.media_id == media_id, MediaSidecar.format == B.PRODUCTION_SOURCE_FORMAT))
        assert "program_source" not in row.info_json and "@production" not in row.info_json

        # A plain clip is a video of one shot; nothing is stored for it.
        other = await clip_media(session, tmp_path, "plain", color="green")
        plain = await B.load_production_source(session, other.id, "default")
        assert plain["plain_clip"] is True and plain["meta"] == {"width": 320, "height": 180, "fps": 24.0}
        assert [t["media_id"] for t in plain["slots"]["clip"]["takes"]] == [other.id]
        assert await B.production_summary(session, other.id, "default") is None
        with pytest.raises(B.ProductionSourceMissing):
            await B.load_production_source(session, 999999, "default")


@pytest.mark.asyncio
async def test_take_ids_are_stable_when_appending_and_replacing(db_session, tmp_path):
    async with db_session() as session:
        c1, c2, c3, c4 = [await clip_media(session, tmp_path, f"take{i}") for i in range(4)]
        slot = await B.add_takes(None, [(c1, None, None), (c2, "Close", {"door": 1.25, "bad": "x"})])
        assert [(t["id"], t["media_id"], t["label"]) for t in slot["takes"]] == [
            ("t1", c1.id, "Take 1"), ("t2", c2.id, "Close")]
        assert slot["takes"][1]["marks"] == {"door": 1.25}
        assert slot["kind"] == "clip"

        # Appending keeps old ids; the same media again keeps its take.
        slot = await B.add_takes(slot, [(c3, None, None), (c1, "Wide", None)])
        assert [(t["id"], t["media_id"]) for t in slot["takes"]] == [("t1", c1.id), ("t2", c2.id), ("t3", c3.id)]
        assert slot["takes"][0]["label"] == "Wide"

        # Replacing continues the numbering, and a kept media keeps its id.
        slot = await B.add_takes(slot, [(c4, None, None), (c2, None, None)], replace=True)
        assert [(t["id"], t["media_id"]) for t in slot["takes"]] == [("t4", c4.id), ("t2", c2.id)]

        edits = {"takes": {"s": "t1", "other": "t9"}}
        B.drop_stale_take_choices(edits, {"s": slot})
        assert edits["takes"] == {"other": "t9"}


@pytest.mark.asyncio
async def test_a_voice_comes_with_the_times_of_its_words(db_session, tmp_path, monkeypatch):
    import speech.listen
    from speech.listen import Speech, Word
    from tests.helpers.media import create_media_item

    asked = []
    sure = [True]

    def listen(path, *, text=None):
        asked.append(text)
        return Speech("words", [Word("Good", 0.12, 0.4, 0.9, sure[0]), Word("morning.", 0.41, 0.9, 0.9, False)])

    monkeypatch.setattr(speech.listen, "get_listener", lambda: listen)

    async def voice(session, name):
        path = tmp_path / f"{name}.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=1", str(path)], check=True)
        return await create_media_item(session, file_path=path, file_hash=name, file_format="wav", duration=1.0,
                                       generation_metadata=json.dumps({"task_type": "text-to-speech", "prompt": "Good morning."}))

    async with db_session() as session:
        clip, first, second = await clip_media(session, tmp_path, "clip"), await voice(session, "one"), await voice(session, "two")
        await session.commit()
        # Put in by hand it does not wait; made by the agent it is listened to first.
        assert "words" not in await B.take_record(first, take_id="t1", label=None, marks=None, session=session)
        slot = await B.add_takes(None, [(first, None, None), (clip, None, None)], session=session)
        assert slot["takes"][0]["words"] == [["Good", 0.12, 0.4], ["morning.", 0.41, 0.9]]
        assert "words" not in slot["takes"][1] and asked == ["Good morning."]
        # It is known from then on.
        assert (await B.take_record(first, take_id="t1", label=None, marks=None, session=session))["words"]
        # A take that is in a video stays as it came in.
        kept = await B.add_takes({"kind": "audio", "takes": [{"id": "t1", "media_id": first.id}]}, [(first, None, None)], session=session)
        assert kept["takes"] == [{"id": "t1", "media_id": first.id}]
        # Slow to come, it is waited for so long and no longer; the next save listens again.
        monkeypatch.setattr(speech.listen, "get_listener", lambda: lambda path, *, text=None: time.sleep(0.5) or listen(path, text=text))
        monkeypatch.setattr(B, "LISTEN_SECONDS", 0.1)
        third = await voice(session, "three")
        await session.commit()
        assert "words" not in (await B.add_takes(None, [(third, None, None)], session=session))["takes"][0]
        monkeypatch.setattr(B, "LISTEN_SECONDS", 15.0)
        assert (await B.add_takes(None, [(third, None, None)], session=session))["takes"][0]["words"]
        # A recording saved before anybody listened to it has its words from when they are known; a voice made from words stays.
        saved = {"id": "t1", "kind": "audio", "media_id": first.id}
        slots = {"mine": {"kind": "audio", "takes": [saved]}, "made": {"kind": "audio", "takes": [{**saved, "said": "Good morning."}]}}
        laid = await B.with_hand_clips(session, slots, {"clips": {"put in": [third.id]}})
        assert laid["mine"]["takes"][0]["words"] and "words" not in laid["made"]["takes"][0] and laid["put in"]["takes"][0]["words"]
        assert "words" not in saved
        # So do a clip that is used for its sound, and a voice with a beat; music and effects have none.
        for take, any_words in (({"kind": "clip", "has_audio": True}, True), ({"kind": "clip"}, False), ({"kind": "audio", "rhythm": {"bpm": 90}}, True), ({"kind": "audio", "effect": True}, False)):
            laid = await B.with_hand_clips(session, {"s": {"takes": [{"id": "t1", "media_id": first.id, **take}]}}, {})
            assert bool(laid["s"]["takes"][0].get("words")) is any_words, take
        # Laying it out never waits for anybody to listen.
        slots = {"mine": {"kind": "audio", "takes": [{**saved, "media_id": second.id}]}}
        calls = len(asked)
        assert await B.with_hand_clips(session, slots, {}) == slots and len(asked) == calls
        # Words that could not be put on the sound are none.
        sure[0] = False
        assert "words" not in (await B.add_takes(None, [(second, None, None)], session=session))["takes"][0]


@pytest.mark.asyncio
async def test_takes_are_pinned_released_on_delete_and_carried_on_restore(db_session, tmp_path):
    from asset_service import commit_revision, restore_revision_as_latest
    from database import Asset, AssetRevision
    from scalable_image_bundle import SCALABLE_OWNER_ROOT_KIND, release_scalable_owners_for_media

    async with db_session() as session:
        media_id, asset_id, slots, _ = await make_video(session, tmp_path, name="pins")
        take_ids = sorted(B.take_media_ids(slots))
        owners = (await session.scalars(select(MediaOwner).where(
            MediaOwner.root_kind == SCALABLE_OWNER_ROOT_KIND, MediaOwner.root_id == str(media_id),
            MediaOwner.deleted_at.is_(None)))).all()
        assert sorted(o.media_id for o in owners) == take_ids
        assert {o.role for o in owners} == {"take"}

        # A second version, then restore the first: sidecar and pins follow the restored media.
        v1 = await session.get(AssetRevision, (await session.get(Asset, asset_id)).current_revision_id)
        second, _, _, _ = await make_video(session, tmp_path, name="pins2", asset=False)
        await commit_revision(session, asset_id=asset_id, media_id=second, parent_revision_id=v1.id)
        restored = await restore_revision_as_latest(session, asset_id=asset_id, revision_id=v1.id)
        await session.commit()
        assert restored.primary_media_id != media_id
        stored = await B.load_production_source(session, restored.primary_media_id, "default")
        assert stored["slots"] == slots
        carried = (await session.scalars(select(MediaOwner.media_id).where(
            MediaOwner.root_kind == SCALABLE_OWNER_ROOT_KIND,
            MediaOwner.root_id == str(restored.primary_media_id), MediaOwner.deleted_at.is_(None)))).all()
        assert sorted(carried) == take_ids

        # Deleting a video's media releases its takes (the call media deletion makes).
        released = await release_scalable_owners_for_media(session, [media_id])
        assert sorted(released) == take_ids
        await session.rollback()


@pytest.mark.asyncio
async def test_program_never_reaches_providers_or_portable_manifests(db_session, tmp_path):
    from generation_queue import GenerationQueue
    from media_sidecars import (
        attach_sidecars,
        companions_for_media,
        import_portable_manifest,
        write_portable_manifest,
    )
    from providers.base import OutputSidecar

    async with db_session() as session:
        media_id, _, _, _ = await make_video(session, tmp_path, name="firewall")
        records = await companions_for_media(session, media_id, "default", include_paths=True)
        assert [r["format"] for r in records] == [B.PRODUCTION_SOURCE_FORMAT]

        # Provider inputs: the video's companions are not forwarded.
        resolved = await GenerationQueue()._resolve_media_ids_in_params(session, {"input_videos": [media_id]})
        assert "_media_sidecars" not in resolved

        # Portable export writes no companion manifest for it.
        primary = tmp_path / "export" / "video.mp4"
        primary.parent.mkdir()
        primary.write_bytes(b"not really a video")
        await write_portable_manifest(primary, records)
        assert not Path(str(primary) + ".stimma-sidecars.json").exists()

        # A provider (or an imported manifest) cannot plant one on other media.
        target = await clip_media(session, tmp_path, "target")
        forged = OutputSidecar(info={"format": B.PRODUCTION_SOURCE_FORMAT, "format_version": 1}, data=b"{}")
        await attach_sidecars(session, media=target, sidecars=[forged], profile_id="default")
        manifest = Path(str(target.file_path) + ".stimma-sidecars.json")
        manifest.write_text(json.dumps({"version": 1, "primary_sha256": target.file_hash, "sidecars": [
            {"format": B.PRODUCTION_SOURCE_FORMAT, "format_version": 1, "status": "unavailable"}]}))
        await import_portable_manifest(session, media=target, source=target.file_path, profile_id="default")
        assert await companions_for_media(session, target.id, "default") == []
        await session.rollback()


@pytest.mark.asyncio
async def test_switch_reads_the_preference(db_session):
    from productions.switch import SWITCH_KEY, productions_enabled, productions_enabled_cached

    async with db_session() as session:
        assert await productions_enabled(session) is False
        assert productions_enabled_cached() is False
        session.add(UserPreference(key=SWITCH_KEY, value=json.dumps({"enabled": True})))
        await session.flush()
        assert await productions_enabled(session) is True
        assert productions_enabled_cached() is True
        (await session.get(UserPreference, SWITCH_KEY)).value = json.dumps({"enabled": False})
        await session.flush()
        assert await productions_enabled(session) is False
        (await session.get(UserPreference, SWITCH_KEY)).value = "not json"
        await session.flush()
        assert await productions_enabled(session) is False
        await session.rollback()


@pytest.mark.asyncio
async def test_agent_hears_of_videos_only_while_switched_on(db_session):
    from types import SimpleNamespace

    from agent.v2 import sdk_help
    from productions import help as H
    from productions.switch import SWITCH_KEY

    async with db_session() as session:
        assert await H.video_reminder(session, SimpleNamespace(flow_id=None)) == ""
        before = (sdk_help.get_sdk_quick_ref(), sdk_help.get_sdk_method_help("video.save"),
                  sdk_help.get_sdk_overview())
        # Off: byte-for-byte what the wrapped functions say.
        assert before == (sdk_help.get_sdk_quick_ref.__wrapped__(),
                          sdk_help.get_sdk_method_help.__wrapped__("video.save"),
                          sdk_help.get_sdk_overview.__wrapped__())
        assert "stimma.video" not in before[0]

        session.add(UserPreference(key=SWITCH_KEY, value=json.dumps({"enabled": True})))
        await session.flush()
        assert await H.video_reminder(session, SimpleNamespace(flow_id=None)) == H.REMINDER
        assert await H.video_reminder(session, SimpleNamespace(flow_id=7)) == ""
        assert "stimma.video.check" in sdk_help.get_sdk_quick_ref()
        assert len(sdk_help.get_sdk_method_help("video.check")) < 3000
        assert "loop_beats" in sdk_help.get_sdk_method_help("stimma.video.music")
        assert 'stimma.video.help("tools")' in sdk_help.get_sdk_method_help("video.tools")
        assert "await stimma.video.beats" in sdk_help.get_sdk_method_help("video.beats()")
        assert sdk_help.get_sdk_method_help("video.save").startswith("await stimma.video.save(")
        assert "Video - " in sdk_help.get_sdk_overview()
        await session.rollback()
        await H.video_reminder(session)  # re-read the switch so later tests see it off
    for text in (H.OVERVIEW, H.PROGRAM, H.EXAMPLE, H.REMINDER, H.QUICK_REF_LINE):
        lowered = text.replace("@production", "").replace("production (the decorator)", "").lower()
        assert "production" not in lowered and "sidecar" not in lowered and "bundle" not in lowered


def test_prune_draft_drops_what_the_version_already_saved():
    saved = {"overrides": {"b": {"out_delta": -0.5, "mute": True}}, "takes": {"b": "t2"}, "params": {"pace": 1.5}}
    draft = {
        "overrides": {"b": {"out_delta": -0.5, "mute": None, "volume_db": None}, "c": {"dur_delta": 1.0}},
        "takes": {"b": "t2", "a": "t3"},
        "params": {"pace": 1.5, "gone": None},
    }
    # Kept: an undo of a saved edit (mute), and edits the version does not have yet.
    assert B.prune_draft(saved, draft) == {
        "overrides": {"b": {"mute": None}, "c": {"dur_delta": 1.0}},
        "takes": {"a": "t3"},
        "params": {},
    }
    assert not B.has_edits(B.prune_draft(saved, saved))


def test_hand_order_travels_with_the_edits():
    assert B.normalize_edits({"order": ["b", "a"], "junk": 1}) == {"overrides": {}, "takes": {}, "params": {},
                                                                   "order": ["b", "a"]}
    assert B.normalize_edits({"order": [1, 2]}) == B.empty_edits()
    # In a draft, None takes back a saved order; it is an edit of its own.
    assert B.normalize_edits({"order": None})["order"] is None and B.has_edits({"order": None})
    saved = {"order": ["b", "a"]}
    assert B.prune_draft(saved, {"order": ["b", "a"]}) == B.empty_edits()
    assert B.prune_draft(saved, {"order": None})["order"] is None
    assert B.prune_draft({}, {"order": None}) == B.empty_edits()
    assert B.prune_draft(saved, {"order": ["a", "b"]})["order"] == ["a", "b"]
    assert B.merged_edits(saved, {"order": None}) == B.empty_edits()
    assert B.merged_edits(saved, None)["order"] == ["b", "a"]
    edits = {"order": ["a", "b"]}
    assert B.drop_program_order(edits, {"order": {"program": ["a", "b"], "hand": False}}) == {}
    assert B.drop_program_order({"order": ["b", "a"]}, {"order": {"hand": True}}) == {"order": ["b", "a"]}
