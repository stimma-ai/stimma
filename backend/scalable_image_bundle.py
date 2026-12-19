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
import re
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
# An edited print: pixels from the image editor's stack over a print base.
SCALABLE_EDITS_FORMAT = "scalable_image.edits"
SCALABLE_INTERNAL_FORMATS = frozenset({SCALABLE_SOURCE_FORMAT, SCALABLE_FONT_FORMAT, SCALABLE_EDITS_FORMAT,
                                       "production.source"})  # experimental video timeline: productions/SEAMS.md
SCALABLE_SOURCE_VERSION = 1
SCALABLE_OWNER_ROOT_KIND = "scalable_image_media"


PRINT_EDITS_VERSION = 1
# Summary fields of the print base's source carried onto an edited print, so
# its Controls show wherever a print's do. Never the program source.
_PRINT_EDITS_SUMMARY_KEYS = (
    "engine", "engine_version", "program_name", "document_width", "document_height",
    "physical", "inch", "default_dpi", "render_sizing", "seed", "props", "props_schema",
    "pinned_media", "palettes", "palette", "render_cost",
)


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


MAX_NAMED_PALETTES = 12
MAX_PALETTE_NAME_LENGTH = 40
_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def normalize_hex_color(value: Any) -> str | None:
    """Return ``#rrggbb`` for a hex string or an RGB(A) 0..255 sequence, else None."""
    if isinstance(value, str):
        m = _HEX_RE.match(value.strip())
        if not m:
            return None
        digits = m.group(1)
        if len(digits) == 3:
            digits = "".join(ch * 2 for ch in digits)
        return "#" + digits.lower()
    if isinstance(value, (list, tuple)) and len(value) in (3, 4):
        try:
            channels = [int(round(float(c))) for c in value[:3]]
        except (TypeError, ValueError):
            return None
        if all(0 <= c <= 255 for c in channels):
            return "#" + "".join(f"{c:02x}" for c in channels)
    return None


def color_prop_names(props_schema: dict[str, Any]) -> list[str]:
    """Names of the single-color props declared by a program (``dd.Color``)."""
    return [
        name
        for name, spec in (props_schema or {}).items()
        if isinstance(spec, dict)
        and spec.get("type") == "str"
        and (spec.get("ui") or {}).get("control") == "color"
    ]


def clean_named_palettes(
    palettes: Any,
    props_schema: dict[str, Any],
    *,
    strict: bool,
) -> list[dict[str, Any]]:
    """Validate ``[{name, colors: {prop: hex}}]`` against the program's color props.

    ``strict`` raises ValueError on the first problem (the agent passed them);
    otherwise bad entries are dropped (carried forward from an earlier version).
    """
    def fail(message: str) -> None:
        if strict:
            raise ValueError(message)

    if palettes is None:
        return []
    if not isinstance(palettes, (list, tuple)):
        fail("palettes must be a list of {name, colors} entries")
        return []
    if len(palettes) > MAX_NAMED_PALETTES:
        fail(f"At most {MAX_NAMED_PALETTES} palettes, got {len(palettes)}")
        palettes = list(palettes)[:MAX_NAMED_PALETTES]
    color_props = set(color_prop_names(props_schema))
    cleaned: list[dict[str, Any]] = []
    for entry in palettes:
        if not isinstance(entry, dict):
            fail("Each palette must be a dict with 'name' and 'colors'")
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            fail("Each palette needs a name")
            continue
        name = name.strip()
        if len(name) > MAX_PALETTE_NAME_LENGTH:
            fail(f"Palette name '{name[:20]}...' is longer than {MAX_PALETTE_NAME_LENGTH} characters")
            continue
        colors = entry.get("colors")
        if not isinstance(colors, dict) or not colors:
            fail(f"Palette '{name}' needs colors as {{prop_name: '#rrggbb'}}")
            continue
        clean_colors: dict[str, str] = {}
        for prop, raw in colors.items():
            if prop not in color_props:
                known = ", ".join(sorted(color_props)) or "none"
                fail(f"Palette '{name}' sets '{prop}', which is not a color prop of this program (color props: {known})")
                clean_colors = {}
                break
            hex_value = normalize_hex_color(raw)
            if hex_value is None:
                fail(f"Palette '{name}' has an invalid color for '{prop}': {raw!r} (use '#rrggbb')")
                clean_colors = {}
                break
            clean_colors[prop] = hex_value
        if clean_colors:
            cleaned.append({"name": name, "colors": clean_colors})
    return cleaned


def matching_palette(
    palette: Any,
    props: dict[str, Any],
    props_schema: dict[str, Any],
) -> dict[str, Any] | None:
    """``{name, colors: [hex]}`` when its colors are exactly the color props' values, else None."""
    if not isinstance(palette, dict):
        return None
    name = palette.get("name")
    colors = palette.get("colors")
    if not isinstance(name, str) or not isinstance(colors, (list, tuple)) or not colors:
        return None
    hexes = [normalize_hex_color(c) for c in colors]
    if any(h is None for h in hexes):
        return None
    values = [normalize_hex_color((props or {}).get(prop)) for prop in color_prop_names(props_schema)]
    if not values or any(v is None for v in values) or set(values) != set(hexes):
        return None
    return {"name": name.strip()[:MAX_PALETTE_NAME_LENGTH], "colors": hexes}


def build_scalable_bundle(
    *,
    program_source: str,
    filename: str,
    worker_result: dict[str, Any],
    pinned_media: dict[str, Any],
    pinned_font_meta: list[dict[str, Any]],
    render_sizing: dict[str, Any] | None = None,
    palettes: list[dict[str, Any]] | None = None,
    palette: dict[str, Any] | None = None,
    render_cost: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build ``(full_bundle, safe_summary_info)`` from a worker render response.

    ``palettes`` (the program's named palettes), ``palette`` (the browsed palette
    a version was saved on) and ``render_cost`` (``{ms, width, height}`` of this
    render) are optional and recorded on both the bundle and the summary.
    """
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
    for key, value in (("palettes", palettes), ("palette", palette), ("render_cost", render_cost)):
        if value:
            bundle[key] = value
            summary_info[key] = value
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
    palettes: list[dict[str, Any]] | None = None,
    palette: dict[str, Any] | None = None,
    render_cost: dict[str, Any] | None = None,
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
        palettes=palettes,
        palette=palette,
        render_cost=render_cost,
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


@dataclass
class PrintEdits:
    """An edited print: the image editor's stack replayed over a print base.

    ``document`` is the stack document that made the edited pixels, its base
    naming the print render (``base.media_id``) it sat on.
    """
    media_id: int
    print_media_id: int
    working_document_id: int
    document: dict[str, Any]
    # Payload refs the document names -> frozen copies made when it was saved.
    payloads: dict[str, str] = field(default_factory=dict)
    info: dict[str, Any] = field(default_factory=dict)


async def print_source_summary(session: AsyncSession, media_id: int, profile_id: str) -> dict[str, Any] | None:
    """A print's safe source summary (its sidecar info), or None when the media is not a print."""
    companions = await companions_for_media(session, media_id, profile_id, include_paths=False)
    return next(
        (c for c in companions if c.get("format") == SCALABLE_SOURCE_FORMAT and c.get("status") == "available"),
        None,
    )


async def attach_print_edits(
    session: AsyncSession,
    *,
    media: MediaItem,
    profile_id: str,
    print_media_id: int,
    working_document_id: int,
    document: dict[str, Any],
    payloads: dict[str, str] | None = None,
) -> None:
    """Record that ``media`` is the editor's stack over the print ``print_media_id``.

    The sidecar's info mirrors the print's Controls summary; its file holds the
    stack document. The print base is pinned for as long as the edited media lives.
    """
    summary = await print_source_summary(session, print_media_id, profile_id)
    if summary is None:
        raise ValueError(f"Media {print_media_id} is not a print")
    payload = {
        "version": PRINT_EDITS_VERSION,
        "print_media_id": int(print_media_id),
        "working_document_id": int(working_document_id),
        "document": document,
        "payloads": dict(payloads or {}),
    }
    # Key order kept as the editor wrote it: its state hash reads the document as text.
    data = json.dumps(payload).encode("utf-8")
    info: dict[str, Any] = {k: summary[k] for k in _PRINT_EDITS_SUMMARY_KEYS if summary.get(k) is not None}
    info.update({
        "format": SCALABLE_EDITS_FORMAT,
        "format_version": PRINT_EDITS_VERSION,
        "mime_type": "application/json",
        "display_label": "Edited print",
        "print_media_id": int(print_media_id),
        "working_document_id": int(working_document_id),
        "sha256": hashlib.sha256(data).hexdigest(),
        "byte_size": len(data),
        "descriptor": {"print_media_id": int(print_media_id)},
    })
    await attach_sidecars(
        session,
        media=media,
        sidecars=[OutputSidecar(info=info, data=data)],
        profile_id=profile_id,
        allow_internal_scalable=True,
    )
    await acquire_media_owner(
        session,
        media_id=int(print_media_id),
        root_kind=SCALABLE_OWNER_ROOT_KIND,
        root_id=str(media.id),
        role="print_base",
        idempotency_key=f"scalable-print-base:{media.id}:{print_media_id}",
        allow_deleted=True,
    )


async def load_print_edits(session: AsyncSession, media_id: int, profile_id: str) -> PrintEdits | None:
    """The edited-print record on ``media_id``, or None for anything else."""
    companions = await companions_for_media(session, media_id, profile_id, include_paths=True)
    record = next(
        (c for c in companions if c.get("format") == SCALABLE_EDITS_FORMAT and c.get("status") == "available"),
        None,
    )
    if record is None or not record.get("file"):
        return None
    path = Path(record["file"])
    if not path.is_file():
        return None
    try:
        payload = json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
        info = {k: v for k, v in record.items() if k != "file"}
        return PrintEdits(
            media_id=int(media_id),
            print_media_id=int(payload["print_media_id"]),
            working_document_id=int(payload["working_document_id"]),
            document=dict(payload["document"]),
            payloads=dict(payload.get("payloads") or {}),
            info=info,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def rebased_print_document(document: dict[str, Any], base: MediaItem) -> dict[str, Any]:
    """The stack document moved onto a new render of its print.

    Only the base pixels change. Asset and revision name the lineage saves
    commit against, and the document's size stays its coordinate space: a
    render at another resolution is drawn into it, so every edit keeps its place.
    """
    out = json.loads(json.dumps(document))
    base_ref = dict(out.get("base") or {})
    base_ref.update(media_id=int(base.id), file_hash=base.file_hash)
    base_ref.pop("payload_ref", None)
    out["base"] = base_ref
    return out


def merge_scalable_props(
    loaded: LoadedScalableSource,
    plain_overrides: dict[str, Any] | None = None,
    staged_overrides: dict[str, Any] | None = None,
    pinned_overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Overlay prop overrides on a version's stored props as ``(plain, staged_images, pinned_media)``.

    Stored image props ride in ``staged_images``/``pinned_media``; a plain
    override (including ``None``) replaces an image prop, and an image override
    replaces a plain value.
    """
    bundle = loaded.bundle
    stored_pinned = dict(bundle.get("pinned_media") or {})
    plain = {k: v for k, v in (bundle.get("props") or {}).items() if k not in stored_pinned}
    staged = dict(loaded.staged_images)
    pinned = dict(stored_pinned)
    for k, v in (plain_overrides or {}).items():
        plain[k] = v
        staged.pop(k, None)
        pinned.pop(k, None)
    for k, v in (staged_overrides or {}).items():
        staged[k] = v
        plain.pop(k, None)
    for k, v in (pinned_overrides or {}).items():
        pinned[k] = v
    return plain, staged, pinned


def stored_render_sizing(bundle: dict[str, Any], media_width: int | None) -> dict[str, Any]:
    """The sizing a version was rendered at: ``{width|height|dpi|long_edge}``, possibly empty."""
    stored = bundle.get("render_sizing")
    if isinstance(stored, dict):
        return {
            k: v for k, v in stored.items()
            if k in ("width", "height", "dpi", "long_edge") and v is not None
        }
    if bundle.get("physical") and bundle.get("default_dpi"):
        return {"dpi": float(bundle["default_dpi"])}
    if media_width:
        return {"width": int(media_width)}
    return {}


async def read_pinned_font_snapshots(loaded: LoadedScalableSource) -> list[tuple[str, bytes]]:
    """Read a loaded source's pinned fonts as ``(filename, bytes)`` for a fresh bundle."""
    snapshots: list[tuple[str, bytes]] = []
    for f in loaded.pinned_fonts:
        p = Path(str(f.get("path") or ""))
        if not p.is_file():
            raise ScalableSourceMissingInputError(
                f"Pinned font file unavailable: {f.get('filename') or p.name}"
            )
        snapshots.append((str(f.get("filename") or p.name), await asyncio.to_thread(p.read_bytes)))
    return snapshots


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

    registered = dd.register_fonts(RENDER_FONTS_DIR) if RENDER_FONTS_DIR.is_dir() else []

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
                "bundled": fam in registered or bool(entry.get("bundled", False)),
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
