"""Routes for the op-stack image editor's working documents.

The stack document is server-persisted so a session survives app restarts and
so generated candidates can be owned by something durable. See
``image_stack_service`` for the on-disk shape.

One client at a time writes a given document (saves name the generation they
built on, and a stale one is refused); these routes are
storage, not orchestration. The open handshake resolves the base Revision and
creates or resumes the Asset's stack document.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import image_stack_service as stack
from core.dependencies import get_db_session
from core.logging import get_logger
from core.profile_context import get_current_profile
from database import Asset, AssetRevision, MediaItem, WorkingDocument

router = APIRouter(prefix="/api/image-stack", tags=["image-stack"])
log = get_logger(__name__)


class OpenStackRequest(BaseModel):
    asset_id: int
    # Open from a specific version ("Edit from this version"); defaults to head.
    revision_id: Optional[int] = None


class BaseInfo(BaseModel):
    asset_id: int
    revision_id: int
    media_id: int
    file_hash: str
    width: int
    height: int


class OpenStackResponse(BaseModel):
    document_id: int
    base: BaseInfo
    # Null when this version has never been edited.
    document: Optional[dict] = None
    # The head at open time, so the client can tell when it has drifted.
    head_revision_id: Optional[int] = None
    # Whether the Asset's current version is the one this stack edits. False
    # for a stack on an older version: its edits show only once saved.
    current: bool = True
    # Which save of the document this is; a later write names it to prove it
    # isn't overwriting a save it never saw.
    generation: int = 0
    # The opened version's own stack, when that version is this document
    # replayed over a newer render of its print (the print's controls changed
    # outside the editor). The editor moves onto that render.
    print_document: Optional[dict] = None


class WriteDocumentRequest(BaseModel):
    document: dict
    expected_generation: Optional[int] = None


class AppendJournalRequest(BaseModel):
    entries: list[dict]
    expected_generation: Optional[int] = None


_document_locks: dict[tuple, asyncio.Lock] = {}


def _document_lock(document_id: int) -> asyncio.Lock:
    """Held from checking a save's generation through to committing the next one."""
    key = (get_current_profile(), document_id, asyncio.get_running_loop())
    return _document_locks.setdefault(key, asyncio.Lock())


def _require_generation(document, expected: Optional[int]) -> None:
    """Another client saved since this one last read the document: its edits are
    built on a state that no longer exists, and writing them would erase the save."""
    if expected is not None and expected != document.generation:
        raise HTTPException(status_code=409, detail="Document was saved by another client")


async def _load_document(
    session: AsyncSession, document_id: int
) -> tuple[WorkingDocument, Path]:
    document = await session.get(WorkingDocument, document_id)
    if (
        document is None
        or document.deleted_at is not None
        or document.editor_type != stack.EDITOR_TYPE
    ):
        raise HTTPException(status_code=404, detail="Stack document not found")
    directory = stack.document_dir(document, get_current_profile())
    return document, directory


@router.post("/open", response_model=OpenStackResponse)
async def open_stack(
    request: OpenStackRequest,
    session: AsyncSession = Depends(get_db_session),
):
    """Create or resume the stack document for a version of an Asset.

    The version decides the stack: reopening one the editor made resumes its
    stack, and one that anything else made (an upscale, the agent) starts a
    new stack on its pixels. See ``working_document_for_revision``.
    """
    from asset_service import (
        ensure_working_document_artifact,
        revision_belongs_to_document,
        working_document_for_revision,
    )

    asset = await session.get(Asset, request.asset_id)
    if asset is None or asset.deleted_at is not None or asset.state != "active":
        raise HTTPException(status_code=404, detail="Asset not found")

    revision_id = request.revision_id or asset.current_revision_id
    revision = await session.get(AssetRevision, revision_id) if revision_id else None
    if (
        revision is None
        or revision.deleted_at is not None
        or revision.asset_id != asset.id
    ):
        raise HTTPException(status_code=400, detail="Base revision does not belong to this Asset")

    media = await session.get(MediaItem, revision.primary_media_id)
    if media is None:
        raise HTTPException(status_code=404, detail="Base revision has no media")

    # Entering the editor is a use of the Asset and clears auto-expiration.
    from asset_association_service import clear_asset_expiration
    await clear_asset_expiration(session, asset.id)

    document = await working_document_for_revision(
        session, revision=revision, editor_type=stack.EDITOR_TYPE
    )
    head = (
        revision if revision.id == asset.current_revision_id
        else await session.get(AssetRevision, asset.current_revision_id)
    )
    current = await revision_belongs_to_document(session, revision=head, document=document)
    directory = stack.document_dir(document, get_current_profile())
    stack.ensure_layout(directory)
    if document.state_locator != str(directory):
        document.state_locator = str(directory)
    await ensure_working_document_artifact(
        session,
        document=document,
        locator=str(directory),
        artifact_kind="image_stack_dir",
    )
    await session.commit()

    stored = await stack.read_document(directory)

    # A resumed working document keeps the base its composition was authored
    # against. Saving advances the Asset's current Revision, but that flattened
    # output must never become the base under the still-live stack or every
    # edit is effectively baked in before it is replayed. The document JSON is
    # the authoritative description of that base.
    base_info = BaseInfo(
        asset_id=asset.id,
        revision_id=revision.id,
        media_id=media.id,
        file_hash=media.file_hash,
        width=media.width or 0,
        height=media.height or 0,
    )
    if stored is not None:
        stored_base = stored.get("base") if isinstance(stored, dict) else None
        if isinstance(stored_base, dict):
            try:
                base_info = BaseInfo(
                    asset_id=int(stored_base["asset_id"]),
                    revision_id=int(stored_base["revision_id"]),
                    media_id=int(stored_base["media_id"]),
                    file_hash=str(stored_base["file_hash"]),
                    width=int(stored_base["width"]),
                    height=int(stored_base["height"]),
                )
            except (KeyError, TypeError, ValueError):
                log.warning(
                    f"image-stack: stored document {document.id} has an invalid "
                    "base; falling back to the requested revision"
                )

    print_document = None
    if stored is not None:
        from scalable_image_bundle import load_print_edits

        edits = await load_print_edits(session, media.id, get_current_profile())
        edits_base = (edits.document.get("base") or {}) if edits is not None else {}
        if (
            edits is not None
            and edits.working_document_id == document.id
            and edits_base.get("media_id") != base_info.media_id
        ):
            print_document = edits.document

    return OpenStackResponse(
        document_id=document.id,
        base=base_info,
        document=stored,
        head_revision_id=asset.current_revision_id,
        current=current,
        generation=document.generation or 0,
        print_document=print_document,
    )


@router.get("/{document_id}")
async def get_stack(
    document_id: int,
    session: AsyncSession = Depends(get_db_session),
):
    document, directory = await _load_document(session, document_id)
    return {
        "document_id": document.id,
        "asset_id": document.asset_id,
        "base_revision_id": document.base_revision_id,
        "document": await stack.read_document(directory),
        "journal_length": await stack.journal_length(directory),
    }


@router.get("/{document_id}/standing")
async def get_stack_standing(
    document_id: int,
    session: AsyncSession = Depends(get_db_session),
):
    """Whether the Asset's current version is still the one this stack edits."""
    from asset_service import revision_belongs_to_document

    document, _ = await _load_document(session, document_id)
    asset = await session.get(Asset, document.asset_id)
    head_id = asset.current_revision_id if asset is not None else None
    head = await session.get(AssetRevision, head_id) if head_id else None
    return {
        "current": await revision_belongs_to_document(session, revision=head, document=document),
        "head_revision_id": head_id,
    }


@router.put("/{document_id}/document")
async def put_stack_document(
    document_id: int,
    request: WriteDocumentRequest,
    session: AsyncSession = Depends(get_db_session),
):
    async with _document_lock(document_id):
        document, directory = await _load_document(session, document_id)
        _require_generation(document, request.expected_generation)
        try:
            await stack.write_document(directory, request.document)
        except stack.ImageStackError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        document.generation = (document.generation or 0) + 1
        await session.commit()
        return {"ok": True, "generation": document.generation}


@router.post("/{document_id}/journal")
async def append_stack_journal(
    document_id: int,
    request: AppendJournalRequest,
    session: AsyncSession = Depends(get_db_session),
):
    async with _document_lock(document_id):
        document, directory = await _load_document(session, document_id)
        _require_generation(document, request.expected_generation)
        try:
            length = await stack.append_journal(directory, request.entries)
        except stack.ImageStackError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "journal_length": length}


@router.get("/{document_id}/journal")
async def get_stack_journal(
    document_id: int,
    session: AsyncSession = Depends(get_db_session),
):
    """The bounded recent undo window, loaded independently of the document."""
    _, directory = await _load_document(session, document_id)
    return {"entries": await stack.read_journal(directory)}


class NameEditRequest(BaseModel):
    """A generative step and the region it touched, to be named."""

    operation: str
    # Base64 JPEG of the region as it looked BEFORE the step ran.
    image_b64: str
    prompt: Optional[str] = None


class NameEditResponse(BaseModel):
    # Null whenever no usable name came back; the caller keeps its verb label.
    label: Optional[str] = None


def _clean_step_label(text: str) -> Optional[str]:
    """Accept only what fits a 320px row: a few words, sentence case.

    A model that answers with a sentence, a refusal or a paragraph gets dropped
    rather than truncated — a label cut mid-word is worse than "Repaint".
    """
    label = " ".join((text or "").split())
    label = label.strip().strip('".\'')
    label = label.replace("->", "→").replace("  ", " ")
    if not label or len(label) > 32:
        return None
    if len(label.split()) > 5:
        return None
    return label[0].upper() + label[1:]


def _bare_noun(text: str) -> Optional[str]:
    """Reduce a subject phrase to the one noun the row needs.

    Models answer "german shepherd dog" or "abandoned house" however tightly the
    instruction is worded, and no amount of prompting kills the adjective every
    time. The head noun of an English noun phrase is its last word, so the
    phrase is cut back to that: "dog", "house". This does clip real compounds
    ("fire hydrant" -> "hydrant"), which reads fine in a row and is the price of
    a rule that never leaves an adjective standing.
    """
    words = " ".join((text or "").split()).strip('".\'').lower().split()
    if not words or len(words) > 4:
        # Not a subject phrase — a sentence or a refusal. Keep the verb label.
        return None
    return words[-1]


@router.post("/name-edit", response_model=NameEditResponse)
async def name_edit(request: NameEditRequest):
    """Name a Remove or Repaint step from what it actually did.

    "Remove" and "Repaint" are the verbs; a column of them says nothing about
    which one took the house out. The quick-task model looks at the region as it
    was before the step and names the subject, so the stack reads as a history
    of the picture rather than a history of button presses.

    Advisory by construction: any failure returns no label, and the caller keeps
    the verb. Never raises for a model or provider problem.
    """
    from llm import llm_complete_vision
    from llm_resolver import get_effective_llm_config

    target = " ".join((request.prompt or "").split())[:200]
    if request.operation == "remove":
        instruction = (
            "This is a crop of a photo, centered on something that is about to "
            "be erased. Reply with ONE lowercase word: the plainest common noun "
            "for it. No breed, no color, no age, no condition, no adjectives of "
            "any kind. Examples of well-formed answers:\n"
            "a german shepherd in a field -> dog\n"
            "a boarded-up farmhouse -> house\n"
            "a red pickup truck -> truck\n"
            "a woman in a yellow raincoat -> woman\n"
            "Reply with ONLY that word — no punctuation, no sentence, no "
            "explanation."
        )
    elif request.operation == "repaint" and target:
        instruction = (
            "This is a crop of a photo, centered on content that is about to be "
            "replaced. The replacement was requested as: "
            f"\"{target}\"\n"
            "Reply with ONLY \"X -> Y\", where X names what is there now and Y "
            "names what it becomes. Lowercase, one word per side whenever one "
            "word will do, two at the most, and only keep an adjective when it "
            "is the whole point of the change. Examples of well-formed "
            "answers:\n"
            "dog -> cat\n"
            "house -> barn\n"
            "tree -> statue\n"
            "cloudy sky -> clear sky\n"
            "No other text."
        )
    else:
        return NameEditResponse()

    try:
        config = await get_effective_llm_config("quick_task")
        if not config:
            return NameEditResponse()
        result, error = await llm_complete_vision(
            config, instruction, request.image_b64, max_tokens=24, temperature=0.2
        )
        if error or not result:
            return NameEditResponse()
        if request.operation == "remove":
            subject = _bare_noun(result)
            label = _clean_step_label(f"remove {subject}") if subject else None
        else:
            label = _clean_step_label(result)
        if not label:
            return NameEditResponse()
        return NameEditResponse(label=label)
    except Exception as exc:
        log.debug("step naming failed", error_type=type(exc).__name__)
        return NameEditResponse()


def _payload_path(directory: Path, document_id: int, subdir: str, name: str) -> Path:
    if subdir == "payloads":
        return stack.resolve_payload(directory / "payloads", name)
    if subdir == "cache":
        return stack.resolve_payload(stack.render_cache_dir(get_current_profile(), document_id), name, cache=True)
    raise stack.ImageStackError("Unknown payload subdirectory")


@router.post("/{document_id}/payloads")
async def upload_stack_payload(
    document_id: int,
    file: UploadFile = File(...),
    name: str = Form(...),
    subdir: str = Form("payloads"),
    session: AsyncSession = Depends(get_db_session),
):
    """Store a mask, patch, stroke set or rendered layer under its op's name."""
    data = await file.read()
    if subdir == "cache":
        # Serialize the live-document check and cache publication with identity deletion.
        await session.execute(text("BEGIN IMMEDIATE"))
    _, directory = await _load_document(session, document_id)
    try:
        path = _payload_path(directory, document_id, subdir, name)
        if subdir == "cache":
            await asyncio.to_thread(stack.write_render_cache, get_current_profile(), path, data)
            await stack.prune_head_caches(path.parent, keep=name)
        else:
            await asyncio.to_thread(stack.write_payload, path, data)
    except stack.ImageStackError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ref": f"{subdir}/{name}", "bytes": len(data)}


@router.get("/{document_id}/payloads/{name}")
async def get_stack_payload(
    document_id: int,
    name: str,
    subdir: str = "payloads",
    session: AsyncSession = Depends(get_db_session),
):
    _, directory = await _load_document(session, document_id)
    try:
        path = _payload_path(directory, document_id, subdir, name)
    except stack.ImageStackError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not path.exists():
        raise HTTPException(status_code=404, detail="Payload not found")
    # Paint layers are intentionally rewritten under a stable raster_ref as
    # strokes land. Force clients to revalidate that URL; otherwise WebKit can
    # keep returning the first PNG and the compositor appears to lose every
    # later stroke until a browser refresh.
    return FileResponse(path, headers={"Cache-Control": "no-store"})


@router.delete("/{document_id}/cache")
async def clear_stack_cache(
    document_id: int,
    session: AsyncSession = Depends(get_db_session),
):
    """Discard composite intermediates. Safe by construction: pure function of
    document + payloads + base."""
    await _load_document(session, document_id)
    try:
        await asyncio.to_thread(stack.discard_render_cache, stack.render_cache_dir(get_current_profile(), document_id))
    except stack.ImageStackError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}
