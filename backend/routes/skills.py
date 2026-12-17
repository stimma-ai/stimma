"""Profile-local skill library and optimistic, whole-folder edits."""

from __future__ import annotations

import asyncio
import base64
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

import skill_workspace as ws
from core.dependencies import get_db_session
from core.profile_context import get_current_profile
from database import Chat, ChatItem

router = APIRouter(prefix="/api/skills", tags=["skills"])


@router.get("")
def library():
    from agent.v2 import stimpacks as sp

    profile = get_current_profile()
    skills = ws.catalog(profile)
    active = {s.qualified_name for s in sp.list_skills(profile)}
    copies = ws.settings(profile).get("copies", {})

    def original_updated(s):
        if not s.is_local or s.qualified_name not in copies:
            return False
        original = next(
            (t for t in skills if t.slug == s.slug and not t.is_local), None
        )
        if original is None:
            return False
        current = ws.original_version(original)
        return current is not None and current != copies[s.qualified_name]

    def edited(s):
        try:
            return s.dir_path.stat().st_mtime
        except OSError:
            return None

    return [
        dict(
            key=s.qualified_name,
            name=s.display_name,
            description=s.description,
            personal=s.is_local,
            pack=s.pack_display_name,
            enabled=s.qualified_name in active,
            testable=s.environments.chat,
            edited=edited(s),
            original_updated=original_updated(s),
            files_path=s.dir_path.relative_to(
                sp.get_user_stimpacks_dir(profile)
            ).as_posix()
            if s.is_local
            and s.dir_path.is_relative_to(sp.get_user_stimpacks_dir(profile))
            else None,
            other=next(
                (
                    t.qualified_name
                    for t in skills
                    if t.slug == s.slug and s.is_local != t.is_local
                ),
                None,
            ),
        )
        for s in skills
    ]


class NewSkill(BaseModel):
    source: str | None = None


@router.post("")
def new_skill(request: NewSkill):
    return {"key": ws.create(get_current_profile(), request.source)}


def load(profile, key, writable=False):
    skill = ws.lookup(profile, key, writable)
    tree = ws.scan(skill.dir_path)
    return skill, tree, ws.version(tree)


@router.get("/tree")
def tree_info(key: str):
    profile = get_current_profile()
    skill, tree, token = load(profile, key)
    history = ws.history(profile, key, token)
    return dict(
        version=token,
        undo=bool(history["past"]),
        redo=bool(history["future"]),
        edited=skill.dir_path.stat().st_mtime,
        files=[
            dict(path=k, folder=v is None, size=len(v or b""))
            for k, v in sorted(tree.items())
            if ws.editable(k)
        ],
    )


@router.get("/file")
def read(key: str, path: str, version: str):
    ws.valid(path)
    _, tree, token = load(get_current_profile(), key)
    ws.require(token == version, "Reload to view the latest file", 409)
    ws.require(tree.get(path) is not None, "File missing", 404)
    return Response(
        tree[path],
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


class Operation(BaseModel):
    op: Literal["write", "add", "move", "mkdir", "remove"]
    path: str
    dest: str = ""
    content: str | None = None


class Edit(BaseModel):
    key: str
    version: str
    action: Literal["edit", "undo", "redo", "enable", "disable", "delete", "keep"] = "edit"
    changes: list[Operation] = Field(default_factory=list, max_length=ws.MAX_ENTRIES)


@router.post("/edit")
def edit(request: Edit):
    profile = get_current_profile()
    key = request.key
    if request.action in ("enable", "disable"):
        ws.toggle(profile, key, request.action == "enable")
    elif request.action == "delete":
        return {"ok": True, "restore": ws.archive(profile, key, request.version)}
    elif request.action == "keep":
        ws.keep_copy(profile, key)
    else:
        _, tree, _ = load(profile, key, True)
        for op in request.changes:
            try:
                data = (
                    base64.b64decode(op.content, validate=True)
                    if op.content is not None
                    else None
                )
            except ValueError:
                raise HTTPException(400, "Invalid file data")
            ws.change(tree, op.op, op.path, op.dest, data)
        ws.commit(
            profile,
            key,
            request.version,
            tree,
            {"undo": "past", "redo": "future"}.get(request.action),
        )
    return {"ok": True}


class Restore(BaseModel):
    restore: str


@router.post("/restore")
def restore(request: Restore):
    return {"key": ws.unarchive(get_current_profile(), request.restore)}


@router.get("/chats")
async def related(key: str, session=Depends(get_db_session)):
    profile = get_current_profile()
    await asyncio.to_thread(ws.lookup, profile, key)
    links = ws.settings(profile).get("chats", {}).get(key, {})
    rows = (
        await session.execute(
            select(Chat)
            .where(Chat.id.in_([int(k) for k in links]), Chat.deleted_at.is_(None))
            .order_by(Chat.updated_at.desc())
        )
    ).scalars()
    return [
        dict(
            id=c.id,
            name=c.name or "Skill edit",
            quick=c.scope_kind == "skill_editor",
            origin=links[str(c.id)] == "created",
        )
        for c in rows
    ]


def thread_matches(chat, key):
    return (
        chat
        and not chat.deleted_at
        and chat.scope_kind == "skill_editor"
        and chat.scope_key.startswith(ws.digest(key.encode()) + ":")
    )


@router.get("/messages")
async def messages(key: str, chat_id: int, session=Depends(get_db_session)):
    ws.require(
        thread_matches(await session.get(Chat, chat_id), key),
        "Conversation unavailable",
        404,
    )
    items = (
        await session.execute(
            select(ChatItem)
            .where(
                ChatItem.chat_id == chat_id,
                ChatItem.item_type.in_(["user_message", "assistant_message", "error"]),
            )
            .order_by(ChatItem.id.desc())
            .limit(100)
        )
    ).scalars()
    return list(
        reversed(
            [
                dict(user=i.item_type == "user_message", text=i.message_text)
                for i in items
                if i.message_text
            ]
        )
    )


class Request(BaseModel):
    key: str
    chat_id: int | None = None
    version: str
    focus: str
    text: str = Field(default="", max_length=50000)
    promote: bool = False


@router.post("/conversation")
async def converse(request: Request, session=Depends(get_db_session)):
    from skill_conversation import run

    profile = get_current_profile()
    skill, tree, token = await asyncio.to_thread(load, profile, request.key, True)
    ws.require(
        request.version == token, "Skill changed. Reload before continuing.", 409
    )
    ws.require(request.focus in tree, "Select an existing file")
    scope = None
    if request.chat_id is not None:
        chat = await session.get(Chat, request.chat_id)
        ws.require(thread_matches(chat, request.key), "Conversation unavailable", 409)
        scope = chat.scope_key
        await session.rollback()
    return await run(profile, skill, scope, request, tree)
