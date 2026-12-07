"""The tool screen's assistant: messages in, its chat ended (see ``prompt_assistant`` and ``agent_runtime.scoped``).

The editor claims its tab's key over the WebSocket (``claim_scoped_chat``)
before it sends; the turn's progress, its tool calls for the editor to run
and its end arrive over the WebSocket too. Stop and steer use the chat routes.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from core.logging import get_logger

router = APIRouter(prefix="/api/prompt/assistant", tags=["prompt"])
log = get_logger(__name__)


class AssistantMessageRequest(BaseModel):
    scope_key: str = Field(min_length=1, max_length=200)
    project_id: Optional[int] = None
    text: str
    # The editor's state as the user sent the message; it goes out as the turn's context.
    state_context: dict[str, Any] = {}
    # The user's hand edits since the assistant last acted: [{field, before, after}].
    screen_edits: list[dict[str, Any]] = []


class AssistantMessageResponse(BaseModel):
    chat_id: int
    item_id: int


class AssistantKeyRequest(BaseModel):
    scope_key: str = Field(min_length=1, max_length=200)


STILL_RUNNING = {"code": "still_running",
                 "message": "The assistant is still stopping. Try again in a moment."}


def _profile() -> str:
    from core.profile_context import get_current_profile
    return get_current_profile()


@router.post("/messages", response_model=AssistantMessageResponse)
async def send_message(request: AssistantMessageRequest) -> AssistantMessageResponse:
    """The user's message to the assistant of this tab: opens its chat on the first message.

    409 ``no_owner`` when no open editor has claimed the key (the turn would
    have nothing to run its tools in).
    """
    from agent_runtime import scoped
    from agent_runtime.actor import actors
    from prompt_assistant import KIND, record_turn_start, render_screen_edits

    text = request.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail={"code": "empty", "message": "Type a message first."})
    profile_id = _profile()
    if scoped.owner(profile_id, KIND, request.scope_key) is None:
        raise HTTPException(status_code=409, detail={"code": "no_owner", "message": scoped.NO_OWNER_TEXT})
    try:
        chat_id = await scoped.open_chat(profile_id, KIND, request.scope_key, project_id=request.project_id)
    except scoped.StillRunning:
        raise HTTPException(status_code=409, detail=STILL_RUNNING) from None
    rendered_model_text = render_screen_edits(text, request.screen_edits)
    item, _input_id = await scoped.post_message(
        profile_id, chat_id, text, model_text=rendered_model_text,
        context=request.state_context)
    record_turn_start(
        profile_id,
        chat_id,
        item.id,
        user_text=text,
        model_text=rendered_model_text,
        state_context=request.state_context,
    )
    actors.get(profile_id, chat_id).signal()
    return AssistantMessageResponse(chat_id=chat_id, item_id=item.id)


@router.get("/chat")
async def get_chat(scope_key: str) -> dict:
    """The tab's live chat, if it has one, and whether a turn is running in it."""
    from agent_runtime import scoped
    from agent_runtime.actor import actors
    from prompt_assistant import KIND

    profile_id = _profile()
    chat_id = await scoped.chat_for(profile_id, KIND, scope_key)
    found = actors.existing(profile_id, chat_id) if chat_id is not None else None
    return {"chat_id": chat_id, "running": bool(found and found.running)}


@router.get("/trace")
async def get_trace(
    scope_key: str = Query(..., min_length=1, max_length=256),
    limit_sessions: int = Query(20, ge=1, le=50),
) -> dict:
    """Developer Mode read-only trace of ToolView Agent sessions, turns, and tool calls for this tab."""
    from prompt_assistant import inspect_scope, normalize_scope_key
    from prompt_improver_trace import require_developer_mode

    require_developer_mode()
    cleaned = normalize_scope_key(scope_key)
    if not cleaned:
        raise HTTPException(status_code=400, detail={"code": "empty_scope", "message": "scope_key is required."})
    return await inspect_scope(cleaned, profile_id=_profile(), limit_sessions=limit_sessions)


@router.post("/end")
async def end_chat(request: AssistantKeyRequest) -> dict:
    """The tab's conversation is over (/clear, the prompt emptied by hand, the tab closed): its chat ends.

    ``{"ended": false}`` when the tab had no live chat (nothing to end). 409 ``still_running`` when its
    turn didn't stop, so the chat is still live: don't send the next message as a new conversation yet.
    """
    from agent_runtime import scoped
    from prompt_assistant import KIND

    try:
        return {"ended": await scoped.end_key(_profile(), KIND, request.scope_key)}
    except scoped.StillRunning:
        raise HTTPException(status_code=409, detail=STILL_RUNNING) from None
