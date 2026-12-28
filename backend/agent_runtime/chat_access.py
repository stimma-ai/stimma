"""Addressing, project boundaries and model choices for chat-to-chat tools."""
from __future__ import annotations

import json
import re

from sqlalchemy import select

from database import Asset, AssetRevision, Chat, ChatItem, MediaItem, RuntimeInput

from . import chat_tasks
from .routing import chat_route


async def source(session, chat_id):
    chat = await session.get(Chat, chat_id)
    if not chat_tasks.managed(chat):
        raise ValueError("Only an ordinary Stimma chat can use chat tools.")
    return chat


async def _referenced(session, caller, target_id):
    # An explicit @chat:123 in an original user input. Copied histories,
    # agent reports, timer text and messages relayed by a peer grant nothing.
    ref = f"@chat:{target_id}"
    rows = await session.execute(select(ChatItem.message_text, ChatItem.item_metadata)
        .join(RuntimeInput, RuntimeInput.source_item_id == ChatItem.id).where(
            RuntimeInput.chat_id == caller.id, RuntimeInput.kind.in_(("user", "steer", "followup")),
            RuntimeInput.deleted_at.is_(None), RuntimeInput.state == "consumed",
            ChatItem.chat_id == caller.id, ChatItem.item_type == "user_message",
            ChatItem.message_text.contains(ref)))
    for text, raw in rows:
        if re.search(rf"(?<!\w){ref}(?!\w)", text) and not (json.loads(raw or "{}") or {}).get("agent_from"):
            return True
    return False


async def _can_send(session, caller, target):
    """A message cannot run tools on more permissive terms in another chat."""
    from agent.v2.permissions import (
        GATED_TOOLS, _get_project_config, _load_json_config, get_permission_decision, get_stp_permission_decision,
    )

    rank = {"deny": 0, "ask": 1, "allow": 2}
    for key in GATED_TOOLS:
        if rank[await get_permission_decision(key, caller, session)] < rank[await get_permission_decision(key, target, session)]:
            return False
    # MCP tools allowed in one chat only.
    def mcp_grants(chat):
        granted = _load_json_config(chat.agent_tool_config).get("v2_permissions") or {}
        return {key for key, value in granted.items() if key.startswith("mcp:") and value == "allow"}

    if mcp_grants(target) - mcp_grants(caller):
        return False
    # Profile defaults coincide. Only per-chat or project overrides can differ.
    keys = set()
    for chat in (caller, target):
        for config in (_load_json_config(chat.agent_tool_config), await _get_project_config(session, chat)):
            for field in ("allowed_tools", "denied_tools"):
                keys.update(config.get(field) or [])
    for key in keys:
        if rank[await get_stp_permission_decision(key, caller, session)] < rank[await get_stp_permission_decision(key, target, session)]:
            return False
    return True


async def target(session, caller, target_id, *, send=False):
    if type(target_id) is not int or target_id <= 0:
        raise ValueError("Choose a target_chat_id from chat_list or an explicit chat reference.")
    if target_id == caller.id:
        raise ValueError("Choose another chat.")
    dest = await session.get(Chat, target_id)
    if not chat_tasks.managed(dest) or (caller.project_id != dest.project_id and not await _referenced(
            session, caller, target_id)):
        raise ValueError("Chat unavailable. Across projects the user must reference it with @chat:<id>.")
    if send and not await _can_send(session, caller, dest):
        raise ValueError("This chat has broader tool permissions. Ask the user to message it directly.")
    return dest


async def catalog(chat):
    from llm_resolver import _locked_out
    from routes.models import get_available_models
    from privacy_lockdown import is_local_endpoint_url, is_privacy_lockdown_enabled

    entries = (await get_available_models(chat.project_id))["models"]
    return [
        {"model": entry["slug"], "name": entry["name"], "provider": entry.get("provider_name") or entry["source"],
         "efforts": (entry.get("reasoning") or {}).get("levels") or []}
        for entry in entries
        if entry.get("available") and entry.get("supports_tools", True) and not _locked_out(entry["slug"])
        and not (entry["slug"] == "local" and is_privacy_lockdown_enabled()
                 and not is_local_endpoint_url(entry.get("endpoint_url") or ""))
    ]


async def choose(session, chat, model, effort):
    route = await chat_route(session, chat)
    if not route:
        raise ValueError("No model available.")
    slug = model or route.model_slug
    if model or effort:
        choices = await catalog(chat)
        entry = next((m for m in choices if m["model"] == slug), None)
        if not entry:
            raise ValueError("Model unavailable. Use an exact model from agent_capabilities.")
        if effort and effort not in entry["efforts"]:
            raise ValueError(f"Choose a supported effort for {slug}: {entry['efforts']}.")
    return slug, effort or (route.effort if slug == route.model_slug else None)


async def references(session, media_ids, asset_ids):
    for ids in (media_ids, asset_ids):
        if ids is not None and (not isinstance(ids, list) or any(type(i) is not int or i <= 0 for i in ids)):
            raise ValueError("Media and asset IDs must be lists of positive integers.")
    mids = list(media_ids or [])
    if asset_ids:
        rows = await session.execute(select(Asset.id, AssetRevision.primary_media_id)
            .join(AssetRevision, Asset.current_revision_id == AssetRevision.id).where(
                Asset.id.in_(asset_ids), Asset.deleted_at.is_(None), Asset.state == "active",
                AssetRevision.deleted_at.is_(None)))
        by_asset = dict(rows.all())
        for aid in asset_ids:
            if not by_asset.get(aid):
                raise ValueError(f"Asset {aid} has no available media.")
            mids.append(by_asset[aid])
    if mids:
        live = set(await session.scalars(select(MediaItem.id).where(
            MediaItem.id.in_(mids), MediaItem.deleted_at.is_(None), MediaItem.deletion_pending_at.is_(None),
            MediaItem.ephemeral_run_id.is_(None), MediaItem.file_unavailable.is_(False))))
        if live != set(mids):
            raise ValueError("A media reference is unavailable.")
    return list(dict.fromkeys(mids))


def brief(chat):
    from .chats import is_running
    return {"chat_id": chat.id, "name": chat.name, "parent_chat_id": chat.parent_chat_id,
            "model": chat.model_slug, "running": is_running(chat.id)}


async def read(session, caller, chat, *, after=None, before=None, limit=20, view="messages",
               item_id=None, text_offset=0):
    """Page either direction. Address an individual long item to continue its text."""
    if view not in ("messages", "activity"):
        raise ValueError("Choose messages or activity.")
    if sum(value is not None for value in (before, after, item_id)) > 1:
        raise ValueError("Choose one of before_id, after_id or item_id.")
    if text_offset < 0 or (text_offset and item_id is None):
        raise ValueError("Use text_offset with an item_id.")
    kinds = ["assistant_message", "user_message", "media_display", "error"]
    if view == "activity":
        kinds.extend(["tool_call", "tool_result", "hitl_request", "hitl_response"])
    query = select(ChatItem).where(ChatItem.chat_id == chat.id, ChatItem.item_type.in_(kinds))
    if item_id is not None:
        query = query.where(ChatItem.id == item_id)
    if before is not None:
        query = query.where(ChatItem.id < before)
    if after is not None:
        query = query.where(ChatItem.id > after)
    limit = max(1, min(limit, 50))
    rows = list(await session.scalars(query.order_by(
        ChatItem.id if after is not None else ChatItem.id.desc()).limit(limit + 1)))
    page = rows[:limit]
    if after is None:
        page.reverse()
    items = []
    for item in page:
        record = {"id": item.id, "type": item.item_type}
        text = item.message_text or item.tool_error or item.tool_result or item.tool_args
        if item.item_type in ("hitl_request", "hitl_response"):
            meta = json.loads(item.item_metadata or "{}") or {}
            text = meta.get("prompt") or meta.get("answer") or text
            if "approved" in meta:
                record["approved"] = meta["approved"]
            if meta.get("agent_from"):
                record["from_chat_id"] = meta["agent_from"]
        if text:
            text = str(text)
            end = text_offset + (16000 if item_id is not None else 4000)
            record["text"] = text[text_offset:end]
            if len(text) > end:
                record["next_text_offset"] = end
        if item.tool_name:
            record["tool"] = item.tool_name
        if item.media_id or item.media_ids:
            record["media_ids"] = chat_tasks.media_of(item)
        if item.asset_ids or item.asset_id:
            record["asset_ids"] = json.loads(item.asset_ids) if item.asset_ids else [item.asset_id]
        if item.item_type == "user_message":
            meta = json.loads(item.item_metadata or "{}") or {}
            if meta.get("agent_from"):
                record["from_chat_id"] = meta["agent_from"]
            if meta.get("agent_notice"):
                record["type"] = "agent_notice"
        items.append(record)
    result = {**brief(chat), "items": items, "more": len(rows) > limit}
    if items:
        result.update(before_id=items[0]["id"], after_id=items[-1]["id"])
    if chat.parent_chat_id:
        from database import ChatTask
        task = await session.scalar(select(ChatTask).where(
            ChatTask.chat_id == chat.id, ChatTask.deleted_at.is_(None)).order_by(ChatTask.id.desc()).limit(1))
        if task:
            result["task"] = chat_tasks.describe(task)
            await chat_tasks.acknowledge(session, task, caller.id)
    return result
