"""The admission barrier: every tool call for a chat passes here before it runs.

Under one lock per chat:

- A fenced chat (Stop, or a pause about to interrupt the turn) refuses new
  calls, so nothing new starts between the decision and the interrupt.
- An open pause refuses new calls with "paused for the user"; the refused
  calls are recorded (``runtime_jobs`` state ``refused``) and listed when the
  answer starts the next turn.
- A call that needs the user (``ask_user``, or one that needs permission)
  records the pause and its card in one transaction and fences the chat.
  Siblings already running are asked to move to the background.

Approvals bind to the exact arguments (``args_hash``) and are claimed once.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlalchemy import func, or_, select

from core.logging import get_logger

from .ledger import args_hash

log = get_logger(__name__)

PAUSED_TEXT = ("Not run: this chat is waiting for the user to answer. If the call is still needed after "
               "they answer, issue it again.")
STOPPED_TEXT = "Not run: the user stopped this turn."
ASK_TEXT = ("The question is shown to the user. Stop here and end your turn; their answer arrives as the "
            "next message.")
PERMISSION_TEXT = ("This call needs the user's permission, and the request is shown to them. Stop here and end "
                   "your turn; if they approve, the call runs exactly as issued and its result arrives as the "
                   "next message.")


@dataclass
class Gate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    fenced: bool = False
    reason: str = ""
    # Pauses recorded this turn, by tool_use_id: the actor interrupts once each has committed.
    paused: set[str] = field(default_factory=set)
    # A delegated task's calls waiting on their card in place, by tool_use_id: a retry of
    # the same call joins the wait (see ``dispatch``) instead of putting up a second card.
    asking: dict = field(default_factory=dict)


_gates: dict[tuple[str, int], Gate] = {}


def gate(chat_key: tuple[str, int]) -> Gate:
    return _gates.setdefault(chat_key, Gate())


def fence(chat_key: tuple[str, int], reason: str) -> None:
    g = gate(chat_key)
    g.fenced = True
    g.reason = reason


def forget(chat_key: tuple[str, int]) -> None:
    """The chat is gone: its gate goes too, so nothing (a Stop fence) outlives it."""
    _gates.pop(chat_key, None)


def reopen(chat_key: tuple[str, int]) -> None:
    """A new turn starts: admission opens again (an open pause still refuses)."""
    g = gate(chat_key)
    g.fenced = False
    g.reason = ""
    g.paused.clear()


async def open_pause(session, chat_id: int):
    from database import RuntimePause
    return (await session.execute(
        select(RuntimePause).where(RuntimePause.chat_id == chat_id, RuntimePause.state == "open",
                                   RuntimePause.deleted_at.is_(None)).order_by(RuntimePause.id.desc()).limit(1)
    )).scalar_one_or_none()


async def pause_card_id(session, chat_id: int, tool_use_id: str) -> Optional[int]:
    """A permission request from detached code may be newer than this pause."""
    from database import ChatItem

    raw = ChatItem.item_metadata
    return await session.scalar(select(ChatItem.id).where(
        ChatItem.chat_id == chat_id, ChatItem.item_type == "hitl_request",
        func.json_extract(func.iif(func.json_valid(raw), raw, "{}"), "$.tool_call_id") == tool_use_id
    ).order_by(ChatItem.id.desc()).limit(1))


async def close_deleted(session, chat_id: int, items: list) -> Optional[int]:
    """The chat's open pause ends when its card is among ``items``, which are being deleted."""
    pause = await open_pause(session, chat_id)
    if pause is None:
        return
    for item in items:
        if item.item_type == "hitl_request" and pause.tool_use_id:
            try:
                card = json.loads(item.item_metadata or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(card, dict) and card.get("tool_call_id") == pause.tool_use_id:
                pause.resolve()
                return pause.id


async def _ask_card(session, chat, tool_use_id: str, args: dict, workspace_dir: Optional[str]) -> dict:
    from agent.hitl import HumanActionRequest
    from agent.v2.service import _resolve_ask_option_media
    from agent.v2.workspace import get_project_workspace

    project_dir = get_project_workspace(chat.project_id)
    project_dir = str(project_dir) if project_dir else None
    options = await _resolve_ask_option_media(args.get("options"), workspace_dir, session, chat.id, project_dir)
    questions = args.get("questions")
    if questions:
        questions = [
            {**q, "options": await _resolve_ask_option_media(q.get("options"), workspace_dir, session, chat.id,
                                                             project_dir)} if isinstance(q, dict) else q
            for q in questions
        ]
    return HumanActionRequest(
        type="ask_user", prompt=args.get("question", ""), ask_options=options, ask_questions=questions,
        ask_question_index=args.get("question_index"), ask_question_total=args.get("question_total"),
        ask_question_plan=args.get("question_plan"), node_id=tool_use_id, tool_call_id=tool_use_id,
    ).to_dict()


def permission_request(name: str, args: dict, tool_use_id: str):
    """The permission card for one call: every path that asks (the chat's calls, a delegated task's) builds it here.

    ``args`` are the call's arguments as they will run
    (``tool_calls.normalize_tool_args``). The card shows those and nothing the
    model made up about itself: keys starting with ``_`` are the server's
    (display name, provider, the tool's name ``_v2_tool_name`` the card picks
    its layout by), so the model's own are dropped.
    """
    from agent.hitl import HumanActionRequest
    from agent.v2.service import _build_tool_prompt

    shown = {k: v for k, v in args.items() if not str(k).startswith("_")}
    shown["_v2_tool_name"] = name
    if name == "call_tool" and isinstance(args.get("tool_id"), str) and args["tool_id"]:
        try:
            from agent.v2.permissions import can_allow_whole_provider
            from agent.v2.tools.call_tool import _resolve_effective_task_type
            from providers.registry import ProviderRegistry
            found = ProviderRegistry().get_tool(args["tool_id"])
            if found:
                provider, descriptor = found
                parameters = args.get("parameters") or {}
                shown.update({
                    "_display_name": descriptor.name, "_provider_name": provider.provider_name,
                    "_provider_id": provider.provider_id,
                    "_provider_grantable": can_allow_whole_provider(provider.provider_id),
                    "_task_type": (_resolve_effective_task_type(descriptor, parameters)
                                   if isinstance(parameters, dict) else None),
                })
        except Exception:
            pass
    if name == "mcp":
        from mcp_client.service import display
        shown.update(display(args))
    return HumanActionRequest(
        type="v2_tool_permission", prompt=_build_tool_prompt(name, shown), node_id=tool_use_id,
        tool_call_id=tool_use_id, v2_tool_args=shown,
    )


def _permission_card(name: str, args: dict, tool_use_id: str) -> dict:
    return permission_request(name, args, tool_use_id).to_dict()


async def _already_shown(session, chat_id: int, content: str) -> bool:
    """Whether the agent's message right above already has all of ``content``, whatever its Markdown."""
    from database import ChatItem

    def plain(text: str) -> str:
        words = "".join(c for c in text if c not in "*_#>`\"“”").split()
        return f" {' '.join(words)} "

    latest = (await session.execute(
        select(ChatItem.item_type, ChatItem.message_text).where(
            ChatItem.chat_id == chat_id, ChatItem.item_type.in_(("assistant_message", "user_message", "hitl_response")),
            ChatItem.parent_item_id.is_(None),  # a delegated task's messages aren't in the chat itself
            or_(ChatItem.item_type == "hitl_response", func.coalesce(ChatItem.message_text, "") != ""))
        .order_by(ChatItem.id.desc()).limit(1))).first()
    return latest is not None and latest[0] == "assistant_message" and plain(content) in plain(latest[1])


async def record_pause(session, ws_manager, chat, *, kind: str, tool_use_id: str, name: str, args: dict,
                       workspace_dir: Optional[str], generation: int):
    """Record a pause and its card, and the call's job row, in one transaction. Returns (pause, item)."""
    from database import ChatItem, RuntimePause

    from .ledger import Ledger, Receipt

    card = (await _ask_card(session, chat, tool_use_id, args, workspace_dir) if kind == "ask_user"
            else _permission_card(name, args, tool_use_id))
    pause = RuntimePause(chat_id=chat.id, kind=kind, tool_use_id=tool_use_id, tool_name=name,
                         args_json=json.dumps(args, default=str), args_hash=args_hash(name, args), state="open")
    item = ChatItem(chat_id=chat.id, item_type="hitl_request", item_metadata=json.dumps(card))
    # What the question is about shows as a message of its own above it, and stays there once answered.
    content = args.get("content") if kind == "ask_user" else None
    content = content.strip() if isinstance(content, str) else ""
    job = Ledger.new_row(chat.id, generation, tool_use_id, name, args, state="paused")
    job.args_json = "{}"  # Only the open pause needs the arguments.
    job.receipt = Receipt.text(ASK_TEXT if kind == "ask_user" else PERMISSION_TEXT).to_json()
    added = [pause, item, job]
    if kind == "ask_user":
        # The question shows as a call; its answer becomes the call's result.
        added.insert(0, ChatItem(chat_id=chat.id, item_type="tool_call", tool_name=name, tool_call_id=tool_use_id,
                                 tool_args=json.dumps(args)))
        if content and not await _already_shown(session, chat.id, content):
            # For the user only: the model has it in the call's arguments (see conversation._items_to_messages).
            added.insert(0, ChatItem(chat_id=chat.id, item_type="assistant_message", message_text=content,
                                     item_metadata=json.dumps({"shown_for_call": tool_use_id})))
    session.add_all(added)
    await session.commit()
    for added_item in added:
        if isinstance(added_item, ChatItem):
            await ws_manager.broadcast("chat_item_created", {"chat_id": chat.id, "item": added_item.to_dict()})
    return pause, item


async def record_refusal(session, chat_id: int, *, generation: int, tool_use_id: str, name: str, args: dict,
                         text: str) -> None:
    from .ledger import Ledger, Receipt

    job = Ledger.new_row(chat_id, generation, tool_use_id, name, args, state="refused")
    job.receipt = Receipt.text(text, is_error=True).to_json()
    job.settled_at = datetime.utcnow()
    session.add(job)
    await session.commit()


async def refused_since(session, chat_id: int, since) -> list:
    from database import RuntimeJob
    return list((await session.execute(
        select(RuntimeJob).where(RuntimeJob.chat_id == chat_id, RuntimeJob.state == "refused",
                                 RuntimeJob.started_at >= since, RuntimeJob.deleted_at.is_(None))
        .order_by(RuntimeJob.id)
    )).scalars().all())
