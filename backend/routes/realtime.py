"""Real-time communication routes (WebSocket and SSE)."""
import asyncio
import json
from core.logging import get_logger
from datetime import datetime
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sse_starlette.sse import EventSourceResponse

from core.profile_context import get_current_profile
from ingestion import get_ingestion
from utils.websocket import (
    PIN_REJECTED_CLOSE_CODE,
    PIN_REJECTED_REASON,
    REALTIME_PROTOCOL,
    PinRejected,
    scope_from_query,
    ws_manager,
)
from agent_state import agent_state_manager

router = APIRouter(tags=["realtime"])
log = get_logger(__name__)


@router.get("/api/progress")
async def get_progress_stream():
    """
    Server-sent events endpoint for ingestion progress, scoped to the active profile.
    """
    profile_id = get_current_profile()

    async def event_generator():
        ingestion = get_ingestion()
        while True:
            progress_data = ingestion.get_progress_dict(profile_id)
            yield {
                "event": "progress",
                "data": json.dumps(progress_data)
            }
            await asyncio.sleep(1)  # Update every second

    return EventSourceResponse(event_generator())


_SCOPE_MESSAGES = {
    "realtime_scope": "scope",
    "realtime_subscribe": "subscribe",
    "realtime_unsubscribe": "unsubscribe",
}


async def _profile_cache_epoch_fields(profile_id: str | None) -> dict:
    """Return {db_guid, deletion_epoch} for a profile so WS clients reconcile on connect."""
    if not profile_id:
        return {}
    from database_registry import get_database_registry
    from deletion_epoch import get_profile_deletion_epoch

    registry = get_database_registry()
    if not registry.has_profile(profile_id):
        return {}
    try:
        db_guid = registry.get_db_guid(profile_id)
    except Exception:
        db_guid = None
    epoch = await get_profile_deletion_epoch(profile_id)
    fields: dict = {"deletion_epoch": epoch}
    if db_guid:
        fields["db_guid"] = db_guid
    return fields


async def _handle_scope_message(websocket: WebSocket, message: dict) -> None:
    """Apply a scope message and acknowledge it with the resulting scope.

    The acknowledgement is queued behind everything broadcast before the
    change, so a client that waits for it before reading state over HTTP
    cannot miss an event for what it just subscribed to.
    """
    data = message.get("data")
    seq = data.get("seq") if isinstance(data, dict) else None
    try:
        applied = await ws_manager.apply_scope_message(websocket, _SCOPE_MESSAGES[message["event"]], data)
    except ValueError as e:
        await ws_manager.send_to(websocket, "realtime_scope_rejected", {"seq": seq, "reason": str(e)})
        return
    if applied is not None:
        epoch_fields = (
            await _profile_cache_epoch_fields(applied.get("profile_id"))
            if applied.get("authorized")
            else {}
        )
        # The acknowledgement names the profile but carries none of its data
        # unless the client is authorized for it.
        await ws_manager.send_to(
            websocket, "realtime_scope_applied", {"seq": seq, **applied, **epoch_fields}, profile_scoped=False
        )


async def _handle_scoped_claim(websocket: WebSocket, message: dict) -> None:
    """``claim_scoped_chat`` / ``release_scoped_chat`` ``{kind, scope_key, profile_id?}``.

    The profile is the one named, else the socket's realtime profile; the
    socket must be allowed that profile's events. Answers
    ``scoped_chat_claimed {kind, scope_key, chat_id}`` (``chat_id`` null until
    the first message opens it) or ``scoped_chat_released``; an owner replaced
    by another socket's claim is told ``scoped_chat_released`` with
    ``reason: "claimed_elsewhere"``. ``scoped_chat_error {kind, scope_key, code}``
    when the claim can't be taken.
    """
    from agent_runtime import scoped

    data = message.get("data") or {}
    kind, scope_key = data.get("kind"), data.get("scope_key")
    client = ws_manager.client_for(websocket)
    profile_id = data.get("profile_id") or (
        client.scope.profile_id if client is not None and client.scope is not None else None)
    reply = {"kind": kind, "scope_key": scope_key}
    if not isinstance(kind, str) or not isinstance(scope_key, str) or not scope_key or len(scope_key) > 200 \
            or scoped.kind(kind) is None:
        await ws_manager.send_to(websocket, "scoped_chat_error", {**reply, "code": "unknown"}, profile_scoped=False)
        return
    if not isinstance(profile_id, str) or client is None or not client.authorized_for(
            profile_id, ws_manager.required_pin_hash(profile_id)):
        await ws_manager.send_to(websocket, "scoped_chat_error", {**reply, "code": "not_allowed"},
                                 profile_scoped=False)
        return
    if message.get("event") == "release_scoped_chat":
        await scoped.release_owner(profile_id, kind, scope_key, websocket)
        await ws_manager.send_to(websocket, "scoped_chat_released", {**reply, "profile_id": profile_id})
        return
    replaced = scoped.claim(profile_id, kind, scope_key, websocket)
    if replaced is not None:
        await ws_manager.send_to(replaced.websocket, "scoped_chat_released",
                                 {**reply, "profile_id": profile_id, "reason": "claimed_elsewhere"})
    try:
        chat_id = await scoped.chat_for(profile_id, kind, scope_key)
    except Exception as e:  # an unknown profile: nothing is open for it
        log.warning(f"Couldn't look up a scoped chat for a claim: {type(e).__name__}")
        chat_id = None
    await ws_manager.send_to(websocket, "scoped_chat_claimed", {**reply, "chat_id": chat_id, "profile_id": profile_id})


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """
    WebSocket endpoint for real-time updates.
    Clients can connect here to receive events about:
    - media_added: New media items indexed
    - media_updated: Media items processed/updated
    - media_deleted: Media items removed
    - progress_update: Processing progress changes

    Clients that declare the realtime capability (``?realtime=1``, see
    ``utils.websocket``) receive only their profile's events and per-entity
    detail for what they subscribe to; others receive every broadcast.
    Either way, events of a PIN-protected profile are delivered only once
    the socket proves its PIN (``?profile=P&pin=...``, or ``pin`` on a
    ``realtime_scope`` message). A wrong PIN on connect closes the socket
    with ``PIN_REJECTED_CLOSE_CODE``.
    """
    try:
        scope = scope_from_query(websocket.query_params)
    except ValueError as e:
        # Unusable scope: fall back to the legacy stream rather than refuse.
        log.warning("Ignoring invalid realtime scope on connect", error=str(e))
        scope = None
    try:
        pin_proof = await ws_manager.prove_pin(
            websocket.query_params.get("profile"), websocket.query_params.get("pin")
        )
    except PinRejected:
        # Accept first so the browser sees the close code; a refused
        # handshake surfaces only as an anonymous connection failure.
        await websocket.accept()
        await websocket.close(code=PIN_REJECTED_CLOSE_CODE, reason=PIN_REJECTED_REASON)
        return
    await ws_manager.connect(websocket, scope, pin_proof)

    try:
        # Send welcome message
        welcome = {
            "message": "Connected to Stimma WebSocket",
            "timestamp": datetime.now().isoformat(),
            "realtime_protocol": REALTIME_PROTOCOL,
        }
        client = ws_manager.client_for(websocket)
        if scope is not None and client is not None:
            welcome["realtime"] = ws_manager.describe_scope(client)
        profile_for_epoch = (
            (scope.profile_id if scope is not None else None)
            or websocket.query_params.get("profile")
        )
        if (
            client is not None
            and profile_for_epoch
            and client.authorized_for(
                profile_for_epoch, ws_manager.required_pin_hash(profile_for_epoch)
            )
        ):
            welcome.update(await _profile_cache_epoch_fields(profile_for_epoch))
        await ws_manager.send_to(websocket, "connected", welcome)

        # Keep connection alive and handle incoming messages
        while True:
            try:
                # Wait for messages from client (e.g., subscriptions, pings)
                data = await websocket.receive_text()
                message = json.loads(data)

                # Log incoming message (skip noisy ping events)
                if message.get("event") != "ping":
                    message_data = message.get("data", {})
                    log.info(
                        "WS IN",
                        ws_event=message.get("event"),
                        data_keys=sorted(str(key) for key in message_data)
                        if isinstance(message_data, dict) else [],
                    )

                # Handle ping/pong for keep-alive
                if message.get("event") == "ping":
                    await ws_manager.send_to(websocket, "pong", {"timestamp": datetime.now().isoformat()})

                # Realtime scope: profile, entity subscriptions, preview policy
                elif message.get("event") in _SCOPE_MESSAGES:
                    await _handle_scope_message(websocket, message)

                # Handle generator instance registration (for cleanup on disconnect)
                elif message.get("event") == "register_generator_instance":
                    generator_instance_id = message.get("data", {}).get("generator_instance_id")
                    if generator_instance_id and ws_manager.register_generator_instance(
                        websocket, generator_instance_id
                    ):
                        await ws_manager.send_to(websocket, "generator_instance_registered", {
                            "generator_instance_id": generator_instance_id
                        })
                        from generation_queue import get_generation_queue
                        await get_generation_queue().generator_instance_connected(
                            generator_instance_id
                        )

                # A screen claims (or lets go of) a scoped chat's key: it runs that chat's
                # screen tools from now on (agent_runtime.scoped).
                elif message.get("event") in ("claim_scoped_chat", "release_scoped_chat"):
                    await _handle_scoped_claim(websocket, message)

                # Handle agent control messages. These only set flags that no
                # agent run reads, and a chat id alone does not name a profile
                # (ids are per-profile), so they carry no PIN check.
                elif message.get("event") == "agent_pause":
                    chat_id = message.get("data", {}).get("chat_id")
                    if chat_id:
                        agent_state_manager.request_pause(chat_id)
                        await ws_manager.send_to(websocket, "agent_paused", {"chat_id": chat_id})

                elif message.get("event") == "agent_resume":
                    chat_id = message.get("data", {}).get("chat_id")
                    if chat_id:
                        agent_state_manager.resume(chat_id)
                        await ws_manager.send_to(websocket, "agent_resumed", {"chat_id": chat_id})

                # Handle generation work request decline (frontend couldn't submit)
                elif message.get("event") == "generation_decline_work":
                    data = message.get("data", {})
                    client_id = data.get("generator_instance_id")
                    backend_name = data.get("backend_name")
                    if client_id and backend_name:
                        from generation_queue import get_generation_queue
                        queue = get_generation_queue()
                        reservation_id = data.get("reservation_id")
                        if reservation_id:
                            await queue.decline_work_reservation(
                                reservation_id, client_id, backend_name
                            )
                        else:
                            await queue.decline_work_request(client_id, backend_name)

                elif message.get("event") == "agent_cancel":
                    chat_id = message.get("data", {}).get("chat_id")
                    if chat_id:
                        agent_state_manager.request_cancel(chat_id)
                        await ws_manager.send_to(websocket, "agent_cancelled", {"chat_id": chat_id})

            except WebSocketDisconnect:
                break
            except json.JSONDecodeError:
                await ws_manager.send_to(websocket, "error", {"message": "Invalid JSON"})
            except Exception as e:
                log.error(f"Error handling WebSocket message: {e}")
                break

    except Exception as e:
        log.error(f"WebSocket error: {e}")
    finally:
        try:
            from agent_runtime.scoped import connection_closed
            await connection_closed(websocket)
        except Exception as e:
            log.error(f"Error releasing scoped chats of a closed WebSocket: {e}")
        await ws_manager.disconnect(websocket)
