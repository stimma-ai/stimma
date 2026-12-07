"""The tool screen's assistant: a scoped chat of kind ``tool_screen``, one per tool tab.

It runs in the chat runtime like any chat (Claude and Antigravity plans in the
vendor's own agent with Stimma's MCP tools, everything else in process), on
the Fast slot (``tool_assistant``, the project's override honored), with its
own system prompt. Its tools (``prompt_agent_tools``) run in the open editor
that owns the chat. Each message carries the editor's state, which goes out as
the turn's context block, and the user's hand edits since the assistant last
acted, written before their words.
"""
from __future__ import annotations

import json
from typing import Optional

from agent_runtime import scoped

KIND = "tool_screen"
# Model requests per turn (in process) or turns (Claude): the browser loop it replaced allowed 8.
MAX_STEPS = 10
SEED = ("We've been working on this prompt together. That earlier conversation isn't available here, so "
        "work from the editor's current state above and the request below.")

_SCREEN_EDIT_LABELS = {"prompt": "prompt", "instructions": "Instructions"}


def system_prompt() -> str:
    from prompts import get_prompt

    return get_prompt("prompt_enhancement", "agent_system_prompt")


def render_screen_edits(text: str, edits: Optional[list]) -> str:
    """The user's hand edits written into their message, as the model should read them.

    The conversation otherwise records only the assistant's own edits, so its
    old tool calls are the most prominent copy of text the user has since
    replaced or cleared. The note stays on this message for the rest of the
    conversation.
    """
    notes = []
    for edit in edits or []:
        if not isinstance(edit, dict):
            continue
        label = _SCREEN_EDIT_LABELS.get(edit.get("field"))
        if not label:
            continue
        before, after = str(edit.get("before") or ""), str(edit.get("after") or "")
        if after.strip():
            notes.append(
                f"Since you last acted, the user changed the {label} themselves. That was "
                f"deliberate. What's there now replaces every earlier version in this "
                f"conversation: work from it, and don't bring back anything they removed "
                f"unless they ask for it.\n"
                f"Before: {json.dumps(before, ensure_ascii=False)}\n"
                f"Now: {json.dumps(after, ensure_ascii=False)}"
            )
        else:
            notes.append(
                f"Since you last acted, the user emptied the {label} themselves. That was "
                f"deliberate: the old text is gone, so don't copy any of it from earlier in "
                f"this conversation. Write only what this message asks for into the {label}, "
                f"even if that's just a fragment. They're drafting: writing it is the whole "
                f"request, unless they say to generate."
            )
    if not notes:
        return text
    return "<system-reminder>\n" + "\n\n".join(notes) + "\n</system-reminder>\n\n" + text


def editor_context(state_context: dict) -> str:
    """The editor's state on a message, as the model reads it: the state, then guidance it carries.

    Skill guidance (installed skills that target this tool) and attached
    elements' instructions are taken out of the state and given as guidance,
    so they read as instructions rather than data.
    """
    from routes.prompt_enhancement import element_guidance_text

    state = dict(state_context or {})
    skill_guidance = None
    notes = state.get("notes")
    if isinstance(notes, dict) and notes.get("skill_guidance"):
        notes = dict(notes)
        skill_guidance = str(notes.pop("skill_guidance"))
        state["notes"] = notes
    element_guidance = ""
    active = state.get("active_elements")
    if isinstance(active, dict):
        element_guidance = element_guidance_text(active, "tool_agent").strip()
        state["active_elements"] = {k: v for k, v in active.items() if k != "guidance"} | {"elements": [
            {k: v for k, v in e.items() if k != "instructions"}
            for e in active.get("elements") or [] if isinstance(e, dict)
        ]}
    state_json = json.dumps(state, ensure_ascii=False, indent=2)
    parts = [
        "<system-reminder>\n"
        "Editor state when the user sent the message below (before any tools you call now). "
        "After you call tools, rely on their results for what changed (or call read_editor): describe "
        "what YOU changed, and don't say something is 'already' set if your own tool calls just set it.\n"
        f"```json\n{state_json}\n```\n"
        "</system-reminder>"
    ]
    if element_guidance:
        parts.append(
            "<system-reminder>\n"
            "Elements attached on this tool (the editor state's active_elements lists what each placed). "
            "Weave their rules into the prompt when the user asks; a prompt-only element works "
            "through the prompt's words.\n"
            f"{element_guidance}\n"
            "</system-reminder>"
        )
    if skill_guidance:
        parts.append(
            "<system-reminder>\n"
            "Skill guidance for this tool (from the user's installed skills):\n\n"
            f"{skill_guidance}\n"
            "</system-reminder>"
        )
    return "\n".join(parts)


from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any

_MAX_TURN_RECORDS = 500
_MAX_SCOPE_KEY_LEN = 256
# (profile_id, chat_id, user_item_id) -> turn telemetry dict
_turn_traces: "OrderedDict[tuple[str, int, int], dict[str, Any]]" = OrderedDict()


def normalize_scope_key(scope_key: Optional[str]) -> str:
    if not scope_key:
        return ""
    cleaned = str(scope_key).strip()
    if len(cleaned) > _MAX_SCOPE_KEY_LEN:
        cleaned = cleaned[:_MAX_SCOPE_KEY_LEN]
    return cleaned


def _profile(profile_id: Optional[str] = None) -> str:
    if profile_id:
        return profile_id
    try:
        from core.profile_context import get_current_profile

        return get_current_profile() or "default"
    except Exception:  # noqa: BLE001
        return "default"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _clip(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    try:
        from prompt_programs.session import _clip_trace_text

        return _clip_trace_text(text)
    except Exception:  # noqa: BLE001
        s = str(text)
        return s if len(s) <= 24_000 else s[:24_000] + "\n… [truncated]"


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            pass
    return {}


def _duration_between(started_iso: Optional[str], ended_iso: Optional[str]) -> Optional[int]:
    if not started_iso or not ended_iso:
        return None
    try:
        s_dt = datetime.fromisoformat(started_iso.replace("Z", "+00:00"))
        e_dt = datetime.fromisoformat(ended_iso.replace("Z", "+00:00"))
        return max(0, int((e_dt - s_dt).total_seconds() * 1000))
    except ValueError:
        return None


def record_turn_start(
    profile_id: str,
    chat_id: int,
    user_item_id: int,
    *,
    user_text: str,
    model_text: str,
    state_context: Optional[dict[str, Any]] = None,
) -> None:
    """Record live turn metadata when a ToolView Agent user message is posted."""
    from prompt_improver_trace import is_developer_mode_enabled

    if not is_developer_mode_enabled():
        return
    key = (profile_id, int(chat_id), int(user_item_id))
    ctx_rendered: Optional[str] = None
    if isinstance(state_context, dict) and state_context:
        try:
            ctx_rendered = _clip(editor_context(state_context))
        except Exception:  # noqa: BLE001
            ctx_rendered = None
    _turn_traces[key] = {
        "status": "running",
        "started_at": _now_iso(),
        "ended_at": None,
        "duration_ms": None,
        "user_text": _clip(user_text),
        "model_text": _clip(model_text),
        "context_text": ctx_rendered,
        "driver": None,
        "model": None,
        "vendor_session_id": None,
        "refused": False,
        "error": None,
        "error_code": None,
    }
    _turn_traces.move_to_end(key)
    while len(_turn_traces) > _MAX_TURN_RECORDS:
        _turn_traces.popitem(last=False)


def record_turn_outcome(outcome: scoped.TurnOutcome, profile_id: Optional[str] = None) -> None:
    """Record finished turn timing, driver/model metadata, and outcome for Developer Mode inspection."""
    from prompt_improver_trace import is_developer_mode_enabled

    result = outcome.result
    pid = _profile(profile_id)
    cid = int(result.chat_id)
    explicit_ids = tuple(i for i in (getattr(result, "user_item_ids", ()) or ()) if isinstance(i, int))
    dropped_ids = tuple(i for i in (getattr(result, "dropped_user_item_ids", ()) or ()) if isinstance(i, int))
    if explicit_ids:
        target_uids = list(dict.fromkeys(explicit_ids))
    elif isinstance(result.user_item_id, int):
        target_uids = [result.user_item_id]
        # Fallback when only user_item_id is populated: also cover any newer in-flight
        # traces started on the same chat batch (excluding explicitly dropped IDs).
        dropped_set = set(dropped_ids)
        for (k_pid, k_cid, k_uid), k_rec in list(_turn_traces.items()):
            if (
                k_pid == pid
                and k_cid == cid
                and k_uid > result.user_item_id
                and k_uid not in dropped_set
                and k_rec.get("status") == "running"
            ):
                target_uids.append(k_uid)
    else:
        target_uids = []

    target_set = set(target_uids)
    dropped_uids = [i for i in dict.fromkeys(dropped_ids) if i not in target_set]
    if not target_uids and not dropped_uids:
        return

    status = result.outcome or "completed"
    ended_iso = _now_iso()
    dur_ms = max(0, int(outcome.duration_ms)) if outcome.duration_ms is not None else None

    # Queued/held messages dropped before they ever ran always finalize as "canceled"
    # with terminal timing only (never inheriting the failed turn's error or provider metadata).
    for dropped_uid in dropped_uids:
        d_rec = _turn_traces.get((pid, cid, dropped_uid))
        if d_rec is None:
            continue
        d_rec["status"] = "canceled"
        d_rec["ended_at"] = ended_iso
        d_dur = _duration_between(d_rec.get("started_at"), ended_iso)
        if d_dur is not None:
            d_rec["duration_ms"] = d_dur

    if not target_uids:
        return

    if not is_developer_mode_enabled():
        # Finalize every already-started trace in the batch with terminal status and timing
        # only, without creating new entries or capturing payloads while Developer Mode is off.
        for target_uid in target_uids:
            rec = _turn_traces.get((pid, cid, target_uid))
            if rec is None:
                continue
            rec["status"] = status
            rec["ended_at"] = ended_iso
            if dur_ms is not None:
                rec["duration_ms"] = dur_ms
        return

    driver = result.driver
    model = result.model
    if (not driver or not model) and outcome.llm_config is not None:
        try:
            from prompt_improver_trace import extract_llm_meta

            cfg_driver, _cfg_provider, cfg_model = extract_llm_meta(outcome.llm_config)
            driver = driver or cfg_driver
            model = model or cfg_model
        except Exception:  # noqa: BLE001
            pass

    primary_uid = target_uids[0]
    for target_uid in target_uids:
        key = (pid, cid, target_uid)
        rec = _turn_traces.get(key)
        if rec is None:
            if target_uid != primary_uid:
                continue
            rec = {}
            _turn_traces[key] = rec
        else:
            _turn_traces.move_to_end(key)

        rec["status"] = status
        rec["ended_at"] = ended_iso
        if dur_ms is not None:
            rec["duration_ms"] = dur_ms
        if driver:
            rec["driver"] = driver
        if model:
            rec["model"] = model
        if result.vendor_session_id:
            rec["vendor_session_id"] = result.vendor_session_id
        rec["refused"] = bool(result.refused)
        if result.error:
            rec["error"] = _clip(result.error)
        if result.error_code:
            rec["error_code"] = result.error_code

    while len(_turn_traces) > _MAX_TURN_RECORDS:
        _turn_traces.popitem(last=False)


def _extract_tool_result_text(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    try:
        from agent_runtime.hosts import _result_text

        text = _result_text(raw)
        if text is not None:
            return text
    except Exception:  # noqa: BLE001
        pass
    return str(raw)


def _reconstruct_agent_turns(
    profile_id: str,
    chat_id: int,
    items: list[Any],
    context_by_item: dict[int, str],
    *,
    is_live: bool,
    actor_running: bool,
) -> list[dict[str, Any]]:
    """Group persisted ``tool_screen`` ChatItems into sequential turns with paired tool calls."""
    turns: list[dict[str, Any]] = []
    turns_by_user_item_id: dict[int, dict[str, Any]] = {}
    current: Optional[dict[str, Any]] = None
    tool_calls_by_id: dict[str, dict[str, Any]] = {}
    turn_idx = 0

    for item in items:
        itype = getattr(item, "item_type", None)
        item_id = getattr(item, "id", None)
        created_iso = _iso_utc(getattr(item, "created_at", None))
        if itype == "user_message":
            turn_idx += 1
            meta = _parse_json_dict(getattr(item, "item_metadata", None))
            model_text = getattr(item, "message_text", None) or ""
            user_text = meta.get("user_text") if isinstance(meta.get("user_text"), str) else model_text
            mem = _turn_traces.get((profile_id, chat_id, item_id)) if isinstance(item_id, int) else None
            ctx_text = (mem.get("context_text") if mem else None) or (
                context_by_item.get(item_id) if isinstance(item_id, int) else None
            )
            current = {
                "turn_id": f"turn-{chat_id}-{item_id if item_id is not None else turn_idx}",
                "chat_id": chat_id,
                "turn_index": turn_idx,
                "user_item_id": item_id,
                "user_text": _clip(user_text),
                "model_text": _clip(model_text),
                "context_text": _clip(ctx_text),
                "status": "unknown",
                "refused": False,
                "driver": mem.get("driver") if mem else None,
                "model": mem.get("model") if mem else None,
                "vendor_session_id": mem.get("vendor_session_id") if mem else None,
                "tool_calls": [],
                "response_text": None,
                "error": None,
                "error_code": None,
                "started_at": created_iso or (mem.get("started_at") if mem else None),
                "ended_at": None,
                "duration_ms": None,
                "source": "memory+db" if mem else "db",
                "_mem": mem,
                "_replies": [],
                "_last_item_at": created_iso,
            }
            turns.append(current)
            if isinstance(item_id, int):
                turns_by_user_item_id[item_id] = current
            tool_calls_by_id = {}
        elif current is None:
            continue
        elif itype == "tool_call":
            tc_id = getattr(item, "tool_call_id", None) or f"tc-{item_id}"
            raw_args = getattr(item, "tool_args", None) or "{}"
            try:
                parsed_args = json.loads(raw_args)
            except (TypeError, ValueError):
                parsed_args = None
            tc_rec: dict[str, Any] = {
                "tool_call_id": tc_id,
                "name": getattr(item, "tool_name", None) or "tool",
                "arguments_raw": _clip(raw_args),
                "arguments": parsed_args if isinstance(parsed_args, (dict, list)) else None,
                "result": None,
                "is_error": False,
                "started_at": created_iso,
                "ended_at": None,
                "duration_ms": None,
            }
            current["tool_calls"].append(tc_rec)
            tool_calls_by_id[tc_id] = tc_rec
            if created_iso:
                current["_last_item_at"] = created_iso
        elif itype == "tool_result":
            tc_id = getattr(item, "tool_call_id", None) or ""
            res_text = _extract_tool_result_text(getattr(item, "tool_result", None))
            tool_err = getattr(item, "tool_error", None)
            is_err = bool(tool_err) or bool(res_text and res_text.startswith("Error"))
            target = tool_calls_by_id.get(tc_id)
            if target is not None:
                target["result"] = _clip(tool_err if tool_err and not res_text else res_text)
                target["is_error"] = is_err
                target["ended_at"] = created_iso
                target["duration_ms"] = _duration_between(target.get("started_at"), created_iso)
            else:
                current["tool_calls"].append({
                    "tool_call_id": tc_id or f"tr-{item_id}",
                    "name": "tool",
                    "arguments_raw": None,
                    "arguments": None,
                    "result": _clip(tool_err if tool_err and not res_text else res_text),
                    "is_error": is_err,
                    "started_at": None,
                    "ended_at": created_iso,
                    "duration_ms": None,
                })
            if created_iso:
                current["_last_item_at"] = created_iso
        elif itype == "assistant_message":
            meta = _parse_json_dict(getattr(item, "item_metadata", None))
            reply = getattr(item, "message_text", None) or ""
            if meta.get("thinking_status") and not reply.strip():
                continue
            if reply.strip():
                current["_replies"].append(reply)
            if created_iso:
                current["_last_item_at"] = created_iso
        elif itype == "error":
            err_msg = getattr(item, "message_text", None) or "Turn error"
            err_meta = _parse_json_dict(getattr(item, "item_metadata", None))
            err_src_id = err_meta.get("source_item_id")
            err_target = (
                turns_by_user_item_id.get(err_src_id)
                if isinstance(err_src_id, int)
                else None
            ) or current
            err_target["error"] = _clip(err_msg)
            err_target["status"] = "error"
            if isinstance(err_meta.get("code"), str) and not err_target.get("error_code"):
                err_target["error_code"] = err_meta["code"]
            if created_iso:
                err_target["_last_item_at"] = created_iso

    last_index = len(turns) - 1
    for idx, turn in enumerate(turns):
        mem = turn.pop("_mem", None)
        replies = turn.pop("_replies", [])
        last_item_at = turn.pop("_last_item_at", None)
        if replies:
            turn["response_text"] = _clip("\n\n".join(replies))

        is_latest = idx == last_index
        if mem:
            mem_status = mem.get("status")
            if mem_status in ("completed", "error", "canceled"):
                turn["status"] = mem_status
            elif mem_status == "running" and is_live and is_latest:
                turn["status"] = "running"
            if mem.get("refused"):
                turn["refused"] = True
            if mem.get("error") and not turn["error"]:
                turn["error"] = mem["error"]
            if mem.get("error_code") and not turn["error_code"]:
                turn["error_code"] = mem["error_code"]
            if mem.get("ended_at"):
                turn["ended_at"] = mem["ended_at"]
            if mem.get("duration_ms") is not None:
                turn["duration_ms"] = mem["duration_ms"]

        if turn["status"] == "unknown":
            if turn["error"]:
                turn["status"] = "error"
            elif is_live and actor_running and is_latest:
                turn["status"] = "running"
            elif turn["response_text"] is not None or turn["tool_calls"]:
                turn["status"] = "completed"

        if turn["ended_at"] is None and turn["status"] != "running" and last_item_at:
            turn["ended_at"] = last_item_at
        if turn["duration_ms"] is None and turn["started_at"] and turn["ended_at"]:
            turn["duration_ms"] = _duration_between(turn["started_at"], turn["ended_at"])

    return turns


async def inspect_scope(
    scope_key: str,
    *,
    profile_id: Optional[str] = None,
    limit_sessions: int = 20,
) -> dict[str, Any]:
    """Strictly read-only inspection of ToolView Agent (``tool_screen``) sessions, turns, and tool calls."""
    cleaned = normalize_scope_key(scope_key)
    pid = _profile(profile_id)
    if not cleaned:
        return {
            "scope_key": "",
            "profile_id": pid,
            "system_prompt": system_prompt(),
            "live_session_id": None,
            "live_chat_id": None,
            "sessions": [],
        }

    limit = max(1, min(int(limit_sessions), 50))
    chats: list[Any] = []
    rs_by_chat: dict[int, list[dict[str, Any]]] = {}
    items_by_chat: dict[int, list[Any]] = {}
    context_by_chat_item: dict[tuple[int, int], str] = {}

    try:
        from sqlalchemy import select
        from database import Chat, ChatItem, RuntimeInput, RuntimeSession
        from database_registry import get_database_registry

        db = get_database_registry().get_database(pid)
        async with db.async_session_maker() as db_session:
            chats = list((await db_session.execute(
                select(Chat)
                .where(Chat.scope_kind == KIND, Chat.scope_key == cleaned)
                .order_by(Chat.id.desc())
                .limit(limit)
            )).scalars().all())
            chat_ids = [c.id for c in chats]
            if chat_ids:
                rs_rows = (await db_session.execute(
                    select(RuntimeSession)
                    .where(RuntimeSession.chat_id.in_(chat_ids))
                    .order_by(RuntimeSession.id.asc())
                )).scalars().all()
                for rs in rs_rows:
                    rs_by_chat.setdefault(rs.chat_id, []).append({
                        "id": rs.id,
                        "driver": rs.driver,
                        "model": rs.model,
                        "vendor_session_id": rs.vendor_session_id,
                        "state": rs.state,
                        "created_at": _iso_utc(rs.created_at),
                        "updated_at": _iso_utc(rs.updated_at),
                    })
                item_rows = (await db_session.execute(
                    select(ChatItem)
                    .where(
                        ChatItem.chat_id.in_(chat_ids),
                        ChatItem.item_type.in_(("user_message", "assistant_message", "tool_call", "tool_result", "error")),
                    )
                    .order_by(ChatItem.id.asc())
                )).scalars().all()
                floors = {c.id: scoped.history_floor(c) for c in chats}
                for item in item_rows:
                    if item.id > floors.get(item.chat_id, 0):
                        items_by_chat.setdefault(item.chat_id, []).append(item)

                input_rows = (await db_session.execute(
                    select(RuntimeInput)
                    .where(
                        RuntimeInput.chat_id.in_(chat_ids),
                        RuntimeInput.source_item_id.is_not(None),
                    )
                    .order_by(RuntimeInput.id.asc())
                )).scalars().all()
                for row in input_rows:
                    payload = _parse_json_dict(getattr(row, "payload", None))
                    state_ctx = payload.get("context")
                    if isinstance(state_ctx, dict) and state_ctx and isinstance(row.source_item_id, int):
                        try:
                            context_by_chat_item[(row.chat_id, row.source_item_id)] = editor_context(state_ctx)
                        except Exception:  # noqa: BLE001
                            pass
    except Exception:  # noqa: BLE001 - graceful empty fallback if DB unavailable
        chats = []

    from agent_runtime.actor import actors

    sessions_out: list[dict[str, Any]] = []
    live_chat_id: Optional[int] = None

    for chat in chats:
        cid = chat.id
        is_live = chat.deleted_at is None
        if is_live and live_chat_id is None:
            live_chat_id = cid
        found_actor = actors.existing(pid, cid)
        actor_running = bool(found_actor and found_actor.running)
        ctx_map = {item_id: ctx for (c_id, item_id), ctx in context_by_chat_item.items() if c_id == cid}
        turns = _reconstruct_agent_turns(
            pid,
            cid,
            items_by_chat.get(cid, []),
            ctx_map,
            is_live=is_live,
            actor_running=actor_running,
        )
        runtime_sessions = rs_by_chat.get(cid, [])

        driver: Optional[str] = None
        model: Optional[str] = chat.model_slug
        for rs in reversed(runtime_sessions):
            if not driver and rs.get("driver"):
                driver = rs["driver"]
            if not model and rs.get("model"):
                model = rs["model"]
        for t in reversed(turns):
            if not driver and t.get("driver"):
                driver = t["driver"]
            if not model and t.get("model"):
                model = t["model"]

        turn_count = len(turns)
        tool_call_count = sum(len(t.get("tool_calls") or ()) for t in turns)
        error_count = sum(1 for t in turns if t.get("status") in ("error", "timeout"))
        running_count = sum(1 for t in turns if t.get("status") == "running")

        sessions_out.append({
            "chat_id": cid,
            "session_id": f"chat:{cid}",
            "status": "live" if is_live else "ended",
            "created_at": _iso_utc(chat.created_at),
            "updated_at": _iso_utc(chat.updated_at),
            "touched_at": _iso_utc(chat.scope_touched_at),
            "ended_at": _iso_utc(chat.deleted_at),
            "project_id": chat.project_id,
            "driver": driver,
            "model": model,
            "turn_count": turn_count,
            "tool_call_count": tool_call_count,
            "error_count": error_count,
            "running_count": running_count,
            "runtime_sessions": runtime_sessions,
            "turns": turns,
        })

    sessions_out.sort(key=lambda s: (
        0 if s["status"] == "live" else 1,
        -(s["chat_id"] if isinstance(s["chat_id"], int) else -1),
    ))

    return {
        "scope_key": cleaned,
        "profile_id": pid,
        "system_prompt": system_prompt(),
        "live_session_id": f"chat:{live_chat_id}" if live_chat_id is not None else None,
        "live_chat_id": live_chat_id,
        "sessions": sessions_out,
    }


def reset_trace() -> None:
    """Tests: clear in-memory ToolView Agent turn traces."""
    _turn_traces.clear()


def _report(outcome: scoped.TurnOutcome) -> None:
    """One ``prompt_agent_step`` per turn (the event and properties the old per-step loop sent).

    A turn the user stopped isn't reported (the old loop had no such outcome).
    ``errorType`` stays in the closed agent list.
    """
    from telemetry import get_telemetry_client
    from telemetry_props import AGENT_ERROR_TYPES, llm_config_fields

    record_turn_outcome(outcome)

    result = outcome.result
    if result.outcome == "canceled":
        return
    props = {**llm_config_fields(outcome.llm_config), "durationMs": outcome.duration_ms}
    if result.outcome == "error":
        code = {"plan_limit": "quota_exceeded", "signed_out": "llm_not_configured"}.get(
            result.error_code or "", result.error_code)
        props["status"] = "failed"
        props["errorType"] = code if code in AGENT_ERROR_TYPES else "other"
    elif result.refused:
        props["status"] = "failed"
        props["errorType"] = "refusal"
    else:
        props["status"] = "completed"
    get_telemetry_client().track("prompt_agent_step", props, category="prompt_agent")


def _kind() -> scoped.Kind:
    from prompt_agent_tools import READ_ONLY_TOOLS, TOOL_SCHEMAS

    return scoped.Kind(
        name=KIND, role="tool_assistant", system_prompt=system_prompt, client_tools=tuple(TOOL_SCHEMAS),
        read_only=READ_ONLY_TOOLS, context=editor_context, seed=SEED, thinking=False, max_steps=MAX_STEPS,
        correlation="prompt-agent", on_turn=_report,
    )


scoped.register(_kind())
