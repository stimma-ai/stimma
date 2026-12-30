"""Keeping what was heard with its media.

Two processes listen to library media: the background worker, and the app when somebody needs
the words now. Whichever finishes first wins, as with faces (``face_index``).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import and_, delete, not_, select, update
from sqlalchemy.exc import OperationalError

from core.logging import get_logger
from database import SOUND_FORMATS, MediaItem, MediaSpeech, StorageObject

from .listen import ENGINE, ENGINE_VERSION, Speech, Word, listen_now, spoken_text

log = get_logger(__name__)


def version() -> str:
    """What a result is stamped with: another engine or version listens again."""
    return f"{ENGINE}:{ENGINE_VERSION}"


def needs_speech(media_id: int):
    """The media, unless it already has a result from this version, or its file was saved over or lost
    since it was asked for: what was heard is somebody else's then."""
    return and_(
        MediaItem.id == media_id,
        MediaItem.file_unavailable.is_not(True),
        not_(and_(
            MediaItem.speech_status == "completed",
            MediaItem.speech_config_version.is_not(None),
            MediaItem.speech_config_version == version(),
        )),
    )


def made_from(generation_metadata: str | None) -> str | None:
    """The words a voice was made from, when the media is a voice made from words."""
    try:
        made = json.loads(generation_metadata or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(made, dict) or made.get("task_type") != "text-to-speech" or not isinstance(made.get("prompt"), str):
        return None
    return spoken_text(made["prompt"]) or None


def as_row(speech: Speech) -> dict[str, Any]:
    return {
        "outcome": speech.outcome,
        "text": speech.text,
        "words": json.dumps([[w.text, round(w.start, 3), round(w.end, 3), round(w.sure, 2), bool(w.time_sure)]
                             for w in speech.words], ensure_ascii=False, separators=(",", ":")),
        "language": speech.language,
        "words_from": speech.words_from,
        "engine": ENGINE,
        "engine_version": ENGINE_VERSION,
    }


def from_row(row: MediaSpeech) -> Speech:
    return Speech(outcome=row.outcome, language=row.language, words_from=row.words_from,
                  words=[Word(*w) for w in json.loads(row.words or "[]")])


async def _saved_over(session, media_id: int) -> bool:
    """Whether a watched file has changed since it was scanned, by the scan's own rule: the next scan
    makes it another media, and what was heard belongs to that one."""
    row = (await session.execute(
        select(MediaItem.file_path, MediaItem.modified_date)
        .join(StorageObject, StorageObject.id == MediaItem.storage_object_id)
        .where(MediaItem.id == media_id, StorageObject.kind == "external"))).first()
    if row is None or row.modified_date is None:
        return False
    try:
        changed = datetime.utcfromtimestamp((await asyncio.to_thread(Path(row.file_path).stat)).st_mtime)
    except OSError:
        return True
    return (changed - row.modified_date).total_seconds() > 1.0


async def store_speech(session_maker, media_id: int, speech: Speech) -> bool:
    """Replace the media's words and mark it done, in one transaction. False, storing nothing, when the
    media is gone, its file is another one by now, or it already has a result from this version."""
    async with session_maker() as session:  # its own: reading first would cost the write below its lock
        if await _saved_over(session, media_id):
            return False
    async with session_maker() as session:
        # First, because it takes SQLite's write lock: the check and the writes can't interleave
        # with the other process.
        claimed = await session.execute(
            update(MediaItem).where(needs_speech(media_id)).values(
                speech_status="completed", speech_config_version=version(),
                speech_processed_at=datetime.utcnow(), speech_error=None,
            ).execution_options(synchronize_session=False))
        if not claimed.rowcount:
            await session.rollback()
            return False
        await session.execute(delete(MediaSpeech).where(MediaSpeech.media_id == media_id))
        session.add(MediaSpeech(media_id=media_id, **as_row(speech)))
        await session.commit()
        return True


async def stored_speech(session, media_id: int) -> Speech | None:
    """What was heard in the media, or None when nobody has listened yet."""
    row = (await session.execute(
        select(MediaSpeech).join(MediaItem, MediaItem.id == MediaSpeech.media_id)
        .where(MediaSpeech.media_id == media_id, MediaItem.speech_status == "completed")
    )).scalar_one_or_none()
    return from_row(row) if row is not None else None


def as_answer(status: str, speech: Speech | None) -> dict[str, Any]:
    """What the API says about a media: ``state`` and, when somebody speaks, the words."""
    state = speech.outcome if speech is not None else "pending" if status in ("completed", "processing") else status
    return {
        "state": state,
        "language": speech.language if speech is not None else None,
        "words_from": speech.words_from if speech is not None else "sound",
        "words": [[w.text, w.start, w.end, w.sure, w.time_sure] for w in speech.words] if speech is not None else [],
    }


_listening: dict[tuple[str, int], asyncio.Task] = {}


async def speech_now(session_maker, media_id: int, *, timeout: float | None = None) -> Speech | None:
    """What is said in the media, listening to it right away when nobody has yet.

    None when it isn't audio or video. Two callers asking for the same media share one pass, and one
    that stops waiting (TimeoutError after ``timeout`` seconds) leaves it running: the words are
    stored when it is done."""
    async with session_maker() as session:
        row = (await session.execute(select(
            MediaItem.file_path, MediaItem.file_format, MediaItem.generation_metadata, MediaItem.speech_status,
            MediaItem.ephemeral_run_id, MediaItem.deleted_at, MediaItem.file_unavailable).where(MediaItem.id == media_id))).first()
        if row is None:
            raise ValueError(f"Media item {media_id} not found")
        known = await stored_speech(session, media_id)
        where = str(session.bind.url)
    if known is not None:
        return known
    if (row.file_format or "").lower() not in SOUND_FORMATS:
        return None
    path = Path(row.file_path)
    # Marked unavailable: gone, or a watched file saved over, where the path now holds something else.
    if row.file_unavailable or not await asyncio.to_thread(path.is_file):
        raise FileNotFoundError(f"The file for media {media_id} is missing, so it can't be listened to.")

    async def listen() -> Speech:
        # Another caller's pass may have finished since the look above, and it stored before it left.
        async with session_maker() as session:
            stored = await stored_speech(session, media_id)
        if stored is not None:
            return stored
        found = await listen_now(path, text=made_from(row.generation_metadata))
        if row.speech_status == "skipped" or row.ephemeral_run_id is not None or row.deleted_at is not None:
            return found  # a run's own file, or on its way out: not kept
        try:
            if await store_speech(session_maker, media_id, found):
                return found
        except OperationalError as exc:  # busy database: the words are still good
            log.warning(f"Could not store what is said in media {media_id}: {exc}")
            return found
        # The other process was first, or the media went away while this was listening.
        async with session_maker() as session:
            stored = await stored_speech(session, media_id)
        if stored is None:
            raise FileNotFoundError(f"The file for media {media_id} was replaced or removed while it was listened to.")
        return stored

    key = (where, media_id)
    task = _listening.get(key)
    if task is None:
        task = _listening[key] = asyncio.create_task(listen())
        task.add_done_callback(lambda t: (_listening.pop(key, None), t.cancelled() or t.exception()))
    return await asyncio.wait_for(asyncio.shield(task), timeout)
