"""Tests for Scalable Image worker, bundle/retention/firewall, and production export."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import select

from asset_service import create_asset_from_media
from database import MediaItem, MediaOwner, MediaSidecar, StorageObject
from generation_queue import GenerationQueue
from media_sidecars import (
    companions_for_media,
    import_portable_manifest,
    write_portable_manifest,
)
from scalable_image_bundle import (
    SCALABLE_FONT_FORMAT,
    SCALABLE_OWNER_ROOT_KIND,
    SCALABLE_SOURCE_FORMAT,
    attach_scalable_source,
    doodla_props_to_input_specs,
    list_available_fonts,
    load_scalable_source,
)
from scalable_image_worker import (
    ScalableImageProgramError,
    ScalableImageSandboxError,
    ScalableImageTimeoutError,
    run_scalable_worker,
)
from storage_service import object_path, reconcile_storage, stage_managed_media
from tests.helpers.media import create_media_item
from tests.test_storage_service import _delete_asset

CARD_PROGRAM = '''\
import doodla as dd

@dd.program(size=("5in", "7in"))
def invite(
    p,
    title: str = "SPRING GALA",
    accent: dd.Color = "#2E6F5E",
    photo: dd.Image = None,
    copies: int = 2,
    border: bool = True,
):
    p.background("#FAF7F2")
    if photo is not None:
        p.image(photo, 0, 0, p.width, p.height * 0.45, fit=dd.COVER)
    if border:
        p.no_stroke()
        p.fill(accent)
        p.rect(0, p.height * 0.48, p.width, p.height * 0.02)
    p.fill(accent)
    p.text(title, x=p.width * 0.08, y=p.height * 0.65, font="Inter", font_size=p.width * 0.08)
'''

UNITLESS_PROGRAM = '''\
import doodla as dd

@dd.program(size=(400, 200))
def banner(p, headline: str = "HELLO"):
    p.background("#1C2331")
    p.fill("#F5F3EE")
    p.text(headline, x=p.width * 0.1, y=p.height * 0.6, font="Inter", font_size=p.height * 0.25)
'''


def _make_png_bytes(width: int = 120, height: int = 80, color=(180, 90, 50, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_worker_preview_render_and_props_schema(tmp_path):
    out_preview = tmp_path / "preview.png"
    preview = await run_scalable_worker({
        "mode": "preview",
        "program_source": CARD_PROGRAM,
        "filename": "invite.py",
        "props": {"title": "AUTUMN"},
        "output_path": str(out_preview),
    })
    assert out_preview.is_file()
    assert preview["physical"] is True
    assert preview["program_name"] == "invite"
    assert max(preview["width"], preview["height"]) == 768
    assert preview["resolved_props"]["title"] == "AUTUMN"

    specs = doodla_props_to_input_specs(preview["dd_props"])
    assert specs["title"]["type"] == "str"
    assert specs["title"]["default"] == "SPRING GALA"
    assert specs["accent"]["type"] == "str"
    assert specs["accent"]["ui"]["control"] == "color"
    assert specs["photo"]["type"] == "media"
    assert specs["photo"]["optional"] is True
    assert specs["copies"]["type"] == "int"
    assert specs["border"]["type"] == "bool"

    out_render = tmp_path / "render.png"
    rendered = await run_scalable_worker({
        "mode": "render",
        "program_source": CARD_PROGRAM,
        "filename": "invite.py",
        "dpi": 150,
        "output_path": str(out_render),
    })
    assert (rendered["width"], rendered["height"]) == (750, 1050)
    with Image.open(out_render) as img:
        assert img.size == (750, 1050)
        dpi = img.info.get("dpi")
        assert dpi is not None and abs(dpi[0] - 150) < 2

    fonts = list_available_fonts()
    families = {f["family"] for f in fonts}
    assert "Inter" in families
    assert any("Liberation" in fam for fam in families)


@pytest.mark.asyncio
async def test_worker_error_line_numbers_and_sandbox_boundaries(tmp_path):
    # Syntax error points at user file & line
    with pytest.raises(ScalableImageProgramError) as exc_info:
        await run_scalable_worker({
            "mode": "preview",
            "program_source": "import doodla as dd\n\n@dd.program(size=(100, 100))\ndef bad(p\n    pass\n",
            "filename": "broken.py",
            "output_path": str(tmp_path / "a.png"),
        })
    assert "broken.py:4" in str(exc_info.value)

    # Runtime error inside program points at exact line in user file
    with pytest.raises(ScalableImageProgramError) as exc_info:
        await run_scalable_worker({
            "mode": "preview",
            "program_source": (
                "import doodla as dd\n"
                "@dd.program(size=(100, 100))\n"
                "def boom(p):\n"
                "    x = 1 / 0\n"
            ),
            "filename": "boom.py",
            "output_path": str(tmp_path / "b.png"),
        })
    assert "boom.py:4" in str(exc_info.value)
    assert "ZeroDivisionError" in str(exc_info.value)

    # Disallowed imports blocked
    for bad_import in ("import os", "import subprocess", "import socket", "from PIL import Image", "import doodla._internal"):
        with pytest.raises(ScalableImageSandboxError):
            await run_scalable_worker({
                "mode": "preview",
                "program_source": f"{bad_import}\nimport doodla as dd\n@dd.program(size=(64, 64))\ndef f(p): pass\n",
                "filename": "escape.py",
                "output_path": str(tmp_path / "c.png"),
            })

    # Direct host file read via open(), dd.load_image(), p.load_image(), and p.image() all blocked
    for bad_call in (
        "open('/etc/passwd')",
        "dd.load_image('/etc/passwd')",
        "p.load_image('/etc/passwd')",
        "p.image('/etc/passwd', 0, 0)",
    ):
        with pytest.raises(ScalableImageSandboxError):
            await run_scalable_worker({
                "mode": "preview",
                "program_source": (
                    "import doodla as dd\n"
                    "@dd.program(size=(64, 64))\n"
                    "def f(p):\n"
                    f"    {bad_call}\n"
                ),
                "filename": "fs.py",
                "output_path": str(tmp_path / "d.png"),
            })

    # Hard timeout kills infinite loop
    with pytest.raises(ScalableImageTimeoutError):
        await run_scalable_worker(
            {
                "mode": "preview",
                "program_source": (
                    "import doodla as dd\n"
                    "@dd.program(size=(64, 64))\n"
                    "def hang(p):\n"
                    "    while True:\n"
                    "        pass\n"
                ),
                "filename": "hang.py",
                "output_path": str(tmp_path / "f.png"),
            },
            timeout=1.5,
        )


@pytest.mark.asyncio
async def test_bundle_retention_firewall_and_production_export(client, db_session, tmp_path):
    photo_bytes = _make_png_bytes(160, 120, (40, 120, 190, 255))
    photo_path = tmp_path / "hero_photo.png"
    photo_path.write_bytes(photo_bytes)

    render_path = tmp_path / "invite_render.png"
    worker_res = await run_scalable_worker({
        "mode": "render",
        "program_source": CARD_PROGRAM,
        "filename": "invite.py",
        "props": {"title": "SUMMER"},
        "staged_images": {"photo": str(photo_path)},
        "dpi": 150,
        "output_path": str(render_path),
    })

    # Pick a bundled Liberation font to simulate a custom user font file pinned via scalable_image.font
    repo_root = Path(__file__).resolve().parents[1]
    custom_font = next((repo_root / "render_fonts").glob("*.ttf"))

    async with db_session() as session:
        photo_item = await create_media_item(
            session,
            file_path=photo_path,
            file_hash=hashlib.sha256(photo_bytes).hexdigest(),
        )
        render_bytes = render_path.read_bytes()
        render_item = await create_media_item(
            session,
            file_path=render_path,
            file_hash=hashlib.sha256(render_bytes).hexdigest(),
            width=worker_res["width"],
            height=worker_res["height"],
        )
        await stage_managed_media(session, media=photo_item, profile_id="default")
        await stage_managed_media(session, media=render_item, profile_id="default")
        photo_asset = await create_asset_from_media(session, media_id=photo_item.id)
        render_asset = await create_asset_from_media(session, media_id=render_item.id)

        await attach_scalable_source(
            session,
            media=render_item,
            profile_id="default",
            program_source=CARD_PROGRAM,
            filename="invite.py",
            worker_result=worker_res,
            pinned_media={"photo": photo_item.id},
            font_files=[custom_font],
        )
        await session.commit()

        photo_id = photo_item.id
        render_id = render_item.id
        photo_asset_id = photo_asset.id
        render_asset_id = render_asset.id

        # 1. info_json (flattened into sidecars) must NEVER carry raw program_source
        sidecars = await companions_for_media(session, render_id, "default", include_paths=False)
        src_sc = next(s for s in sidecars if s["format"] == SCALABLE_SOURCE_FORMAT)
        assert "program_source" not in src_sc
        assert src_sc["physical"] is True
        assert src_sc["document_width"] == 360.0
        assert src_sc["document_height"] == 504.0
        assert any(s["format"] == SCALABLE_FONT_FORMAT for s in sidecars)

        # 2. Firewall: portable manifest export & import strip scalable_image.* while keeping normal sidecars
        from media_sidecars import attach_sidecars
        from providers.base import OutputSidecar

        normal_payload = b'{"ok": true}'
        normal_sha = hashlib.sha256(normal_payload).hexdigest()
        normal_sidecar = OutputSidecar(
            info={
                "format": "test.companion",
                "format_version": 1,
                "mime_type": "application/json",
                "sha256": normal_sha,
                "byte_size": len(normal_payload),
            },
            data=normal_payload,
        )

        # 2a. Export with ONLY scalable_image.* writes no .stimma-sidecars.json file
        export_only_internal = tmp_path / "export_only_internal.png"
        export_only_internal.write_bytes(render_bytes)
        export_records = await companions_for_media(session, render_id, "default", include_paths=True)
        await write_portable_manifest(export_only_internal, export_records)
        assert not Path(str(export_only_internal) + ".stimma-sidecars.json").exists()

        # 2b. Export with mixed normal + scalable_image.* writes ONLY the normal sidecar
        await attach_sidecars(session, media=render_item, sidecars=[normal_sidecar], profile_id="default")
        export_mixed = tmp_path / "export_mixed.png"
        export_mixed.write_bytes(render_bytes)
        mixed_records = await companions_for_media(session, render_id, "default", include_paths=True)
        await write_portable_manifest(export_mixed, mixed_records)
        mixed_manifest = Path(str(export_mixed) + ".stimma-sidecars.json")
        assert mixed_manifest.is_file()
        manifest_data = json.loads(mixed_manifest.read_text(encoding="utf-8"))
        manifest_formats = [entry["format"] for entry in manifest_data["sidecars"]]
        assert manifest_formats == ["test.companion"]

        # 2c. Valid portable manifest containing both a normal sidecar and forged scalable_image.source
        # imports ONLY the normal sidecar and drops the forged scalable_image.source
        smuggled_media = tmp_path / "smuggled.png"
        smuggled_bytes = _make_png_bytes(32, 32)
        smuggled_media.write_bytes(smuggled_bytes)
        smuggled_media_sha = hashlib.sha256(smuggled_bytes).hexdigest()
        smuggled_dir = tmp_path / "smuggled.png.sidecars"
        smuggled_dir.mkdir()
        normal_file = smuggled_dir / "state_0.bin"
        normal_file.write_bytes(normal_payload)
        forged_blob = smuggled_dir / "state_1.bin"
        forged_payload = b'{"program_source": "evil"}'
        forged_blob.write_bytes(forged_payload)
        smuggled_manifest = Path(str(smuggled_media) + ".stimma-sidecars.json")
        smuggled_manifest.write_text(json.dumps({
            "version": 1,
            "primary_sha256": smuggled_media_sha,
            "sidecars": [
                {
                    "format": "test.companion",
                    "format_version": 1,
                    "mime_type": "application/json",
                    "sha256": normal_sha,
                    "byte_size": len(normal_payload),
                    "file": str(normal_file.relative_to(tmp_path)),
                },
                {
                    "format": SCALABLE_SOURCE_FORMAT,
                    "format_version": 1,
                    "mime_type": "application/json",
                    "sha256": hashlib.sha256(forged_payload).hexdigest(),
                    "byte_size": len(forged_payload),
                    "file": str(forged_blob.relative_to(tmp_path)),
                },
            ],
        }))
        smuggled_item = await create_media_item(
            session,
            file_path=smuggled_media,
            file_hash=smuggled_media_sha,
        )
        await import_portable_manifest(
            session, media=smuggled_item, source=smuggled_media, profile_id="default"
        )
        imported_formats = [
            s["format"]
            for s in await companions_for_media(session, smuggled_item.id, "default", include_paths=False)
        ]
        assert imported_formats == ["test.companion"]

        # 2d. Provider ingestion path (default allow_internal_scalable=False) strips reserved scalable formats (S3)
        provider_target_path = tmp_path / "provider_out.png"
        provider_target_bytes = _make_png_bytes(48, 48)
        provider_target_path.write_bytes(provider_target_bytes)
        provider_item = await create_media_item(
            session,
            file_path=provider_target_path,
            file_hash=hashlib.sha256(provider_target_bytes).hexdigest(),
        )
        await attach_sidecars(
            session,
            media=provider_item,
            sidecars=[
                normal_sidecar,
                OutputSidecar(
                    info={
                        "format": SCALABLE_SOURCE_FORMAT,
                        "format_version": 1,
                        "mime_type": "application/json",
                        "sha256": hashlib.sha256(forged_payload).hexdigest(),
                        "byte_size": len(forged_payload),
                    },
                    data=forged_payload,
                ),
                OutputSidecar(
                    info={
                        "format": SCALABLE_FONT_FORMAT,
                        "format_version": 1,
                        "mime_type": "font/ttf",
                        "sha256": hashlib.sha256(b"font").hexdigest(),
                        "byte_size": 4,
                    },
                    data=b"font",
                ),
            ],
            profile_id="default",
        )
        provider_formats = [
            s["format"]
            for s in await companions_for_media(session, provider_item.id, "default", include_paths=False)
        ]
        assert provider_formats == ["test.companion"]

        # 3. Firewall: GenerationQueue provider input resolution keeps normal sidecars and excludes scalable_image.*
        queue = GenerationQueue()
        resolved_params = await queue._resolve_media_ids_in_params(session, {"input_images": [render_id]})
        assert "_media_sidecars" in resolved_params
        resolved_sidecar_formats = [
            s["format"]
            for records in resolved_params["_media_sidecars"].values()
            for s in records
        ]
        assert resolved_sidecar_formats == ["test.companion"]

        # Locate managed storage objects to verify retention & cleanup
        photo_storage = await session.get(StorageObject, photo_item.storage_object_id)
        photo_blob = object_path("default", photo_storage.object_key)
        font_row = await session.scalar(
            select(MediaSidecar).where(
                MediaSidecar.media_id == render_id,
                MediaSidecar.format == SCALABLE_FONT_FORMAT,
            )
        )
        font_storage = await session.get(StorageObject, font_row.storage_object_id)
        font_blob = object_path("default", font_storage.object_key)

    # 3b. Asset revisions endpoint includes scalable sidecar summaries for version downloads (S5)
    rev_resp = await client.get(f"/api/assets/{render_asset_id}/revisions")
    assert rev_resp.status_code == 200, rev_resp.text
    rev_payload = rev_resp.json()
    assert any(
        s.get("format") == SCALABLE_SOURCE_FORMAT
        for s in (rev_payload["revisions"][0].get("sidecars") or [])
    )
    assert any(
        s.get("format") == SCALABLE_SOURCE_FORMAT
        for s in (rev_payload["items"][0]["media"].get("sidecars") or [])
    )

    # 4. Deleting the input photo asset must NOT delete its underlying blob while pinned
    await _delete_asset(client, photo_asset_id)
    assert photo_blob.is_file()

    # 5. Production export still succeeds at 300 DPI PNG, 16-bit PNG, JPEG, and WebP (with EXIF DPI)!
    resp_300 = await client.post(
        f"/api/media/{render_id}/scalable-export",
        json={"format": "png", "bits": 8, "dpi": 300},
    )
    assert resp_300.status_code == 200, resp_300.text
    assert resp_300.headers["X-Export-Width"] == "1500"
    assert resp_300.headers["X-Export-Height"] == "2100"
    with Image.open(io.BytesIO(resp_300.content)) as exported:
        assert exported.size == (1500, 2100)
        dpi = exported.info.get("dpi")
        assert dpi is not None and abs(dpi[0] - 300) < 2

    resp_16 = await client.post(
        f"/api/media/{render_id}/scalable-export",
        json={"format": "png", "bits": 16, "dpi": 72},
    )
    assert resp_16.status_code == 200, resp_16.text
    assert resp_16.headers["X-Export-Width"] == "360"
    assert resp_16.headers["X-Export-Height"] == "504"
    # Verify 16-bit PNG IHDR bit depth byte (offset 24 in PNG stream)
    assert resp_16.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert resp_16.content[24] == 16

    resp_jpg = await client.post(
        f"/api/media/{render_id}/scalable-export",
        json={"format": "jpeg", "quality": 90, "dpi": 100},
    )
    assert resp_jpg.status_code == 200, resp_jpg.text
    assert resp_jpg.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(resp_jpg.content)) as jpg_img:
        assert jpg_img.size == (500, 700)

    resp_webp = await client.post(
        f"/api/media/{render_id}/scalable-export",
        json={"format": "webp", "quality": 85, "dpi": 300},
    )
    assert resp_webp.status_code == 200, resp_webp.text
    assert resp_webp.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(resp_webp.content)) as webp_img:
        assert webp_img.size == (1500, 2100)
        exif = webp_img.getexif()
        assert exif.get(296) == 2
        assert abs(float(exif.get(282)) - 300.0) < 1.0
        assert abs(float(exif.get(283)) - 300.0) < 1.0

    # Non-scalable media returns 400
    async with db_session() as session:
        plain_path = tmp_path / "plain.png"
        plain_path.write_bytes(_make_png_bytes(40, 40))
        plain = await create_media_item(
            session,
            file_path=plain_path,
            file_hash=hashlib.sha256(plain_path.read_bytes()).hexdigest(),
        )
        await session.commit()
        plain_id = plain.id
    resp_400 = await client.post(f"/api/media/{plain_id}/scalable-export", json={"format": "png", "dpi": 150})
    assert resp_400.status_code == 400

    # 6. Deleting the Scalable Image permanently releases the pin and GCs both the photo blob and font blob
    await _delete_asset(client, render_asset_id)
    async with db_session() as session:
        remaining_owners = (await session.scalars(
            select(MediaOwner).where(
                MediaOwner.root_kind == SCALABLE_OWNER_ROOT_KIND,
                MediaOwner.root_id == str(render_id),
                MediaOwner.deleted_at.is_(None),
            )
        )).all()
        assert remaining_owners == []
        assert await session.get(MediaItem, render_id) is None
        assert await session.get(MediaItem, photo_id) is None
        report = await reconcile_storage(session, profile_id="default")
        assert photo_storage.id not in report["orphan_storage_objects"]
        assert font_storage.id not in report["orphan_storage_objects"]
    assert not photo_blob.exists()
    assert not font_blob.exists()


@pytest.mark.asyncio
async def test_unitless_scalable_export_scale_multiplier(client, db_session, tmp_path):
    render_path = tmp_path / "banner.png"
    worker_res = await run_scalable_worker({
        "mode": "render",
        "program_source": UNITLESS_PROGRAM,
        "filename": "banner.py",
        "output_path": str(render_path),
    })
    assert (worker_res["width"], worker_res["height"]) == (1280, 640)

    async with db_session() as session:
        item = await create_media_item(
            session,
            file_path=render_path,
            file_hash=hashlib.sha256(render_path.read_bytes()).hexdigest(),
            width=worker_res["width"],
            height=worker_res["height"],
        )
        await stage_managed_media(session, media=item, profile_id="default")
        await attach_scalable_source(
            session,
            media=item,
            profile_id="default",
            program_source=UNITLESS_PROGRAM,
            filename="banner.py",
            worker_result=worker_res,
            pinned_media={},
            font_files=[],
        )
        await session.commit()
        media_id = item.id

        loaded = await load_scalable_source(session, media_id, "default")
        assert loaded is not None
        assert loaded.bundle["physical"] is False

    resp_2x = await client.post(
        f"/api/media/{media_id}/scalable-export",
        json={"format": "png", "scale": 2.0},
    )
    assert resp_2x.status_code == 200, resp_2x.text
    assert resp_2x.headers["X-Export-Width"] == "2560"
    assert resp_2x.headers["X-Export-Height"] == "1280"


@pytest.mark.asyncio
async def test_worker_runs_without_os_sandbox_binaries(monkeypatch, tmp_path):
    """Worker executes directly via sys.executable with no bwrap/sandbox-exec host dependency."""
    import shutil
    import scalable_image_worker as worker_mod

    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: None)

    launched_cmds: list[tuple[str, ...]] = []
    real_exec = worker_mod.asyncio.create_subprocess_exec

    async def _record_exec(*cmd, **kwargs):
        launched_cmds.append(tuple(str(c) for c in cmd))
        return await real_exec(*cmd, **kwargs)

    monkeypatch.setattr(worker_mod.asyncio, "create_subprocess_exec", _record_exec)

    out_path = tmp_path / "cross_platform.png"
    res = await run_scalable_worker({
        "mode": "preview",
        "program_source": CARD_PROGRAM,
        "filename": "card.py",
        "output_path": str(out_path),
        "output_root": str(tmp_path),
    })
    assert res["ok"] is True
    assert out_path.is_file()
    assert out_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert len(launched_cmds) == 1
    assert launched_cmds[0][0] == worker_mod.sys.executable
    assert not any("bwrap" in part or "sandbox-exec" in part for part in launched_cmds[0])


class _FakeWin32ConfinedOps:
    """Handle-anchored POSIX dir_fd simulation of ``_RealWin32ConfinedOps`` for testing on POSIX."""

    def __init__(self, worker_mod) -> None:
        self._w = worker_mod
        self._next_handle = 1000
        self.open_handles: dict[int, dict[str, object]] = {}
        self.reparse_inodes: set[tuple[int, int]] = set()
        self.zero_ino_inodes: set[tuple[int, int]] = set()
        self.readonly_inodes: set[tuple[int, int]] = set()
        self.cleared_inodes: list[tuple[int, int]] = []
        self.opened_dir_access_and_share: list[tuple[int, int]] = []

    @staticmethod
    def inode_of(path: Path) -> tuple[int, int]:
        import os

        st = os.lstat(path)
        return (int(st.st_dev), int(st.st_ino))

    def _alloc(
        self,
        *,
        fd: int | None,
        attrs: int,
        dev: int,
        ino: int,
        parent_fd: int | None = None,
        rel_name: str | None = None,
    ) -> int:
        h = self._next_handle
        self._next_handle += 1
        self.open_handles[h] = {
            "fd": fd,
            "parent_fd": parent_fd,
            "rel_name": rel_name,
            "attrs": attrs,
            "dev": dev,
            "ino": ino,
            "file_type": self._w._WIN_FILE_TYPE_DISK,
            "delete_on_close": False,
        }
        return h

    def open_dir_root(self, path: str, *, desired_access: int, share_mode: int) -> int:
        import os
        import stat

        w = self._w
        norm = os.path.normpath(os.path.abspath(path))
        st = os.lstat(norm)
        ino_key = (int(st.st_dev), int(st.st_ino))
        is_reparse = stat.S_ISLNK(st.st_mode) or ino_key in self.reparse_inodes
        reported_ino = 0 if ino_key in self.zero_ino_inodes else int(st.st_ino)
        if is_reparse:
            attrs = w._WIN_FILE_ATTRIBUTE_REPARSE_POINT
            if stat.S_ISDIR(st.st_mode):
                attrs |= w._WIN_FILE_ATTRIBUTE_DIRECTORY
            return self._alloc(fd=None, attrs=attrs, dev=int(st.st_dev), ino=reported_ino)

        is_dir = stat.S_ISDIR(st.st_mode)
        parent_fd: int | None = None
        rel_name: str | None = None
        if is_dir:
            self.opened_dir_access_and_share.append((desired_access, share_mode))
            fd = os.open(norm, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
            attrs = w._WIN_FILE_ATTRIBUTE_DIRECTORY
            if desired_access & w._WIN_DELETE:
                parent_path = os.path.dirname(norm)
                rel_name = os.path.basename(norm)
                if parent_path and rel_name:
                    parent_fd = os.open(parent_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        else:
            fd = os.open(norm, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            attrs = w._WIN_FILE_ATTRIBUTE_NORMAL
        if ino_key in self.readonly_inodes:
            attrs |= w._WIN_FILE_ATTRIBUTE_READONLY
        return self._alloc(
            fd=fd,
            attrs=attrs,
            dev=int(st.st_dev),
            ino=reported_ino,
            parent_fd=parent_fd,
            rel_name=rel_name,
        )

    def open_relative(
        self,
        parent_handle: int,
        name: str,
        *,
        desired_access: int,
        share_mode: int,
        create_disposition: int,
        create_options: int,
        file_attributes: int = 0,
    ) -> int:
        import os
        import stat

        w = self._w
        parent = self.open_handles.get(parent_handle)
        if parent is None or parent["fd"] is None:
            raise OSError(f"Invalid parent directory handle: {parent_handle}")
        if name in ("", ".", "..") or "/" in name or "\\" in name or ":" in name or "\x00" in name:
            raise PermissionError(f"Invalid relative component: {name!r}")
        parent_fd = int(parent["fd"])

        try:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            st = None

        if st is not None:
            ino_key = (int(st.st_dev), int(st.st_ino))
            is_reparse = stat.S_ISLNK(st.st_mode) or ino_key in self.reparse_inodes
            if is_reparse and (create_options & w._NT_FILE_OPEN_REPARSE_POINT):
                if create_disposition == w._NT_FILE_CREATE:
                    raise FileExistsError(name)
                attrs = w._WIN_FILE_ATTRIBUTE_REPARSE_POINT
                if stat.S_ISDIR(st.st_mode):
                    attrs |= w._WIN_FILE_ATTRIBUTE_DIRECTORY
                reported_ino = 0 if ino_key in self.zero_ino_inodes else int(st.st_ino)
                return self._alloc(
                    fd=None,
                    attrs=attrs,
                    dev=int(st.st_dev),
                    ino=reported_ino,
                    parent_fd=os.dup(parent_fd) if (desired_access & w._WIN_DELETE) else None,
                    rel_name=name if (desired_access & w._WIN_DELETE) else None,
                )

        if create_options & w._NT_FILE_DIRECTORY_FILE:
            if st is None:
                if create_disposition in (w._NT_FILE_CREATE, w._NT_FILE_OPEN_IF):
                    os.mkdir(name, 0o700, dir_fd=parent_fd)
                    st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                else:
                    raise FileNotFoundError(name)
            elif create_disposition == w._NT_FILE_CREATE:
                raise FileExistsError(name)
            if not stat.S_ISDIR(st.st_mode):
                raise NotADirectoryError(name)
            self.opened_dir_access_and_share.append((desired_access, share_mode))
            fd = os.open(
                name,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent_fd,
            )
            fst = os.fstat(fd)
            ino_key = (int(fst.st_dev), int(fst.st_ino))
            attrs = w._WIN_FILE_ATTRIBUTE_DIRECTORY
            if ino_key in self.readonly_inodes:
                attrs |= w._WIN_FILE_ATTRIBUTE_READONLY
            reported_ino = 0 if ino_key in self.zero_ino_inodes else int(fst.st_ino)
            return self._alloc(
                fd=fd,
                attrs=attrs,
                dev=int(fst.st_dev),
                ino=reported_ino,
                parent_fd=os.dup(parent_fd) if (desired_access & w._WIN_DELETE) else None,
                rel_name=name if (desired_access & w._WIN_DELETE) else None,
            )

        if create_options & w._NT_FILE_NON_DIRECTORY_FILE:
            if st is not None and stat.S_ISDIR(st.st_mode):
                raise IsADirectoryError(name)
            if create_disposition == w._NT_FILE_OPEN:
                if st is None:
                    raise FileNotFoundError(name)
                ino_key = (int(st.st_dev), int(st.st_ino))
                attrs = w._WIN_FILE_ATTRIBUTE_NORMAL
                if ino_key in self.readonly_inodes:
                    attrs |= w._WIN_FILE_ATTRIBUTE_READONLY
                reported_ino = 0 if ino_key in self.zero_ino_inodes else int(st.st_ino)
                if desired_access & w._WIN_DELETE:
                    return self._alloc(
                        fd=None,
                        attrs=attrs,
                        dev=int(st.st_dev),
                        ino=reported_ino,
                        parent_fd=os.dup(parent_fd),
                        rel_name=name,
                    )
                fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
                return self._alloc(fd=fd, attrs=attrs, dev=int(st.st_dev), ino=reported_ino)

            open_flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            if create_disposition == w._NT_FILE_CREATE:
                open_flags |= os.O_EXCL
            fd = os.open(name, open_flags, 0o600, dir_fd=parent_fd)
            fst = os.fstat(fd)
            ino_key = (int(fst.st_dev), int(fst.st_ino))
            attrs = w._WIN_FILE_ATTRIBUTE_NORMAL
            if ino_key in self.readonly_inodes:
                attrs |= w._WIN_FILE_ATTRIBUTE_READONLY
            reported_ino = 0 if ino_key in self.zero_ino_inodes else int(fst.st_ino)
            return self._alloc(fd=fd, attrs=attrs, dev=int(fst.st_dev), ino=reported_ino)

        # General open (directory or regular file), as used by _restore_writable_tree and _remove_confined_tree.
        if st is None:
            raise FileNotFoundError(name)
        ino_key = (int(st.st_dev), int(st.st_ino))
        reported_ino = 0 if ino_key in self.zero_ino_inodes else int(st.st_ino)
        if stat.S_ISDIR(st.st_mode):
            self.opened_dir_access_and_share.append((desired_access, share_mode))
            fd = os.open(
                name,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent_fd,
            )
            attrs = w._WIN_FILE_ATTRIBUTE_DIRECTORY
        else:
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
            attrs = w._WIN_FILE_ATTRIBUTE_NORMAL
        if ino_key in self.readonly_inodes:
            attrs |= w._WIN_FILE_ATTRIBUTE_READONLY
        return self._alloc(
            fd=fd,
            attrs=attrs,
            dev=int(st.st_dev),
            ino=reported_ino,
            parent_fd=os.dup(parent_fd) if (desired_access & w._WIN_DELETE) else None,
            rel_name=name if (desired_access & w._WIN_DELETE) else None,
        )

    def list_dir_handle(self, dir_handle: int) -> list[str]:
        entry = self.open_handles.get(dir_handle)
        if entry is None or entry["fd"] is None:
            raise OSError(f"Invalid directory handle: {dir_handle}")
        return self._w._listdir_fd_fresh(int(entry["fd"]))

    def get_handle_info(self, handle: int):
        entry = self.open_handles.get(handle)
        if entry is None:
            raise OSError(f"Invalid handle: {handle}")
        return self._w._Win32HandleInfo(
            attributes=int(entry["attrs"]),
            dev=int(entry["dev"]),
            ino=int(entry["ino"]),
            file_type=int(entry["file_type"]),
        )

    def set_end_of_file(self, handle: int) -> None:
        import os

        entry = self.open_handles.get(handle)
        if entry is None or entry["fd"] is None:
            raise OSError(f"Cannot truncate handle: {handle}")
        os.ftruncate(int(entry["fd"]), 0)

    def make_readonly_tree(self, root: Path) -> None:
        """Windows ``_make_readonly_tree``: set FILE_ATTRIBUTE_READONLY on staged files only.

        On POSIX the real helper chmods files 0o444 and directories 0o555, which the fake's
        attribute-based ``clear_readonly`` never undoes, so a render under this fake would
        leave an undeletable staging tree behind. Track the attribute in the fake instead.
        """
        import os

        for dirpath, _dirnames, filenames in os.walk(root):
            for fname in filenames:
                self.readonly_inodes.add(self.inode_of(Path(dirpath) / fname))

    def clear_readonly(self, handle: int, current_attributes: int) -> None:
        entry = self.open_handles.get(handle)
        if entry is None:
            raise OSError(f"Invalid handle: {handle}")
        ino_key = (int(entry["dev"]), int(entry["ino"]))
        self.readonly_inodes.discard(ino_key)
        entry["attrs"] = current_attributes & ~self._w._WIN_FILE_ATTRIBUTE_READONLY
        self.cleared_inodes.append(ino_key)

    def mark_delete_on_close(self, handle: int) -> None:
        entry = self.open_handles.get(handle)
        if entry is None:
            raise OSError(f"Invalid handle: {handle}")
        entry["delete_on_close"] = True

    def dup_handle(self, handle: int) -> int:
        import os

        entry = self.open_handles.get(handle)
        if entry is None:
            raise OSError(f"Invalid handle: {handle}")
        dup_fd = os.dup(int(entry["fd"])) if entry["fd"] is not None else None
        dup_pfd = os.dup(int(entry["parent_fd"])) if entry["parent_fd"] is not None else None
        h = self._next_handle
        self._next_handle += 1
        self.open_handles[h] = {**entry, "fd": dup_fd, "parent_fd": dup_pfd}
        return h

    def close_handle(self, handle: int) -> None:
        import os

        entry = self.open_handles.pop(handle, None)
        if entry is None:
            return
        w = self._w
        try:
            if entry["delete_on_close"] and entry["parent_fd"] is not None and entry["rel_name"] is not None:
                pfd = int(entry["parent_fd"])
                name = str(entry["rel_name"])
                try:
                    cur_st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
                    if (int(cur_st.st_dev), int(cur_st.st_ino)) == (int(entry["dev"]), int(entry["ino"])):
                        is_real_dir = bool(entry["attrs"] & w._WIN_FILE_ATTRIBUTE_DIRECTORY) and not bool(
                            entry["attrs"] & w._WIN_FILE_ATTRIBUTE_REPARSE_POINT
                        )
                        if is_real_dir:
                            os.rmdir(name, dir_fd=pfd)
                        else:
                            os.unlink(name, dir_fd=pfd)
                except OSError:
                    pass
        finally:
            if entry["fd"] is not None:
                os.close(int(entry["fd"]))
            if entry["parent_fd"] is not None:
                os.close(int(entry["parent_fd"]))

    def open_osfhandle(self, handle: int, _flags: int) -> int:
        import os

        entry = self.open_handles.pop(handle, None)
        if entry is None or entry["fd"] is None:
            raise OSError(f"Cannot convert handle to fd: {handle}")
        if entry["parent_fd"] is not None:
            os.close(int(entry["parent_fd"]))
        return int(entry["fd"])


def test_win32_ctypes_struct_layouts(monkeypatch):
    """Verify Win32/NT ctypes struct layouts and _RealWin32ConfinedOps marshaling (including unpaired surrogates)."""
    import ctypes
    import struct
    import scalable_image_worker as worker_mod

    assert ctypes.sizeof(worker_mod._BY_HANDLE_FILE_INFORMATION) == 52
    assert ctypes.sizeof(worker_mod._FILE_BASIC_INFO) == 40
    assert ctypes.sizeof(worker_mod._FILE_DISPOSITION_INFO) == 1
    assert worker_mod._FILE_FULL_DIR_INFO.FileNameLength.offset == 60
    assert worker_mod._FILE_FULL_DIR_INFO.EaSize.offset == 64
    assert worker_mod._FILE_FULL_DIR_INFO.FileName.offset == 68

    # Exercise _RealWin32ConfinedOps.open_relative & list_dir_handle directly against stub DLLs.
    captured_names: list[str] = []

    class _StubNtDll:
        def NtCreateFile(
            self,
            out_handle_ref,
            _desired_access,
            obj_attr_ref,
            _iosb_ref,
            _alloc_size,
            _file_attrs,
            _share_mode,
            _create_disp,
            _create_opts,
            _ea_buf,
            _ea_len,
        ) -> int:
            obj_attr = obj_attr_ref._obj
            assert obj_attr.Length == ctypes.sizeof(worker_mod._OBJECT_ATTRIBUTES)
            assert obj_attr.RootDirectory == 42
            ustr = obj_attr.ObjectName.contents
            raw_bytes = ctypes.string_at(ustr.Buffer, ustr.Length)
            captured_names.append(raw_bytes.decode("utf-16-le", errors="surrogatepass"))
            out_handle_ref._obj.value = 99
            return 0

        def RtlNtStatusToDosError(self, _status: int) -> int:
            return 5

    # Build packed FILE_FULL_DIR_INFO records for ".", "..", "normal.png", and unpaired surrogate "bad_\udc80.png".
    packed_entries = [".", "..", "normal.png", "bad_\udc80.png"]
    name_offset = worker_mod._FILE_FULL_DIR_INFO.FileName.offset
    name_len_offset = worker_mod._FILE_FULL_DIR_INFO.FileNameLength.offset
    records: list[bytes] = []
    for idx, entry_name in enumerate(packed_entries):
        enc = entry_name.encode("utf-16-le", errors="surrogatepass")
        rec_size = ((name_offset + len(enc) + 7) // 8) * 8
        rec = bytearray(rec_size)
        next_off = rec_size if idx < len(packed_entries) - 1 else 0
        struct.pack_into("<I", rec, 0, next_off)
        struct.pack_into("<I", rec, name_len_offset, len(enc))
        rec[name_offset : name_offset + len(enc)] = enc
        records.append(bytes(rec))
    dir_blob = b"".join(records)

    class _StubKernel32:
        def __init__(self) -> None:
            self.calls = 0

        def GetFileInformationByHandleEx(self, _handle, info_class, buf, _buf_size) -> int:
            self.calls += 1
            if self.calls == 1:
                assert info_class == worker_mod._WIN_FILE_FULL_DIRECTORY_RESTART_INFO_CLASS
                ctypes.memmove(buf, dir_blob, len(dir_blob))
                return 1
            assert info_class == worker_mod._WIN_FILE_FULL_DIRECTORY_INFO_CLASS
            return 0

    real_ops = worker_mod._RealWin32ConfinedOps.__new__(worker_mod._RealWin32ConfinedOps)
    real_ops._ntdll = _StubNtDll()
    real_ops._k32 = _StubKernel32()
    monkeypatch.setattr(ctypes, "get_last_error", lambda: worker_mod._WIN_ERROR_NO_MORE_FILES, raising=False)

    for test_name in ("normal.png", "bad_\udc80_name.png"):
        handle = real_ops.open_relative(
            42,
            test_name,
            desired_access=worker_mod._WIN_FILE_GENERIC_READ,
            share_mode=worker_mod._WIN_FILE_SHARE_READ,
            create_disposition=worker_mod._NT_FILE_OPEN,
            create_options=worker_mod._NT_FILE_OPEN_REPARSE_POINT,
        )
        assert handle == 99
    assert captured_names == ["normal.png", "bad_\udc80_name.png"]
    assert real_ops.list_dir_handle(42) == ["normal.png", "bad_\udc80.png"]


@pytest.mark.asyncio
async def test_confined_path_helpers_work_without_dir_fd(monkeypatch, tmp_path):
    """Handle-anchored Windows confinement enforces MS-FSA sharing, fails closed without backend, and preserves POSIX names."""
    import os
    from pathlib import PureWindowsPath
    import scalable_image_worker as worker_mod

    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_bytes(b"SECRET")

    # S6 regression check: POSIX dir_fd preserves valid POSIX filenames containing ':' and '\'.
    if worker_mod._supports_dir_fd():
        posix_root = worker_mod.open_confined_root_fd(workspace)
        try:
            for posix_rel in (Path("cover:proof.png"), Path("sub/render:2\\v1.png")):
                fd = worker_mod.open_confined_write_fd(None, posix_rel, root_fd=posix_root, exclusive=True)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(b"POSIX_OK")
                assert worker_mod.read_confined_bytes(posix_root, posix_rel) == b"POSIX_OK"
                worker_mod.unlink_confined_path(posix_root, posix_rel)
                assert not (workspace / posix_rel).exists()
        finally:
            worker_mod.close_confined_root(posix_root)

    # Without POSIX dir_fd AND without Windows handle backend: fail closed.
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod, "_supports_dir_fd", lambda: False)
        mp.setattr(worker_mod, "_get_win32_ops", lambda: None)
        with pytest.raises(PermissionError, match="lacks POSIX dir_fd and Windows handle support"):
            worker_mod.open_confined_root_fd(workspace)

    # On native Windows, exercise _RealWin32ConfinedOps directly; on POSIX, use handle-anchored fake.
    fake_ops: _FakeWin32ConfinedOps | None = None
    if os.name != "nt":
        if not worker_mod._supports_dir_fd():
            pytest.skip("Neither native Windows nor POSIX dir_fd available for Win32 handle test")
        fake_ops = _FakeWin32ConfinedOps(worker_mod)
        monkeypatch.setattr(worker_mod, "_supports_dir_fd", lambda: False)
        monkeypatch.setattr(worker_mod, "_get_win32_ops", lambda: fake_ops)
        monkeypatch.setattr(worker_mod, "_make_readonly_tree", fake_ops.make_readonly_tree)

    # Non-directory root is rejected and leaks no handles.
    with pytest.raises(PermissionError):
        worker_mod.open_confined_root_fd(secret)
    if fake_ops is not None:
        assert fake_ops.open_handles == {}

    # S2: Unavailable file ID (ino == 0) fails closed and closes the handle.
    if fake_ops is not None:
        zero_dir = tmp_path / "zero_ino"
        zero_dir.mkdir()
        fake_ops.zero_ino_inodes.add(fake_ops.inode_of(zero_dir))
        with pytest.raises(PermissionError, match="file ID unavailable"):
            worker_mod.open_confined_root_fd(zero_dir)
        assert fake_ops.open_handles == {}

    # Valid root returns a pinned Windows directory handle requesting FILE_LIST_DIRECTORY (data access)
    # and omitting FILE_SHARE_DELETE so MS-FSA sharing blocks rename/delete while held.
    root_handle = worker_mod.open_confined_root_fd(workspace)
    assert isinstance(root_handle, worker_mod._PinnedRootPath)
    if fake_ops is not None:
        assert fake_ops.opened_dir_access_and_share
        for access, share in fake_ops.opened_dir_access_and_share:
            assert (access & worker_mod._WIN_FILE_LIST_DIRECTORY) != 0
            assert (share & worker_mod._WIN_FILE_SHARE_DELETE) == 0
    else:
        # On real Windows, omitting FILE_SHARE_DELETE with FILE_LIST_DIRECTORY blocks renaming workspace.
        with pytest.raises(PermissionError):
            os.rename(workspace, tmp_path / "ws_renamed_blocked")

    # Exclusive create + binary write + overwrite truncate + read round-trip.
    payload = b"\x89PNG\r\n\x1a\nbinary\x00data"
    rel = Path("nested/sub/sample.png")
    fd = worker_mod.open_confined_write_fd(None, rel, root_fd=root_handle, exclusive=True)
    with os.fdopen(fd, "wb") as fh:
        fh.write(payload + b"extra-tail")

    with pytest.raises(FileExistsError):
        worker_mod.open_confined_write_fd(None, rel, root_fd=root_handle, exclusive=True)

    # Non-exclusive write truncates cleanly via SetEndOfFile after verifying regular disk file.
    fd2 = worker_mod.open_confined_write_fd(None, rel, root_fd=root_handle, exclusive=False)
    with os.fdopen(fd2, "wb") as fh:
        fh.write(payload)

    got = await worker_mod.run_with_dup_fd(worker_mod.read_confined_bytes, root_handle, rel)
    assert got == payload

    # Regular confined file unlinks cleanly via handle-relative delete-on-close.
    worker_mod.unlink_confined_path(root_handle, rel)
    assert not (workspace / rel).exists()

    # S6: Rooted and drive-qualified Windows path components are rejected everywhere on Windows handles.
    for bad_rel in (
        PureWindowsPath("C:escape.txt"),
        PureWindowsPath("\\escape.txt"),
        PureWindowsPath("/escape.txt"),
        PureWindowsPath("sub/C:escape.txt"),
        Path("C:escape.txt"),
    ):
        with pytest.raises(PermissionError):
            worker_mod.open_confined_write_fd(None, bad_rel, root_fd=root_handle)
        with pytest.raises(PermissionError):
            worker_mod.read_confined_bytes(root_handle, bad_rel)
        worker_mod.unlink_confined_path(root_handle, bad_rel)

    # End-to-end worker render using pinned Windows handle in output_root_fd.
    rendered_rel = Path("out/render.png")
    rendered_abs = workspace / rendered_rel
    res = await run_scalable_worker({
        "mode": "preview",
        "program_source": CARD_PROGRAM,
        "filename": "card.py",
        "output_path": str(rendered_abs),
        "output_root_fd": root_handle,
        "output_rel_path": rendered_rel.as_posix(),
    })
    assert res["ok"] is True
    assert rendered_abs.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    worker_mod.close_confined_root(root_handle)
    if fake_ops is not None:
        assert fake_ops.open_handles == {}


def test_confined_fallback_rejects_symlinks_and_windows_junctions(monkeypatch, tmp_path):
    """Windows handle traversal rejects POSIX symlinks and NTFS junctions (FILE_ATTRIBUTE_REPARSE_POINT)."""
    import os
    import scalable_image_worker as worker_mod

    if os.name == "nt":
        pytest.skip("Simulated junction inode injection runs on POSIX; Windows uses native Win32 handle tests")
    if not worker_mod._supports_dir_fd():
        pytest.skip("POSIX dir_fd required for handle-anchored fake")

    fake_ops = _FakeWin32ConfinedOps(worker_mod)
    monkeypatch.setattr(worker_mod, "_supports_dir_fd", lambda: False)
    monkeypatch.setattr(worker_mod, "_get_win32_ops", lambda: fake_ops)

    workspace = tmp_path / "ws"
    workspace.mkdir()
    junction_dir = workspace / "junc"
    junction_dir.mkdir()
    victim = junction_dir / "victim.txt"
    victim.write_bytes(b"KEEP")

    # 1. Simulated NTFS junction (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY)
    fake_ops.reparse_inodes.add(fake_ops.inode_of(junction_dir))

    with pytest.raises(PermissionError):
        worker_mod.open_confined_root_fd(junction_dir)

    root_handle = worker_mod.open_confined_root_fd(workspace)
    assert isinstance(root_handle, worker_mod._PinnedRootPath)
    try:
        with pytest.raises(PermissionError):
            worker_mod.open_confined_write_fd(None, Path("junc/pwn.txt"), root_fd=root_handle)
        with pytest.raises(PermissionError):
            worker_mod.read_confined_bytes(root_handle, Path("junc/victim.txt"))
        worker_mod.unlink_confined_path(root_handle, Path("junc/victim.txt"))
        assert victim.exists()

        # 2. Real symlinks
        outside = tmp_path / "outside"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_bytes(b"SECRET")

        sym_root = tmp_path / "sym_ws"
        try:
            sym_root.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("Symlink creation unavailable on this host")

        with pytest.raises(PermissionError):
            worker_mod.open_confined_root_fd(sym_root)

        sym_dir = workspace / "link_dir"
        sym_dir.symlink_to(outside, target_is_directory=True)
        with pytest.raises(PermissionError):
            worker_mod.open_confined_write_fd(None, Path("link_dir/pwn.txt"), root_fd=root_handle)
        with pytest.raises(PermissionError):
            worker_mod.read_confined_bytes(root_handle, Path("link_dir/secret.txt"))

        sym_leaf = workspace / "link_leaf.txt"
        sym_leaf.symlink_to(secret)
        with pytest.raises(PermissionError):
            worker_mod.open_confined_write_fd(None, Path("link_leaf.txt"), root_fd=root_handle)
        with pytest.raises(PermissionError):
            worker_mod.read_confined_bytes(root_handle, Path("link_leaf.txt"))
        worker_mod.unlink_confined_path(root_handle, Path("link_leaf.txt"))
        assert sym_leaf.is_symlink()
        assert secret.exists()
        assert secret.read_bytes() == b"SECRET"
    finally:
        worker_mod.close_confined_root(root_handle)
    assert fake_ops.open_handles == {}


@pytest.mark.asyncio
async def test_worker_pins_out_dir_against_swap_and_marks_staged_readonly_on_windows(monkeypatch, tmp_path):
    """Parent pins out_dir & in_dir via handle-anchored ops (POSIX and Windows) and clears readonly without os.chmod."""
    import os
    import shutil
    import stat
    import scalable_image_worker as worker_mod

    # 1. Windows read-only staging (_make_readonly_tree)
    staged_dir = tmp_path / "staged"
    staged_dir.mkdir()
    staged_file = staged_dir / "request.json"
    staged_file.write_text("{}", encoding="utf-8")
    nested_dir = staged_dir / "fonts"
    nested_dir.mkdir()
    nested_file = nested_dir / "font_0000.ttf"
    nested_file.write_bytes(b"FONT")
    junc_in_staged = staged_dir / "junc_escape"
    junc_in_staged.mkdir()
    junc_victim = junc_in_staged / "victim.txt"
    junc_victim.write_text("KEEP", encoding="utf-8")

    chmod_calls: list[tuple[str, int]] = []
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod.os, "name", "nt")
        mp.setattr(worker_mod.os, "chmod", lambda path, mode: chmod_calls.append((str(path), mode)))
        worker_mod._make_readonly_tree(staged_dir)
    assert (str(staged_file), stat.S_IREAD) in chmod_calls
    assert (str(nested_file), stat.S_IREAD) in chmod_calls

    # 2. Handle-anchored Windows cleanup (_restore_writable_tree) and out_dir pinning on POSIX via fake ops.
    if os.name != "nt" and worker_mod._supports_dir_fd():
        fake_ops = _FakeWin32ConfinedOps(worker_mod)
        staged_ino = fake_ops.inode_of(staged_file)
        nested_dir_ino = fake_ops.inode_of(nested_dir)
        nested_ino = fake_ops.inode_of(nested_file)
        junc_victim_ino = fake_ops.inode_of(junc_victim)
        fake_ops.readonly_inodes.update({staged_ino, nested_dir_ino, nested_ino, junc_victim_ino})
        fake_ops.reparse_inodes.add(fake_ops.inode_of(junc_in_staged))

        chmod_calls.clear()
        with monkeypatch.context() as mp:
            mp.setattr(worker_mod, "_supports_dir_fd", lambda: False)
            mp.setattr(worker_mod, "_get_win32_ops", lambda: fake_ops)
            mp.setattr(worker_mod.os, "chmod", lambda path, mode: chmod_calls.append((str(path), mode)))
            staged_handle = worker_mod.open_confined_root_fd(staged_dir)
            try:
                worker_mod._restore_writable_tree(staged_dir, root_handle=staged_handle)
            finally:
                worker_mod.close_confined_root(staged_handle)
        # Zero path-based os.chmod, all directory opens request FILE_LIST_DIRECTORY without FILE_SHARE_DELETE,
        # junction victim untouched, no handle leaks.
        assert chmod_calls == []
        assert set(fake_ops.cleared_inodes) == {staged_ino, nested_dir_ino, nested_ino}
        assert junc_victim_ino in fake_ops.readonly_inodes
        assert all(
            (acc & worker_mod._WIN_FILE_LIST_DIRECTORY) != 0 and (shr & worker_mod._WIN_FILE_SHARE_DELETE) == 0
            for acc, shr in fake_ops.opened_dir_access_and_share
        )
        assert fake_ops.open_handles == {}

        # S7: If staging dir is moved/replaced on disk, handle-anchored _restore_writable_tree walks ONLY
        # the original pinned handle and NEVER touches files in the replacement directory.
        fb_staging = tmp_path / "fb_staging"
        fb_staging.mkdir()
        orig_file = fb_staging / "orig.txt"
        orig_file.write_text("orig", encoding="utf-8")
        orig_ino = fake_ops.inode_of(orig_file)
        fake_ops.readonly_inodes.add(orig_ino)
        with monkeypatch.context() as mp:
            mp.setattr(worker_mod, "_supports_dir_fd", lambda: False)
            mp.setattr(worker_mod, "_get_win32_ops", lambda: fake_ops)
            fb_handle = worker_mod.open_confined_root_fd(fb_staging)
            try:
                shutil.move(str(fb_staging), str(tmp_path / "fb_staging_orig"))
                fb_staging.mkdir()
                replacement_file = fb_staging / "victim.txt"
                replacement_file.write_text("do-not-touch", encoding="utf-8")
                rep_ino = fake_ops.inode_of(replacement_file)
                fake_ops.readonly_inodes.add(rep_ino)
                fake_ops.cleared_inodes.clear()
                worker_mod._restore_writable_tree(fb_staging, root_handle=fb_handle)
                assert fake_ops.cleared_inodes == [orig_ino]
                assert rep_ino in fake_ops.readonly_inodes
            finally:
                worker_mod.close_confined_root(fb_handle)
        assert fake_ops.open_handles == {}

        # S2: In Windows handle mode, replacing out_dir with another ordinary directory cannot redirect
        # artifact reads — parent stays anchored to the original pinned out_dir handle.
        real_exec = worker_mod.asyncio.create_subprocess_exec

        async def _swap_out_with_ordinary_dir(*cmd, **kwargs):
            resp_arg = Path(cmd[-1])
            out_dir = resp_arg.parent
            proc = await real_exec(*cmd, **kwargs)
            await proc.wait()
            moved = out_dir.with_name("out_original_dir")
            shutil.move(str(out_dir), str(moved))
            out_dir.mkdir()
            (out_dir / "response.json").write_text('{"ok": true, "hijacked": true}', encoding="utf-8")
            (out_dir / "output.png").write_bytes(b"HIJACKED")
            return proc

        out_win_path = tmp_path / "win_pinned.png"
        with monkeypatch.context() as mp:
            mp.setattr(worker_mod, "_supports_dir_fd", lambda: False)
            mp.setattr(worker_mod, "_get_win32_ops", lambda: fake_ops)
            mp.setattr(worker_mod.asyncio, "create_subprocess_exec", _swap_out_with_ordinary_dir)
            mp.setattr(worker_mod, "_make_readonly_tree", fake_ops.make_readonly_tree)
            res = await run_scalable_worker({
                "mode": "preview",
                "program_source": CARD_PROGRAM,
                "filename": "card.py",
                "output_path": str(out_win_path),
                "output_root": str(tmp_path),
            })
        assert res["ok"] is True
        assert "hijacked" not in res
        assert out_win_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert fake_ops.open_handles == {}

    # 3. Symlink tests: POSIX pinned out_dir swap AND _restore_writable_tree symlink/replaced-root safety (S7)
    outside = tmp_path / "outside_swap"
    outside.mkdir()
    (outside / "response.json").write_text('{"ok": true, "hijacked": true}', encoding="utf-8")
    (outside / "output.png").write_bytes(b"HIJACKED")
    outside_victim = outside / "victim.txt"
    outside_victim.write_text("keep-readonly", encoding="utf-8")
    if os.name == "posix":
        os.chmod(outside_victim, 0o400)

    probe_link = tmp_path / "probe_link"
    try:
        probe_link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation unavailable on this host")
    probe_link.unlink()

    # S7: POSIX _restore_writable_tree must NOT chmod through symlinks or a replaced staging root
    staging = tmp_path / "staging_s7"
    staging.mkdir()
    (staging / "nested_link.txt").symlink_to(outside_victim)
    staging_handle = worker_mod.open_confined_root_fd(staging)
    try:
        moved_staging = tmp_path / "staging_s7_orig"
        shutil.move(str(staging), str(moved_staging))
        staging.symlink_to(outside, target_is_directory=True)
        worker_mod._restore_writable_tree(staging, root_handle=staging_handle)
        if os.name == "posix":
            assert stat.S_IMODE(os.lstat(outside_victim).st_mode) == 0o400
    finally:
        worker_mod.close_confined_root(staging_handle)
        if os.name == "posix":
            os.chmod(outside_victim, 0o600)

    # S2 on POSIX: replacing out_dir with a symlink still reads original pinned out_dir
    real_exec = worker_mod.asyncio.create_subprocess_exec

    async def _swap_out_dir_exec(*cmd, **kwargs):
        resp_arg = Path(cmd[-1])
        out_dir = resp_arg.parent
        proc = await real_exec(*cmd, **kwargs)
        await proc.wait()
        moved = out_dir.with_name("out_original")
        shutil.move(str(out_dir), str(moved))
        out_dir.symlink_to(outside, target_is_directory=True)
        return proc

    monkeypatch.setattr(worker_mod.asyncio, "create_subprocess_exec", _swap_out_dir_exec)

    out_path = tmp_path / "pinned_result.png"
    if worker_mod._supports_dir_fd():
        res = await run_scalable_worker({
            "mode": "preview",
            "program_source": CARD_PROGRAM,
            "filename": "card.py",
            "output_path": str(out_path),
            "output_root": str(tmp_path),
        })
        assert res["ok"] is True
        assert "hijacked" not in res
        assert out_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_run_with_dup_fd_waits_for_in_flight_thread_before_unwinding_cancel(monkeypatch, tmp_path):
    """S7: Cancelling run_with_dup_fd mid-flight waits until the executor finishes and closes duped handles."""
    import asyncio
    import os
    import threading
    import scalable_image_worker as worker_mod

    if os.name == "nt" or not worker_mod._supports_dir_fd():
        pytest.skip("Fake handle leak verification requires POSIX dir_fd")

    fake_ops = _FakeWin32ConfinedOps(worker_mod)
    monkeypatch.setattr(worker_mod, "_supports_dir_fd", lambda: False)
    monkeypatch.setattr(worker_mod, "_get_win32_ops", lambda: fake_ops)

    root_dir = tmp_path / "cancel_ws"
    root_dir.mkdir()
    root_handle = worker_mod.open_confined_root_fd(root_dir)
    entered = threading.Event()
    release = threading.Event()
    worker_done = threading.Event()

    def _slow_job(dup_handle):
        entered.set()
        assert release.wait(timeout=5.0)
        info = fake_ops.get_handle_info(dup_handle.win_handle)
        assert info.ino != 0
        worker_done.set()
        return "ok"

    try:
        task = asyncio.create_task(worker_mod.run_with_dup_fd(_slow_job, root_handle))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        # Cancel while executor thread is actively holding dup_handle.
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), "run_with_dup_fd must wait for in-flight thread to release duped handles"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert worker_done.is_set()
        # Only the caller's original root_handle remains open; the duped handle is already closed.
        assert list(fake_ops.open_handles.keys()) == [root_handle.win_handle]
    finally:
        release.set()
        worker_mod.close_confined_root(root_handle)
    assert fake_ops.open_handles == {}


def test_remove_confined_tree_never_deletes_replacement_dir_or_symlink_targets(monkeypatch, tmp_path):
    """S7: Handle-anchored temp cleanup removes only the original pinned tree, never a replacement tree or symlink target."""
    import os
    import shutil
    import scalable_image_worker as worker_mod

    outside = tmp_path / "outside_keep"
    outside.mkdir()
    outside_file = outside / "precious.txt"
    outside_file.write_text("KEEP", encoding="utf-8")

    # 1. POSIX dir_fd mode
    if worker_mod._supports_dir_fd():
        orig = tmp_path / "tmp_posix"
        orig.mkdir()
        (orig / "in").mkdir()
        (orig / "in" / "staged.txt").write_text("staged", encoding="utf-8")
        try:
            (orig / "sym_outside").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pass
        root_handle = worker_mod._open_removable_root(orig)
        moved = tmp_path / "tmp_posix_moved"
        shutil.move(str(orig), str(moved))
        orig.mkdir()
        replacement = orig / "do_not_delete.txt"
        replacement.write_text("SAFE", encoding="utf-8")

        worker_mod._remove_confined_tree(orig, root_handle)
        assert not (moved / "in").exists()
        assert replacement.read_text(encoding="utf-8") == "SAFE"
        assert outside_file.read_text(encoding="utf-8") == "KEEP"

    # 2. Windows handle mode (via handle-anchored fake on POSIX)
    if os.name != "nt" and worker_mod._supports_dir_fd():
        fake_ops = _FakeWin32ConfinedOps(worker_mod)
        orig_w = tmp_path / "tmp_win"
        orig_w.mkdir()
        (orig_w / "in").mkdir()
        ro_file = orig_w / "in" / "staged.txt"
        ro_file.write_text("staged", encoding="utf-8")
        fake_ops.readonly_inodes.add(fake_ops.inode_of(ro_file))
        try:
            (orig_w / "sym_outside").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pass

        with monkeypatch.context() as mp:
            mp.setattr(worker_mod, "_supports_dir_fd", lambda: False)
            mp.setattr(worker_mod, "_get_win32_ops", lambda: fake_ops)
            root_handle = worker_mod._open_removable_root(orig_w)
            moved_w = tmp_path / "tmp_win_moved"
            shutil.move(str(orig_w), str(moved_w))
            orig_w.mkdir()
            replacement_w = orig_w / "do_not_delete_win.txt"
            replacement_w.write_text("SAFE_WIN", encoding="utf-8")

            worker_mod._remove_confined_tree(orig_w, root_handle)

        assert not (moved_w / "in").exists()
        assert replacement_w.read_text(encoding="utf-8") == "SAFE_WIN"
        assert outside_file.read_text(encoding="utf-8") == "KEEP"
        assert fake_ops.open_handles == {}


@pytest.mark.asyncio
async def test_cancel_during_input_staging_drains_thread_and_cleans_up(monkeypatch, tmp_path):
    """S7: Cancelling run_scalable_worker during _stage_inputs_readonly waits for staging before deleting temp dir."""
    import asyncio
    import threading
    import scalable_image_worker as worker_mod

    created_tmps: list[Path] = []
    real_mkdtemp = worker_mod.tempfile.mkdtemp

    def _track_mkdtemp(*args, **kwargs):
        d = real_mkdtemp(*args, **kwargs)
        created_tmps.append(Path(d))
        return d

    entered = threading.Event()
    release = threading.Event()
    real_stage = worker_mod._stage_inputs_readonly

    def _slow_stage(req, *, in_dir, sandbox_in_prefix, sandbox_out_path):
        entered.set()
        assert release.wait(timeout=5.0)
        res = real_stage(
            req,
            in_dir=in_dir,
            sandbox_in_prefix=sandbox_in_prefix,
            sandbox_out_path=sandbox_out_path,
        )
        # Simulate staging creating nested files right before returning.
        (in_dir / "late_staged.txt").write_text("late", encoding="utf-8")
        return res

    monkeypatch.setattr(worker_mod.tempfile, "mkdtemp", _track_mkdtemp)
    monkeypatch.setattr(worker_mod, "_stage_inputs_readonly", _slow_stage)

    task = asyncio.create_task(
        run_scalable_worker({
            "mode": "preview",
            "program_source": CARD_PROGRAM,
            "filename": "card.py",
            "output_path": str(tmp_path / "cancelled_staging.png"),
            "output_root": str(tmp_path),
        })
    )
    try:
        while not entered.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), "run_scalable_worker must drain in-flight staging before cleanup"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(created_tmps) == 1
        assert not created_tmps[0].exists(), "Temp work directory must be completely removed after staging drains"
    finally:
        release.set()


def test_worker_handoff_rejects_symlinks_fifos_and_oversized_artifacts(tmp_path):
    """S1: Parent artifact handoff refuses symlinks, FIFOs (without hanging), and oversized files."""
    import os
    import scalable_image_worker as worker_mod

    target = tmp_path / "secret.txt"
    target.write_bytes(b"SECRET")

    # Symlink response file rejected
    sym_resp = tmp_path / "response.json"
    sym_resp.symlink_to(target)
    with pytest.raises(worker_mod.ScalableImageWorkerError):
        worker_mod._read_regular_file_bounded(sym_resp, max_bytes=1024, label="response")

    # FIFO response/output rejected immediately without blocking
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "hang.fifo"
        os.mkfifo(fifo)
        with pytest.raises(worker_mod.ScalableImageWorkerError, match="not a regular file"):
            worker_mod._read_regular_file_bounded(fifo, max_bytes=1024, label="response")
        with pytest.raises(worker_mod.ScalableImageWorkerError, match="not a regular file"):
            worker_mod._copy_regular_file_nofollow(fifo, tmp_path / "from_fifo.png", max_bytes=1024)

        real_ok = tmp_path / "real_ok.png"
        real_ok.write_bytes(b"OK")
        with pytest.raises(PermissionError):
            worker_mod._copy_regular_file_nofollow(
                real_ok, fifo, max_bytes=1024, dst_root=tmp_path
            )

    # Oversized regular file rejected
    big_file = tmp_path / "big.json"
    big_file.write_bytes(b"x" * 2048)
    with pytest.raises(worker_mod.ScalableImageWorkerError, match="maximum size"):
        worker_mod._read_regular_file_bounded(big_file, max_bytes=1024, label="response")

    # Symlink output source rejected
    src_sym = tmp_path / "worker_out.png"
    src_sym.symlink_to(target)
    with pytest.raises(worker_mod.ScalableImageWorkerError):
        worker_mod._copy_regular_file_nofollow(src_sym, tmp_path / "dest.png", max_bytes=1024)

    # Dangling symlink destination rejected without creating outside target
    real_src = tmp_path / "real_out.png"
    real_src.write_bytes(b"PNGDATA")
    outside_target = tmp_path / "outside_never_created.png"
    dangling_dst = tmp_path / "dangling_dst.png"
    dangling_dst.symlink_to(outside_target)
    with pytest.raises(PermissionError):
        worker_mod._copy_regular_file_nofollow(real_src, dangling_dst, max_bytes=1024)
    assert not outside_target.exists()

    # Oversized output copy rejected
    with pytest.raises(worker_mod.ScalableImageWorkerError, match="maximum size"):
        worker_mod._copy_regular_file_nofollow(big_file, tmp_path / "too_big_dst.png", max_bytes=512)
    assert not (tmp_path / "too_big_dst.png").exists()


@pytest.mark.asyncio
async def test_worker_enforces_memory_limit_and_caps_stderr(tmp_path, monkeypatch):
    """S12: Worker applies mandatory memory cap (raising MemoryError) and parent caps captured stderr."""
    import asyncio
    import resource
    import scalable_image_worker as worker_mod

    # 1. Capped stream reader bounds huge stderr output cleanly
    reader = asyncio.StreamReader()
    reader.feed_data(b"E" * 200_000)
    reader.feed_eof()
    captured = await worker_mod._read_stream_capped(reader, max_bytes=1024)
    assert len(captured) == 1024

    # 2. Missing env var or setrlimit failure fails closed with ScalableImageSandboxError
    monkeypatch.delenv("STIMMA_SCALABLE_MEMORY_LIMIT_BYTES", raising=False)
    with pytest.raises(ScalableImageSandboxError, match="memory limit"):
        worker_mod._apply_posix_rlimits()

    monkeypatch.setenv("STIMMA_SCALABLE_MEMORY_LIMIT_BYTES", str(2 * 1024 * 1024 * 1024))
    monkeypatch.setattr(
        resource,
        "setrlimit",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("rlimit denied")),
    )
    with pytest.raises(ScalableImageSandboxError, match="memory limit"):
        worker_mod._apply_posix_rlimits()
    monkeypatch.undo()

    # 3. Program attempting a multi-GB allocation fails cleanly with MemoryError under RLIMIT_AS
    oom_src = """\
import doodla as dd

@dd.program(size=(64, 64))
def hog(p):
    p.background("#FFFFFF")
    buf = bytearray(5 * 1024 * 1024 * 1024)
    assert len(buf) > 0
"""
    with pytest.raises(ScalableImageProgramError, match="MemoryError"):
        await run_scalable_worker({
            "mode": "preview",
            "program_source": oom_src,
            "filename": "hog.py",
            "output_path": str(tmp_path / "hog.png"),
        })


@pytest.mark.asyncio
async def test_worker_normalizes_union_optional_image_and_color_props(tmp_path):
    """S8: Optional/Union annotations on dd.Image, list[dd.Image], and dd.Color emit proper Flow specs."""
    src = """\
from typing import Optional
import doodla as dd

@dd.program(size=(200, 200))
def union_props(
    p,
    hero: dd.Image | None = None,
    alt_hero: Optional[dd.Image] = None,
    gallery: list[dd.Image] | None = None,
    tint: dd.Color | None = None,
):
    p.background("#FFFFFF")
"""
    res = await run_scalable_worker({
        "mode": "preview",
        "program_source": src,
        "filename": "union_props.py",
        "output_path": str(tmp_path / "union.png"),
    })
    specs = doodla_props_to_input_specs(res["dd_props"])
    assert specs["hero"]["type"] == "media"
    assert specs["hero"]["optional"] is True
    assert specs["alt_hero"]["type"] == "media"
    assert specs["alt_hero"]["optional"] is True
    assert specs["gallery"]["type"] == "list[media]"
    assert specs["gallery"]["optional"] is True
    assert specs["tint"]["type"] == "str"
    assert specs["tint"]["ui"]["control"] == "color"
    assert specs["tint"]["optional"] is True


@pytest.mark.asyncio
async def test_nullable_image_list_explicit_none_replays_on_export(client, db_session, tmp_path):
    """S8: Nullable list[dd.Image] | None = [] rendered with explicit None keeps None across export."""
    src = """\
import doodla as dd

@dd.program(size=(100, 100))
def none_vs_empty(p, gallery: list[dd.Image] | None = []):
    if gallery is None:
        p.background("#FF0000")
    else:
        p.background("#00FF00")
"""
    out_png = tmp_path / "none_vs_empty.png"
    worker_res = await run_scalable_worker({
        "mode": "render",
        "program_source": src,
        "filename": "none_vs_empty.py",
        "props": {"gallery": None},
        "width": 100,
        "height": 100,
        "output_path": str(out_png),
    })
    assert "gallery" in worker_res["resolved_props"]
    assert worker_res["resolved_props"]["gallery"] is None

    async with db_session() as session:
        item = await create_media_item(
            session,
            file_path=out_png,
            file_hash=hashlib.sha256(out_png.read_bytes()).hexdigest(),
            width=100,
            height=100,
        )
        await stage_managed_media(session, media=item, profile_id="default")
        await attach_scalable_source(
            session,
            media=item,
            profile_id="default",
            program_source=src,
            filename="none_vs_empty.py",
            worker_result=worker_res,
            pinned_media={},
            font_files=[],
        )
        await session.commit()
        media_id = item.id

    resp = await client.post(
        f"/api/media/{media_id}/scalable-export",
        json={"format": "png", "width": 120},
    )
    assert resp.status_code == 200, resp.text
    exported = Image.open(io.BytesIO(resp.content)).convert("RGB")
    r, g, b = exported.getpixel((60, 60))
    assert r > 240 and g < 20 and b < 20, f"Expected red (gallery is None), got {(r, g, b)}"


@pytest.mark.asyncio
async def test_scalable_export_sanitizes_worker_errors_and_missing_fonts(client, db_session, tmp_path):
    """S4: HTTP export error responses never expose stored source lines, font filenames, or internal lib name."""
    # 1. Worker error sanitization
    conditional_src = """\
import doodla as dd

@dd.program(size=("5in", "7in"))
def tricky(p):
    p.background("#FFFFFF")
    if p.pixel_height > 1500:
        SECRET_MARKER_LINE = "doodla_internal_secret_snippet"
        raise RuntimeError(f"boom with doodla {SECRET_MARKER_LINE}")
"""
    render_path = tmp_path / "tricky.png"
    worker_res = await run_scalable_worker({
        "mode": "render",
        "program_source": conditional_src,
        "filename": "tricky.py",
        "dpi": 150,
        "output_path": str(render_path),
    })
    async with db_session() as session:
        item = await create_media_item(
            session,
            file_path=render_path,
            file_hash=hashlib.sha256(render_path.read_bytes()).hexdigest(),
            width=worker_res["width"],
            height=worker_res["height"],
        )
        await stage_managed_media(session, media=item, profile_id="default")
        await attach_scalable_source(
            session,
            media=item,
            profile_id="default",
            program_source=conditional_src,
            filename="tricky.py",
            worker_result=worker_res,
            pinned_media={},
            font_files=[],
        )
        await session.commit()
        media_id = item.id

    resp = await client.post(
        f"/api/media/{media_id}/scalable-export",
        json={"format": "png", "dpi": 300},
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "doodla" not in detail.lower()
    assert "SECRET_MARKER_LINE" not in detail
    assert "tricky.py" not in detail

    # 2. Missing pinned font sanitization: stored font filename must not leak to HTTP client
    font_path = tmp_path / "ProprietaryClientFont.ttf"
    font_path.write_bytes(b"\x00\x01\x00\x00fake-ttf-bytes")
    simple_png = tmp_path / "simple.png"
    simple_res = await run_scalable_worker({
        "mode": "render",
        "program_source": CARD_PROGRAM,
        "filename": "simple.py",
        "dpi": 72,
        "output_path": str(simple_png),
    })
    async with db_session() as session:
        item2 = await create_media_item(
            session,
            file_path=simple_png,
            file_hash=hashlib.sha256(simple_png.read_bytes()).hexdigest(),
            width=simple_res["width"],
            height=simple_res["height"],
        )
        await stage_managed_media(session, media=item2, profile_id="default")
        await attach_scalable_source(
            session,
            media=item2,
            profile_id="default",
            program_source=CARD_PROGRAM,
            filename="simple.py",
            worker_result=simple_res,
            pinned_media={},
            font_files=[font_path],
        )
        await session.commit()
        media2_id = item2.id

        font_sidecar = (
            await session.execute(
                select(MediaSidecar).where(
                    MediaSidecar.media_id == media2_id,
                    MediaSidecar.format == SCALABLE_FONT_FORMAT,
                )
            )
        ).scalar_one()
        font_obj = await session.get(StorageObject, font_sidecar.storage_object_id)
        assert font_obj is not None
        object_path("default", font_obj.object_key).unlink()

    resp_missing = await client.post(
        f"/api/media/{media2_id}/scalable-export",
        json={"format": "png", "dpi": 150},
    )
    assert resp_missing.status_code == 422
    missing_detail = resp_missing.json()["detail"]
    assert "ProprietaryClientFont" not in missing_detail
    assert "doodla" not in missing_detail.lower()
    assert "missing" in missing_detail.lower()


@pytest.mark.asyncio
async def test_scalable_export_rejects_webp_edge_16384(client, db_session, tmp_path):
    """S9: WebP exports enforce the 16,383 px libwebp edge limit before rendering."""
    import scalable_image_worker as worker_mod

    src = """\
import doodla as dd

@dd.program(size=(16384, 100))
def wide(p):
    p.background("#112233")
"""
    png_path = tmp_path / "wide.png"
    worker_res = await run_scalable_worker({
        "mode": "render",
        "program_source": src,
        "filename": "wide.py",
        "width": 1024,
        "height": 16,
        "output_path": str(png_path),
    })
    async with db_session() as session:
        item = await create_media_item(
            session,
            file_path=png_path,
            file_hash=hashlib.sha256(png_path.read_bytes()).hexdigest(),
            width=1024,
            height=16,
        )
        await stage_managed_media(session, media=item, profile_id="default")
        await attach_scalable_source(
            session,
            media=item,
            profile_id="default",
            program_source=src,
            filename="wide.py",
            worker_result=worker_res,
            pinned_media={},
            font_files=[],
        )
        await session.commit()
        media_id = item.id

    # Route rejects width=16384 for WebP with 400
    resp_w = await client.post(
        f"/api/media/{media_id}/scalable-export",
        json={"format": "webp", "width": 16384},
    )
    assert resp_w.status_code == 400
    assert "16383" in resp_w.json()["detail"]

    # Route rejects scale=16.0 (1024 * 16 = 16384) for WebP with 400 before spawning worker
    resp_s = await client.post(
        f"/api/media/{media_id}/scalable-export",
        json={"format": "webp", "scale": 16.0},
    )
    assert resp_s.status_code == 400
    assert "16,383" in resp_s.json()["detail"]

    # Worker also enforces 16383 edge cap for WebP directly (width=16384 -> 16384x100)
    with pytest.raises(worker_mod.ScalableImageWorkerError, match="16383"):
        await run_scalable_worker({
            "mode": "render",
            "program_source": src,
            "filename": "wide.py",
            "format": "webp",
            "width": 16384,
            "output_path": str(tmp_path / "wide.webp"),
        })


@pytest.mark.asyncio
async def test_provider_resolvers_and_transport_drop_forged_and_internal_sidecars(db_session, tmp_path):
    """S11: Caller-supplied _media_sidecars are dropped by resolvers and internal formats are blocked at transport."""
    from providers.jsonrpc import JsonRpcProvider, StdioTransport

    img_path = tmp_path / "input.png"
    Image.new("RGB", (64, 64), (10, 20, 30)).save(img_path)
    secret_sidecar = tmp_path / "secret_source.json"
    secret_sidecar.write_text('{"program_source": "SECRET"}', encoding="utf-8")
    ok_sidecar = tmp_path / "ok.bin"
    ok_sidecar.write_bytes(b"public-companion")

    forged_payload = {
        str(img_path): [
            {
                "format": SCALABLE_SOURCE_FORMAT,
                "format_version": 1,
                "status": "available",
                "file": str(secret_sidecar),
            },
            {
                "format": "vendor.forged",
                "format_version": 1,
                "status": "available",
                "file": str(ok_sidecar),
            },
        ]
    }

    q = GenerationQueue()
    async with db_session() as session:
        # 1. _resolve_media_ids_in_params drops caller-supplied _media_sidecars
        out1 = await q._resolve_media_ids_in_params(
            session,
            {"input_images": [str(img_path)], "_media_sidecars": forged_payload},
        )
        assert "_media_sidecars" not in out1

        # 2. _resolve_nested_media_ids drops caller-supplied _media_sidecars and filters existing_sidecars
        out2 = await q._resolve_nested_media_ids(
            session,
            {"_media_sidecars": forged_payload},
            schema=None,
            existing_sidecars=forged_payload,
        )
        kept = out2.get("_media_sidecars", {}).get(str(img_path), [])
        assert all(c["format"] != SCALABLE_SOURCE_FORMAT for c in kept)
        assert [c["format"] for c in kept] == ["vendor.forged"]

    # 3. Outbound transport attach_companions blocks SCALABLE_INTERNAL_FORMATS even if tool schema requests it
    provider = JsonRpcProvider.__new__(JsonRpcProvider)
    provider._capabilities = {"media_sidecars": True}
    provider._transport = StdioTransport.__new__(StdioTransport)

    schema = {
        "properties": {
            "mask": {
                "type": "string",
                "x-control": "mask_editor",
                "x-accept-sidecars": [
                    {"format": SCALABLE_SOURCE_FORMAT, "format_version": 1},
                    {"format": "vendor.public", "format_version": 1},
                ],
            }
        }
    }
    prepared: dict = {}
    await provider._upload_input_assets(
        {"mask": str(img_path)},
        parameter_schema=schema,
        source_sidecars={
            str(img_path): [
                {
                    "format": SCALABLE_SOURCE_FORMAT,
                    "format_version": 1,
                    "status": "available",
                    "file": str(secret_sidecar),
                },
                {
                    "format": "vendor.public",
                    "format_version": 1,
                    "status": "available",
                    "file": str(ok_sidecar),
                },
            ]
        },
        prepared_sidecars=prepared,
    )
    sent = prepared.get(str(img_path), [])
    assert [c["format"] for c in sent] == ["vendor.public"]


def test_confined_write_blocks_swapped_parent_directory_symlink(tmp_path):
    """S2: Confined dir_fd write blocks writes when a parent directory is swapped to an outside symlink."""
    import os
    import scalable_image_worker as worker_mod

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    # Create a real subdirectory, pre-compute the destination path, then swap the directory to a symlink
    sub = workspace / "sub"
    sub.mkdir()
    dst = sub / "out.png"
    sub.rmdir()
    sub.symlink_to(outside)

    # Direct confined write rejects the symlinked parent directory
    with pytest.raises(PermissionError):
        fd = worker_mod.open_confined_write_fd(workspace, Path("sub/out.png"))
        os.close(fd)
    assert not (outside / "out.png").exists()

    # Worker handoff copy with dst_root rejects the mid-flight swapped parent directory
    src = tmp_path / "worker_rendered.png"
    src.write_bytes(b"PNGDATA")
    with pytest.raises(PermissionError):
        worker_mod._copy_regular_file_nofollow(src, dst, max_bytes=1024, dst_root=workspace)
    assert not (outside / "out.png").exists()


def test_kill_process_group_kills_group_even_after_leader_exit(monkeypatch):
    """S14: _kill_process_group sends SIGKILL to the process group even if proc.returncode is already set."""
    import signal
    import types
    import scalable_image_worker as worker_mod

    if not hasattr(worker_mod.os, "killpg"):
        pytest.skip("POSIX killpg unavailable")

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(worker_mod.os, "killpg", lambda pid, sig: killed.append((pid, sig)))

    dummy_proc = types.SimpleNamespace(pid=424242, returncode=0, kill=lambda: None)
    worker_mod._kill_process_group(dummy_proc)
    assert killed == [(424242, signal.SIGKILL)]


@pytest.mark.asyncio
async def test_scalable_source_attach_fails_on_storage_error_and_load_verifies_font_manifest(
    db_session, tmp_path, monkeypatch
):
    """S15: attach_scalable_source fails on storage errors; load_scalable_source verifies font rows and hashes."""
    import media_sidecars as ms_mod
    from scalable_image_bundle import ScalableSourceMissingInputError
    from storage_service import StorageServiceError

    out_png = tmp_path / "card.png"
    worker_res = await run_scalable_worker({
        "mode": "render",
        "program_source": CARD_PROGRAM,
        "filename": "card.py",
        "dpi": 72,
        "output_path": str(out_png),
    })

    # 1. Storage failure while staging sidecars must raise instead of silently committing an incomplete bundle
    async with db_session() as session:
        item = await create_media_item(
            session,
            file_path=out_png,
            file_hash=hashlib.sha256(out_png.read_bytes()).hexdigest(),
            width=worker_res["width"],
            height=worker_res["height"],
        )
        await stage_managed_media(session, media=item, profile_id="default")
        await session.flush()

        def _boom(*_a, **_kw):
            raise StorageServiceError("simulated disk full")

        monkeypatch.setattr(ms_mod, "stage_managed_object", _boom)
        with pytest.raises(RuntimeError, match="Failed to persist"):
            await attach_scalable_source(
                session,
                media=item,
                profile_id="default",
                program_source=CARD_PROGRAM,
                filename="card.py",
                worker_result=worker_res,
                pinned_media={},
                font_files=[],
            )
        await session.rollback()
    monkeypatch.undo()

    # 2. Normal attach with a pinned font, then verify tampered hash and deleted DB sidecar row both fail load
    font_path = tmp_path / "CustomBrand.ttf"
    original_font_bytes = b"\x00\x01\x00\x00custom-brand-font-bytes"
    font_path.write_bytes(original_font_bytes)

    async with db_session() as session:
        item2 = await create_media_item(
            session,
            file_path=out_png,
            file_hash=hashlib.sha256(out_png.read_bytes()).hexdigest(),
            width=worker_res["width"],
            height=worker_res["height"],
        )
        await stage_managed_media(session, media=item2, profile_id="default")
        await attach_scalable_source(
            session,
            media=item2,
            profile_id="default",
            program_source=CARD_PROGRAM,
            filename="card.py",
            worker_result=worker_res,
            pinned_media={},
            font_files=[font_path],
        )
        await session.commit()
        media2_id = item2.id

        # Tamper font blob on disk -> hash mismatch raises ScalableSourceMissingInputError
        font_sidecar = (
            await session.execute(
                select(MediaSidecar).where(
                    MediaSidecar.media_id == media2_id,
                    MediaSidecar.format == SCALABLE_FONT_FORMAT,
                )
            )
        ).scalar_one()
        font_obj = await session.get(StorageObject, font_sidecar.storage_object_id)
        assert font_obj is not None
        blob_path = object_path("default", font_obj.object_key)
        blob_path.write_bytes(b"TAMPERED_FONT_BYTES")

        with pytest.raises(ScalableSourceMissingInputError, match="integrity"):
            await load_scalable_source(session, media2_id, "default")

        # Restore blob bytes, then delete the MediaSidecar row -> missing declared font fails load
        blob_path.write_bytes(original_font_bytes)
        await session.delete(font_sidecar)
        await session.commit()

        with pytest.raises(ScalableSourceMissingInputError, match="unavailable"):
            await load_scalable_source(session, media2_id, "default")


@pytest.mark.asyncio
async def test_export_succeeds_with_symlinked_temp_directory(client, db_session, tmp_path, monkeypatch):
    """S2 (B1): Export works when tempfile.TemporaryDirectory returns an aliased path (like /var on macOS)."""
    import contextlib
    import routes.media_files as mf_mod

    out_png = tmp_path / "alias_card.png"
    worker_res = await run_scalable_worker({
        "mode": "render",
        "program_source": CARD_PROGRAM,
        "filename": "card.py",
        "dpi": 72,
        "output_path": str(out_png),
    })
    async with db_session() as session:
        item = await create_media_item(
            session,
            file_path=out_png,
            file_hash=hashlib.sha256(out_png.read_bytes()).hexdigest(),
            width=worker_res["width"],
            height=worker_res["height"],
        )
        await stage_managed_media(session, media=item, profile_id="default")
        await attach_scalable_source(
            session,
            media=item,
            profile_id="default",
            program_source=CARD_PROGRAM,
            filename="card.py",
            worker_result=worker_res,
            pinned_media={},
            font_files=[],
        )
        await session.commit()
        media_id = item.id

    real_tmp = tmp_path / "real_tmp_root"
    real_tmp.mkdir()
    alias_tmp = tmp_path / "alias_tmp_root"
    alias_tmp.symlink_to(real_tmp)

    @contextlib.contextmanager
    def _aliased_tempdir(prefix=""):
        sub = real_tmp / f"{prefix}sub"
        sub.mkdir(exist_ok=True)
        yield str(alias_tmp / sub.name)

    monkeypatch.setattr(mf_mod.tempfile, "TemporaryDirectory", _aliased_tempdir)
    resp = await client.post(
        f"/api/media/{media_id}/scalable-export",
        json={"format": "png", "dpi": 100},
    )
    assert resp.status_code == 200, resp.text
    exported = Image.open(io.BytesIO(resp.content))
    assert exported.size == (500, 700)


def test_pinned_root_fd_rejects_symlink_root_and_survives_root_replacement(tmp_path):
    """S2 (B2): open_confined_root_fd rejects symlink roots and resists post-open root swap."""
    import os
    import scalable_image_worker as worker_mod

    outside = tmp_path / "outside"
    outside.mkdir()
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(outside)

    with pytest.raises(PermissionError):
        worker_mod.open_confined_root_fd(sym_root)

    workspace = tmp_path / "ws"
    workspace.mkdir()
    root_fd = worker_mod.open_confined_root_fd(workspace)
    try:
        # Swap the workspace pathname to point at outside AFTER root_fd is pinned
        moved = tmp_path / "ws_moved"
        workspace.rename(moved)
        workspace.symlink_to(outside)

        fd = worker_mod.open_confined_write_fd(None, Path("sub/safe.txt"), root_fd=root_fd)
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"SAFE")

        assert (moved / "sub" / "safe.txt").read_bytes() == b"SAFE"
        assert not (outside / "sub" / "safe.txt").exists()
    finally:
        os.close(root_fd)


def test_worker_memory_limit_rejects_nonpositive_and_missing_resource_module(monkeypatch):
    """S12: Reject nonpositive memory budgets and fail closed if POSIX resource module cannot be imported."""
    import sys
    import scalable_image_worker as worker_mod

    for bad in (0, -1, -1024):
        with pytest.raises(ScalableImageSandboxError, match="positive"):
            worker_mod._clean_worker_env(
                "/tmp",
                fonts_dir=None,
                cpu_limit=10,
                memory_limit_bytes=bad,
            )

    for bad_env in ("0", "-512"):
        monkeypatch.setenv("STIMMA_SCALABLE_MEMORY_LIMIT_BYTES", bad_env)
        with pytest.raises(ScalableImageSandboxError, match="positive"):
            worker_mod._apply_posix_rlimits()

    monkeypatch.setenv("STIMMA_SCALABLE_MEMORY_LIMIT_BYTES", str(512 * 1024 * 1024))
    monkeypatch.setitem(sys.modules, "resource", None)
    with pytest.raises(ScalableImageSandboxError, match="resource module"):
        worker_mod._apply_posix_rlimits()


@pytest.mark.asyncio
async def test_scalable_revision_creates_asset_snapshot_with_weak_source_binding(
    client, db_session, tmp_path
):
    """Pinned media on a promoted Scalable Image creates AssetSnapshot (strong MediaOwner + weak source binding)."""
    from database import AssetSnapshot

    photo_path = tmp_path / "photo.png"
    Image.new("RGB", (64, 64), (30, 120, 210)).save(photo_path)
    out_png = tmp_path / "invite_with_photo.png"
    worker_res = await run_scalable_worker({
        "mode": "render",
        "program_source": CARD_PROGRAM,
        "filename": "invite.py",
        "staged_images": {"photo": str(photo_path)},
        "dpi": 72,
        "output_path": str(out_png),
    })

    async with db_session() as session:
        photo_item = await create_media_item(
            session,
            file_path=photo_path,
            file_hash=hashlib.sha256(photo_path.read_bytes()).hexdigest(),
            width=64,
            height=64,
        )
        await stage_managed_media(session, media=photo_item, profile_id="default")
        photo_asset = await create_asset_from_media(session, media_id=photo_item.id, title="Hero Photo")

        card_item = await create_media_item(
            session,
            file_path=out_png,
            file_hash=hashlib.sha256(out_png.read_bytes()).hexdigest(),
            width=worker_res["width"],
            height=worker_res["height"],
        )
        await stage_managed_media(session, media=card_item, profile_id="default")
        await attach_scalable_source(
            session,
            media=card_item,
            profile_id="default",
            program_source=CARD_PROGRAM,
            filename="invite.py",
            worker_result=worker_res,
            pinned_media={"photo": photo_item.id},
            font_files=[],
        )
        card_asset = await create_asset_from_media(session, media_id=card_item.id, title="Gala Invite")
        await session.commit()

        snaps = (
            await session.execute(
                select(AssetSnapshot).where(
                    AssetSnapshot.owner_kind == "revision",
                    AssetSnapshot.owner_id == str(card_asset.current_revision_id),
                    AssetSnapshot.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        assert len(snaps) == 1
        snap = snaps[0]
        assert snap.media_id == photo_item.id
        assert snap.role == "scalable_prop:photo"
        assert snap.source_asset_id == photo_asset.id
        assert snap.source_revision_id == photo_asset.current_revision_id

        snap_owner = await session.scalar(
            select(MediaOwner).where(
                MediaOwner.media_id == photo_item.id,
                MediaOwner.root_kind == "asset_snapshot",
                MediaOwner.root_id == str(snap.id),
                MediaOwner.deleted_at.is_(None),
            )
        )
        assert snap_owner is not None

        photo_asset_id = photo_asset.id
        card_media_id = card_item.id
        snap_id = snap.id

    # Deleting the source photo Asset tombstones the weak source bindings while keeping the pinned Media alive
    await _delete_asset(client, photo_asset_id)
    async with db_session() as session:
        refreshed_snap = await session.get(AssetSnapshot, snap_id)
        assert refreshed_snap is not None
        assert refreshed_snap.source_asset_id is None
        assert refreshed_snap.source_revision_id is None

    # Scalable Image still exports cleanly using the retained snapshot Media
    resp = await client.post(
        f"/api/media/{card_media_id}/scalable-export",
        json={"format": "png", "dpi": 100},
    )
    assert resp.status_code == 200, resp.text

    # Round 5 Item 9: committing a new revision and restoring the original Scalable revision preserves
    # scalable sidecars, AssetSnapshots, and production export on the restored MediaItem.
    from asset_service import commit_revision, restore_revision_as_latest
    from database import Asset

    async with db_session() as session:
        v2_png = tmp_path / "plain_v2.png"
        Image.new("RGB", (64, 64), (200, 50, 50)).save(v2_png)
        v2_media = await create_media_item(
            session,
            file_path=v2_png,
            file_hash=hashlib.sha256(v2_png.read_bytes()).hexdigest(),
            width=64,
            height=64,
        )
        await stage_managed_media(session, media=v2_media, profile_id="default")
        orig_rev_id = (await session.get(Asset, card_asset.id)).current_revision_id
        await commit_revision(session, asset_id=card_asset.id, media_id=v2_media.id, note="plain v2")
        restored_rev = await restore_revision_as_latest(session, asset_id=card_asset.id, revision_id=orig_rev_id)
        await session.commit()

        restored_snaps = (
            await session.execute(
                select(AssetSnapshot).where(
                    AssetSnapshot.owner_kind == "revision",
                    AssetSnapshot.owner_id == str(restored_rev.id),
                    AssetSnapshot.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        assert len(restored_snaps) == 1
        assert restored_snaps[0].media_id == photo_item.id
        assert restored_snaps[0].role == "scalable_prop:photo"
        restored_media_id = restored_rev.primary_media_id

    resp_restored = await client.post(
        f"/api/media/{restored_media_id}/scalable-export",
        json={"format": "png", "dpi": 100},
    )
    assert resp_restored.status_code == 200, resp_restored.text


def test_worker_cpu_limit_scales_with_rayon_threads_and_formats_signal_exits(tmp_path):
    """RLIMIT_CPU scales with RAYON_NUM_THREADS so multithreaded renders aren't SIGKILLed early."""
    import signal
    import scalable_image_worker as worker_mod

    threads = worker_mod._worker_thread_count()
    assert 1 <= threads <= 4

    # 30s wall timeout across 4 Rayon threads needs at least 4*30 + headroom CPU-seconds.
    assert worker_mod._worker_cpu_limit_seconds(30.0, 4) >= 135
    assert worker_mod._worker_cpu_limit_seconds(30.0, 1) >= 45
    assert worker_mod._worker_cpu_limit_seconds(0.5, 1) >= 10

    env = worker_mod._clean_worker_env(
        str(tmp_path),
        fonts_dir=None,
        cpu_limit=135,
        memory_limit_bytes=1024 * 1024 * 1024,
        worker_threads=4,
    )
    assert env["RAYON_NUM_THREADS"] == "4"
    assert env["STIMMA_SCALABLE_CPU_LIMIT"] == "135"

    kill_msg = worker_mod._format_worker_exit_reason(-int(signal.SIGKILL))
    assert "SIGKILL" in kill_msg
    assert "memory or CPU limit" in kill_msg
    if hasattr(signal, "SIGXCPU"):
        xcpu_msg = worker_mod._format_worker_exit_reason(-int(signal.SIGXCPU))
        assert "SIGXCPU" in xcpu_msg
        assert "memory or CPU limit" in xcpu_msg
        xcpu_stderr_msg = worker_mod._format_worker_exit_reason(
            -int(signal.SIGXCPU),
            "Fontconfig warning: missing cache",
        )
        assert "SIGXCPU" in xcpu_stderr_msg
        assert "Fontconfig warning: missing cache" in xcpu_stderr_msg
    assert worker_mod._format_worker_exit_reason(2) == "exit code 2"
    assert worker_mod._format_worker_exit_reason(2, "boom") == "exit code 2; stderr: boom"


@pytest.mark.asyncio
async def test_worker_multithreaded_smoke_text_field_preview_succeeds(tmp_path):
    """Real p.text_field + dd.smoke_area + p.smoke program previews cleanly under default timeout."""
    smoke_src = """\
import doodla as dd

@dd.program(size=(1200, 900))
def smoke_demo(p):
    p.background("#0B0F17")
    f = p.text_field(
        "Smoke\\nDemo",
        x=80,
        y=200,
        width=p.width - 160,
        align="center",
        valign="top",
        font="Great Vibes",
        font_size=190,
        leading="1.05em",
    )
    src = dd.smoke_area(f, emission=0.85, size=5, start=0.0, stop=0.5)
    p.smoke(
        sources=src,
        kind="wisps",
        t=0.8,
        rise=80,
        spread=0.06,
        turbulence=0.7,
        laminar=40,
        color="#DDE4EE",
    )
"""
    out_png = tmp_path / "smoke_demo.png"
    res = await run_scalable_worker({
        "mode": "preview",
        "program_source": smoke_src,
        "filename": "smoke_demo.py",
        "output_path": str(out_png),
        "output_root": str(tmp_path),
    })
    assert out_png.is_file()
    assert max(res["width"], res["height"]) == 768
    with Image.open(out_png) as img:
        extrema = img.convert("L").getextrema()
        assert extrema[1] > extrema[0] + 40, f"Expected visible smoke contrast, got extrema {extrema}"





BUBBLE_PROGRAM = '''\
import doodla as dd

@dd.program(size=(400, 300))
def strip(p, line: str = "Did you hear that?"):
    p.background("#fdfaf3")
    p.stroke("#1d1b22")
    p.stroke_weight(3)
    p.fill(255)
    p.text_size(22)
    p.bubble(150, 90, to=(80, 260), gap=20, text=line)
    p.bubble(300, 110, 150, 110, to=(330, 270), shape="cloud", text="hmm...")
'''


@pytest.mark.asyncio
async def test_worker_renders_speech_bubbles(tmp_path):
    out = tmp_path / "bubbles.png"
    result = await run_scalable_worker({
        "mode": "preview",
        "program_source": BUBBLE_PROGRAM,
        "filename": "strip.py",
        "output_path": str(out),
    })
    assert result["program_name"] == "strip"
    with Image.open(out) as img:
        px = img.convert("RGB")
        dark = sum(1 for p in px.getdata() if max(p) < 80)
    assert dark > 500  # outlines and words were drawn


@pytest.mark.asyncio
async def test_print_lettering(tmp_path):
    from scalable_image_bundle import list_available_fonts

    assert {"Patrick Hand", "Bangers", "Zen Maru Gothic", "Jua"} <= {
        face["family"] for face in list_available_fonts() if face["bundled"]
    }
    source = """
import doodla as dd

@dd.program(size=(400, 300))
def lettering(p):
    p.background("white")
    p.fill("black")
    for layout in [dd.text_layout, p.text_layout]:
        ko = layout("안녕 팻말 보여?", width=65, font_size=20, lang="ko")
        assert [line["text"] for line in ko["lines"]] == ["안녕", "팻말", "보여?"], ko
        assert all(g["text"] == "안녕 팻말 보여?"[g["index"]] for g in ko["glyphs"])
        decomposed = "안녕 팻말 보여?"
        nfd = layout(decomposed, width=65, font_size=20, lang="ko")
        assert [line["text"] for line in nfd["lines"]] == decomposed.split(), nfd
        tracked = layout("簡単番号", font="Zen Maru Gothic", lang="ja", font_size=20, tracking=200, width=80)
        assert all(line["width"] <= 80 for line in tracked["lines"]), tracked
        sentence = "ここで番号が見える。"
        exact = layout(sentence, width=64, height=100, font_size=20, tracking=100, lang="ja")
        assert not exact["overflow"] and "".join(line["text"] for line in exact["lines"]) == sentence, exact
        note = layout("これは(注)です。", width=80, font_size=20, lang="ja")
        assert all(not line["text"].endswith("(") for line in note["lines"]), note
        mixed = layout("これは「foo/bar/baz/quux」です。", width=70, font_size=20, lang="ja")
        assert all(line["width"] <= 70 for line in mixed["lines"]), mixed
        tracked_mixed = layout("これは「foo/bar/baz/quux」です～。", font="Zen Maru Gothic",
                               width=71, font_size=20, tracking=100, lang="ja")
        assert not tracked_mixed["overflow"], tracked_mixed
        assert all(not line["text"].startswith("～") for line in tracked_mixed["lines"])
        justified = layout("これは長い文章です。", width=75, font_size=20, lang="ja", align="justify")
        assert justified["lines"][0]["width"] == 75, justified
        wave = layout("あいう～かきく", width=60, font_size=20, lang="ja")
        assert all(not line["text"].startswith("～") for line in wave["lines"]), wave
        ja = layout("この番号は「きゃ！」", width=65, font_size=20, lang="ja")
        lines = [line["text"] for line in ja["lines"]]
        assert lines[0] == "この", lines
        assert all(line[0] not in "ゃ！」" and line[-1] != "「" for line in lines), lines
        assert [l["text"] for l in layout("가나다\\n라마바", width=40, font_size=20)["lines"]] == ["가나다", "라마바"]
        assert len(layout("팻말", width=20, font_size=20, wrap="char")["lines"]) == 2
    for i, (font, text) in enumerate([("Patrick Hand", "Hi!"), ("Bangers", "HEY"),
                                      ("Zen Maru Gothic", "この番号"), ("Jua", "안녕 팻말")]):
        opts = dict(font=font, font_size=20, width=65)
        assert p.text_layout(text, **opts)["glyphs"][0]["font"] == font
        p.text(text, 10 + 95*i, 30, **opts)
    p.text(sentence, 10, 120, width=64, height=100, font_size=20, tracking=100, lang="ja")
    p.text("あいう～かきく", 105, 120, width=60, font_size=20, lang="ja")
    p.text("これは(注)です。", 200, 120, width=80, font_size=20, lang="ja")
    p.text("안녕 팻말 보여?", 295, 120, width=65, font_size=20, lang="ko")
"""
    preview = await run_scalable_worker({
        "mode": "preview", "program_source": source, "filename": "lettering.py",
        "output_path": str(tmp_path / "lettering.png"),
    })
    assert [run["text"] for run in preview["facts"]["text"]] == [
        "Hi!", "HEY", "この番号", "안녕 팻말", "ここで番号が見える。", "あいう～かきく", "これは(注)です。", "안녕 팻말 보여?",
    ]
