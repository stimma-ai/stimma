"""Transactional primitives for the Asset/Revision/Media model.

The current media APIs do not use these functions yet.  They are intentionally
small and additive so new producers can dual-write without changing legacy
browse behavior during the migration.
"""

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database import (
    Asset,
    AssetRevision,
    AssetSnapshot,
    Flow,
    ManagedArtifact,
    MediaItem,
    MediaOwner,
    WorkingDocument,
)


class AssetServiceError(ValueError):
    """The requested Asset operation would violate a model invariant."""


def require_asset_format(file_format: str | None) -> None:
    """Only formats with a library datatype may become an Asset revision.

    Arbitrary files can be retained as package members or workspace files;
    retaining bytes does not make them a standalone library item.
    """
    from utils.query_builder import ATOMIC_FORMATS, STRUCTURED_FORMATS

    if (file_format or "").lower() not in set(ATOMIC_FORMATS + STRUCTURED_FORMATS):
        raise AssetServiceError(
            f"Unsupported library asset format: {file_format or '(none)'}. "
            "Keep this file in the workspace or add it directly to a package; "
            "ZIPs, code and other loose files are not standalone library assets."
        )


def infer_asset_type(media: MediaItem) -> str:
    """Infer the user-facing Asset type from a supported Media format."""
    require_asset_format(media.file_format)
    fmt = (media.file_format or "").lower()
    if fmt == "stimmagrid.json":
        return "grid"
    if fmt == "stimmaset.json":
        return "set"
    if fmt == "stimmasprite.json":
        return "sprite"
    if fmt == "stimmapackage":
        return "package"
    if fmt == "stimmaelement":
        return "element"
    if fmt == "stimmasheet.html":
        return "sheet"
    if fmt in {"mp4", "mov", "mkv", "webm", "avi", "m4v"}:
        return "video"
    if fmt in {"mp3", "wav", "flac", "aac", "m4a", "ogg", "opus"}:
        return "audio"
    if fmt == "md":
        return "document"
    return "image"


async def _live_media(
    session: AsyncSession, media_id: int, *, allow_deleted: bool = False
) -> MediaItem:
    media = await session.get(MediaItem, media_id)
    if (
        media is None
        or media.deletion_pending_at is not None
        or (media.deleted_at is not None and not allow_deleted)
    ):
        raise AssetServiceError("Media is unavailable")
    return media


async def acquire_media_owner(
    session: AsyncSession,
    *,
    media_id: int,
    root_kind: str,
    root_id: int | str,
    role: str,
    idempotency_key: Optional[str] = None,
    allow_deleted: bool = False,
) -> MediaOwner:
    """Create an idempotent strong-retention edge to Media."""
    # Reserve the SQLite writer before inspecting any cached owner. A session
    # may have read this Media before another writer installed the barrier.
    conditions = [MediaItem.id == media_id, MediaItem.deletion_pending_at.is_(None)]
    if not allow_deleted:
        conditions.append(MediaItem.deleted_at.is_(None))
    reserved = await session.scalar(
        update(MediaItem).where(*conditions)
        .values(indexed_date=MediaItem.indexed_date).returning(MediaItem.id)
    )
    if reserved is None:
        raise AssetServiceError("Media is unavailable")
    if root_kind == "working_document" and not await session.scalar(
        select(WorkingDocument.id).where(
            WorkingDocument.id == root_id, WorkingDocument.deleted_at.is_(None)
        )
    ):
        raise AssetServiceError("Working document is unavailable")
    if root_kind == "flow_equation" and not await session.scalar(
        select(Flow.id).where(Flow.id == str(root_id).partition(":")[0])
    ):
        raise AssetServiceError("Flow is unavailable")
    root_id_string = str(root_id)

    if idempotency_key:
        existing_by_key = await session.scalar(
            select(MediaOwner).where(
                MediaOwner.idempotency_key == idempotency_key,
            ).order_by(MediaOwner.id.desc()).execution_options(populate_existing=True)
        )
        if existing_by_key is not None:
            expected = (media_id, root_kind, root_id_string, role)
            actual = (
                existing_by_key.media_id,
                existing_by_key.root_kind,
                existing_by_key.root_id,
                existing_by_key.role,
            )
            if actual != expected:
                raise AssetServiceError("Idempotency key was already used for another owner")
            if existing_by_key.deleted_at is not None:
                existing_by_key.deleted_at = None
                await session.flush()
            return existing_by_key

    existing = await session.scalar(
        select(MediaOwner).where(
            MediaOwner.media_id == media_id,
            MediaOwner.root_kind == root_kind,
            MediaOwner.root_id == root_id_string,
            MediaOwner.role == role,
            MediaOwner.deleted_at.is_(None),
        )
    )
    if existing is not None:
        return existing

    owner = MediaOwner(
        media_id=media_id,
        root_kind=root_kind,
        root_id=root_id_string,
        role=role,
        idempotency_key=idempotency_key,
    )
    session.add(owner)
    await session.flush()
    return owner


async def release_media_owner(session: AsyncSession, owner_id: int) -> None:
    """Soft-delete one strong-retention edge. Missing/deleted edges are a no-op."""
    owner = await session.get(MediaOwner, owner_id)
    if owner is not None and owner.deleted_at is None:
        owner.deleted_at = datetime.utcnow()
        await session.flush()


async def create_asset_from_media(
    session: AsyncSession,
    *,
    media_id: int,
    asset_type: Optional[str] = None,
    title: Optional[str] = None,
    origin_type: Optional[str] = None,
    origin_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    expires_at: Optional[datetime] = None,
    mirror_associations: bool = True,
    assume_new: bool = False,
) -> Asset:
    """Promote Media into a stable Asset with its first immutable Revision.

    Retrying promotion for the same Media returns the existing Asset. A Media
    object cannot be the primary payload of two Asset identities.
    """
    media = await _live_media(session, media_id)
    require_asset_format(media.file_format)
    existing_revision = None
    if not assume_new:
        existing_revision = await session.scalar(
            select(AssetRevision).where(AssetRevision.primary_media_id == media_id)
        )
    if existing_revision is not None:
        asset = await session.get(Asset, existing_revision.asset_id)
        if asset is None or asset.deleted_at is not None:
            raise AssetServiceError("Media belongs to an unavailable Asset")
        return asset

    asset = Asset(
        asset_type=asset_type or infer_asset_type(media),
        title=title,
        state="active",
        expires_at=expires_at,
        origin_type=origin_type,
        origin_id=origin_id,
    )
    session.add(asset)
    await session.flush()

    revision = AssetRevision(
        asset_id=asset.id,
        primary_media_id=media.id,
        revision_number=1,
    )
    session.add(revision)
    await session.flush()
    asset.current_revision_id = revision.id
    if assume_new:
        session.add(MediaOwner(
            media_id=media.id,
            root_kind="asset_revision",
            root_id=str(revision.id),
            role="primary",
            idempotency_key=idempotency_key,
        ))
        await session.flush()
    else:
        await acquire_media_owner(
            session,
            media_id=media.id,
            root_kind="asset_revision",
            root_id=revision.id,
            role="primary",
            idempotency_key=idempotency_key,
        )
    # Promotion consumes any provisional pre-Asset staging rows (legacy
    # media_markers/media_tags/project_media/collection_items) so every promotion
    # site — not just the organization routes — upholds the staging contract.
    if mirror_associations:
        from asset_association_service import mirror_media_associations_to_asset

        await mirror_media_associations_to_asset(
            session, media_id=media.id, asset_id=asset.id
        )
    if not assume_new:
        from scalable_image_bundle import attach_scalable_revision_snapshots

        await attach_scalable_revision_snapshots(session, revision=revision)
    await session.flush()
    return asset


async def commit_revision(
    session: AsyncSession,
    *,
    asset_id: int,
    media_id: int,
    parent_revision_id: Optional[int] = None,
    note: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    allow_inactive: bool = False,
    autosave: bool = False,
    working_document_id: Optional[int] = None,
) -> AssetRevision:
    """Save Media as a new immutable revision and make it current.

    Passing a non-current parent deliberately creates a branch; the new branch
    becomes current while the old revisions remain addressable.

    allow_inactive lets a watched file that changed on disk advance its
    trashed Asset's history without resurrecting it — the Asset keeps its
    state and stays wherever the user put it.
    """
    asset = await session.get(Asset, asset_id)
    if asset is None:
        raise AssetServiceError("Asset is unavailable")
    is_active = asset.state == "active" and asset.deleted_at is None
    is_trashed = asset.state == "trashed"
    if not is_active and not (allow_inactive and is_trashed):
        raise AssetServiceError("Asset is unavailable")
    media = await _live_media(session, media_id)
    require_asset_format(media.file_format)

    existing = await session.scalar(
        select(AssetRevision).where(AssetRevision.primary_media_id == media_id)
    )
    if existing is not None:
        if existing.asset_id != asset_id:
            raise AssetServiceError("Media is already the primary payload of another Asset")
        return existing

    parent_id = parent_revision_id or asset.current_revision_id
    parent = await session.get(AssetRevision, parent_id) if parent_id else None
    if parent is None or parent.deleted_at is not None or parent.asset_id != asset_id:
        raise AssetServiceError("Parent revision does not belong to this Asset")

    highest_number = await session.scalar(
        select(func.max(AssetRevision.revision_number)).where(
            AssetRevision.asset_id == asset_id
        )
    )
    revision = AssetRevision(
        asset_id=asset_id,
        parent_revision_id=parent.id,
        primary_media_id=media_id,
        revision_number=(highest_number or 0) + 1,
        note=note,
        autosave=autosave,
        working_document_id=working_document_id,
    )
    session.add(revision)
    # An autosave is provisional only while it's the head. With a version after
    # it, it's part of the history, and where its edits are found again.
    head = await session.get(AssetRevision, asset.current_revision_id) if asset.current_revision_id else None
    if head is not None and head.autosave:
        head.autosave = False
        head.note = "Image editor save"
    await session.flush()
    await acquire_media_owner(
        session,
        media_id=media_id,
        root_kind="asset_revision",
        root_id=revision.id,
        role="primary",
        idempotency_key=idempotency_key,
    )
    from scalable_image_bundle import attach_scalable_revision_snapshots

    await attach_scalable_revision_snapshots(session, revision=revision)
    asset.current_revision_id = revision.id
    asset.updated_at = datetime.utcnow()
    await session.flush()
    return revision


async def retire_autosave_revision(
    session: AsyncSession, revision: AssetRevision
) -> None:
    """Swallow an autosave Revision that a newer commit has replaced.

    Autosaves are working state made visible, not history: at most one lives at
    the head of a chain, so the next commit from the same parent retires it
    along with its retention edges. The Media loses its revision owner and is
    reaped like any other unowned payload; other owners (containers, exports)
    keep it alive if they exist.
    """
    now = datetime.utcnow()
    displaced = {revision.primary_media_id}
    revision.deleted_at = now
    owners = await session.scalars(
        select(MediaOwner).where(
            MediaOwner.root_kind == "asset_revision",
            MediaOwner.root_id == str(revision.id),
            MediaOwner.deleted_at.is_(None),
        )
    )
    for owner in owners:
        displaced.add(owner.media_id)
        owner.deleted_at = now
    snapshots = list(await session.scalars(
        select(AssetSnapshot).where(
            AssetSnapshot.owner_kind == "revision",
            AssetSnapshot.owner_id == str(revision.id),
            AssetSnapshot.deleted_at.is_(None),
        )
    ))
    if snapshots:
        snapshot_owners = await session.scalars(
            select(MediaOwner).where(
                MediaOwner.root_kind == "asset_snapshot",
                MediaOwner.root_id.in_([str(s.id) for s in snapshots]),
                MediaOwner.deleted_at.is_(None),
            )
        )
        for owner in snapshot_owners:
            displaced.add(owner.media_id)
            owner.deleted_at = now
        for snapshot in snapshots:
            displaced.add(snapshot.media_id)
            snapshot.deleted_at = now
    from delete_operations import queue_released_media
    await queue_released_media(session, displaced)


async def update_autosave_revision(
    session: AsyncSession,
    *,
    revision: AssetRevision,
    media_id: int,
    autosave: bool,
    note: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> AssetRevision:
    """Replace or promote the mutable autosave at an Asset's head.

    An autosave is optimistic working state, not a historical version. Later
    autosaves replace its payload in place; explicit Save promotes that same
    row by clearing ``autosave``. This keeps one provisional version number
    throughout an editing session.
    """
    if revision.deleted_at is not None or not revision.autosave:
        raise AssetServiceError("Revision is not an active autosave")
    asset = await session.get(Asset, revision.asset_id)
    if asset is None or asset.current_revision_id != revision.id:
        raise AssetServiceError("Autosave is not the Asset head")
    media = await _live_media(session, media_id)
    require_asset_format(media.file_format)

    existing = await session.scalar(
        select(AssetRevision).where(AssetRevision.primary_media_id == media_id)
    )
    if existing is not None and existing.id != revision.id:
        raise AssetServiceError("Media is already the primary payload of another Revision")

    now = datetime.utcnow()
    owners = list(await session.scalars(
        select(MediaOwner).where(
            MediaOwner.root_kind == "asset_revision",
            MediaOwner.root_id == str(revision.id),
            MediaOwner.role == "primary",
            MediaOwner.deleted_at.is_(None),
        )
    ))
    for owner in owners:
        owner.deleted_at = now

    revision.primary_media_id = media_id
    revision.autosave = autosave
    revision.note = note
    revision.created_at = now
    asset.updated_at = now
    await session.flush()
    await acquire_media_owner(
        session,
        media_id=media_id,
        root_kind="asset_revision",
        root_id=revision.id,
        role="primary",
        idempotency_key=idempotency_key,
    )
    await session.flush()
    return revision


async def commit_artifact_revision(
    session: AsyncSession,
    *,
    media_id: int,
    revises: int,
    note: Optional[str] = None,
    parent_revision_id: Optional[int] = None,
) -> AssetRevision:
    """Commit ``media_id`` as the next revision of the Asset ``revises`` names.

    ``revises`` is an Asset id. Asset ids and Media ids are independent
    integer spaces, so a Media id must never be tried here as a fallback —
    that would risk silently landing the revision on an unrelated Asset that
    happens to share the number. The one Media-id case handled is when
    ``revises`` names Media that's already a revision's primary payload
    (e.g. the caller only had a Media id on hand): that's unambiguous, since
    no Asset claims that id, so its Asset is used instead.
    """
    asset = await session.get(Asset, revises)
    if asset is None or asset.deleted_at is not None:
        prior_revision = await session.scalar(
            select(AssetRevision).where(AssetRevision.primary_media_id == revises)
        )
        if prior_revision is None:
            raise AssetServiceError(f"No asset with id {revises}")
        asset = await session.get(Asset, prior_revision.asset_id)
        if asset is None or asset.deleted_at is not None:
            raise AssetServiceError(f"No asset with id {revises}")
    return await commit_revision(
        session,
        asset_id=asset.id,
        media_id=media_id,
        parent_revision_id=parent_revision_id,
        note=note,
    )


async def split_revision_to_asset(
    session: AsyncSession,
    *,
    asset_id: int,
    revision_id: int,
) -> Asset:
    """Move one version out of an Asset into a new Asset of its own.

    The revision row itself moves, so its Media keeps its owner and identity.
    The Asset it leaves falls back to the version it was made from when it
    was current, and later versions skip over it in their history.
    """
    from container_service import CONTAINER_TYPES
    from database import GenerationJob

    asset = await session.get(Asset, asset_id)
    if asset is None or asset.deleted_at is not None or asset.state != "active":
        raise AssetServiceError("Asset is unavailable")
    if asset.asset_type in CONTAINER_TYPES:
        raise AssetServiceError("Only a single image, video or audio version can be split off")
    revision = await session.get(AssetRevision, revision_id)
    if revision is None or revision.deleted_at is not None or revision.asset_id != asset_id:
        raise AssetServiceError("Revision does not belong to this Asset")
    remaining = (
        await session.scalars(
            select(AssetRevision)
            .where(
                AssetRevision.asset_id == asset_id,
                AssetRevision.id != revision_id,
                AssetRevision.deleted_at.is_(None),
            )
            .order_by(AssetRevision.revision_number.desc())
        )
    ).all()
    if not remaining:
        raise AssetServiceError("An Asset's only version can't be split off")

    if asset.current_revision_id == revision.id:
        by_id = {r.id: r for r in remaining}
        fallback = by_id.get(revision.parent_revision_id) or next(
            (r for r in remaining if not r.autosave), remaining[0]
        )
        asset.current_revision_id = fallback.id
    await session.execute(
        update(AssetRevision)
        .where(AssetRevision.parent_revision_id == revision.id)
        .values(parent_revision_id=revision.parent_revision_id)
        .execution_options(synchronize_session="fetch")
    )

    split = Asset(
        asset_type=asset.asset_type,
        state="active",
        origin_type="revision_split",
        origin_id=str(asset_id),
    )
    session.add(split)
    await session.flush()
    revision.asset_id = split.id
    revision.revision_number = 1
    revision.parent_revision_id = None
    split.current_revision_id = revision.id
    asset.updated_at = datetime.utcnow()
    # A Tool View result that made this version now shows the new Asset.
    await session.execute(
        update(GenerationJob)
        .where(GenerationJob.result_media_id == revision.primary_media_id)
        .values(result_asset_id=split.id)
        .execution_options(synchronize_session="fetch")
    )
    await session.flush()
    return split


async def restore_revision_as_latest(
    session: AsyncSession,
    *,
    asset_id: int,
    revision_id: int,
) -> AssetRevision:
    """Restore an old saved state by committing a new immutable revision.

    A revision's primary Media can only belong to that revision, so restoring
    creates a new Media identity over the same immutable storage object. This
    preserves history and makes the restore itself undoable.
    """
    asset = await session.get(Asset, asset_id)
    if asset is None or asset.deleted_at is not None or asset.state != "active":
        raise AssetServiceError("Asset is unavailable")
    source_revision = await session.get(AssetRevision, revision_id)
    if (
        source_revision is None
        or source_revision.deleted_at is not None
        or source_revision.asset_id != asset_id
    ):
        raise AssetServiceError("Revision does not belong to this Asset")
    if source_revision.id == asset.current_revision_id:
        return source_revision

    source_media = await _live_media(session, source_revision.primary_media_id)
    excluded = {
        "id",
        "indexed_date",
        "deleted_at",
        "deletion_pending_at",
        "ephemeral_run_id",
        "random_sort_value",
        "auto_delete_at",
    }
    values = {
        column.name: getattr(source_media, column.name)
        for column in MediaItem.__table__.columns
        if column.name not in excluded
    }
    restored_media = MediaItem(**values)
    session.add(restored_media)
    await session.flush()
    from scalable_image_bundle import carry_scalable_media_bundle

    await carry_scalable_media_bundle(
        session,
        source_media_id=source_media.id,
        target_media_id=restored_media.id,
    )
    revision = await commit_revision(
        session,
        asset_id=asset_id,
        media_id=restored_media.id,
        parent_revision_id=source_revision.id,
        note=f"Restored version {source_revision.revision_number}",
        # The stack still stands where this version left it, so the restored
        # version stays editable. A later save moved it on: then these pixels
        # are all there is of it.
        working_document_id=(
            source_revision.working_document_id
            if await _is_latest_output(session, source_revision)
            else None
        ),
    )
    # A container's members live on its revision rows, not in the payload, so
    # the restored revision carries the source revision's members (and
    # ownership of its embedded media) along with the cloned payload.
    from container_service import CONTAINER_TYPES, carry_revision_members

    if asset.asset_type in CONTAINER_TYPES:
        await carry_revision_members(
            session, asset_id=asset_id, source_revision_id=source_revision.id, revision_id=revision.id
        )
    return revision


async def _is_latest_output(session: AsyncSession, revision: AssetRevision) -> bool:
    """Whether ``revision`` is the last version its edit stack saved."""
    if revision.working_document_id is None:
        return False
    latest = await session.scalar(
        select(AssetRevision.id)
        .where(
            AssetRevision.asset_id == revision.asset_id,
            AssetRevision.working_document_id == revision.working_document_id,
            AssetRevision.deleted_at.is_(None),
        )
        .order_by(AssetRevision.revision_number.desc())
        .limit(1)
    )
    return latest == revision.id


async def _print_edits_document_id(session: AsyncSession, revision: AssetRevision) -> Optional[int]:
    """The stack behind an edited print, including one replayed outside the editor."""
    from core.profile_context import get_current_profile
    from scalable_image_bundle import load_print_edits

    edits = await load_print_edits(session, revision.primary_media_id, get_current_profile())
    return edits.working_document_id if edits is not None else None


async def revision_belongs_to_document(
    session: AsyncSession, *, revision: Optional[AssetRevision], document: WorkingDocument
) -> bool:
    """Whether ``revision`` is what this edit stack was started on, or made.

    False for a version something else made: a tool, the agent, another stack.
    """
    if revision is None or revision.asset_id != document.asset_id:
        return False
    return (
        revision.id == document.base_revision_id
        or revision.working_document_id == document.id
        or await _print_edits_document_id(session, revision) == document.id
    )


async def working_document_for_revision(
    session: AsyncSession, *, revision: AssetRevision, editor_type: str
) -> WorkingDocument:
    """The edit stack to open on a version, started fresh when it has none.

    A stack belongs to the version it last saved, or, until it saves one, to
    the version it was started on. A version anything else made has no stack,
    so editing it starts a new one on its own pixels; older stacks stay with
    their own versions.
    """
    document_id = (
        revision.working_document_id
        if await _is_latest_output(session, revision)
        else await _print_edits_document_id(session, revision)
    )
    if document_id is not None:
        document = await session.get(WorkingDocument, document_id)
        if (
            document is not None
            and document.deleted_at is None
            and document.asset_id == revision.asset_id
            and document.editor_type == editor_type
        ):
            return document

    live_output = select(AssetRevision.id).where(
        AssetRevision.working_document_id == WorkingDocument.id,
        AssetRevision.deleted_at.is_(None),
    )
    unsaved = await session.scalar(
        select(WorkingDocument)
        .where(
            WorkingDocument.asset_id == revision.asset_id,
            WorkingDocument.editor_type == editor_type,
            WorkingDocument.base_revision_id == revision.id,
            WorkingDocument.deleted_at.is_(None),
            ~live_output.exists(),
        )
        .order_by(WorkingDocument.id.desc())
        .limit(1)
    )
    if unsaved is not None:
        return unsaved
    has_main = await session.scalar(
        select(WorkingDocument.id).where(
            WorkingDocument.asset_id == revision.asset_id,
            WorkingDocument.editor_type == editor_type,
            WorkingDocument.branch_key == "main",
            WorkingDocument.deleted_at.is_(None),
        ).limit(1)
    )
    return await create_working_document(
        session,
        asset_id=revision.asset_id,
        editor_type=editor_type,
        base_revision_id=revision.id,
        branch_key=f"version-{uuid.uuid4().hex}" if has_main else "main",
    )


async def ensure_working_document_artifact(
    session: AsyncSession,
    *,
    document: WorkingDocument,
    locator: str,
    artifact_kind: str = "working_document_dir",
) -> ManagedArtifact:
    """Idempotently register a working document's on-disk directory as a ManagedArtifact."""
    existing = await session.scalar(
        select(ManagedArtifact).where(
            ManagedArtifact.owner_kind == "working_document",
            ManagedArtifact.owner_id == str(document.id),
            ManagedArtifact.artifact_kind == artifact_kind,
            ManagedArtifact.locator == locator,
            ManagedArtifact.deleted_at.is_(None),
        )
    )
    if existing is not None:
        return existing
    artifact = ManagedArtifact(
        owner_kind="working_document",
        owner_id=str(document.id),
        artifact_kind=artifact_kind,
        locator=locator,
        state="available",
    )
    session.add(artifact)
    await session.flush()
    return artifact


async def create_working_document(
    session: AsyncSession,
    *,
    asset_id: int,
    editor_type: str,
    base_revision_id: Optional[int] = None,
    branch_key: str = "main",
    state_locator: Optional[str] = None,
) -> WorkingDocument:
    """Create or return an active editor branch for an Asset."""
    asset = await session.get(Asset, asset_id)
    if asset is None or asset.deleted_at is not None or asset.state != "active":
        raise AssetServiceError("Asset is unavailable")
    base_id = base_revision_id or asset.current_revision_id
    base = await session.get(AssetRevision, base_id) if base_id else None
    if base is None or base.deleted_at is not None or base.asset_id != asset_id:
        raise AssetServiceError("Base revision does not belong to this Asset")

    existing = await session.scalar(
        select(WorkingDocument).where(
            WorkingDocument.asset_id == asset_id,
            WorkingDocument.editor_type == editor_type,
            WorkingDocument.branch_key == branch_key,
            WorkingDocument.deleted_at.is_(None),
        )
    )
    if existing is not None:
        if state_locator and not existing.state_locator:
            existing.state_locator = state_locator
            await ensure_working_document_artifact(
                session,
                document=existing,
                locator=state_locator,
                artifact_kind="image_stack_dir" if editor_type == "image_stack" else "working_document_dir",
            )
        return existing

    document = WorkingDocument(
        asset_id=asset_id,
        editor_type=editor_type,
        branch_key=branch_key,
        base_revision_id=base.id,
        state_locator=state_locator,
    )
    session.add(document)
    await session.flush()
    resolved_locator = state_locator
    if not resolved_locator and editor_type == "image_stack":
        import app_dirs
        from core.profile_context import get_current_profile

        resolved_locator = str(
            app_dirs.get_profile_dir(get_current_profile()) / "image_stacks" / str(document.id)
        )
        document.state_locator = resolved_locator
    if resolved_locator:
        await ensure_working_document_artifact(
            session,
            document=document,
            locator=resolved_locator,
            artifact_kind="image_stack_dir" if editor_type == "image_stack" else "working_document_dir",
        )
    return document


async def create_asset_snapshot(
    session: AsyncSession,
    *,
    owner_kind: str,
    owner_id: int | str,
    media_id: int,
    role: str,
    position: int = 0,
    source_asset_id: Optional[int] = None,
    source_revision_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
) -> AssetSnapshot:
    """Capture exact Media for editor integrity plus a weak source binding."""
    if owner_kind not in {"revision", "working_document"}:
        raise AssetServiceError("Invalid snapshot owner kind")
    owner_id_string = str(owner_id)
    owner_model = AssetRevision if owner_kind == "revision" else WorkingDocument
    owner_record = await session.get(owner_model, int(owner_id_string))
    if owner_record is None or owner_record.deleted_at is not None:
        raise AssetServiceError("Snapshot owner is unavailable")
    await _live_media(session, media_id)

    if source_asset_id is not None:
        source_asset = await session.get(Asset, source_asset_id)
        if source_asset is None or source_asset.deleted_at is not None:
            raise AssetServiceError("Source Asset is unavailable")
    if source_revision_id is not None:
        source_revision = await session.get(AssetRevision, source_revision_id)
        if source_revision is None or source_revision.deleted_at is not None:
            raise AssetServiceError("Source revision is unavailable")
        if source_asset_id is not None and source_revision.asset_id != source_asset_id:
            raise AssetServiceError("Source revision does not belong to source Asset")

    existing = await session.scalar(
        select(AssetSnapshot).where(
            AssetSnapshot.owner_kind == owner_kind,
            AssetSnapshot.owner_id == owner_id_string,
            AssetSnapshot.role == role,
            AssetSnapshot.position == position,
            AssetSnapshot.deleted_at.is_(None),
        )
    )
    if existing is not None:
        if existing.media_id != media_id:
            raise AssetServiceError("Snapshot slot already captures different Media")
        return existing

    snapshot = AssetSnapshot(
        owner_kind=owner_kind,
        owner_id=owner_id_string,
        media_id=media_id,
        source_asset_id=source_asset_id,
        source_revision_id=source_revision_id,
        role=role,
        position=position,
    )
    session.add(snapshot)
    await session.flush()
    await acquire_media_owner(
        session,
        media_id=media_id,
        root_kind="asset_snapshot",
        root_id=snapshot.id,
        role="snapshot",
        idempotency_key=idempotency_key,
    )
    await session.flush()
    return snapshot


async def clear_snapshot_source_bindings(
    session: AsyncSession,
    *,
    source_asset_id: int,
) -> int:
    """Tombstone weak source bindings without disturbing snapshot Media."""
    snapshots = list(
        await session.scalars(
            select(AssetSnapshot).where(
                AssetSnapshot.source_asset_id == source_asset_id,
            )
        )
    )
    for snapshot in snapshots:
        snapshot.source_asset_id = None
        snapshot.source_revision_id = None
    await session.flush()
    return len(snapshots)


async def trash_asset(session: AsyncSession, *, asset_id: int) -> Asset:
    """Move an Asset root to Trash without releasing any Media ownership."""
    asset = await session.get(Asset, asset_id)
    if asset is None:
        raise AssetServiceError("Asset not found")
    if asset.state == "deleting":
        raise AssetServiceError("Asset deletion is already in progress")
    if asset.state != "trashed":
        now = datetime.utcnow()
        asset.state = "trashed"
        asset.deleted_at = now
        asset.updated_at = now
        await session.flush()
    return asset


async def restore_asset(session: AsyncSession, *, asset_id: int) -> Asset:
    """Restore a trashed Asset and clear the expiration that put it there."""
    asset = await session.get(Asset, asset_id)
    if asset is None:
        raise AssetServiceError("Asset not found")
    if asset.state != "trashed":
        raise AssetServiceError("Asset is not in Trash")
    asset.state = "active"
    asset.deleted_at = None
    asset.expires_at = None
    asset.updated_at = datetime.utcnow()
    await session.flush()
    return asset
