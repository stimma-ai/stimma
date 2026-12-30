"""What is said in audio and video, for the run_code ``stimma`` SDK.

Library media answers with the words background work already wrote down. Media it hasn't
reached is listened to right here and stored, so asking never waits for its queue. Workspace
files are listened to and not stored.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from speech.listen import Speech

    from .code_runtime import StimmaSDK

SAID = 400  # characters of what is said that a look at a library item shows


def as_dict(speech: "Speech | None") -> dict[str, Any]:
    if speech is None:
        return {"state": "none", "text": "", "words": [], "words_from": "sound"}
    return {
        "state": speech.outcome,
        "text": speech.text,
        "words": [{"text": w.text, "start": w.start, "end": w.end, "sure": w.sure, "time_sure": w.time_sure}
                  for w in speech.words],
        "words_from": speech.words_from,
    }


async def transcript(sdk: "StimmaSDK", target: Any) -> dict[str, Any]:
    from speech.listen import get_listener
    from speech.store import speech_now

    from .embeddings import _parse_ref, _sessions

    ref = _parse_ref(sdk, target, kind="face")  # a media id or a workspace path, nothing else
    if ref.kind == "media":
        return as_dict(await speech_now(_sessions(sdk), ref.media_id))
    if ref.kind != "path":
        raise TypeError("transcript takes a media id or a workspace audio or video path")
    return as_dict(await asyncio.to_thread(get_listener(), Path(ref.path)))


async def at_a_glance(session, item) -> dict[str, Any]:
    """What ``library.get`` says about speech in an audio or video item; nothing for other media."""
    from speech.store import stored_speech

    if item.speech_status == "skipped":
        return {}
    call = f"await stimma.transcript({item.id})"
    speech = await stored_speech(session, item.id)
    if speech is None:
        # Say so: a missing key reads as "nobody speaks in this".
        return {"speech": None, "speech_note": f"Not listened to yet. In run_code, {call} does it now."}
    said = speech.text
    out = {"state": speech.outcome, "text": said if len(said) <= SAID else said[:SAID].rsplit(" ", 1)[0] + " …"}
    if not speech.words:
        return {"speech": out}
    return {"speech": out, "speech_note": f"In run_code, {call} gives every word with its time."}
