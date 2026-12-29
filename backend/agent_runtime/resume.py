"""Picking up a chat's work after the server restarts.

A restart cuts off whatever a chat's agent was doing: its turn, the calls and
scripts it had running, its background tasks, generations in flight. None of
that can be rebuilt by Stimma alone (a half-run script's state lived in the
dead process), so the agent rebuilds it. Stimma's part is to notice, tell it
exactly what happened, and give it a turn:

- Each turn holds a durable mark (``runtime_turn_marks``) from when it starts
  until it ends on its own. A graceful shutdown leaves it open; so does a
  crash. A mark still open at startup is a turn the last process cut off.
- A chat whose background work was lost (a background run, a call that was
  running, a generation whose outcome is unknown) counts too: it was waiting
  on that work and nothing will ever report it.
- Each such chat gets one notice and one turn: what stopped, which
  generations finished (with their media), which still queued will run now,
  which may or may not have run, and the timers still set. Then "pick up where
  you left off". Inputs a failure held go out with it.
- Not resumed: a chat waiting on the user (an open question or permission
  card; the answer starts the turn), a deleted or scoped chat, one an outside
  controller drives, and one whose mark survived :data:`MAX_RESUMES` restarts
  in a row without its turn ever ending (a chat that keeps taking the server
  down gets the old "try again" card instead).
- The resumed chats start a few at a time (:data:`RESUME_STAGGER_SECONDS`),
  so a restart with many busy chats doesn't start every harness at once.

A user's Stop is recorded on the mark (``stopped_at``) until the chat's next
turn: a stopped chat is never resumed, even for work Stop left running.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select, update

from core.logging import get_logger

log = get_logger(__name__)

MAX_RESUMES = 3
RESUME_STAGGER_SECONDS = 2.0
RESUME_AT_ONCE = 2
NOTICE_PREFIX = "restart-"


# -- the mark -------------------------------------------------------------------------------------


async def open_mark(session, chat_id: int) -> None:
    """The chat's turn is under way (kept open across turns that resume it)."""
    from database import RuntimeTurnMark

    row = (await session.execute(select(RuntimeTurnMark).where(RuntimeTurnMark.chat_id == chat_id))).scalar_one_or_none()
    if row is None:
        session.add(RuntimeTurnMark(chat_id=chat_id, opened_at=datetime.utcnow(), resumes=0))
    elif row.closed_at is not None or row.deleted_at is not None:
        row.opened_at, row.closed_at, row.deleted_at, row.resumes = datetime.utcnow(), None, None, 0
    if row is not None:
        row.stopped_at = None  # the user's Stop is over once the chat works again
    await session.commit()


async def close_mark(session, chat_id: int) -> None:
    """The turn ended on its own: nothing to pick up, and the restart count starts over."""
    from database import RuntimeTurnMark

    await session.execute(update(RuntimeTurnMark).where(
        RuntimeTurnMark.chat_id == chat_id, RuntimeTurnMark.closed_at.is_(None)
    ).values(closed_at=datetime.utcnow(), resumes=0))
    await session.commit()


async def stop_mark(session, chat_id: int) -> None:
    """The user stopped the chat: nothing of it is picked up, even work Stop left running. The caller commits."""
    from database import RuntimeTurnMark

    now = datetime.utcnow()
    row = (await session.execute(select(RuntimeTurnMark).where(RuntimeTurnMark.chat_id == chat_id))).scalar_one_or_none()
    if row is None:
        session.add(RuntimeTurnMark(chat_id=chat_id, opened_at=now, closed_at=now, stopped_at=now, resumes=0))
    else:
        row.closed_at, row.stopped_at, row.resumes = row.closed_at or now, now, 0


async def open_marks(session) -> dict[int, object]:
    from database import RuntimeTurnMark

    rows = (await session.execute(select(RuntimeTurnMark).where(
        RuntimeTurnMark.closed_at.is_(None), RuntimeTurnMark.deleted_at.is_(None)))).scalars().all()
    return {row.chat_id: row for row in rows}


# -- at startup -----------------------------------------------------------------------------------


def _resumable(chat) -> bool:
    if chat is None or chat.deleted_at is not None or getattr(chat, "scope_kind", None) is not None:
        return False
    try:
        settings = json.loads(getattr(chat, "generation_settings", None) or "{}") or {}
    except (ValueError, TypeError):
        settings = {}
    # A chat an outside agent started over MCP answers to that agent, which is gone.
    return not (isinstance(settings, dict) and settings.get("mcp_origin"))


async def choose(session, lost_chats: set[int]) -> tuple[set[int], set[int]]:
    """Which chats to pick up: (resume, cut_but_not_resumed). Counts this restart on each mark; the caller commits."""
    from database import Chat

    from . import admission

    marks = await open_marks(session)
    resume: set[int] = set()
    gave_up: set[int] = set()
    for chat_id in sorted(set(marks) | lost_chats):
        chat = await session.get(Chat, chat_id)
        mark = marks.get(chat_id)
        if not _resumable(chat) or await _stopped(session, chat_id) \
                or await admission.open_pause(session, chat_id) is not None:
            if mark is not None:
                mark.closed_at = datetime.utcnow()
            continue
        if mark is not None:
            if mark.resumes >= MAX_RESUMES:
                log.warning("chat kept restarting mid-turn; not resuming it again", chat=chat_id,
                            resumes=mark.resumes)
                mark.closed_at = datetime.utcnow()
                gave_up.add(chat_id)
                continue
            mark.resumes += 1
        else:
            # Resumed for lost background work: the turn it gets counts toward the restarts in a row too.
            await _open_counted(session, chat_id)
        resume.add(chat_id)
    return resume, gave_up


async def _stopped(session, chat_id: int) -> bool:
    from database import RuntimeTurnMark

    return await session.scalar(select(RuntimeTurnMark.stopped_at).where(RuntimeTurnMark.chat_id == chat_id)) is not None


async def _open_counted(session, chat_id: int) -> None:
    from database import RuntimeTurnMark

    row = (await session.execute(select(RuntimeTurnMark).where(RuntimeTurnMark.chat_id == chat_id))).scalar_one_or_none()
    if row is None:
        session.add(RuntimeTurnMark(chat_id=chat_id, opened_at=datetime.utcnow(), resumes=1))
    else:
        row.opened_at, row.closed_at, row.deleted_at, row.resumes = datetime.utcnow(), None, None, 1


def _local(dt: Optional[datetime]) -> str:
    from agent.v2.timers import local_time
    return local_time(dt) or "an unknown time"


async def _generations(session, chat_id: int, job_ids: list[int], unknown: list) -> list[str]:
    """What became of the generations the cut-off calls had submitted."""
    from database import RuntimeIntent

    from . import intents as intents_module

    rows = list((await session.execute(select(RuntimeIntent).where(
        RuntimeIntent.chat_id == chat_id, RuntimeIntent.deleted_at.is_(None),
        RuntimeIntent.job_id.in_(job_ids)))).scalars().all()) if job_ids else []
    seen = {r.id for r in rows}
    rows += [i for i in unknown if i.id not in seen]
    done_media: list[str] = []
    queued: list[str] = []
    unknown_ids: list[str] = []
    failed = 0
    for intent in rows:
        job = await intents_module._job_for(session, intent)
        if intent.state == "done" or (job is not None and job.status == "completed"):
            if job is not None and job.result_media_id is not None:
                done_media.append(str(job.result_media_id))
        elif intent.state == "outcome_unknown":
            unknown_ids.append(str(intent.generation_job_id or "?"))
        elif job is not None and job.status in ("queued", "assigned", "processing"):
            queued.append(str(job.id))
        elif intent.state in ("failed", "cancelled"):
            failed += 1
    lines = []
    if done_media:
        lines.append(f"- {len(done_media)} generation(s) finished before the restart: media_id "
                     f"{', '.join(done_media)}. They're in the library; you never saw their results.")
    if queued:
        lines.append(f"- {len(queued)} generation(s) were still waiting in the queue and will run now "
                     f"(generation jobs {', '.join(queued)}); their results appear in the chat as they finish. "
                     "Don't submit those again.")
    if unknown_ids:
        lines.append(f"- {len(unknown_ids)} generation(s) were running when the server stopped (generation jobs "
                     f"{', '.join(unknown_ids)}): they may have finished or not, and may have been charged. Look "
                     "for their results in the chat first; run again only what's missing.")
    if failed:
        lines.append(f"- {failed} generation(s) had already failed.")
    return lines


async def notice_text(session, chat_id: int, *, cut: bool, parts: list[str], job_ids: list[int],
                      unknown: list) -> str:
    from database import ChatItem

    from agent.v2 import timers

    last = await session.scalar(select(func.max(ChatItem.created_at)).where(ChatItem.chat_id == chat_id))
    lines = ["<restart>"]
    head = ("The Stimma server restarted while you were in the middle of a turn."
            if cut else "The Stimma server restarted while work you started was still running.")
    lines.append(f"{head} The chat's last activity was at {_local(last)}; it is back now, at "
                 f"{_local(datetime.utcnow())}.")
    lines.append("Everything that ran inside Stimma stopped with it: tool calls, scripts and commands you had "
                 "running, in the foreground or the background, are gone and won't report back.")
    lines += [p.replace("<task-notification>\n", "").replace("\n</task-notification>", "").strip()
              for p in parts if p]
    lines += await _generations(session, chat_id, job_ids, unknown)
    active = await timers.list_timers(session, chat_id)
    if active:
        described = "; ".join(
            f"{timers.timer_ref(t.id)} ({'every ' if t.repeat else 'once, '}{timers.duration(t.interval_s)}, "
            f"next at {timers.local_time(t.fire_at)}): {t.note[:200]}" for t in active)
        lines.append(f"Your timers are still set: {described}")
    lines.append("This turn is yours to pick up where you left off: check what finished, redo what was lost, and "
                 "carry on with what the user asked for, the way you were doing it. If the work was already done, "
                 "say so briefly.")
    lines.append("</restart>")
    return "\n".join(lines)


def add_resume(session, chat_id: int, text: str, *, cut: bool, parts: list[str], job_ids: list[int],
               intent_ids: list[int]):
    """The notice (one line on screen; the text is for the model) and the input that starts its turn.

    The input keeps what the notice was built from, for a restart that comes before it's taken in.
    """
    import uuid

    from database import ChatItem

    from . import inputs

    task = {"state": "interrupted", "resumed": True, "cut": cut}
    item = ChatItem(chat_id=chat_id, item_type="user_message", message_text=text,
                    item_metadata=json.dumps({"background_task": task}))
    session.add(item)
    row = inputs.new(chat_id, "continuation", f"{NOTICE_PREFIX}{uuid.uuid4().hex[:12]}", {
        "text": text, "cut": cut, "parts": parts, "job_ids": job_ids, "intent_ids": intent_ids})
    session.add(row)
    return item, row


async def drop_stale_notices(session, chat_ids: set[int]) -> dict[int, dict]:
    """An earlier restart's notice still queued or sent (the harness never took it in) goes; the caller commits.

    Returns, by chat, what the dropped notices were built from (``cut``, ``parts``,
    ``job_ids``, ``intent_ids``), for the new notice to carry.
    """
    from database import RuntimeInput

    if not chat_ids:
        return {}
    rows = (await session.execute(select(RuntimeInput).where(
        RuntimeInput.chat_id.in_(chat_ids), RuntimeInput.state.in_(("queued", "sent", "held")),
        RuntimeInput.input_uid.startswith(NOTICE_PREFIX), RuntimeInput.deleted_at.is_(None),
    ).order_by(RuntimeInput.id))).scalars().all()
    dropped: dict[int, dict] = {}
    from database import ChatItem

    for row in rows:
        row.state = "dropped"
        item = await session.get(ChatItem, row.source_item_id) if row.source_item_id else None
        if item is not None:
            # Superseded: the new notice retells it as things stand now, so a fresh session's seed skips it.
            meta = json.loads(item.item_metadata or "{}") or {}
            meta.setdefault("background_task", {})["superseded"] = True
            item.item_metadata = json.dumps(meta)
        try:
            payload = json.loads(row.payload or "{}") or {}
        except (ValueError, TypeError):
            payload = {}
        carried = dropped.setdefault(row.chat_id, {"cut": False, "parts": [], "job_ids": [], "intent_ids": []})
        carried["cut"] = carried["cut"] or bool(payload.get("cut"))
        for key in ("parts", "job_ids", "intent_ids"):
            carried[key] += [v for v in payload.get(key) or [] if v not in carried[key]]
    return dropped


async def intents_by_id(session, ids: list[int]) -> list:
    from database import RuntimeIntent

    if not ids:
        return []
    return list((await session.execute(select(RuntimeIntent).where(RuntimeIntent.id.in_(ids)))).scalars().all())
