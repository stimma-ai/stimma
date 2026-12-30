"""What is said in audio and video: stored with the media, found in the background or on demand."""

import asyncio
import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from sqlalchemy import func, select

import speech.listen
import speech.store
from database import MediaItem, MediaSpeech
from speech.listen import Speech, Word
from speech.recognizer import Heard
from speech.store import made_from, speech_now, store_speech, stored_speech, version
from tests.helpers.media import create_media_item

HELLO = Speech("words", [Word("Hello", 0.5, 0.9, 0.99, True), Word("Siobhan.", 1.0, 1.6, 0.4, False)])


class Ears:
    """Stands in for both models."""

    def __init__(self, found=HELLO, fails=None):
        self.found, self.fails, self.calls = found, fails, []

    def __call__(self, path, *, text=None):
        self.calls.append((path.name, text))
        if self.fails:
            raise self.fails
        return self.found


@pytest.fixture
def ears(monkeypatch):
    made = Ears()
    monkeypatch.setattr(speech.listen, "get_listener", lambda: made)
    return made


async def _sound(session, tmp_path, name="voice.wav", **given):
    path = tmp_path / name
    path.write_bytes(b"sound")
    return await create_media_item(session, file_path=path, file_format=path.suffix[1:], materialize_asset=True, **given)


def _worker(session_maker, *, enabled=True):
    from ingestion import MediaIngestion

    async def get_db(_profile_id):
        return SimpleNamespace(async_session_maker=session_maker)

    worker = MediaIngestion.__new__(MediaIngestion)
    worker._get_profile_db = get_db
    worker.settings = SimpleNamespace(profiles=[SimpleNamespace(id="p")], speech=SimpleNamespace(enabled=enabled))
    worker.config_mgr = SimpleNamespace(get_version=lambda _phase: version())
    worker.slots, worker.active_workers = {"speech": 1}, {"speech": set()}
    worker._worker_profiles, worker.progress_by_profile = {}, {}
    worker._work_available = asyncio.Event()
    return worker


async def _work(worker) -> int:
    started = await worker._process_speech()
    await asyncio.gather(*worker.active_workers["speech"])
    return started


async def _finish_everything_else(session_maker):
    """The database is shared by the module: nothing earlier tests left behind is waiting."""
    async with session_maker() as session:
        await session.execute(MediaItem.__table__.update().values(speech_status="skipped"))
        await session.commit()


# ── Which media waits ─────────────────────────────────────────────────────


@pytest.mark.parametrize("file_format,status", [
    ("mp3", "pending"), ("WAV", "pending"), ("mp4", "pending"), ("mov", "pending"),
    ("png", "skipped"), ("md", "skipped"), ("stimmaset.json", "skipped"),
])
async def test_only_audio_and_video_waits(db_session, file_format, status):
    async with db_session() as session:
        item = await create_media_item(session, file_format=file_format)
        assert item.speech_status == status
        assert item.to_dict()["speech_status"] == status


def test_an_existing_library_waits_after_upgrading(tmp_path):
    from alembic import command

    from utils.migrations import get_alembic_config

    path = tmp_path / "profile.db"
    config = get_alembic_config(str(path))
    command.upgrade(config, "turnmark01")
    with closing(sqlite3.connect(path)) as db:
        for i, kind in enumerate(("mp4", "MP3", "png", "md"), 1):
            db.execute("INSERT INTO media_items (id, file_path, file_hash, file_size, file_format, width, height, megapixels,"
                       " indexed_date) VALUES (?, ?, ?, 1, ?, 1, 1, 1, '2026-01-01')", (i, f"/m/{i}", str(i), kind))
        db.commit()
    command.upgrade(config, "speech01")
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT id, speech_status, speech_retry_count FROM media_items ORDER BY id").fetchall()
        assert rows == [(1, "pending", 0), (2, "pending", 0), (3, "skipped", 0), (4, "skipped", 0)]
        assert db.execute("SELECT count(*) FROM media_speech").fetchone() == (0,)
        # Cut off right after the column was added, the next start finishes the job.
        db.execute("UPDATE media_items SET speech_status = 'skipped'")
        db.execute("DROP INDEX ix_media_speech_media_id")
        db.execute("UPDATE alembic_version SET version_num = 'turnmark01'")
        db.commit()
    command.upgrade(config, "speech01")
    with closing(sqlite3.connect(path)) as db:
        assert [s for s, in db.execute("SELECT speech_status FROM media_items ORDER BY id")] == [
            "pending", "pending", "skipped", "skipped"]
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name = 'ix_media_speech_media_id'").fetchone()
    command.downgrade(config, "turnmark01")
    command.upgrade(config, "speech01")


# ── Storage ───────────────────────────────────────────────────────────────


async def test_words_are_stored_with_their_media_and_go_with_it(db_session, tmp_path):
    async with db_session() as session:
        item = await create_media_item(session, file_format="wav")
    assert await store_speech(db_session, item.id, HELLO)
    # The other process finishing later changes nothing.
    assert not await store_speech(db_session, item.id, Speech("none"))
    async with db_session() as session:
        assert await stored_speech(session, item.id) == HELLO
        row = (await session.execute(select(MediaSpeech).where(MediaSpeech.media_id == item.id))).scalar_one()
        assert (row.text, row.engine) == ("Hello Siobhan.", speech.listen.ENGINE)
        media = await session.get(MediaItem, item.id)
        assert (media.speech_status, media.speech_config_version) == ("completed", version())
        await session.execute(MediaItem.__table__.delete().where(MediaItem.id == item.id))
        assert not await session.scalar(select(func.count()).where(MediaSpeech.media_id == item.id))
        await session.rollback()


# ── In the background ─────────────────────────────────────────────────────


async def test_background_works_newest_first_and_finishes(db_session, tmp_path, ears):
    await _finish_everything_else(db_session)
    async with db_session() as session:
        old = await _sound(session, tmp_path, "old.wav")
        new = await _sound(session, tmp_path, "new.mp4")
        await create_media_item(session, file_format="png")
        (await session.get(MediaItem, old.id)).indexed_date = datetime.utcnow() - timedelta(days=9)
        await session.commit()
    worker = _worker(db_session)
    assert [await _work(worker) for _ in range(3)] == [1, 1, 0]
    assert [name for name, _ in ears.calls] == ["new.mp4", "old.wav"]
    async with db_session() as session:
        assert (await stored_speech(session, new.id)).text == "Hello Siobhan."


async def test_background_stays_away_when_turned_off(db_session, tmp_path, ears):
    async with db_session() as session:
        await _sound(session, tmp_path, "off.wav")
    assert await _work(_worker(db_session, enabled=False)) == 0
    assert not ears.calls


async def test_background_picks_up_what_a_restart_cut_off(db_session, tmp_path, ears):
    await _finish_everything_else(db_session)
    async with db_session() as session:
        item = await _sound(session, tmp_path, "cut.wav")
        (await session.get(MediaItem, item.id)).speech_status = "processing"
        (await session.get(MediaItem, item.id)).speech_processed_at = datetime.utcnow() - timedelta(minutes=30)
        await session.commit()
    worker = _worker(db_session)
    worker.processing_timeout_minutes = 5
    assert await _work(worker) == 0
    assert await worker._reset_stale_processing() >= 1
    assert await _work(worker) == 1


async def test_background_tries_a_broken_file_again_later(db_session, tmp_path, ears):
    await _finish_everything_else(db_session)
    ears.fails = RuntimeError("moov atom not found")
    async with db_session() as session:
        item = await _sound(session, tmp_path, "broken.mp4")
    worker = _worker(db_session)
    assert await _work(worker) == 1
    assert await _work(worker) == 0  # not right away
    async with db_session() as session:
        media = await session.get(MediaItem, item.id)
        assert (media.speech_status, media.speech_error, media.speech_retry_count) == ("failed", "moov atom not found", 1)
        media.speech_processed_at = datetime.utcnow() - timedelta(minutes=2)
        await session.commit()
    ears.fails = None
    assert await _work(worker) == 1
    async with db_session() as session:
        assert (await session.get(MediaItem, item.id)).speech_error is None


async def test_better_models_listen_again(db_session, tmp_path, ears):
    await _finish_everything_else(db_session)
    async with db_session() as session:
        item = await _sound(session, tmp_path, "again.wav")
    await store_speech(db_session, item.id, Speech("none"))
    assert await _work(_worker(db_session)) == 0
    async with db_session() as session:
        (await session.get(MediaItem, item.id)).speech_config_version = "older:1"
        await session.commit()
        assert (await stored_speech(session, item.id)).outcome == "none"  # still there meanwhile
    assert await _work(_worker(db_session)) == 1
    async with db_session() as session:
        assert (await stored_speech(session, item.id)).text == "Hello Siobhan."


# ── On demand ─────────────────────────────────────────────────────────────


async def test_asking_listens_now_once_and_stores(db_session, tmp_path, ears):
    async with db_session() as session:
        item = await _sound(session, tmp_path, "now.wav")
        picture = await create_media_item(session, file_format="png")
    both = await asyncio.gather(speech_now(db_session, item.id), speech_now(db_session, item.id))
    assert [s.text for s in both] == ["Hello Siobhan."] * 2
    assert (await speech_now(db_session, item.id)).text == "Hello Siobhan."
    assert len(ears.calls) == 1
    assert await speech_now(db_session, picture.id) is None


async def test_a_pass_that_finishes_while_another_caller_looks_is_not_repeated(db_session, tmp_path, ears, monkeypatch):
    async with db_session() as session:
        item = await _sound(session, tmp_path, "race.wav")
    look = speech.store.stored_speech
    first = True

    async def late_look(session, media_id):
        nonlocal first
        found = await look(session, media_id)
        if first:
            # Another caller's whole pass fits between this look and what it leads to.
            first = False
            await speech_now(db_session, media_id)
        return found

    monkeypatch.setattr(speech.store, "stored_speech", late_look)
    assert (await speech_now(db_session, item.id)).text == "Hello Siobhan."
    assert len(ears.calls) == 1


async def test_a_file_saved_over_is_not_taken_for_the_old_one(db_session, tmp_path, ears):
    async with db_session() as session:
        item = await _sound(session, tmp_path, "over.wav")
        (await session.get(MediaItem, item.id)).file_unavailable = True
        await session.commit()
    with pytest.raises(FileNotFoundError):
        await speech_now(db_session, item.id)
    assert not ears.calls
    assert not await store_speech(db_session, item.id, HELLO)


async def test_a_file_saved_over_while_listening_gives_no_words(db_session, tmp_path, monkeypatch):
    loop = asyncio.get_running_loop()
    async with db_session() as session:
        item = await _sound(session, tmp_path, "swap.wav")

    async def scan():
        async with db_session() as session:
            (await session.get(MediaItem, item.id)).file_unavailable = True
            await session.commit()

    def ears(path, *, text=None):
        asyncio.run_coroutine_threadsafe(scan(), loop).result(10)
        return HELLO

    monkeypatch.setattr(speech.listen, "get_listener", lambda: ears)
    with pytest.raises(FileNotFoundError):
        await speech_now(db_session, item.id)


async def test_a_watched_file_saved_over_before_the_next_scan_keeps_no_words(db_session, tmp_path, ears):
    import os

    from database import StorageObject

    async with db_session() as session:
        item = await _sound(session, tmp_path, "watched.wav")
        path = tmp_path / "watched.wav"
        kept = StorageObject(kind="external", external_path=str(path), expected_hash="h")
        session.add(kept)
        await session.flush()
        media = await session.get(MediaItem, item.id)
        media.storage_object_id = kept.id
        media.modified_date = datetime.utcfromtimestamp(path.stat().st_mtime)
        await session.commit()
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 60))
    with pytest.raises(FileNotFoundError):
        await speech_now(db_session, item.id)
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime - 60))
    assert (await speech_now(db_session, item.id)).text == "Hello Siobhan."


async def test_somebody_who_stops_waiting_still_gets_it_stored(db_session, tmp_path, monkeypatch):
    import threading

    done = threading.Event()
    monkeypatch.setattr(speech.listen, "get_listener", lambda: lambda path, *, text=None: (done.wait(10), HELLO)[1])
    async with db_session() as session:
        item = await _sound(session, tmp_path, "slow.wav")
    with pytest.raises(TimeoutError):
        await speech_now(db_session, item.id, timeout=0.05)
    done.set()
    assert (await speech_now(db_session, item.id, timeout=10)).text == "Hello Siobhan."


async def test_a_voice_made_from_text_hands_over_its_text(db_session, tmp_path, ears):
    made = json.dumps({"task_type": "text-to-speech", "prompt": "[warmly] Hello,  Siobhan. " + "And more. " * 60})
    assert made_from(made).startswith("Hello, Siobhan. And more.") and len(made_from(made)) > 300
    assert made_from(json.dumps({"task_type": "text-to-music", "prompt": "a hum"})) is None
    assert made_from("not json") is None and made_from(None) is None
    async with db_session() as session:
        item = await _sound(session, tmp_path, "line.mp3", generation_metadata=made)
    await speech_now(db_session, item.id)
    assert ears.calls == [("line.mp3", made_from(made))]


def _sdk(session, workspace):
    from agent.v2.code_runtime import StimmaSDK

    return StimmaSDK(session=session, chat_id=None, workspace_dir=workspace, project_workspace_dir=None,
                     interrupt_checker=lambda: False)


async def test_the_agent_reads_library_items_and_files(db_session, tmp_path, ears):
    (tmp_path / "take.wav").write_bytes(b"sound")
    async with db_session() as session:
        item = await _sound(session, tmp_path, "agent.wav")
        before = await session.scalar(select(func.count(MediaSpeech.id)))
        sdk = _sdk(session, tmp_path)
        file = await sdk.transcript("take.wav")
        assert file["state"] == "words" and file["text"] == "Hello Siobhan."
        assert file["words"][1] == {"text": "Siobhan.", "start": 1.0, "end": 1.6, "sure": 0.4, "time_sure": False}
        assert await session.scalar(select(func.count(MediaSpeech.id))) == before
        assert await sdk.transcript(item.id) == file
        picture = await create_media_item(session, file_format="png")
        assert (await sdk.transcript(picture.id))["state"] == "none"


async def test_a_look_at_an_item_says_whether_somebody_speaks(db_session, tmp_path, ears):
    from agent.v2.tools.library import _get

    (tmp_path / "desk").mkdir()
    async with db_session() as session:
        item = await _sound(session, tmp_path, "look.mp4")
        looked = json.loads(await _get(session, item.id, workspace_dir=tmp_path / "desk"))
        assert looked["speech"] is None and f"stimma.transcript({item.id})" in looked["speech_note"]
        await store_speech(db_session, item.id, Speech("words", [Word("la", i, i + 1.0) for i in range(500)]))
    async with db_session() as session:
        looked = json.loads(await _get(session, item.id, workspace_dir=tmp_path / "desk"))
        assert looked["speech"]["state"] == "words" and looked["speech"]["text"].endswith("la …")
        assert len(looked["speech"]["text"]) < 420


async def test_the_api_answers_while_it_waits(db_session, client, tmp_path):
    async with db_session() as session:
        item = await _sound(session, tmp_path, "api.wav")
        picture = await create_media_item(session, file_format="png")

    async def answer(media_id):
        return (await client.get(f"/api/media/{media_id}/speech")).json()

    nothing = {"language": None, "words_from": "sound", "words": []}
    assert await answer(item.id) == {"state": "pending", **nothing}
    assert await answer(picture.id) == {"state": "skipped", **nothing}
    await store_speech(db_session, item.id, HELLO)
    assert await answer(item.id) == {
        "state": "words", "language": None, "words_from": "sound",
        "words": [["Hello", 0.5, 0.9, 0.99, True], ["Siobhan.", 1.0, 1.6, 0.4, False]]}
    assert (await client.get("/api/media/99999999/speech")).status_code == 404


# ── Listening ─────────────────────────────────────────────────────────────


class Aligned:
    """Places each word a second after the last, from half a second on."""

    def __call__(self, samples, text, unit, sample_rate):
        if not any(c.isalpha() for c in text):
            raise ValueError("the text has no characters this model can align")
        return [SimpleNamespace(start=0.5 + i, end=1.0 + i) for i, _ in enumerate(text.split())]


def _listener(monkeypatch, heard, seconds=10.0):
    listener = speech.listen.Listener()
    monkeypatch.setattr(listener, "_load", lambda: (lambda samples: heard, Aligned()))
    monkeypatch.setattr(speech.listen, "looks",
                        lambda path: iter([(np.full(int(16000 * seconds), 0.1, dtype=np.float32), 0.0, 0.0, float("inf"))]))
    return listener


def test_a_misheard_name_never_reaches_a_voice_made_from_text(monkeypatch):
    heard = [Heard("Hello", 0.45, 0.99), Heard("Shavonne.", 1.4, 0.8), Heard("Welcome.", 5.0, 0.99)]
    found = _listener(monkeypatch, heard)("x.wav", text="Hello Siobhan. Welcome.")
    assert (found.words_from, found.text) == ("text", "Hello Siobhan. Welcome.")
    assert [w.start for w in found.words] == [0.5, 1.5, 2.5]
    assert [w.time_sure for w in found.words] == [True, True, False]  # the last was heard somewhere else


@pytest.mark.parametrize("heard_at,sure", [(0.15, True), (0.05, False), (0.65, True), (0.75, False)])
def test_a_word_after_a_pause_may_have_been_heard_early(monkeypatch, heard_at, sure):
    found = _listener(monkeypatch, [Heard("Hello", heard_at, 0.99)])("x.wav")  # placed at 0.5
    assert [w.time_sure for w in found.words] == [sure]


def test_noise_and_other_languages_never_become_words(monkeypatch):
    assert _listener(monkeypatch, [Heard("Uh", 1.0, 0.5)])("x.wav").outcome == "none"
    mumble = [Heard(w, i, 0.45) for i, w in enumerate("Badirupur Aksha Pup Chao".split())]
    assert _listener(monkeypatch, mumble)("x.wav") == Speech("unclear")
    # A text is known whatever the language, but nothing confirms when its words are said.
    known = _listener(monkeypatch, mumble)("x.wav", text="お皿は 食洗機で")
    assert known.outcome == "words" and not any(w.time_sure for w in known.words)


def test_words_that_cannot_be_placed_keep_the_recognizers_times(monkeypatch):
    found = _listener(monkeypatch, [Heard("1995", 1.0, 0.9), Heard("2026", 2.0, 0.9)])("x.wav")
    assert [(w.start, w.time_sure) for w in found.words] == [(1.0, False), (2.0, False)]


needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], check=True, stdin=subprocess.DEVNULL)


@needs_ffmpeg
def test_long_sound_is_heard_whole_in_overlapping_looks(tmp_path):
    from speech.sound import AROUND, LEAST, LOOK, looks

    path = tmp_path / "long.wav"
    # Noise with a pause every 7 seconds.
    _ffmpeg("-f", "lavfi", "-i", "anoisesrc=d=100:c=pink:r=16000", "-af", "volume='if(lt(mod(t,7),0.4),0,1)':eval=frame", path)
    whole = np.concatenate([s[int(round((a - at) * 16000)):None if b == float("inf") else int(round((b - at) * 16000))]
                            for s, at, a, b in looks(path)])
    assert abs(len(whole) - 1_600_000) < 2
    seen = [(at, a, b, len(s) / 16000) for s, at, a, b in looks(path)]
    assert seen[0][1] == 0 and seen[-1][2] == float("inf")
    for before, after in zip(seen, seen[1:]):
        assert before[2] == after[1] and LEAST <= before[2] - before[1] <= LOOK
        assert after[1] - after[0] == pytest.approx(AROUND)
        assert before[0] + before[3] == pytest.approx(before[2] + AROUND) or after is seen[-1]
        assert before[2] % 7 < 0.45  # cut in a pause


@needs_ffmpeg
def test_times_count_from_the_start_of_the_file(tmp_path):
    from speech.sound import NoSound, looks

    late, silent = tmp_path / "late.mp4", tmp_path / "silent.mp4"
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=64x64:d=3", "-itsoffset", "1", "-f", "lavfi", "-i", "sine=d=2",
            "-map", "0", "-map", "1", late)
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=64x64:d=1", silent)
    (samples, *_), = looks(late)
    first = np.flatnonzero(np.abs(samples) > 0.02)[0] / 16000
    assert first == pytest.approx(1.0, abs=0.03)
    with pytest.raises(NoSound):
        list(looks(silent))
    quiet = tmp_path / "quiet.wav"
    _ffmpeg("-f", "lavfi", "-i", "anullsrc", "-t", "2", quiet)
    listener = speech.listen.Listener()
    listener._load = lambda: pytest.fail("silence needs no model")
    assert listener(silent) == listener(quiet) == Speech("none")


# ── The models' files ─────────────────────────────────────────────────────


@pytest.fixture
def files_here(tmp_path, monkeypatch):
    import hashlib

    from speech import files

    monkeypatch.setattr(files.app_dirs, "get_cache_dir", lambda: tmp_path / "cache")
    small = {"files": [{"path": f["path"], "size": 3, "sha256": hashlib.sha256(b"abc").hexdigest()}
                       for f in files.RECOGNIZER["files"]]}
    monkeypatch.setattr(files, "RECOGNIZER", small)
    folder = tmp_path / "cache" / "voice-models" / "parakeet-tdt-0.6b-v3-int8"
    return files, folder, [f["path"] for f in small["files"]]


def test_the_desktop_apps_copy_is_used_where_it_is(files_here, monkeypatch):
    import model_cache

    files, folder, names = files_here
    folder.mkdir(parents=True)
    for name in names:
        (folder / name).write_bytes(b"abc")
    monkeypatch.setattr(model_cache, "_download", lambda *a, **k: pytest.fail("downloaded a second copy"))
    monkeypatch.setenv("STIMMA_PRIVACY_LOCKDOWN", "1")
    assert files.recognizer() == folder
    assert sorted(names) == sorted(p.name for p in folder.iterdir() if p.name in names)


def test_files_come_from_the_pinned_upstream_when_ours_has_none(files_here, monkeypatch):
    import urllib.error

    import model_cache

    files, folder, names = files_here
    asked = []

    def download(url, part, chunk=None, offset=0):
        asked.append(url)
        if url.startswith(model_cache.base_url()):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        part.write_bytes(b"abc")
        chunk(b"abc")

    monkeypatch.setattr(model_cache, "_download", download)
    assert files.recognizer() == folder
    assert all((folder / name).read_bytes() == b"abc" for name in names)
    assert len(asked) == 2 * len(names) and "2bda32ec70b097a55adaa07d9a7173915b43cc78" in asked[1]


@pytest.mark.parametrize("damaged", [False, True])
def test_privacy_lockdown_downloads_from_nobody(files_here, monkeypatch, damaged):
    import model_cache
    from privacy_lockdown import PrivacyLockdownError

    files, folder, names = files_here
    if damaged:
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).write_bytes(b"xyz")
    monkeypatch.setattr(model_cache, "_download", lambda *a, **k: pytest.fail("downloaded in lockdown"))
    monkeypatch.setenv("STIMMA_MODELS_BASE_URL", "http://localhost:1")  # not even with a mirror of one's own
    monkeypatch.setenv("STIMMA_PRIVACY_LOCKDOWN", "1")
    for ensure in (files.recognizer, files.aligner):
        with pytest.raises(PrivacyLockdownError):
            ensure()
