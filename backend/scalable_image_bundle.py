"""Source bundle, InputSpec prop schema, font/media retention, and lookup for Scalable Images.

A Scalable Image is an ordinary ``image`` MediaItem whose primary bytes are the
rendered PNG, paired with an internal ``scalable_image.source`` MediaSidecar in
managed CAS storage (plus optional content-hashed ``scalable_image.font``
sidecars for custom fonts and ``MediaOwner`` pins for referenced input media).

Security & privacy invariant:
- ``MediaSidecar.info_json`` carries ONLY safe summary metadata (document size,
  physical flag, default DPI, Flow DSL ``InputSpec`` prop schema) — NEVER raw
  program source.
- Both ``scalable_image.source`` and ``scalable_image.font`` are strictly
  internal and excluded from portable manifests, external provider forwarding,
  and public share payloads.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from asset_service import acquire_media_owner
from database import MediaItem, MediaOwner
from media_sidecars import attach_sidecars, companions_for_media
from providers.base import OutputSidecar
from scalable_image_worker import RENDER_FONTS_DIR

SCALABLE_SOURCE_FORMAT = "scalable_image.source"
SCALABLE_FONT_FORMAT = "scalable_image.font"
SCALABLE_INTERNAL_FORMATS = frozenset({SCALABLE_SOURCE_FORMAT, SCALABLE_FONT_FORMAT})
SCALABLE_SOURCE_VERSION = 1
SCALABLE_OWNER_ROOT_KIND = "scalable_image_media"


class ScalableSourceMissingInputError(RuntimeError):
    """A pinned input media item or font required to re-render is unavailable."""


@dataclass
class LoadedScalableSource:
    media_id: int
    bundle: dict[str, Any]
    staged_images: dict[str, Any] = field(default_factory=dict)
    pinned_fonts: list[dict[str, str]] = field(default_factory=list)


def _humanize_name(name: str) -> str:
    text = name.replace("_", " ").strip()
    if not text:
        return name
    return text[0].upper() + text[1:]


def _map_dd_type_to_input_spec(dd_type: str) -> tuple[str, dict[str, Any]]:
    """Map doodla prop types onto Stimma Flow DSL InputSpec ``type`` + ``ui``."""
    t = (dd_type or "any").strip()
    if t in ("str", "int", "float", "bool"):
        return t, {}
    if t == "color":
        return "str", {"control": "color"}
    if t == "image":
        return "media", {"media_kind": "image"}
    if t == "list[image]":
        return "list[media]", {"media_kind": "image"}
    if t == "list[color]":
        return "list[str]", {"control": "color"}
    if t.startswith("list[") and t.endswith("]"):
        inner = t[5:-1].strip()
        if inner in ("str", "int", "float", "bool"):
            return f"list[{inner}]", {}
        return "list[str]", {}
    return "str", {}


def doodla_props_to_input_specs(dd_props: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Convert ``doodla.props(prog)`` entries to Stimma Flow DSL ``InputSpec`` dicts.

    Uses Stimma's ``flow_dsl.primitives.InputSpec`` vocabulary (``type``,
    ``default``, ``options``, ``display_name``, ``description``, ``optional``,
    ``ui``, ``validation``) instead of raw JSON Schema.
    """
    specs: dict[str, dict[str, Any]] = {}
    for entry in dd_props or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        dd_type = str(entry.get("type") or "any")
        spec_type, ui = _map_dd_type_to_input_spec(dd_type)
        lo = entry.get("min")
        hi = entry.get("max")
        validation: dict[str, Any] = {}
        if lo is not None:
            validation["min"] = lo
        if hi is not None:
            validation["max"] = hi
        if spec_type in ("int", "float") and lo is not None and hi is not None and not ui:
            ui = {"control": "slider", "min": lo, "max": hi}

        spec: dict[str, Any] = {
            "type": spec_type,
            "display_name": _humanize_name(name),
            "description": str(entry.get("doc") or ""),
            "default": entry.get("default"),
            "optional": not bool(entry.get("required", False)),
        }
        if entry.get("choices") is not None:
            spec["options"] = list(entry["choices"])
        if ui:
            spec["ui"] = ui
        if validation:
            spec["validation"] = validation
        specs[name] = spec
    return specs


def build_scalable_bundle(
    *,
    program_source: str,
    filename: str,
    worker_result: dict[str, Any],
    pinned_media: dict[str, Any],
    pinned_font_meta: list[dict[str, Any]],
    render_sizing: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build ``(full_bundle, safe_summary_info)`` from a worker render response."""
    props_schema = doodla_props_to_input_specs(worker_result.get("dd_props") or [])
    props_stored: dict[str, Any] = dict(worker_result.get("resolved_props") or {})
    for prop_name, ref in (pinned_media or {}).items():
        if isinstance(ref, list):
            props_stored[prop_name] = [{"media_id": int(mid)} for mid in ref]
        elif ref is not None:
            props_stored[prop_name] = {"media_id": int(ref)}

    doc_w = float(worker_result["document_width"])
    doc_h = float(worker_result["document_height"])
    physical = bool(worker_result.get("physical", False))
    inch = float(worker_result.get("inch") or 72.0)
    default_dpi = float(worker_result["dpi"]) if worker_result.get("dpi") is not None else None
    engine = str(worker_result.get("engine") or "doodla")
    engine_version = str(worker_result.get("engine_version") or "0.1.0")
    program_name = str(worker_result.get("program_name") or "main")
    seed = int(worker_result.get("seed") or 0)
    t = float(worker_result.get("t") or 0.0)
    clean_sizing = {
        k: v
        for k, v in (render_sizing or {}).items()
        if k in ("width", "height", "dpi", "long_edge") and v is not None
    }

    bundle: dict[str, Any] = {
        "version": SCALABLE_SOURCE_VERSION,
        "engine": engine,
        "engine_version": engine_version,
        "program_name": program_name,
        "filename": filename,
        "program_source": program_source,
        "props": props_stored,
        "props_schema": props_schema,
        "seed": seed,
        "t": t,
        "document_width": doc_w,
        "document_height": doc_h,
        "physical": physical,
        "inch": inch,
        "default_dpi": default_dpi,
        "render_sizing": clean_sizing,
        "pinned_media": pinned_media or {},
        "pinned_fonts": pinned_font_meta or [],
    }

    # Safe metadata for MediaSidecar.info_json — NEVER includes program_source.
    summary_info: dict[str, Any] = {
        "format": SCALABLE_SOURCE_FORMAT,
        "format_version": SCALABLE_SOURCE_VERSION,
        "mime_type": "application/json",
        "display_label": "Scalable image",
        "engine": engine,
        "engine_version": engine_version,
        "program_name": program_name,
        "document_width": doc_w,
        "document_height": doc_h,
        "physical": physical,
        "inch": inch,
        "default_dpi": default_dpi,
        "render_sizing": clean_sizing,
        "seed": seed,
        "props": props_stored,
        "props_schema": props_schema,
        "pinned_media": dict(pinned_media or {}),
        "descriptor": {
            "engine": engine,
            "engine_version": engine_version,
            "program_name": program_name,
            "physical": physical,
        },
    }
    return bundle, summary_info


def _collect_pinned_media_ids(pinned_media: dict[str, Any]) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    for val in (pinned_media or {}).values():
        items = val if isinstance(val, list) else ([val] if val is not None else [])
        for raw in items:
            if isinstance(raw, int) and not isinstance(raw, bool) and raw not in seen:
                seen.add(raw)
                ids.append(raw)
    return ids


async def attach_scalable_source(
    session: AsyncSession,
    *,
    media: MediaItem,
    profile_id: str,
    program_source: str,
    filename: str,
    worker_result: dict[str, Any],
    pinned_media: dict[str, Any] | None = None,
    font_files: list[Path] | None = None,
    font_snapshots: list[tuple[str, bytes]] | None = None,
    render_sizing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach the scalable source bundle + font sidecars and acquire media retention pins."""
    pinned_media = pinned_media or {}
    font_sidecars: list[OutputSidecar] = []
    pinned_font_meta: list[dict[str, Any]] = []
    seen_font_hashes: set[str] = set()

    resolved_font_items: list[tuple[str, bytes]] = []
    if font_snapshots is not None:
        resolved_font_items = [(str(name), bytes(data)) for name, data in font_snapshots]
    else:
        for font_path in font_files or []:
            p = Path(font_path)
            if not p.is_file():
                raise FileNotFoundError(f"Pinned font file missing during source attachment: {p.name}")
            resolved_font_items.append((p.name, await asyncio.to_thread(p.read_bytes)))

    for font_name, raw_bytes in resolved_font_items:
        safe_name = Path(font_name.replace("\\", "/")).name or "font.ttf"
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if digest in seen_font_hashes:
            continue
        seen_font_hashes.add(digest)
        mime_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        pinned_font_meta.append({
            "filename": safe_name,
            "sha256": digest,
            "byte_size": len(raw_bytes),
        })
        font_sidecars.append(
            OutputSidecar(
                info={
                    "format": SCALABLE_FONT_FORMAT,
                    "format_version": SCALABLE_SOURCE_VERSION,
                    "mime_type": mime_type,
                    "sha256": digest,
                    "byte_size": len(raw_bytes),
                    "filename": safe_name,
                    "descriptor": {"filename": safe_name, "sha256": digest},
                },
                data=raw_bytes,
            )
        )

    bundle, summary_info = build_scalable_bundle(
        program_source=program_source,
        filename=filename,
        worker_result=worker_result,
        pinned_media=pinned_media,
        pinned_font_meta=pinned_font_meta,
        render_sizing=render_sizing,
    )
    bundle_bytes = json.dumps(bundle, sort_keys=True).encode("utf-8")
    bundle_hash = hashlib.sha256(bundle_bytes).hexdigest()
    summary_info["sha256"] = bundle_hash
    summary_info["byte_size"] = len(bundle_bytes)

    sidecars = [OutputSidecar(info=summary_info, data=bundle_bytes), *font_sidecars]
    await attach_sidecars(
        session,
        media=media,
        sidecars=sidecars,
        profile_id=profile_id,
        allow_internal_scalable=True,
    )

    # Verify the source bundle and every declared custom font actually persisted as available.
    persisted = await companions_for_media(session, media.id, profile_id, include_paths=True)
    source_ok = any(
        c.get("format") == SCALABLE_SOURCE_FORMAT
        and c.get("status") == "available"
        and c.get("sha256") == bundle_hash
        and c.get("file")
        and Path(c["file"]).is_file()
        for c in persisted
    )
    if not source_ok:
        raise RuntimeError("Failed to persist Scalable Image source bundle.")

    available_font_hashes = {
        str(c.get("sha256") or "")
        for c in persisted
        if c.get("format") == SCALABLE_FONT_FORMAT
        and c.get("status") == "available"
        and c.get("file")
        and Path(c["file"]).is_file()
    }
    missing_fonts = [
        meta["filename"]
        for meta in pinned_font_meta
        if meta["sha256"] not in available_font_hashes
    ]
    if missing_fonts:
        raise RuntimeError(f"Failed to persist Scalable Image pinned fonts: {missing_fonts}")

    for input_media_id in _collect_pinned_media_ids(pinned_media):
        if input_media_id == media.id:
            continue
        await acquire_media_owner(
            session,
            media_id=input_media_id,
            root_kind=SCALABLE_OWNER_ROOT_KIND,
            root_id=str(media.id),
            role="input",
            idempotency_key=f"scalable-input:{media.id}:{input_media_id}",
            allow_deleted=True,
        )

    return bundle


async def attach_scalable_revision_snapshots(
    session: AsyncSession,
    *,
    revision: Any,
) -> list[Any]:
    """Create ``AssetSnapshot`` rows (strong MediaOwner + weak source bindings) for a Scalable Image revision."""
    from asset_service import create_asset_snapshot
    from database import Asset, AssetRevision, MediaSidecar

    sidecar = await session.scalar(
        select(MediaSidecar).where(
            MediaSidecar.media_id == revision.primary_media_id,
            MediaSidecar.format == SCALABLE_SOURCE_FORMAT,
            MediaSidecar.deleted_at.is_(None),
        )
    )
    if sidecar is None:
        return []

    try:
        info = json.loads(sidecar.info_json or "{}")
    except (TypeError, ValueError):
        info = {}

    pinned_media = info.get("pinned_media")
    if not isinstance(pinned_media, dict):
        # Fallback for sidecars created before pinned_media was mirrored into info_json
        from core.profile_context import get_current_profile
        from storage_service import object_path
        from database import StorageObject

        pinned_media = {}
        if sidecar.storage_object_id is not None:
            storage_obj = await session.get(StorageObject, sidecar.storage_object_id)
            if storage_obj is not None:
                p = object_path(get_current_profile(), storage_obj.object_key)
                if p.is_file():
                    try:
                        bundle = json.loads(await asyncio.to_thread(p.read_text, encoding="utf-8"))
                        if isinstance(bundle.get("pinned_media"), dict):
                            pinned_media = bundle["pinned_media"]
                    except (OSError, ValueError):
                        pass

    if not pinned_media:
        return []

    snapshots: list[Any] = []
    for prop_name, ref in pinned_media.items():
        items = ref if isinstance(ref, list) else ([ref] if ref is not None else [])
        for pos, raw_mid in enumerate(items):
            if not isinstance(raw_mid, int) or isinstance(raw_mid, bool):
                continue
            mid = int(raw_mid)
            if mid == revision.primary_media_id:
                continue
            source_asset_id: int | None = None
            source_revision_id: int | None = None
            src_rev = await session.scalar(
                select(AssetRevision).where(
                    AssetRevision.primary_media_id == mid,
                    AssetRevision.deleted_at.is_(None),
                )
            )
            if src_rev is not None:
                src_asset = await session.get(Asset, src_rev.asset_id)
                if src_asset is not None and src_asset.deleted_at is None:
                    source_asset_id = int(src_asset.id)
                    source_revision_id = int(src_rev.id)

            snap = await create_asset_snapshot(
                session,
                owner_kind="revision",
                owner_id=revision.id,
                media_id=mid,
                role=f"scalable_prop:{prop_name}",
                position=pos,
                source_asset_id=source_asset_id,
                source_revision_id=source_revision_id,
                idempotency_key=f"scalable-snapshot:{revision.id}:{prop_name}:{pos}",
            )
            snapshots.append(snap)

    return snapshots


async def carry_scalable_media_bundle(
    session: AsyncSession,
    *,
    source_media_id: int,
    target_media_id: int,
) -> bool:
    """Clone internal scalable_image.* sidecars and input ownership onto a restored MediaItem."""
    from database import MediaOwner, MediaSidecar

    sidecars = (
        await session.execute(
            select(MediaSidecar).where(
                MediaSidecar.media_id == source_media_id,
                MediaSidecar.format.in_(SCALABLE_INTERNAL_FORMATS),
                MediaSidecar.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    if not sidecars:
        return False

    for sc in sidecars:
        existing = await session.scalar(
            select(MediaSidecar).where(
                MediaSidecar.media_id == target_media_id,
                MediaSidecar.identity_key == sc.identity_key,
            )
        )
        if existing is None:
            session.add(
                MediaSidecar(
                    media_id=target_media_id,
                    storage_object_id=sc.storage_object_id,
                    format=sc.format,
                    format_version=sc.format_version,
                    identity_key=sc.identity_key,
                    descriptor_json=sc.descriptor_json,
                    mapping_json=sc.mapping_json,
                    info_json=sc.info_json,
                    deleted_at=None,
                )
            )
        else:
            existing.storage_object_id = sc.storage_object_id
            existing.format = sc.format
            existing.format_version = sc.format_version
            existing.descriptor_json = sc.descriptor_json
            existing.mapping_json = sc.mapping_json
            existing.info_json = sc.info_json
            existing.deleted_at = None

    owners = (
        await session.execute(
            select(MediaOwner).where(
                MediaOwner.root_kind == SCALABLE_OWNER_ROOT_KIND,
                MediaOwner.root_id == str(source_media_id),
                MediaOwner.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    for owner in owners:
        if owner.media_id == target_media_id:
            continue
        await acquire_media_owner(
            session,
            media_id=owner.media_id,
            root_kind=SCALABLE_OWNER_ROOT_KIND,
            root_id=str(target_media_id),
            role=owner.role,
            idempotency_key=f"scalable-input:{target_media_id}:{owner.media_id}",
            allow_deleted=True,
        )

    await session.flush()
    return True


async def load_scalable_source(
    session: AsyncSession,
    media_id: int,
    profile_id: str,
) -> LoadedScalableSource | None:
    """Load a Scalable Image's stored source bundle, pinned fonts, and pinned media paths."""
    companions = await companions_for_media(session, media_id, profile_id, include_paths=True)
    source_record = next(
        (c for c in companions if c.get("format") == SCALABLE_SOURCE_FORMAT and c.get("status") == "available"),
        None,
    )
    if source_record is None or not source_record.get("file"):
        return None

    source_file = Path(source_record["file"])
    if not source_file.is_file():
        return None
    raw_text = await asyncio.to_thread(source_file.read_text, encoding="utf-8")
    bundle = json.loads(raw_text)

    # Resolve and verify every pinned custom font declared in the bundle manifest.
    font_companions = [c for c in companions if c.get("format") == SCALABLE_FONT_FORMAT]
    by_hash = {str(c.get("sha256") or ""): c for c in font_companions if c.get("sha256")}
    by_name = {str(c.get("filename") or ""): c for c in font_companions if c.get("filename")}
    declared_fonts = list(bundle.get("pinned_fonts") or [])

    pinned_fonts: list[dict[str, str]] = []
    if declared_fonts:
        for meta in declared_fonts:
            expected_name = str(meta.get("filename") or "unknown")
            expected_hash = str(meta.get("sha256") or "")
            comp = by_hash.get(expected_hash) if expected_hash else by_name.get(expected_name)
            if comp is None or comp.get("status") != "available" or not comp.get("file"):
                raise ScalableSourceMissingInputError(
                    f"Pinned font '{expected_name}' is unavailable."
                )
            font_path = Path(comp["file"])
            if not font_path.is_file():
                raise ScalableSourceMissingInputError(
                    f"Pinned font '{expected_name}' is missing on disk."
                )
            if expected_hash:
                actual_hash = await asyncio.to_thread(
                    lambda p=font_path: hashlib.sha256(p.read_bytes()).hexdigest()
                )
                if actual_hash != expected_hash:
                    raise ScalableSourceMissingInputError(
                        f"Pinned font '{expected_name}' failed integrity verification."
                    )
            pinned_fonts.append({
                "filename": expected_name,
                "path": str(font_path),
                "sha256": expected_hash,
            })
    else:
        for c in font_companions:
            if c.get("status") != "available" or not c.get("file") or not Path(c["file"]).is_file():
                raise ScalableSourceMissingInputError(
                    f"Pinned font '{c.get('filename') or 'unknown'}' is unavailable."
                )
            pinned_fonts.append({
                "filename": str(c.get("filename") or Path(c["file"]).name),
                "path": str(c["file"]),
                "sha256": str(c.get("sha256") or ""),
            })

    # Resolve pinned input media items.
    pinned_media = bundle.get("pinned_media") or {}
    needed_ids = _collect_pinned_media_ids(pinned_media)
    media_paths: dict[int, Path] = {}
    if needed_ids:
        rows = (
            await session.execute(
                select(MediaItem.id, MediaItem.file_path).where(MediaItem.id.in_(needed_ids))
            )
        ).all()
        for mid, fpath in rows:
            if fpath and Path(fpath).is_file():
                media_paths[mid] = Path(fpath)
        missing = [mid for mid in needed_ids if mid not in media_paths]
        if missing:
            raise ScalableSourceMissingInputError(
                f"Pinned input media unavailable for re-render: {missing}"
            )

    staged_images: dict[str, Any] = {}
    for prop_name, ref in pinned_media.items():
        if isinstance(ref, list):
            staged_images[prop_name] = [str(media_paths[int(mid)]) for mid in ref]
        elif ref is not None:
            staged_images[prop_name] = str(media_paths[int(ref)])

    return LoadedScalableSource(
        media_id=media_id,
        bundle=bundle,
        staged_images=staged_images,
        pinned_fonts=pinned_fonts,
    )


async def release_scalable_owners_for_media(
    session: AsyncSession,
    media_ids: list[int] | set[int],
) -> list[int]:
    """Delete ``scalable_image_media`` ownership edges held by ``media_ids`` and return released target IDs."""
    id_set = {int(mid) for mid in media_ids}
    if not id_set:
        return []
    root_ids = [str(mid) for mid in id_set]
    target_ids = list(
        await session.scalars(
            select(MediaOwner.media_id)
            .where(
                MediaOwner.root_kind == SCALABLE_OWNER_ROOT_KIND,
                MediaOwner.root_id.in_(root_ids),
            )
            .distinct()
        )
    )
    if not target_ids:
        return []
    await session.execute(
        delete(MediaOwner).where(
            MediaOwner.root_kind == SCALABLE_OWNER_ROOT_KIND,
            MediaOwner.root_id.in_(root_ids),
        )
    )
    return [mid for mid in target_ids if mid not in id_set]


_CACHED_FONTS: list[dict[str, Any]] | None = None


def list_available_fonts() -> list[dict[str, Any]]:
    """Return available bundled fonts (doodla + Stimma render_fonts) for agent discovery."""
    global _CACHED_FONTS
    if _CACHED_FONTS is not None:
        return [dict(item) for item in _CACHED_FONTS]

    import doodla as dd

    if RENDER_FONTS_DIR.is_dir():
        dd.register_fonts(RENDER_FONTS_DIR)

    grouped: dict[str, dict[str, Any]] = {}
    for entry in dd.fonts():
        fam = str(entry.get("family") or "").strip()
        if not fam:
            continue
        info = grouped.setdefault(
            fam,
            {
                "family": fam,
                "styles": [],
                "italic": False,
                "weight_range": list(entry.get("weight_range") or [400.0, 400.0]),
                "bundled": bool(entry.get("bundled", False)),
            },
        )
        style = str(entry.get("style") or "Regular")
        if style not in info["styles"]:
            info["styles"].append(style)
        if entry.get("italic"):
            info["italic"] = True
        wr = entry.get("weight_range")
        if isinstance(wr, (list, tuple)) and len(wr) == 2:
            info["weight_range"] = [
                min(float(info["weight_range"][0]), float(wr[0])),
                max(float(info["weight_range"][1]), float(wr[1])),
            ]

    _CACHED_FONTS = sorted(grouped.values(), key=lambda item: item["family"].lower())
    return [dict(item) for item in _CACHED_FONTS]
