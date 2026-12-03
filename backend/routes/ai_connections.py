"""Plan connections: Claude, ChatGPT and Antigravity.

See ``ai_connections/base.py`` for the HTTP shape. Providers are imported on
first use, so one connection's module failing never breaks the others.
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from ai_connections import get_provider, programs, sessions
from ai_connections.base import KINDS, Status
from core.logging import get_logger

router = APIRouter(prefix="/api/ai/connections", tags=["ai-connections"])
log = get_logger(__name__)

STATUS_TIMEOUT = 20.0
TERMINAL_CLOSED = 4404


class InputBody(BaseModel):
    text: str = Field(max_length=8192)


def _provider(kind: str):
    if kind not in KINDS:
        raise HTTPException(404, "Unknown connection")
    try:
        return get_provider(kind)  # type: ignore[arg-type]
    except (ImportError, AttributeError):
        log.warning("plan connection unavailable", kind=kind, exc_info=True)
        raise HTTPException(503, "This connection isn't available yet.")


def _entry(session_id: str) -> sessions.Entry:
    entry = sessions.get(session_id)
    if entry is None:
        raise HTTPException(404, "Unknown sign-in")
    return entry


async def _status(kind: str) -> dict:
    try:
        provider = get_provider(kind)  # type: ignore[arg-type]
    except (ImportError, AttributeError):
        return Status(kind=kind, state="error", error="This connection isn't available yet.").to_dict()  # type: ignore[arg-type]
    try:
        status = await asyncio.wait_for(provider.status(), STATUS_TIMEOUT)
    except Exception:
        log.warning("plan connection status failed", kind=kind, exc_info=True)
        return Status(kind=kind, state="error", error="Couldn't check this connection.").to_dict()  # type: ignore[arg-type]
    return status.to_dict()


@router.get("")
@router.get("/")
async def list_connections():
    results = await asyncio.gather(*(_status(kind) for kind in KINDS))
    return {"headless": programs.headless(), "connections": dict(zip(KINDS, results))}


@router.get("/sessions/{session_id}")
async def get_session(session_id: str):
    return _entry(session_id).session.to_dict()


@router.post("/sessions/{session_id}/input")
async def session_input(session_id: str, body: InputBody):
    entry = _entry(session_id)
    session = await _provider(entry.session.kind).submit_input(entry.session, body.text)
    return session.to_dict()


@router.post("/sessions/{session_id}/cancel")
async def cancel_session(session_id: str):
    entry = _entry(session_id)
    session = await _provider(entry.session.kind).cancel(entry.session)
    return session.to_dict()


@router.websocket("/sessions/{session_id}/terminal")
async def session_terminal(websocket: WebSocket, session_id: str):
    """Raw terminal bytes both ways. A text frame ``{"resize": [cols, rows]}`` resizes it."""
    await websocket.accept()
    entry = sessions.get(session_id)
    terminal = entry.terminal if entry else None
    if terminal is None:
        await websocket.close(code=TERMINAL_CLOSED, reason="No terminal for this sign-in")
        return
    queue = terminal.subscribe()

    async def to_browser():
        history = terminal.output
        if history:
            await websocket.send_bytes(history)
        while True:
            chunk = await queue.get()
            if chunk is None:
                return
            await websocket.send_bytes(chunk)

    async def from_browser():
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return
            data = message.get("bytes")
            text = message.get("text")
            if text is not None:
                resize = _resize(text)
                if resize:
                    terminal.resize(*resize)
                    continue
                data = text.encode()
            if data:
                terminal.write(data)

    sender = asyncio.create_task(to_browser())
    receiver = asyncio.create_task(from_browser())
    try:
        await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
    except WebSocketDisconnect:
        pass
    finally:
        sender.cancel()
        receiver.cancel()
        terminal.unsubscribe(queue)
        try:
            await websocket.close()
        except RuntimeError:
            pass


def _resize(text: str):
    if not text.startswith("{"):
        return None
    try:
        msg = json.loads(text)
        cols, rows = msg["resize"]
        return int(cols), int(rows)
    except (ValueError, KeyError, TypeError):
        return None


@router.get("/{kind}/models")
async def list_models(kind: str):
    provider = _provider(kind)
    models = await provider.list_models()
    return {"models": [m.to_dict() for m in models]}


@router.post("/{kind}/connect")
async def connect(kind: str):
    provider = _provider(kind)
    session = await provider.connect(headless=programs.headless())
    sessions.register(session)
    return session.to_dict()


@router.post("/{kind}/sign-out")
async def sign_out(kind: str):
    provider = _provider(kind)
    status = await provider.sign_out()
    return status.to_dict()
