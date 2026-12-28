"""Running one agent tool call and recording it as chat items.

The one implementation of "run this tool for this chat": Stimma's own loop
(``agent/v2/service.py``) and the chat runtime's dispatch both call
:func:`execute_tool`, and both check permissions with
:func:`needs_permission`. What differs between them (how an interrupt is
noticed, how a pending steer is noticed, who hears about background work)
comes in as arguments.
"""
from __future__ import annotations

import json
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from core.logging import get_logger

log = get_logger(__name__)

# Where a tool reports unfinished work (a flow program that no longer builds),
# for a caller that can't pass ``needs_continuation_out`` itself: an in-process
# driver sets it around ``dispatch.call``, and the job's task inherits it.
continuation_flags: ContextVar[Optional[list[bool]]] = ContextVar("continuation_flags", default=None)
# Where a loaded skill's instructions go for a caller that runs the turn in
# memory (an in-process driver): it adds them to its very next request.
injected_context: ContextVar[Optional[list[str]]] = ContextVar("injected_context", default=None)


def tool_scope(chat) -> str:
    """Which tools a chat offers: the agent's, a flow chat's, or a scoped chat's kind (``hosts``)."""
    if chat is not None and getattr(chat, "scope_kind", None):
        return chat.scope_kind
    return "flow" if (chat is not None and chat.flow_id is not None) else "agent"


def parse_tool_args(raw_arguments: Optional[str]) -> dict:
    try:
        parsed = json.loads(raw_arguments) if raw_arguments else {}
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def normalize_tool_args(fn_name: str, args: dict) -> dict:
    """A call's arguments as its tool will run them.

    Every path that checks, shows or runs a call (the chat's calls, a
    delegated task's calls, Stimma's own loop) reads them through this once,
    then uses the result for all three, so the permission check and its card
    always describe what actually runs.
    """
    if fn_name == "call_tool" and isinstance(args, dict):
        from agent.v2.tools.call_tool import normalize_call_tool_args
        return normalize_call_tool_args(args)
    if fn_name == "mcp" and isinstance(args, dict):
        from mcp_client.service import normalize_args
        return normalize_args(args)
    if isinstance(args, dict):
        return _path_argument(fn_name, args)
    return args


# The names models give a tool's one file path. Stimma's tools use different ones (``read_file`` takes
# ``file_path``, ``view_image`` takes ``path``, ``create_svg`` takes ``file``), and a model often guesses the one
# it knows best, so a call that gives the path under another of these names means the one its tool takes.
PATH_ARGUMENTS = ("file_path", "path", "file", "Path", "filePath")


def _path_argument(fn_name: str, args: dict) -> dict:
    import agent.v2.tools  # noqa: F401 - registers the tools
    from agent.v2.tools_registry import get_tool

    tool = get_tool(fn_name)
    if tool is None:
        return args
    declared = [p.name for p in tool.parameters if p.name in PATH_ARGUMENTS]
    if len(declared) != 1 or args.get(declared[0]) not in (None, ""):
        return args
    given = [name for name in PATH_ARGUMENTS if name != declared[0] and name in args]
    if len(given) != 1 or not isinstance(args[given[0]], str):
        return args
    renamed = {k: v for k, v in args.items() if k != given[0]}
    renamed[declared[0]] = args[given[0]]
    return renamed


def normalize_tool_arguments(fn_name: str, raw_arguments: Optional[str]) -> Optional[str]:
    """:func:`normalize_tool_args` for a raw JSON argument string; one that isn't a JSON object stays as it is."""
    if not raw_arguments:
        return raw_arguments
    try:
        parsed = json.loads(raw_arguments)
    except (json.JSONDecodeError, TypeError):
        return raw_arguments
    if not isinstance(parsed, dict):
        return raw_arguments
    normalized = normalize_tool_args(fn_name, parsed)
    return raw_arguments if normalized == parsed else json.dumps(normalized)


async def bind_tool_arguments(fn_name: str, raw_arguments: Optional[str], chat, session: AsyncSession) -> Optional[str]:
    """A model's call, tied to what it refers to now (``mcp_client.service.bind``). Before its permission check."""
    if fn_name != "mcp":
        return raw_arguments
    from mcp_client.service import bind
    return json.dumps(await bind(session, chat, parse_tool_args(raw_arguments)))


def serialize_tool_result(fn_name: str, result_str: str) -> str:
    if isinstance(result_str, str) and result_str.startswith("Error"):
        return json.dumps({
            "tool_name": fn_name,
            "error": result_str,
            "error_summary": result_str,
        })
    return result_str


def execution_workspace_dir(chat) -> str | Path:
    """Where this chat's tool calls run: a flow chat edits its flow's directory."""
    from agent.v2.workspace import get_workspace_dir

    if chat.flow_id is not None:
        from flow_runtime import get_flow_dir
        flow_dir = get_flow_dir(chat.flow_id)
        if flow_dir.exists():
            return str(flow_dir)
    return get_workspace_dir(chat.id, chat.project_id)


async def needs_permission(
    fn_name: str,
    fn_arguments: str,
    chat,
    session: AsyncSession,
    workspace_dir: str | Path | None = None,
) -> bool:
    """Whether a call needs the user's permission (tool-level gating and generation tools).

    ``workspace_dir`` is where the call will run; the bash preflight checks
    that directory, not a default one. The arguments are read as the tool
    runs them (:func:`normalize_tool_args`), so a generation tool named
    inside ``parameters`` is checked like one named at the top level.
    """
    from agent.v2.permissions import check_permission_for_call, check_stp_permission, get_permission_decision

    fn_arguments = normalize_tool_arguments(fn_name, fn_arguments)
    if fn_name == "mcp":
        from mcp_client.service import needs_permission as mcp_needs_permission
        return await mcp_needs_permission(session, chat, parse_tool_args(fn_arguments))
    if fn_name == "bash" and await get_permission_decision("bash", chat, session) == "ask":
        from agent.v2.workspace_commands import can_run_in_workspace
        args = parse_tool_args(fn_arguments)
        if workspace_dir is None:
            workspace_dir = execution_workspace_dir(chat)
        if can_run_in_workspace(str(args.get("command", "")), workspace_dir):
            return False
    if not await check_permission_for_call(fn_name, fn_arguments, chat, session):
        return True
    if fn_name == "call_tool":
        try:
            args = json.loads(fn_arguments) if fn_arguments else {}
            stp_tool_id = args.get("tool_id", "")
            if stp_tool_id and not await check_stp_permission(stp_tool_id, chat, session):
                return True
        except (json.JSONDecodeError, TypeError):
            pass
    return False


async def shell_handler(handler, fn_name: str, kwargs: dict, chat, session: AsyncSession,
                        native_shell_approved: bool = False):
    """The handler a call runs with: a workspace command runs through workspace capabilities.

    :func:`needs_permission` lets a shell command through without asking only
    because it can run that way; it must never fall through to a real shell.
    A shell call the user approved runs natively.
    """
    if fn_name != "bash" or chat is None or native_shell_approved:
        return handler
    from agent.v2.permissions import get_permission_decision
    from agent.v2.workspace_commands import parse_workspace_command, run_workspace_command
    if (await get_permission_decision("bash", chat, session) == "ask"
            and parse_workspace_command(str(kwargs.get("command", ""))) is not None):
        return run_workspace_command
    return handler


async def execute_tool(
    fn_name: str,
    fn_arguments: str,
    tool_call_id: str,
    chat_id: int,
    workspace_dir: str,
    project_workspace_dir: str | None,
    session: AsyncSession,
    ws_manager,
    *,
    chat=None,
    call_item_id: Optional[int] = None,
    shown_media_ids: set[int] | None = None,
    enabled_stimpacks: list[str] | None = None,
    parent_turn: int = 0,
    parent_remaining: list | None = None,
    effective_model_slug: str | None = None,
    needs_continuation_out: list[bool] | None = None,
    native_shell_approved: bool = False,
    interrupt_checker: Optional[Callable[[], bool]] = None,
    has_pending_input: Optional[Callable[[], bool]] = None,
    on_background_finished: Optional[Callable[..., Awaitable[None]]] = None,
    before_result_saved: Optional[Callable[[], None]] = None,
    on_result: Optional[Callable[[AsyncSession, str], Awaitable[None]]] = None,
    passthrough: tuple[type[BaseException], ...] = (),
    extra_kwargs: Optional[dict[str, Any]] = None,
) -> str:
    """Run a tool call and save its tool_result item (and skill injections). Returns the result text.

    ``passthrough`` exceptions propagate (the caller's own control flow);
    any other exception becomes an "Error: ..." result. ``before_result_saved``
    runs between the handler and the result item (Stimma's own loop raises
    there on Stop; the runtime passes nothing, so a result is always saved).
    ``on_result(session, result)`` adds the caller's own record of the result
    to the transaction that saves the tool_result item (the runtime's
    receipt), so history and that record never disagree.
    """
    import asyncio

    from agent.hitl import HumanActionRequired
    from agent.v2.tools_registry import get_tool
    from database import ChatItem

    injected_messages: list[dict] = []
    after_result_saved: list = []
    # A flow chat must never run an agent-only tool, even one that reached the
    # model's calls through a stale schema: get_tool returns None for it.
    scope = tool_scope(chat)
    tool = get_tool(fn_name, scope=scope)
    if tool:
        try:
            kwargs = json.loads(fn_arguments) if fn_arguments else {}
            kwargs["_tool_scope"] = scope
            if shown_media_ids is not None:
                kwargs["_shown_media_ids"] = shown_media_ids
            kwargs["_effective_model_slug"] = effective_model_slug
            if fn_name == "delegate" and call_item_id is not None:
                kwargs["_parent_item_id"] = call_item_id
                kwargs["_ws_manager"] = ws_manager
                kwargs["_parent_turn"] = parent_turn
                kwargs["_parent_remaining"] = parent_remaining or []
            # run_code can move to the background: it needs to know when the user
            # is waiting to be heard, and how to report back once it finishes.
            if fn_name in ("run_code", "run_file"):
                kwargs["_ws_manager"] = ws_manager
                kwargs["_has_pending_input"] = has_pending_input or (lambda: False)
                kwargs["_on_background_finished"] = on_background_finished
                kwargs["_after_result_saved"] = after_result_saved
            if enabled_stimpacks:
                kwargs["_enabled_stimpacks"] = enabled_stimpacks
            kwargs["_injected_messages"] = injected_messages
            if needs_continuation_out is None:
                needs_continuation_out = continuation_flags.get()
            if needs_continuation_out is not None:
                kwargs["_needs_continuation_out"] = needs_continuation_out
            if extra_kwargs:
                kwargs.update(extra_kwargs)
            handler = await shell_handler(tool.handler, fn_name, kwargs, chat, session, native_shell_approved)
            result_str = await handler(
                session=session,
                chat_id=chat_id,
                workspace_dir=workspace_dir,
                project_workspace_dir=project_workspace_dir,
                project_id=chat.project_id if chat else None,
                interrupt_checker=interrupt_checker or (lambda: False),
                **kwargs,
            )
            if before_result_saved:
                before_result_saved()
        except asyncio.CancelledError:
            raise
        except HumanActionRequired:
            raise
        except passthrough:
            raise
        except Exception as e:
            log.error(f"Tool {fn_name} error: {e}")
            result_str = f"Error: {e}"
    else:
        result_str = f"Error: Unknown tool '{fn_name}'"

    if before_result_saved:
        before_result_saved()

    result_metadata: dict[str, Any] = {}
    if fn_name == "delegate" and call_item_id is not None:
        try:
            delegate_args = json.loads(fn_arguments) if fn_arguments else {}
        except (json.JSONDecodeError, TypeError):
            delegate_args = {}
        result_metadata["subagent_trace"] = {
            "task": delegate_args.get("task", ""),
            "context": delegate_args.get("context"),
            "parent_item_id": call_item_id,
        }

    result_item = ChatItem(
        chat_id=chat_id,
        item_type="tool_result",
        tool_call_id=tool_call_id,
        tool_result=serialize_tool_result(fn_name, result_str),
        item_metadata=json.dumps(result_metadata) if result_metadata else None,
    )
    session.add(result_item)
    if on_result is not None:
        await on_result(session, result_str)
    await session.commit()
    await ws_manager.broadcast("chat_item_created", {"chat_id": chat_id, "item": result_item.to_dict()})
    for hook in after_result_saved:
        hook()

    # Skill content goes in as its own items ("stimpack_injection" so existing
    # history renders).
    sink = injected_context.get()
    for inj in injected_messages:
        if sink is not None:
            sink.append(inj["content"])
        inj_item = ChatItem(
            chat_id=chat_id,
            item_type="stimpack_injection",
            message_text=inj["content"],
            item_metadata=json.dumps({
                "skill_name": inj.get("skill_name", ""),
                "skill_display_name": inj.get("skill_display_name", ""),
            }),
        )
        session.add(inj_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {"chat_id": chat_id, "item": inj_item.to_dict()})

    return result_str
