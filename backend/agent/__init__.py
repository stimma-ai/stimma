# Agent system - visual media copilot
import asyncio

from .context import WorkingContext, MediaRef, ToolOutput
from .hitl import HumanActionRequest, HumanActionRequired


async def run_agent(chat, user_message, session, ws_manager, selected_media_ids=None, max_turns=None, force_plan=False, artifact_context=None):
    """Run the agent (v2 agentic loop).

    ``max_turns=None`` lets the v2 loop derive the cap from the chat
    (``_max_turns_for_chat``).
    A hardcoded default here shadows that intent — passing any value makes
    the v2 ``if max_turns is None`` fall-through dead — so leave it None.
    """
    from agent_runtime import chats as runtime_chats
    if await runtime_chats.is_runtime_chat(session, chat):
        # The chat's actor owns its turns, whoever starts them (an outside
        # assistant here). This waits for the turn. A canceled wait never stops
        # the turn by itself: the outside job runner stops it when its caller
        # canceled the job or lost access, and leaves it running when the
        # desktop took the chat over.
        await runtime_chats.start_outside_turn(session, chat, media_ids=selected_media_ids,
                                               artifact_context=artifact_context)
        return
    from .v2 import run_agent as _v2_run_agent
    await _v2_run_agent(chat, user_message, session, ws_manager, selected_media_ids, max_turns, force_plan, artifact_context=artifact_context)


async def abort_plan(chat, session, ws_manager, stop_marker=False, keep_generating=None):
    """Interrupt agent execution.

    keep_generating=True moves a running run_code to the background first, so
    its generations carry on after the turn stops.
    """
    from .v2 import interrupt_execution as _v2_interrupt_execution
    await _v2_interrupt_execution(chat, session, ws_manager, stop_marker=stop_marker,
                                  keep_generating=keep_generating)


async def resume_agent_after_hitl(chat, response_data, session, ws_manager, action_type=None,
                                  response_persisted=False, tool_call_id=None, wait=False):
    """Resume the agent after a human-in-the-loop action.

    action_type is the answered request's type; without it, the newest
    request decides. response_persisted: the hitl_response is already saved.
    tool_call_id: the answered request's call, which the saved resume point
    must still belong to. wait: on a runtime chat, return once the turn the
    answer starts is over (the earlier loop always runs it before returning).
    """
    import json
    from sqlalchemy import select
    from database import ChatItem

    from agent_runtime import chats as runtime_chats
    if await runtime_chats.is_runtime_chat(session, chat):
        # A pause saved by an earlier version: its answer goes to the chat's
        # actor as the next turn's input; the earlier loop never resumes.
        await _answer_legacy_pause(chat, response_data, session)
        if wait:
            # Like a runtime card's answer: the caller (an outside job) reads the turn's outcome next.
            await runtime_chats.wait_idle(chat.id)
        return

    if action_type is None:
        # Peek at the pending HITL action type to decide which handler to use
        result = await session.execute(
            select(ChatItem)
            .where(ChatItem.chat_id == chat.id)
            .where(ChatItem.item_type == "hitl_request")
            .order_by(ChatItem.created_at.desc())
            .limit(1)
        )
        hitl_item = result.scalar_one_or_none()
        if hitl_item and hitl_item.item_metadata:
            try:
                action_data = json.loads(hitl_item.item_metadata) if isinstance(hitl_item.item_metadata, str) else hitl_item.item_metadata
                action_type = action_data.get("type")
            except (json.JSONDecodeError, KeyError, AttributeError):
                pass

    if action_type == "v2_tool_permission":
        from .v2.service import resume_after_hitl
        await resume_after_hitl(chat, response_data, session, ws_manager, response_persisted=response_persisted,
                                expected_tool_call_id=tool_call_id)
    elif action_type == "ask_user":
        from .v2.service import resume_after_ask_user
        await resume_after_ask_user(chat, response_data, session, ws_manager, response_persisted=response_persisted,
                                    expected_tool_call_id=tool_call_id)


async def _answer_legacy_pause(chat, response_data, session):
    """A card an earlier version of Stimma left (its turn unwound): answered through the chat's actor.

    An approved call runs exactly as it was issued (a delegated task resumes
    from its step); a question's answer goes to the model as the next turn.
    """
    import json

    from agent_runtime import chats as runtime_chats
    from agent_runtime.answers import answer_saved_pause
    from utils.websocket import ws_manager

    try:
        settings = json.loads(chat.generation_settings or "{}")
    except (json.JSONDecodeError, TypeError):
        settings = {}
    if "answer" not in response_data and "_v2_ask_pending" not in settings and "_v2_pending" in settings:
        starts = await answer_saved_pause(session, ws_manager, chat, response_data)
        if starts:
            runtime_chats.signal(chat.id)
        elif starts is False:
            await ws_manager.broadcast("agent_stopped", {"chat_id": chat.id, "reason": "completed"})
        return
    settings.pop("_v2_pending", None)
    asked = settings.pop("_v2_ask_pending", None) or {}
    chat.generation_settings = json.dumps(settings)
    await session.commit()
    if "answer" in response_data or asked:
        text = f"The user answered your question: {response_data.get('answer') or ''}"
        await runtime_chats.continue_chat(chat.id, text=text)
