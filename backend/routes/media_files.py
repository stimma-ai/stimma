"""Media file serving routes (thumbnails and original files)."""
import asyncio
import os
import shutil
import uuid
from typing import Optional, List
from core.logging import get_logger
from pathlib import Path
import threading
from queue import LifoQueue
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy import select, update, func
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from PIL import Image, ImageOps
import io
import json
import hashlib

from pydantic import BaseModel
from database import DeleteOperation, DeleteOperationItem, Face, MediaItem, MediaLineage, MediaThumbnailCache
from core.dependencies import get_db_session
from core.profile_context import get_current_profile, set_current_profile
from database_registry import get_database_registry
from config import get_settings
from utils.macos_permissions import notify_macos_permission_denied
from utils.http_headers import content_disposition
import metadata_embed

router = APIRouter(prefix="/api", tags=["media_files"])


class TemporaryFileResponse(FileResponse):
    """Own temporary output through send, including failure and cancellation."""

    def __init__(self, *args, cleanup_dir, **kwargs):
        super().__init__(*args, **kwargs)
        self.cleanup_dir = cleanup_dir

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # No await: an already cancelled request must still remove its files.
            shutil.rmtree(self.cleanup_dir, ignore_errors=True)


# Serve media and thumbnail responses with Cache-Control: no-store so Chromium's
# uninspectable HTTP disk cache never retains permanently deleted media bytes.
# Clients cache media surgically by file_hash in Electron's local proxy cache or
# Cache Storage and evict entries immediately on delete or offline reconnect.
CACHE_HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Access-Control-Allow-Origin': '*',
    'X-Stimma-Media-Cacheable': '1',
}

ID_KEYED_CACHE_HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Access-Control-Allow-Origin': '*',
}

THEMED_FORMATS = {'md', 'stimmaset.json', 'stimmagrid.json', 'stimmasprite.json', 'stimmalayout', 'stimmapackage', 'stimmaelement', 'stimmasheet.html', 'mp3', 'wav', 'flac', 'aac', 'm4a', 'ogg'}

CONTAINER_IMAGE_FORMATS = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp'}
CONTAINER_VIDEO_FORMATS = {'mp4', 'webm', 'mov', 'avi', 'mkv', 'm4v'}
CONTAINER_VISUAL_FORMATS = CONTAINER_IMAGE_FORMATS | CONTAINER_VIDEO_FORMATS

# Invalidate changed container previews without regenerating unrelated thumbnails.
CONTAINER_PREVIEW_VERSIONS = {'stimmaset.json': 3, 'stimmagrid.json': 1, 'stimmapackage': 1}

THUMBNAIL_VERSION = 33  # Include payload identity, even when a locator is reused.


def _thumbnail_cache_key(
    item: MediaItem, size: int, mode: str, face_count: int,
    theme: str, db_guid: str | None = None,
) -> str:
    """One cache identity for HTTP thumbnails and native drag previews."""
    fmt = item.file_format.lower()
    mtime = None
    if fmt in ('md', 'svg', 'stimmaset.json', 'stimmagrid.json', 'stimmalayout', 'stimmapackage', 'stimmaelement'):
        mtime_path = Path(item.file_path)
        if fmt in ('stimmalayout', 'stimmapackage'):
            mtime_path /= 'index.html'
        elif fmt == 'stimmaelement':
            mtime_path /= 'element.json'
        try:
            mtime = mtime_path.stat().st_mtime_ns
        except OSError:
            pass
    render_version = None
    if fmt in BROWSER_RENDERED_FORMATS:
        from utils.local_render import renderer_version
        render_version = renderer_version()
    identity = (
        db_guid, item.file_hash, item.file_path, fmt, size, mode, face_count,
        THUMBNAIL_VERSION, mtime, CONTAINER_PREVIEW_VERSIONS.get(fmt),
        SVG_GROUND_VERSION if fmt == 'svg' else None,
        theme if fmt in THEMED_FORMATS else None, render_version,
    )
    return hashlib.md5(json.dumps(identity).encode()).hexdigest()


def _sharded_cache_path(cache_dir: Path, cache_key: str, ext: str) -> Path:
    """Return a sharded path: cache_dir/ab/cd/cache_key.ext using the first 4 hex chars."""
    return cache_dir / cache_key[:2] / cache_key[2:4] / f"{cache_key}.{ext}"


async def _record_thumbnail_cache(session: AsyncSession, media_id: int, cache_path: Path) -> None:
    cache_key = (media_id, str(cache_path))
    if cache_key in _recorded_thumbnail_cache_entries:
        return
    # A backend restart empties the process cache but not this durable index.
    # Cached-grid requests used to run INSERT OR IGNORE + COMMIT once per tile,
    # needlessly serializing dozens of readers behind SQLite write locks. Most
    # hits already have an index row, so prove that with a read first.
    existing = await session.execute(
        select(MediaThumbnailCache.media_id).where(
            MediaThumbnailCache.media_id == media_id,
            MediaThumbnailCache.cache_path == str(cache_path),
        ).limit(1)
    )
    if existing.scalar_one_or_none() is not None:
        _recorded_thumbnail_cache_entries.add(cache_key)
        return
    stmt = sqlite_insert(MediaThumbnailCache).values(
        media_id=media_id,
        cache_path=str(cache_path),
    ).on_conflict_do_nothing(index_elements=['media_id', 'cache_path'])
    await session.execute(stmt)
    await session.commit()
    _recorded_thumbnail_cache_entries.add(cache_key)


_recorded_thumbnail_cache_entries: set[tuple[int, str]] = set()


async def _get_face_count(session: AsyncSession, media_id: int) -> int:
    result = await session.execute(
        select(func.count(Face.id)).where(Face.media_id == media_id)
    )
    return int(result.scalar() or 0)


async def _get_faces_data(session: AsyncSession, media_id: int) -> list[dict] | None:
    faces_result = await session.execute(
        select(Face).where(Face.media_id == media_id)
    )
    faces = faces_result.scalars().all()
    return [face.to_dict() for face in faces] if faces else None


def _source_path_exists(file_path: str, file_format: str) -> bool:
    path = Path(file_path)
    if file_format.lower() in ('stimmalayout', 'stimmapackage'):
        return path.is_dir() and (path / 'index.html').exists()
    if file_format.lower() == 'stimmaelement':
        return path.is_dir() and (path / 'element.json').exists()
    return path.exists()


def _ensure_readable(file_path: Path) -> None:
    """Turn a macOS TCC read denial into a 403 before streaming starts.

    FileResponse only opens the file after the response headers are sent, so an
    EPERM there becomes a mid-stream connection drop and an unhandled traceback.
    Probing up front lets us return a real status and notify the UI.
    """
    try:
        with open(file_path, 'rb'):
            pass
    except PermissionError:
        notify_macos_permission_denied(file_path)
        raise HTTPException(status_code=403, detail="Read access to file denied by macOS") from None
    except OSError:
        pass  # anything else keeps its existing failure path


def _remove_cache_file(cache_path: Path) -> None:
    try:
        cache_path.unlink(missing_ok=True)
    except Exception:
        pass


async def _media_row_exists(session: AsyncSession, media_id: int) -> bool:
    result = await session.execute(
        select(MediaItem.id).where(MediaItem.id == media_id).limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _media_has_active_delete_operation(session: AsyncSession, media_id: int) -> bool:
    result = await session.execute(
        select(DeleteOperationItem.media_id)
        .join(DeleteOperation, DeleteOperation.id == DeleteOperationItem.operation_id)
        .where(
            DeleteOperationItem.media_id == media_id,
            DeleteOperation.status.in_(["queued", "running"]),
            DeleteOperationItem.state.not_in(["done", "failed"]),
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _raise_if_thumbnail_deleted_after_generation(
    session: AsyncSession,
    media_id: int,
    file_path: str,
    file_format: str,
    cache_path: Path,
) -> None:
    # Release any earlier read transaction so this request can see a delete that
    # completed while the thumbnail worker was running.
    await session.rollback()
    if not await _media_row_exists(session, media_id):
        _remove_cache_file(cache_path)
        raise HTTPException(status_code=404, detail="Asset not found")
    if await _media_has_active_delete_operation(session, media_id):
        _remove_cache_file(cache_path)
        raise HTTPException(status_code=404, detail="Asset is being permanently deleted")
    if not _source_path_exists(file_path, file_format):
        _remove_cache_file(cache_path)
        raise HTTPException(status_code=404, detail="Asset file not found on disk")

THEME_PALETTES = {
    'dark': {
        'set_bg': '#07080a', 'set_card_border': '#000000',
        'grid_bg': '#07080a', 'grid_accent': '#06b6d4', 'grid_empty_fill': '#2a2a3e',
        'text_bg': '#1e293b', 'text_title': '#f1f5f9', 'text_separator': '#475569', 'text_body': '#94a3b8',
        'audio_bg': '#1a1a2e', 'audio_fallback_icon': '#9333ea',
        'placeholder_set_bg': '#1a1a2e', 'placeholder_grid_bg': '#1a1a2e', 'placeholder_default_bg': '#1f2937',
        'sprite_bg': '#07090d', 'sprite_strip_bg': '#000000', 'sprite_strip_cell': '#161a22',
        'package_bg': '#151517', 'package_shelf': '#0d0d0f', 'package_rule': '#2a2a2b',
    },
    'light': {
        'set_bg': '#eae9e6', 'set_card_border': '#d4d4d8',
        'grid_bg': '#eae9e6', 'grid_accent': '#0891b2', 'grid_empty_fill': '#e4e4e7',
        'text_bg': '#f1f5f9', 'text_title': '#1e293b', 'text_separator': '#cbd5e1', 'text_body': '#475569',
        'audio_bg': '#f0f0ff', 'audio_fallback_icon': '#7c3aed',
        'placeholder_set_bg': '#f0f0ff', 'placeholder_grid_bg': '#f0f0ff', 'placeholder_default_bg': '#f1f5f9',
        'sprite_bg': '#e4e4e7', 'sprite_strip_bg': '#d4d4d8', 'sprite_strip_cell': '#f4f4f5',
        'package_bg': '#faf9f7', 'package_shelf': '#eeece8', 'package_rule': '#dedbd5',
    },
}


async def get_db_session_by_guid(db_guid: str):
    """
    Dependency to get database session by db_guid.
    Resolves db_guid to profile and sets profile context.
    """
    registry = get_database_registry()
    profile_id = registry.get_profile_by_db_guid(db_guid)

    if not profile_id:
        raise HTTPException(status_code=404, detail=f"Unknown database: {db_guid}")

    # Set the profile context for this request
    set_current_profile(profile_id)

    db = registry.get_database(profile_id)
    async for session in db.get_session():
        yield session


log = get_logger(__name__)

# Suppress WeasyPrint's CSS warnings (unsupported properties like box-shadow,
# viewport units) and image-load errors — these are expected during thumbnail
# generation and not actionable.
import logging as _logging
_logging.getLogger('weasyprint').setLevel(_logging.CRITICAL)


class _ThumbnailJob:
    """One pending generation, shared by every request waiting on the same cache key.

    `abandoned` is set (from the event loop) once no HTTP request is waiting on
    the result anymore — a worker that pops an abandoned job skips the decode
    entirely, so thumbnails for tiles the user scrolled past never run.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, fn, args):
        self.loop = loop
        self.future: asyncio.Future = loop.create_future()
        self.fn = fn
        self.args = args
        self.waiters = 0
        self.abandoned = threading.Event()

    def _resolve(self, result=None, exc: BaseException | None = None):
        def apply():
            if self.future.done():
                return
            if exc is not None:
                self.future.set_exception(exc)
            else:
                self.future.set_result(result)
        self.loop.call_soon_threadsafe(apply)


class ThumbnailWorkerPool:
    """LIFO worker pool for thumbnail generation with abandonment shedding.

    LIFO keeps the long-standing UX property that the most recently requested
    (i.e. currently visible) thumbnails are generated first after a big scroll,
    while jobs whose clients have all disconnected are dropped unexecuted.
    """

    def __init__(self, max_workers: int, thread_name_prefix: str):
        self._queue: LifoQueue = LifoQueue()
        self._threads = [
            threading.Thread(target=self._worker, name=f"{thread_name_prefix}-{i}", daemon=True)
            for i in range(max_workers)
        ]
        for t in self._threads:
            t.start()

    def submit(self, job: _ThumbnailJob):
        self._queue.put(job)

    def _worker(self):
        while True:
            job = self._queue.get()
            if job.abandoned.is_set():
                job._resolve(exc=asyncio.CancelledError())
                continue
            try:
                result = job.fn(*job.args)
            except BaseException as exc:  # noqa: BLE001 - propagate to the waiter
                job._resolve(exc=exc)
            else:
                job._resolve(result=result)


# Two pools so heavy decodes (ffmpeg video/audio, document rendering) can't
# occupy every slot and starve the cheap PIL image resizes that make up the
# bulk of scroll traffic.
_light_thumbnail_pool = ThumbnailWorkerPool(max_workers=12, thread_name_prefix="thumbnail")
_heavy_thumbnail_pool = ThumbnailWorkerPool(max_workers=4, thread_name_prefix="thumbnail-heavy")

# Frame strips decode a dozen frames each, so they get their own small pool.
frame_strip_pool = ThumbnailWorkerPool(max_workers=2, thread_name_prefix="frame-strip")

_HEAVY_THUMBNAIL_FORMATS = {
    'mp4', 'webm', 'mov', 'avi', 'mkv',          # ffmpeg frame extraction
    'mp3', 'wav', 'flac', 'aac', 'm4a', 'ogg',   # ffmpeg waveform decode
    'md',                                         # document rendering
}

# In-flight generation keyed by cache_key: concurrent requests for the same
# thumbnail share one decode instead of racing duplicate work.
_inflight_thumbnails: dict[str, _ThumbnailJob] = {}


class ThumbnailRequestAbandoned(Exception):
    """Raised when every client waiting on a generation has disconnected."""


class ContainerMembersPending(Exception):
    """Raised when a set/grid has image members whose files aren't on disk yet.

    The stacked/mosaic preview can't be built until member payloads finish
    staging/ingestion. Caching the placeholder fallback here would make it
    stick forever (the container-json mtime doesn't change when members later
    land), so we signal the route to serve a retryable 503 instead — the same
    self-healing contract as a transient layout thumbnail.
    """


async def _generate_thumbnail_in_pool(
    request: Request,
    cache_key: str,
    file_path: str,
    file_format: str,
    cache_path: Path,
    size: int,
    faces_data,
    palette,
    mode: str,
    normalized_content,
) -> bool:
    """Run _generate_thumbnail_sync in a worker pool with dedup + shedding."""
    pool = _heavy_thumbnail_pool if file_format.lower() in _HEAVY_THUMBNAIL_FORMATS else _light_thumbnail_pool
    return await _run_pooled_job(
        request,
        cache_key,
        pool,
        _generate_thumbnail_sync,
        (file_path, file_format, cache_path, size, faces_data, palette, mode, normalized_content),
        file_path,
    )


async def _run_pooled_job(request: Request, cache_key: str, pool: "ThumbnailWorkerPool", fn, args, file_path: str):
    """Run ``fn(*args)`` on ``pool``, sharing one job per cache_key.

    Coalesces concurrent requests for the same cache_key onto one job, and
    marks the job abandoned (skipped by workers) once every waiting client has
    disconnected. Raises ThumbnailRequestAbandoned for a disconnected caller.
    """
    loop = asyncio.get_running_loop()
    job = _inflight_thumbnails.get(cache_key)
    if job is not None and job.abandoned.is_set():
        # Stale entry: every earlier waiter left (e.g. scrolled past) and the
        # worker will skip it. This is a fresh client — start a fresh job.
        job = None
    if job is None:
        # Client already gone before any work was queued — don't enqueue at all.
        if await request.is_disconnected():
            raise ThumbnailRequestAbandoned()
        job = _ThumbnailJob(loop, fn, args)
        _inflight_thumbnails[cache_key] = job

        def _clear_inflight(_f, key=cache_key, created=job):
            # Only remove our own registration — an abandoned job may have
            # been replaced by a fresh one under the same key.
            if _inflight_thumbnails.get(key) is created:
                _inflight_thumbnails.pop(key, None)

        job.future.add_done_callback(_clear_inflight)
        pool.submit(job)

    job.waiters += 1
    try:
        while True:
            # Wake periodically to notice client disconnects while queued, so
            # a fast scroll's worth of stale jobs gets shed instead of decoded.
            done, _ = await asyncio.wait({job.future}, timeout=0.5)
            if done:
                try:
                    return job.future.result()
                except PermissionError as exc:
                    notify_macos_permission_denied(file_path)
                    raise HTTPException(
                        status_code=403,
                        detail="Read access to source file denied by macOS",
                    ) from exc
            if await request.is_disconnected():
                raise ThumbnailRequestAbandoned()
    except asyncio.CancelledError:
        raise ThumbnailRequestAbandoned() from None
    finally:
        job.waiters -= 1
        if job.waiters <= 0 and not job.future.done():
            job.abandoned.set()

def _generate_audio_waveform(file_path: str, size: int, palette=None) -> Image.Image:
    """Generate a waveform visualization for an audio file."""
    import ffmpeg
    import struct

    palette = palette or THEME_PALETTES['dark']

    try:
        # Get audio samples using ffmpeg
        out, _ = (
            ffmpeg
            .input(str(file_path))
            .output('pipe:', format='s16le', acodec='pcm_s16le', ac=1, ar=8000)
            .run(capture_stdout=True, capture_stderr=True, quiet=True)
        )

        # Parse audio samples
        samples = struct.unpack(f'{len(out)//2}h', out)

        if not samples:
            raise ValueError("No audio samples")

        # Create waveform image
        width = size
        height = size
        img = Image.new('RGB', (width, height), palette['audio_bg'])

        # Calculate number of samples per column
        samples_per_col = max(1, len(samples) // width)

        # Draw waveform
        from PIL import ImageDraw
        draw = ImageDraw.Draw(img)

        # Gradient colors for waveform (purple to cyan)
        for x in range(width):
            start_idx = x * samples_per_col
            end_idx = min(start_idx + samples_per_col, len(samples))
            chunk = samples[start_idx:end_idx]

            if chunk:
                # Get max amplitude for this column
                max_amp = max(abs(min(chunk)), abs(max(chunk)))
                normalized = max_amp / 32768  # Normalize to 0-1
                bar_height = int(normalized * (height * 0.8))

                # Center the bar
                y_start = (height - bar_height) // 2
                y_end = y_start + bar_height

                # Color gradient from purple (#9333ea) to cyan (#06b6d4)
                t = x / width
                r = int(147 * (1 - t) + 6 * t)
                g = int(51 * (1 - t) + 182 * t)
                b = int(234 * (1 - t) + 212 * t)

                draw.line([(x, y_start), (x, y_end)], fill=(r, g, b))

        return img

    except Exception as e:
        # Fallback: create a simple music note icon placeholder
        img = Image.new('RGB', (size, size), palette['audio_bg'])
        from PIL import ImageDraw
        draw = ImageDraw.Draw(img)

        # Draw simple music note symbol
        center = size // 2
        note_color = palette['audio_fallback_icon']
        draw.ellipse([center - size//6, center - size//6, center + size//6, center + size//6], fill=note_color)

        return img


def _generate_text_preview(file_path: str, size: int, palette=None) -> Image.Image:
    """Generate a styled markdown thumbnail using WeasyPrint (markdown → HTML → image).

    Renders the top of the document at full width, cropped to a square.
    Theme follows the palette parameter (light or dark).
    Falls back to a simple text render if WeasyPrint is unavailable.
    """
    import re
    from pathlib import Path as PathLib

    palette = palette or THEME_PALETTES['dark']
    is_dark = palette is THEME_PALETTES['dark']

    try:
        import frontmatter
        with open(file_path, 'r', encoding='utf-8') as f:
            post = frontmatter.load(f)
        title = post.metadata.get('title', '') if post.metadata else ''
        content = post.content or ''
    except Exception:
        title = ''
        content = ''

    # Convert markdown to HTML
    try:
        from markdown_it import MarkdownIt
        md = MarkdownIt()
        body_html = md.render(content)
    except ImportError:
        body_html = f'<p>{content[:500]}</p>'

    # Resolve local image paths to absolute file:// URLs so WeasyPrint can load them
    md_dir = PathLib(file_path).parent
    def _resolve_src(match):
        tag_before = match.group(1)
        src = match.group(2)
        tag_after = match.group(3)
        if src.startswith(('http://', 'https://', 'data:', 'file://')):
            return match.group(0)
        resolved = (md_dir / src).resolve()
        if resolved.exists():
            return f'{tag_before}file://{resolved}{tag_after}'
        return match.group(0)
    body_html = re.sub(r'(<img\s[^>]*src=["\'])([^"\']+)(["\'][^>]*>)', _resolve_src, body_html)

    # Theme-aware colors
    if is_dark:
        bg = '#1e293b'; text_color = '#e2e8f0'; title_color = '#f1f5f9'
        muted = '#94a3b8'; border_color = '#475569'; code_bg = '#334155'; link_color = '#60a5fa'
    else:
        bg = '#ffffff'; text_color = '#1e293b'; title_color = '#111827'
        muted = '#6b7280'; border_color = '#d1d5db'; code_bg = '#f1f5f9'; link_color = '#2563eb'

    # Render tall, then crop to square from top — like a screenshot of the doc
    doc_width = 800
    doc_height = doc_width * 3  # Render 3x tall so content has room

    title_html = f'<h1 class="doc-title">{title}</h1>' if title else ''

    html_content = f'''<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body>
{title_html}
{body_html}
</body>
</html>'''

    css_string = f'''
    @page {{ size: {doc_width}px {doc_height}px; margin: 0; }}
    body {{
        margin: 0; padding: 48px 56px;
        background: {bg}; color: {text_color};
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        font-size: 16px; line-height: 1.75;
        overflow: hidden;
    }}
    .doc-title {{
        font-size: 2em; font-weight: 600; color: {title_color};
        margin: 0 0 0.5em 0;
    }}
    h1, h2, h3, h4, h5, h6 {{
        color: {title_color}; font-weight: 600;
        margin-top: 1.5em; margin-bottom: 0.5em;
    }}
    h1 {{ font-size: 2em; }} h2 {{ font-size: 1.5em; }} h3 {{ font-size: 1.25em; }}
    p {{ margin-bottom: 1em; }}
    a {{ color: {link_color}; text-decoration: underline; }}
    strong {{ color: {title_color}; font-weight: 600; }}
    code {{
        background: {code_bg}; padding: 0.2em 0.4em;
        border-radius: 0.25rem; font-size: 0.875em;
        font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}
    pre {{
        background: {code_bg}; border: 1px solid {border_color};
        border-radius: 0.5rem; padding: 1em; overflow: hidden; margin: 1em 0;
    }}
    pre code {{ background: transparent; padding: 0; }}
    ul, ol {{ margin: 1em 0; padding-left: 1.5em; }}
    ul {{ list-style-type: disc; }} ol {{ list-style-type: decimal; }}
    li {{ margin: 0.25em 0; }}
    blockquote {{
        border-left: 4px solid {border_color}; padding-left: 1em;
        margin: 1em 0; color: {muted}; font-style: italic;
    }}
    hr {{ border: none; border-top: 1px solid {border_color}; margin: 2em 0; }}
    img {{ max-width: 100%; height: auto; border-radius: 0.5rem; margin: 1em 0; }}
    table {{ width: 100%; border-collapse: collapse; margin: 1em 0; }}
    th, td {{ border: 1px solid {border_color}; padding: 0.5em 0.75em; text-align: left; }}
    th {{ background: {code_bg}; font-weight: 600; }}
    '''

    try:
        from weasyprint import HTML, CSS
        import pypdfium2 as pdfium

        base_url = str(PathLib(file_path).parent.resolve())

        # Render tall page, then crop to square from top
        page_css = CSS(string=css_string)
        pdf_bytes = HTML(string=html_content, base_url=base_url).write_pdf(
            stylesheets=[page_css],
            presentational_hints=True,
        )
        pdf = pdfium.PdfDocument(pdf_bytes)
        page = pdf[0]
        # Render at 2x for sharp text
        bitmap = page.render(scale=2)
        img = bitmap.to_pil()

        # Crop to square from top (full width), then resize to thumbnail
        w, h = img.size
        img = img.crop((0, 0, w, w))
        img = img.resize((size, size), Image.LANCZOS)
        return img

    except Exception as e:
        log.warning(f"WeasyPrint markdown thumbnail failed for {file_path}: {e}, falling back to simple text")
        # Minimal fallback: plain text thumbnail
        img = Image.new('RGB', (size, size), palette['text_bg'])
        from PIL import ImageDraw, ImageFont
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", max(10, size // 16))
        except Exception:
            font = ImageFont.load_default()
        margin = size // 12
        if title:
            draw.text((margin, margin), title[:40], fill=palette['text_title'], font=font)
        return img


def _generate_placeholder_thumbnail(size: int, icon_type: str = 'default', palette=None) -> Image.Image:
    """Generate a placeholder thumbnail for structured types (fallback when no content available)."""
    palette = palette or THEME_PALETTES['dark']

    # Background colors by type
    bg_colors = {
        'set': palette['placeholder_set_bg'],
        'grid': palette['placeholder_grid_bg'],
        'default': palette['placeholder_default_bg'],
    }

    # Icon colors by type
    icon_colors = {
        'set': '#f59e0b',   # Amber
        'grid': '#06b6d4',  # Cyan
        'default': '#6b7280'
    }

    img = Image.new('RGB', (size, size), bg_colors.get(icon_type, bg_colors['default']))

    from PIL import ImageDraw
    draw = ImageDraw.Draw(img)
    color = icon_colors.get(icon_type, icon_colors['default'])
    center = size // 2
    unit = size // 10

    if icon_type == 'set':
        # Center the entire stack, including both offsets and the final edge.
        card_size = 5 * unit
        stack_size = card_size + 2 * unit
        start = (size - 1 - stack_size) // 2
        for i in range(3):
            offset = i * unit
            draw.rectangle([
                start + offset, start + offset,
                start + card_size + offset, start + card_size + offset
            ], outline=color, width=max(1, size // 64))
    elif icon_type == 'grid':
        # Draw a 3x3 grid
        for row in range(3):
            for col in range(3):
                x1 = center - 3*unit + col * 2*unit
                y1 = center - 3*unit + row * 2*unit
                draw.rectangle([x1, y1, x1 + unit + unit//2, y1 + unit + unit//2], outline=color, width=max(1, size // 64))
    else:
        # Document icon
        draw.rectangle([center - 2*unit, center - 3*unit, center + 2*unit, center + 3*unit], outline=color, width=max(1, size // 64))
        # Fold corner
        draw.polygon([
            (center + unit, center - 3*unit),
            (center + 2*unit, center - 2*unit),
            (center + unit, center - 2*unit)
        ], fill=color)

    return img


def _generate_set_preview(
    file_path: str,
    size: int,
    palette=None,
    normalized_content: dict | None = None,
) -> Image.Image:
    """Generate a stacked card preview for a set from its contained media items."""
    import json
    from pathlib import Path as PathLib

    palette = palette or THEME_PALETTES['dark']

    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        items = (normalized_content or data).get('items', [])
        base_path = PathLib(file_path).parent

        # Collect valid visual-media paths (up to 3 for stacked cards). Track whether
        # any visual member is referenced but not yet on disk — a member payload
        # still staging/ingesting — so a transient miss doesn't get cached as a
        # permanent placeholder.
        image_paths = []
        members_pending = False
        for item in items[:3]:
            resolved = item.get('resolved') or {}
            resolved_path = resolved.get('file_path')
            ref_path = resolved_path or item.get('path')
            if not ref_path:
                continue

            # Resolve relative path
            ref = PathLib(ref_path)
            if ref.is_absolute():
                full_path = ref
            else:
                full_path = (base_path / ref).resolve()

            is_visual_ref = full_path.suffix.lower().lstrip('.') in CONTAINER_VISUAL_FORMATS
            if is_visual_ref and full_path.exists():
                image_paths.append(str(full_path))
            elif is_visual_ref and resolved_path:
                # A live, resolved member whose payload hasn't landed on disk
                # yet (still staging/ingesting). Unavailable/old-style entries
                # (no resolved path) are treated as a stable placeholder below.
                members_pending = True

        if not image_paths:
            if members_pending:
                # Visual members exist but their files haven't landed yet —
                # retryable, do not cache the placeholder.
                raise ContainerMembersPending(file_path)
            # Genuinely no visual members: a stable, cacheable placeholder.
            return _generate_placeholder_thumbnail(size, 'set', palette=palette)

        # Create stacked cards preview
        return _create_stacked_cards(image_paths, size, palette=palette)

    except ContainerMembersPending:
        raise
    except Exception as e:
        log.warning(f"Failed to generate set preview for {file_path}: {e}")
        return _generate_placeholder_thumbnail(size, 'set', palette=palette)


def _sprite_frames(path: str, count: int) -> list:
    """Up to ``count`` RGBA frames sampled evenly across an animated image."""
    from PIL import ImageSequence

    frames = []
    with Image.open(path) as im:
        for frame in ImageSequence.Iterator(im):
            frames.append(frame.convert('RGBA'))
    if not frames:
        return []
    if len(frames) <= count:
        return frames
    step = (len(frames) - 1) / max(1, count - 1)
    return [frames[round(i * step)] for i in range(count)]


def _fit_rgba(img: Image.Image, box_w: int, box_h: int, *, pixelated: bool) -> Image.Image:
    """Scale an RGBA image to fit a box, cropped to its opaque bounds first."""
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    scale = min(box_w / max(1, img.width), box_h / max(1, img.height))
    target = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    # Integer upscales stay crisp for pixel art; everything else gets area averaging.
    resample = Image.Resampling.NEAREST if pixelated and scale >= 1 else Image.Resampling.LANCZOS
    return img.resize(target, resample)


def _generate_sprite_preview(
    file_path: str,
    size: int,
    palette=None,
    normalized_content: dict | None = None,
) -> Image.Image:
    """Portrait (or first idle frame) on a matte with a four-frame filmstrip footer.

    The filmstrip is what says "this is animated" in a static tile. Mirrors the
    approved SpritePlayer mock's browser-tile treatment.
    """
    import json

    from sprite_document import parse_sprite_document, sprite_thumbnail_sources

    palette = palette or THEME_PALETTES['dark']

    try:
        content = normalized_content
        if content is None:
            with open(file_path, 'r', encoding='utf-8') as f:
                content = json.load(f)
        doc = parse_sprite_document(content) or {}
        sources = sprite_thumbnail_sources(doc)
        hero_path, anim_path = sources['hero'], sources['animation']
        if not hero_path and not anim_path:
            if sources['pending']:
                raise ContainerMembersPending(file_path)
            return _generate_placeholder_thumbnail(size, 'sprite', palette=palette)

        style = str(doc.get('style') or '').lower()
        pixelated = any(token in style for token in ('pixel', '8-bit', '16-bit', '1-bit', 'retro'))
        strip_h = max(12, size // 6)
        frames = _sprite_frames(anim_path, 4) if anim_path else []

        canvas = Image.new('RGB', (size, size), palette['sprite_bg'])
        hero_area_h = size - (strip_h if frames else 0)
        hero = None
        if hero_path:
            with Image.open(hero_path) as im:
                hero = im.convert('RGBA')
        elif frames:
            hero = frames[0]
        if hero is not None:
            margin = max(2, size // 16)
            fitted = _fit_rgba(hero, size - 2 * margin, hero_area_h - 2 * margin, pixelated=pixelated)
            x = (size - fitted.width) // 2
            y = (hero_area_h - fitted.height) // 2
            canvas.paste(fitted, (x, y), fitted)

        if frames:
            from PIL import ImageDraw

            draw = ImageDraw.Draw(canvas)
            draw.rectangle([0, size - strip_h, size, size], fill=palette['sprite_strip_bg'])
            gap = max(1, size // 96)
            cell_w = (size - gap * (len(frames) + 1)) // len(frames)
            cell_h = strip_h - 2 * gap
            for i, frame in enumerate(frames):
                cx = gap + i * (cell_w + gap)
                cy = size - strip_h + gap
                draw.rectangle([cx, cy, cx + cell_w, cy + cell_h], fill=palette['sprite_strip_cell'])
                fitted = _fit_rgba(frame, cell_w - 2, cell_h - 2, pixelated=pixelated)
                canvas.paste(
                    fitted,
                    (cx + (cell_w - fitted.width) // 2, cy + (cell_h - fitted.height) // 2),
                    fitted,
                )
        return canvas
    except ContainerMembersPending:
        raise
    except Exception as e:
        log.warning(f"Failed to generate sprite preview for {file_path}: {e}")
        return _generate_placeholder_thumbnail(size, 'sprite', palette=palette)


def _generate_grid_preview(
    file_path: str,
    size: int,
    palette=None,
    normalized_content: dict | None = None,
) -> Image.Image:
    """Generate a grid preview that reflects the actual grid dimensions."""
    import json
    from pathlib import Path as PathLib

    palette = palette or THEME_PALETTES['dark']

    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        content = normalized_content or data
        cells = content.get('cells', [])
        actual_rows = content.get('rows', 2)
        actual_cols = content.get('cols', 3)
        base_path = PathLib(file_path).parent

        # Build a cell lookup by (row, col) position
        cell_lookup = {}
        for cell in cells:
            row = cell.get('row', 0)
            col = cell.get('col', 0)
            cell_lookup[(row, col)] = cell

        # Determine how many cells to show in the preview
        # Show up to 5 cols and 4 rows fully, plus one more row/col for partial clipping
        max_full_cols = 5
        max_full_rows = 5

        # Calculate what we'll show
        full_cols = min(actual_cols, max_full_cols)
        full_rows = min(actual_rows, max_full_rows)
        has_more_cols = actual_cols > max_full_cols
        has_more_rows = actual_rows > max_full_rows

        # Include one extra row/col if there's more (for the clipped partial cells)
        show_cols = full_cols + (1 if has_more_cols else 0)
        show_rows = full_rows + (1 if has_more_rows else 0)

        # Track whether any visual cell is referenced but not yet on disk — a
        # member payload still staging/ingesting — so a transient miss doesn't
        # get cached as a permanent placeholder.
        cell_pending = {"any": False}

        def resolve_cell_path(row, col):
            """Resolve a cell's image or video path, return None if not found."""
            cell = cell_lookup.get((row, col))
            if not cell:
                return None
            resolved = cell.get('resolved') or {}
            resolved_path = resolved.get('file_path')
            ref_path = resolved_path or cell.get('path')
            if not ref_path:
                return None
            ref = PathLib(ref_path)
            if ref.is_absolute():
                full_path = ref
            else:
                full_path = (base_path / ref).resolve()
            is_visual_ref = full_path.suffix.lower().lstrip('.') in CONTAINER_VISUAL_FORMATS
            if is_visual_ref and full_path.exists():
                return str(full_path)
            if is_visual_ref and resolved_path:
                # Live, resolved member whose payload hasn't landed on disk yet.
                cell_pending["any"] = True
            return None

        # Collect visual-media paths in grid order (including partial row/col)
        image_paths = []
        for row in range(show_rows):
            for col in range(show_cols):
                image_paths.append(resolve_cell_path(row, col))

        if not any(image_paths):
            if cell_pending["any"]:
                # Image members exist but their files haven't landed yet —
                # retryable, do not cache the placeholder.
                raise ContainerMembersPending(file_path)
            # Genuinely no image members: a stable, cacheable placeholder.
            return _generate_placeholder_thumbnail(size, 'grid', palette=palette)

        # Create grid preview with actual dimensions
        return _create_grid_mosaic(
            image_paths, size, palette['grid_accent'],
            grid_cols=show_cols,
            grid_rows=show_rows,
            clip_last_col=has_more_cols,
            clip_last_row=has_more_rows,
            palette=palette,
        )

    except ContainerMembersPending:
        raise
    except Exception as e:
        log.warning(f"Failed to generate grid preview for {file_path}: {e}")
        return _generate_placeholder_thumbnail(size, 'grid', palette=palette)


def _generate_sheet_preview(size: int, palette=None, normalized_content: dict | None = None) -> Image.Image:
    """A contact sheet's card: its first four pictures as a 2x2 mosaic."""
    palette = palette or THEME_PALETTES['dark']
    members = (normalized_content or {}).get('members') or {}
    image_paths: list[str] = []
    pending = False
    for member in members.values():
        path = (member or {}).get('file_path')
        if not path or Path(path).suffix.lower().lstrip('.') not in CONTAINER_VISUAL_FORMATS:
            continue
        if Path(path).exists():
            image_paths.append(path)
        else:
            pending = True
        if len(image_paths) == 4:
            break
    if not image_paths:
        if pending:
            raise ContainerMembersPending('contact sheet')
        return _generate_placeholder_thumbnail(size, 'grid', palette=palette)
    cols = 1 if len(image_paths) == 1 else 2
    rows = 1 if len(image_paths) <= 2 else 2
    return _create_grid_mosaic(
        image_paths, size, palette['grid_accent'], grid_cols=cols, grid_rows=rows, palette=palette,
    )


def _load_container_preview_image(path: str | Path) -> Image.Image:
    """Load a still image or a video's first frame for a container thumbnail."""
    if Path(path).suffix.lower().lstrip('.') in CONTAINER_VIDEO_FORMATS:
        from utils.video_frames import extract_frame_to_image

        source, _, _, _ = extract_frame_to_image(path, position="first")
    else:
        source = Image.open(path)
    with source:
        source.load()
        return ImageOps.exif_transpose(source)


def _create_stacked_cards(image_paths: list, size: int, palette=None) -> Image.Image:
    """Create stacked cards from up to 3 images or videos' first frames."""
    from PIL import ImageDraw

    palette = palette or THEME_PALETTES['dark']

    # Create base image with background matching app theme
    img = Image.new('RGB', (size, size), palette['set_bg'])

    # Card dimensions - slightly smaller than the canvas
    card_width = int(size * 0.65)
    card_height = int(size * 0.65)

    # Stack offset for each card
    offset = size // 12

    # Reverse so the first item appears on top
    paths_to_draw = list(reversed(image_paths[:3]))

    for i, path in enumerate(paths_to_draw):
        try:
            # Calculate position - cards stack from bottom-left to top-right
            stack_idx = len(paths_to_draw) - 1 - i
            x = (size - card_width) // 2 - offset * stack_idx + offset
            y = (size - card_height) // 2 - offset * stack_idx + offset

            thumb = _load_container_preview_image(path)
            if thumb.mode not in ('RGB', 'RGBA'):
                thumb = thumb.convert('RGB')

            # Center crop to card aspect ratio
            orig_w, orig_h = thumb.size
            target_ratio = card_width / card_height
            orig_ratio = orig_w / orig_h

            if orig_ratio > target_ratio:
                new_w = int(orig_h * target_ratio)
                left = (orig_w - new_w) // 2
                thumb = thumb.crop((left, 0, left + new_w, orig_h))
            else:
                new_h = int(orig_w / target_ratio)
                top = (orig_h - new_h) // 2
                thumb = thumb.crop((0, top, orig_w, top + new_h))

            # Resize to card size
            thumb = thumb.resize((card_width, card_height), Image.Resampling.LANCZOS)

            # Add a subtle border/shadow effect
            card = Image.new('RGB', (card_width + 4, card_height + 4), palette['set_card_border'])
            if thumb.mode == 'RGBA':
                # Composite RGBA onto white background to handle transparency properly
                # (just converting to RGB leaves transparent areas with garbage values)
                bg = Image.new('RGB', thumb.size, '#FFFFFF')
                bg.paste(thumb, mask=thumb.split()[3])  # Use alpha channel as mask
                thumb = bg
            card.paste(thumb, (2, 2))

            # Paste card onto canvas
            img.paste(card, (x - 2, y - 2))

            thumb.close()

        except Exception as e:
            log.warning(f"Failed to load stacked card image {path}: {e}")

    log.debug(f"Stacked cards complete: {len(paths_to_draw)} cards")
    return img


def _create_grid_mosaic(
    image_paths: list,
    size: int,
    accent_color: str,
    grid_cols: int = 3,
    grid_rows: int = 2,
    clip_last_col: bool = False,
    clip_last_row: bool = False,
    palette=None,
) -> Image.Image:
    """Create a grid thumbnail that reflects actual grid dimensions.

    Args:
        image_paths: List of image/video paths (or None for empty cells) in row-major order.
                     Should include cells for the clipped row/col if clip flags are True.
        size: Thumbnail size in pixels
        accent_color: Color for empty cell outlines
        grid_cols: Total number of columns in image_paths (including clipped col if any)
        grid_rows: Total number of rows in image_paths (including clipped row if any)
        clip_last_col: If True, the last column will be partially clipped at the edge
        clip_last_row: If True, the last row will be partially clipped at the edge
        palette: Theme palette dict for colors
    """
    from PIL import ImageDraw

    palette = palette or THEME_PALETTES['dark']

    # Create base image with background matching app theme
    img = Image.new('RGB', (size, size), palette['grid_bg'])

    if not image_paths:
        return img

    cols = grid_cols
    rows = grid_rows
    gap = max(2, size // 50)  # Small gap between cells

    # How much of the clipped cells to show (fraction)
    clip_fraction = 0.35

    # Minimal padding - just enough to not touch the edge
    padding = max(4, size // 32)

    # Calculate available space
    # For clipped edges, we want cells to extend TO the edge (no padding on that side)
    right_padding = 0 if clip_last_col else padding
    bottom_padding = 0 if clip_last_row else padding

    available_width = size - padding - right_padding
    available_height = size - padding - bottom_padding

    # Number of "full" columns/rows (not clipped)
    full_cols = cols - (1 if clip_last_col else 0)
    full_rows = rows - (1 if clip_last_row else 0)

    # Cell size calculation - fit full cells + partial clipped cells
    if clip_last_col and full_cols > 0:
        # Full cells + gaps + partial cell that extends to edge
        # full_cols * cell + (full_cols) * gap + clip_fraction * cell = available
        cell_size_w = int((available_width - full_cols * gap) / (full_cols + clip_fraction))
    elif cols > 0:
        cell_size_w = (available_width - (cols - 1) * gap) // cols
    else:
        cell_size_w = available_width

    if clip_last_row and full_rows > 0:
        cell_size_h = int((available_height - full_rows * gap) / (full_rows + clip_fraction))
    elif rows > 0:
        cell_size_h = (available_height - (rows - 1) * gap) // rows
    else:
        cell_size_h = available_height

    # Use the smaller dimension to keep cells square
    cell_size = min(cell_size_w, cell_size_h)

    # Simple small padding from top-left
    # Clipped cells will extend to edges via visible_width/height calculation
    start_x = padding
    start_y = padding

    draw = ImageDraw.Draw(img)

    # Load and place each image in grid order
    for i, path in enumerate(image_paths):
        row = i // cols
        col = i % cols

        # Determine if this cell will be clipped
        is_clipped_col = clip_last_col and col == cols - 1
        is_clipped_row = clip_last_row and row == rows - 1

        # Position calculation - cells are positioned normally in the grid
        x = start_x + col * (cell_size + gap)
        y = start_y + row * (cell_size + gap)

        # Skip cells that are entirely outside the image bounds
        if x >= size or y >= size:
            continue

        # Calculate visible size
        # Clipped cells should be partial (smaller than cell_size) to indicate more content
        # Cap at clip_fraction * cell_size to ensure they always look partial
        target_partial = int(clip_fraction * cell_size)

        if is_clipped_col:
            visible_width = min(target_partial, max(1, size - x))
        else:
            visible_width = cell_size

        if is_clipped_row:
            visible_height = min(target_partial, max(1, size - y))
        else:
            visible_height = cell_size

        if path:
            try:
                thumb = _load_container_preview_image(path)
                if thumb.mode not in ('RGB', 'RGBA'):
                    thumb = thumb.convert('RGB')

                # Center crop to square
                orig_w, orig_h = thumb.size
                crop_size = min(orig_w, orig_h)
                left = (orig_w - crop_size) // 2
                top = (orig_h - crop_size) // 2
                thumb = thumb.crop((left, top, left + crop_size, top + crop_size))

                # Resize to visible size (clipped cells will be smaller)
                thumb = thumb.resize((visible_width, visible_height), Image.Resampling.LANCZOS)

                # Convert to RGB for consistent pasting
                if thumb.mode == 'RGBA':
                    # Composite RGBA onto white background to handle transparency properly
                    bg = Image.new('RGB', thumb.size, '#FFFFFF')
                    bg.paste(thumb, mask=thumb.split()[3])
                    thumb = bg

                # Paste into grid
                img.paste(thumb, (x, y))

                thumb.close()
                continue

            except Exception as e:
                log.debug(f"Failed to load grid image {path}: {e}")

        # Draw placeholder cell for missing/failed images
        # But skip placeholders for clipped edge cells - just leave as background
        if is_clipped_col or is_clipped_row:
            continue

        draw.rectangle(
            [x, y, x + visible_width - 1, y + visible_height - 1],
            fill=palette['grid_empty_fill'],
            outline=accent_color,
            width=1
        )

    # Calculate the bottom edge of the grid content
    grid_bottom = start_y + rows * cell_size + (rows - 1) * gap
    grid_right = start_x + cols * cell_size + (cols - 1) * gap

    # Explicitly clear any area below and to the right of the grid to prevent artifacts
    # This ensures the background color is consistent in unused areas
    if grid_bottom < size:
        draw.rectangle([0, grid_bottom, size, size], fill=palette['grid_bg'])
    if grid_right < size:
        draw.rectangle([grid_right, 0, size, grid_bottom], fill=palette['grid_bg'])

    return img


async def _generate_layout_preview(
    file_path: str,
    size: int,
    palette=None,
    *,
    queue_timeout_s: float = 0.25,
    render_timeout_s: float = 30.0,
    raise_transient: bool = False,
) -> Optional[Image.Image]:
    """Render a .stimmalayout bundle to a PIL image using the local browser.

    Returns None on failure. The backend owns a private local browser worker;
    connected frontend clients never participate in thumbnail generation.

    When ``raise_transient`` is set, the "renderer busy / unavailable" cases
    re-raise instead of collapsing to ``None`` so callers can tell a transient
    miss (retry later) apart from a genuine render failure.

    ``size`` is the longest-side target. Scale the browser capture to avoid
    rasterizing a full-resolution canvas only to downsample it immediately.
    """
    from pathlib import Path as PathLib

    bundle_dir = PathLib(file_path)
    if not (bundle_dir / 'index.html').exists():
        return None

    try:
        from utils.document_render import (
            LayoutRenderBusy,
            LayoutRenderUnavailable,
            render_layout_bundle,
        )
        png_bytes, _w, _h = await render_layout_bundle(
            bundle_dir,
            render_timeout_s=render_timeout_s,
            queue_timeout_s=queue_timeout_s,
            target_long_side=size,
        )
        img = Image.open(io.BytesIO(png_bytes))
        img.load()
        img.thumbnail((size, size), Image.LANCZOS)
        return img
    except (LayoutRenderBusy, LayoutRenderUnavailable) as e:
        log.debug(f"Skipped layout preview for {file_path}: {e}")
        if raise_transient:
            raise
        return None
    except Exception as e:
        log.warning(f"Failed to generate layout preview for {file_path}: {e}")
        return None


def _generate_package_preview(
    file_path: str,
    size: int,
    palette=None,
    normalized_content: dict | None = None,
) -> Image.Image:
    """The package's hero artwork sitting on a shelf, with a count of what is inside.

    Composed here rather than rasterized from the cover: a tile is seen at 128px
    in a grid, where a shrunken web page reads as noise, and a package has to
    have a tile whether or not the app is open to render anything.
    """
    import json

    palette = palette or THEME_PALETTES['dark']
    bundle = Path(file_path)
    try:
        manifest = normalized_content
        if manifest is None:
            manifest = json.loads((bundle / 'stimma-package.json').read_text(encoding='utf-8'))

        # A designed tile wins: the agent, or the recipe that knows what it made,
        # gets to decide what a package looks like in a grid. Composing one here
        # is the floor for packages nobody designed a face for.
        designed = (manifest.get('cover_image') or '').strip()
        if designed:
            candidate = bundle / designed
            if candidate.is_file():
                with Image.open(candidate) as im:
                    tile = im.convert('RGB') if im.mode in ('RGB', 'L') else im.convert('RGBA')
                if tile.mode == 'RGBA':
                    flat = Image.new('RGB', tile.size, palette['package_bg'])
                    flat.paste(tile, (0, 0), tile)
                    tile = flat
                tile.thumbnail((size, size), Image.LANCZOS)
                canvas = Image.new('RGB', (size, size), palette['package_bg'])
                canvas.paste(tile, ((size - tile.width) // 2, (size - tile.height) // 2))
                return canvas

        hero_path = None
        for member in manifest.get('members') or []:
            candidate = bundle / (member.get('path') or '')
            if candidate.is_file() and candidate.suffix.lower().lstrip('.') in CONTAINER_VISUAL_FORMATS:
                hero_path = candidate
                break
        if hero_path is None:
            # No usable member: fall back to the largest visual output from a run.
            candidates = []
            for run in manifest.get('runs') or []:
                for entry in run.get('files') or []:
                    path = bundle / entry['path']
                    if path.suffix.lower().lstrip('.') in CONTAINER_VISUAL_FORMATS and path.is_file():
                        candidates.append((entry.get('size') or 0, path))
            if candidates:
                hero_path = max(candidates)[1]
        if hero_path is None:
            return _generate_placeholder_thumbnail(size, 'default', palette=palette)

        file_count = sum(len(run.get('files') or []) for run in manifest.get('runs') or [])
        file_count += len(manifest.get('extras') or [])
        file_count += len(manifest.get('members') or [])

        shelf_h = max(10, size // 7)
        canvas = Image.new('RGB', (size, size), palette['package_bg'])
        with _load_container_preview_image(hero_path) as im:
            hero = im.convert('RGBA')
        margin = max(3, size // 9)
        fitted = _fit_rgba(hero, size - 2 * margin, size - shelf_h - 2 * margin, pixelated=False)
        canvas.paste(
            fitted,
            ((size - fitted.width) // 2, max(margin, (size - shelf_h - fitted.height) // 2)),
            fitted,
        )

        from PIL import ImageDraw, ImageFont

        draw = ImageDraw.Draw(canvas)
        draw.rectangle([0, size - shelf_h, size, size], fill=palette['package_shelf'])
        draw.line([(0, size - shelf_h), (size, size - shelf_h)], fill=palette['package_rule'])
        if file_count and shelf_h >= 14:
            label = f"{file_count} files"
            try:
                font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", max(9, int(shelf_h * 0.5)))
            except OSError:
                font = ImageFont.load_default()
            left, top, right, bottom = draw.textbbox((0, 0), label, font=font)
            draw.text(
                ((size - (right - left)) / 2 - left, size - shelf_h + (shelf_h - (bottom - top)) / 2 - top),
                label, fill=palette['text_body'], font=font,
            )
        return canvas
    except Exception as e:  # noqa: BLE001
        log.warning(f"Failed to generate package preview for {file_path}: {e}")
        return _generate_placeholder_thumbnail(size, 'default', palette=palette)


def _generate_element_preview(file_path: str, size: int, palette=None) -> Image.Image:
    """The element's cover, made into ``_tile.png`` when it was saved, on the package ground."""
    palette = palette or THEME_PALETTES['dark']
    tile_path = Path(file_path) / '_tile.png'
    try:
        if tile_path.is_file():
            with Image.open(tile_path) as im:
                tile = im.convert('RGBA')
            tile.thumbnail((size, size), Image.LANCZOS)
            canvas = Image.new('RGB', (size, size), palette['package_bg'])
            canvas.paste(tile, ((size - tile.width) // 2, (size - tile.height) // 2), tile)
            return canvas
    except Exception as e:  # noqa: BLE001
        log.warning(f"Failed to generate element preview for {file_path}: {e}")
    return _generate_placeholder_thumbnail(size, 'default', palette=palette)


def _svg_render_box(width: int, height: int, target_long_side: int) -> tuple[int, int]:
    """Scale an SVG's intrinsic box so its long side is ``target_long_side``.

    Aspect ratio is preserved, so a 200×100 document still lands inside the
    square thumbnail box rather than being stretched to fill it.
    """
    long_side = max(width, height)
    if long_side <= 0 or target_long_side <= 0:
        return max(1, width), max(1, height)
    scale = target_long_side / long_side
    return max(1, round(width * scale)), max(1, round(height * scale))


async def _generate_svg_preview(
    file_path: str,
    size: int,
    *,
    queue_timeout_s: float = 0.25,
    render_timeout_s: float = 30.0,
    raise_transient: bool = False,
) -> Optional[Image.Image]:
    """Render an .svg document to a PIL image using the local browser.

    Same local browser renderer as layouts, and the same transient-vs-failed contract.
    Alpha is preserved: transparency is the normal state for an icon or logo,
    and flattening it here would be a lie about the document.
    """
    from pathlib import Path as PathLib

    from utils.svg_doc import intrinsic_size, parse_svg, read_svg_file

    svg_path = PathLib(file_path)
    if not svg_path.is_file():
        return None

    try:
        from utils.document_render import (
            LayoutRenderBusy,
            LayoutRenderUnavailable,
            render_svg_document,
        )
        svg_text = read_svg_file(svg_path)
        width, height = intrinsic_size(parse_svg(svg_text))
        # Render into a box the size of the thumbnail we actually want, not the
        # document's own work area. A 24×24 icon is 24×24 only by convention —
        # the geometry is vector, so laying it out at 512px costs nothing and is
        # the difference between a crisp mark and a 48px bitmap stretched across
        # a tile. dpr then supplies the usual supersampling on top of that box.
        render_w, render_h = _svg_render_box(width, height, size)
        png_bytes = await render_svg_document(
            svg_text,
            render_w,
            render_h,
            render_timeout_s=render_timeout_s,
            queue_timeout_s=queue_timeout_s,
            target_long_side=size * 2,
        )
        img = Image.open(io.BytesIO(png_bytes))
        img.load()
        img.thumbnail((size, size), Image.LANCZOS)
        return img
    except (LayoutRenderBusy, LayoutRenderUnavailable) as e:
        log.debug(f"Skipped SVG preview for {file_path}: {e}")
        if raise_transient:
            raise
        return None
    except Exception as e:
        log.warning(f"Failed to generate SVG preview for {file_path}: {e}")
        return None


# Formats rasterized asynchronously by the private local browser worker.
BROWSER_RENDERED_FORMATS = {'stimmalayout', 'svg'}

# Result of an on-demand browser-rendered thumbnail. "transient" means the local
# renderer was busy or unavailable — the same content will render fine
# moments later, so the caller should tell the client to retry rather than
# surface a hard error.
BROWSER_THUMB_OK = "ok"
BROWSER_THUMB_TRANSIENT = "transient"
BROWSER_THUMB_FAILED = "failed"

# Bump when the vector-thumbnail grounding or rasterization below changes.
# Scoped to SVG in the cache key so it does not invalidate the rest of the
# library. v2: render at the requested thumbnail size instead of the document's
# own (often tiny) work area.
SVG_GROUND_VERSION = 3

# Grounds for a vector thumbnail whose ink tone is known. A near-black rather
# than pure black, so a white mark reads as artwork sitting on a surface instead
# of a hole punched in the tile.
_SVG_GROUND_FOR_INK = {"dark": (255, 255, 255), "light": (20, 20, 20)}


def _svg_ink_tone(file_path: str) -> str:
    """Ink tone of an SVG on disk, or 'mixed' when it cannot be determined."""
    try:
        from utils.svg_doc import ink_tone, parse_svg, read_svg_file
        return ink_tone(parse_svg(read_svg_file(Path(file_path))))
    except Exception:
        return "mixed"


async def _generate_browser_thumbnail_to_cache(
    file_path: str, file_format: str, cache_path: Path, size: int, palette=None,
) -> str:
    """Render a layout bundle or SVG document and cache the thumbnail.

    Returns one of ``BROWSER_THUMB_{OK,TRANSIENT,FAILED}``. ``TRANSIENT`` means the
    local render slot was momentarily unavailable (e.g. right after the
    document is created, while the agent is still rendering) — retrying shortly
    will succeed. We wait a little longer here than the agent-vision path since
    a thumbnail GET can afford to block briefly for the slot.

    Layouts flatten to JPEG (they always paint a full opaque canvas). SVGs save
    as PNG so alpha survives — an icon on a transparent ground is the norm, and
    the tile's checkerboard treatment depends on it.

    A single-tone vector is the exception: it gets its legible ground baked in
    here. Transparency is only useful if something behind it makes the mark
    visible, and a black icon lands on dark app chrome everywhere it appears —
    chips, grids, collections. Deciding it once, where the thumbnail is made, is what
    keeps every one of those surfaces from having to solve it separately.
    """
    from utils.document_render import LayoutRenderBusy, LayoutRenderUnavailable

    is_svg = file_format.lower() == 'svg'
    try:
        if is_svg:
            img = await _generate_svg_preview(
                file_path,
                size,
                queue_timeout_s=5.0,
                raise_transient=True,
            )
        else:
            img = await _generate_layout_preview(
                file_path,
                size,
                palette=palette,
                queue_timeout_s=5.0,
                raise_transient=True,
            )
    except (LayoutRenderBusy, LayoutRenderUnavailable):
        return BROWSER_THUMB_TRANSIENT
    if img is None:
        return BROWSER_THUMB_FAILED
    if is_svg:
        if img.mode != 'RGBA':
            img = img.convert('RGBA')
        ground = _SVG_GROUND_FOR_INK.get(_svg_ink_tone(file_path))
        if ground:
            # Composited rather than drawn behind, so the alpha edges of the
            # mark blend against the ground they will actually be seen on.
            backdrop = Image.new('RGBA', img.size, ground + (255,))
            img = Image.alpha_composite(backdrop, img)
        _atomic_save(img, cache_path, 'PNG', optimize=True)
    else:
        if img.mode not in ('RGB',):
            img = img.convert('RGB')
        _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
    return BROWSER_THUMB_OK


def _atomic_save(img: Image.Image, cache_path: Path, format: str, **kwargs):
    """
    Save image to cache_path atomically using write-to-temp-then-rename pattern.
    This prevents race conditions where concurrent requests could read a partially-written file.
    """
    # Write to temp file in same directory (ensures same filesystem for atomic rename)
    temp_path = cache_path.parent / f".tmp_{uuid.uuid4().hex}_{cache_path.name}"
    try:
        img.save(temp_path, format, **kwargs)
        # Atomic rename - on POSIX, this is guaranteed atomic if same filesystem
        os.replace(temp_path, cache_path)
    except Exception:
        # Clean up temp file on failure
        try:
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass
        # If another thread created the cache file, that's fine - not an error
        if not cache_path.exists():
            raise


def _compute_face_crop_region(
    orig_width: int,
    orig_height: int,
    faces_data: list | None,
) -> tuple[int, int, int, int] | None:
    """Square crop panned to the face centroid, clamped to the frame.

    This is the single source of truth for face-aware thumbnail framing.
    The MSE loop manifest exposes the same region (as an object-position)
    so hover video previews line up with the cropped thumbnail.

    Args:
        orig_width/orig_height: Source dimensions in pixels.
        faces_data: List of {bbox: {x, y, width, height}} in normalized coords.

    Returns (x1, y1, x2, y2) in pixels, or None when there are no faces.
    """
    if not faces_data or not orig_width or not orig_height:
        return None

    total_x, total_y = 0, 0
    for face in faces_data:
        bbox = face['bbox']
        total_x += (bbox['x'] + bbox['width'] / 2) * orig_width
        total_y += (bbox['y'] + bbox['height'] / 2) * orig_height

    faces_center_x = total_x / len(faces_data)
    faces_center_y = total_y / len(faces_data)

    crop_size = min(orig_width, orig_height)
    crop_x1 = faces_center_x - crop_size / 2
    crop_y1 = faces_center_y - crop_size / 2

    if crop_x1 < 0:
        crop_x1 = 0
    if crop_y1 < 0:
        crop_y1 = 0
    if crop_x1 + crop_size > orig_width:
        crop_x1 = orig_width - crop_size
    if crop_y1 + crop_size > orig_height:
        crop_y1 = orig_height - crop_size

    return (int(crop_x1), int(crop_y1), int(crop_x1 + crop_size), int(crop_y1 + crop_size))


def _face_crop_object_position(item: MediaItem, faces_data: list | None) -> dict | None:
    """CSS object-position (percentages) matching the face-cropped thumbnail.

    With object-fit: cover in a square container, `P%` aligns the point P% across
    the source with P% across the container — so the visible region's left/top
    edge lands at P% of the source overflow, exactly like the thumbnail crop.
    """
    region = _compute_face_crop_region(item.width, item.height, faces_data)
    if not region:
        return None
    x1, y1, x2, y2 = region
    overflow_x = item.width - (x2 - x1)
    overflow_y = item.height - (y2 - y1)
    return {
        "x": round(x1 / overflow_x * 100, 2) if overflow_x > 0 else 50.0,
        "y": round(y1 / overflow_y * 100, 2) if overflow_y > 0 else 50.0,
    }


def _faces_centroid_object_position(faces_data: list | None) -> dict | None:
    """Raw face centroid as CSS object-position percentages.

    Container-agnostic focal point for a full (fit-mode) image displayed with
    object-fit: cover. Setting `object-position: x% y%` aligns the face centroid
    to that fraction of the container and the browser clamps to the edges, so
    faces stay framed regardless of the container's aspect ratio.

    Unlike `_face_crop_object_position` (tuned to the square baked crop, only
    correct in a square container), this is just the normalized centroid, so it
    frames faces correctly in wide/short containers like the "Jump back in"
    cards. No source dimensions needed — the bbox is already normalized.
    """
    if not faces_data:
        return None
    total_x, total_y = 0.0, 0.0
    for face in faces_data:
        bbox = face['bbox']
        total_x += bbox['x'] + bbox['width'] / 2
        total_y += bbox['y'] + bbox['height'] / 2
    n = len(faces_data)
    return {"x": round(total_x / n * 100, 2), "y": round(total_y / n * 100, 2)}


class FacePositionsRequest(BaseModel):
    media_ids: List[int]


@router.post("/media/face-positions")
async def get_media_face_positions(
    payload: FacePositionsRequest,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, dict | None]:
    """Batch face focal points for static-image framing.

    Returns `{media_id: {x, y} | null}` where x/y are CSS object-position
    percentages of the face centroid. Consumers serve the thumbnail in fit mode
    and apply the position to an object-cover `<img>` so faces stay framed in
    non-square containers. `null` means no detected faces (leave centered).
    """
    ids = list({int(mid) for mid in payload.media_ids})
    if not ids:
        return {}
    result = await session.execute(select(Face).where(Face.media_id.in_(ids)))
    faces_by_media: dict[int, list[dict]] = {}
    for face in result.scalars().all():
        faces_by_media.setdefault(face.media_id, []).append(face.to_dict())
    return {
        str(mid): _faces_centroid_object_position(faces_by_media.get(mid))
        for mid in ids
    }


async def _normalized_thumbnail_content(session, item: MediaItem) -> dict | None:
    """Resolve container members before thumbnail work leaves the DB thread."""
    if item.file_format not in {"stimmaset.json", "stimmagrid.json", "stimmasprite.json", "stimmasheet.html"}:
        return None
    from container_service import get_normalized_container_content

    if item.file_format == "stimmasprite.json":
        # Falls back to id/hash resolution when the sprite is not materialized
        # as a container yet (scanned file, members not populated).
        from sprite_document import resolved_sprite_content_for_media

        return await resolved_sprite_content_for_media(session, item)
    return await get_normalized_container_content(
        session,
        container_media=item,
    )


def _is_blank(img: Image.Image) -> bool:
    """One flat color, near enough."""
    from PIL import ImageStat

    return max(ImageStat.Stat(img.convert("RGB").resize((48, 48))).stddev) < 4


def _generate_thumbnail_sync(
    file_path: str,
    file_format: str,
    cache_path: Path,
    size: int,
    faces_data: list = None,
    palette: dict = None,
    mode: str = "crop",
    normalized_content: dict | None = None,
):
    """
    Synchronous thumbnail generation (runs in thread pool).
    Returns True on success, False on failure.

    Args:
        file_path: Path to the media file
        file_format: File format (jpg, png, mp4, etc.)
        cache_path: Path to save the thumbnail
        size: Target size for shortest dimension
        faces_data: Optional list of face bounding boxes for smart cropping
                    Each face dict should have: {bbox: {x, y, width, height}} in normalized coords
        palette: Theme palette dict for themed synthetic thumbnails
    """
    img = None
    try:
        video_formats = {'mp4', 'webm', 'mov', 'avi', 'mkv'}
        audio_formats = {'mp3', 'wav', 'flac', 'aac', 'm4a', 'ogg'}

        format_lower = file_format.lower()

        # Handle audio files - generate waveform
        if format_lower in audio_formats:
            img = _generate_audio_waveform(file_path, size, palette=palette)
            _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
            return True

        # Handle structured types - generate placeholders
        if format_lower == 'md':
            img = _generate_text_preview(file_path, size, palette=palette)
            _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
            return True

        if format_lower == 'stimmaset.json':
            img = _generate_set_preview(
                file_path,
                size,
                palette=palette,
                normalized_content=normalized_content,
            )
            _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
            return True

        if format_lower == 'stimmagrid.json':
            img = _generate_grid_preview(
                file_path,
                size,
                palette=palette,
                normalized_content=normalized_content,
            )
            _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
            return True

        if format_lower == 'stimmasheet.html':
            img = _generate_sheet_preview(size, palette=palette, normalized_content=normalized_content)
            _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
            return True

        if format_lower == 'stimmaelement':
            img = _generate_element_preview(file_path, size, palette=palette)
            _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
            return True

        if format_lower == 'stimmapackage':
            img = _generate_package_preview(file_path, size, palette=palette)
            _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
            return True

        if format_lower == 'stimmasprite.json':
            img = _generate_sprite_preview(
                file_path,
                size,
                palette=palette,
                normalized_content=normalized_content,
            )
            _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
            return True

        if format_lower in BROWSER_RENDERED_FORMATS:
            # These route through the local browser (async) — callers must dispatch
            # via _generate_browser_thumbnail_to_cache, not the sync path.
            log.error(
                f"{format_lower} dispatched to sync thumbnail path; "
                "this is a bug in the calling code"
            )
            return False

        image_formats = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp'}

        if format_lower in video_formats:
            # The first frame. In a grid, a video that fades in or opens on a plain
            # card is pictured by the first frame with something on it; a fitted
            # picture is a player's poster and stays what playing starts from.
            import ffmpeg

            def frame_at(seconds):
                out, _ = (
                    ffmpeg
                    .input(str(file_path), ss=seconds)
                    .output('pipe:', vframes=1, format='image2', vcodec='mjpeg')
                    .run(capture_stdout=True, capture_stderr=True, quiet=True)
                )
                return Image.open(io.BytesIO(out)) if out else None

            img = frame_at(0)
            if mode == "crop" and img is not None and _is_blank(img):
                for seconds in (1, 2, 4, 7):
                    try:
                        later = frame_at(seconds)
                    except ffmpeg.Error:  # past the end
                        break
                    if later is None:
                        break
                    if not _is_blank(later):
                        img = later
                        break
        elif format_lower in image_formats:
            # Load image
            img = Image.open(file_path)
            img = ImageOps.exif_transpose(img)
        else:
            # Unsupported format - no thumbnail possible
            return False

        # Track if we should preserve transparency
        has_alpha = img.mode in ('RGBA', 'LA', 'PA')

        # Convert to appropriate mode
        if has_alpha:
            # Keep RGBA for transparency
            if img.mode != 'RGBA':
                img = img.convert('RGBA')
        elif img.mode != 'RGB':
            img = img.convert('RGB')

        orig_width, orig_height = img.size

        if mode == "fit":
            width, height = img.size
            longest_side = max(width, height)
            scale = size / longest_side if longest_side > size else 1
            new_width = max(1, int(width * scale))
            new_height = max(1, int(height * scale))
        else:
            # Smart crop calculation - pan to center on faces without zooming
            crop_region = _compute_face_crop_region(orig_width, orig_height, faces_data)

            if crop_region:
                img = img.crop(crop_region)
            else:
                width, height = orig_width, orig_height
                if width < height:
                    crop_size = width
                    top = (height - crop_size) // 2
                    img = img.crop((0, top, width, top + crop_size))
                elif width > height:
                    crop_size = height
                    left = (width - crop_size) // 2
                    img = img.crop((left, 0, left + crop_size, height))

            width, height = img.size
            if width < height:
                new_width = size
                new_height = int(height * (size / width))
            else:
                new_height = size
                new_width = int(width * (size / height))

        # Resize with high-quality LANCZOS resampling
        img = img.resize((new_width, new_height), Image.Resampling.LANCZOS)

        # Save to cache - use PNG for transparency, JPEG otherwise
        if has_alpha:
            _atomic_save(img, cache_path, 'PNG', optimize=True)
        else:
            _atomic_save(img, cache_path, 'JPEG', quality=85, optimize=True)
        return True

    except ContainerMembersPending:
        # Retryable: set/grid member files not on disk yet. Propagate so the
        # route serves a 503 instead of caching a stale placeholder.
        raise
    except (FileNotFoundError, NotADirectoryError) as e:
        log.debug(f"Thumbnail source disappeared before generation for {file_path}: {e}")
        return False
    except PermissionError:
        # macOS TCC denial — propagate so the endpoint can answer 403 and
        # notify the UI instead of a generic 500.
        raise
    except Exception as e:
        log.error(f"Error generating thumbnail for {file_path}: {e}", exc_info=True)
        return False
    finally:
        # Always close the image to free file handles
        if img is not None:
            img.close()


# IMPORTANT: Static path routes must come BEFORE parameterized routes
# Otherwise /media/by-hash/... would match /media/{media_id}/...

async def _find_loop_media(session: AsyncSession, file_hash: str) -> MediaItem:
    result = await session.execute(
        select(MediaItem)
        .where(MediaItem.file_hash == file_hash, MediaItem.ephemeral_run_id.is_(None))
        .order_by(
            MediaItem.deleted_at.asc().nulls_first(),
            MediaItem.file_unavailable.asc().nulls_first(),
        )
        .limit(1)
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")
    if item.file_format.lower() not in {'mp4', 'webm', 'mov', 'avi', 'mkv', 'ogg'}:
        raise HTTPException(status_code=400, detail="Asset is not a video")
    if not Path(item.file_path).is_file():
        raise HTTPException(status_code=404, detail="Asset file not found on disk")
    return item


async def _prepare_loop_media(item: MediaItem, session: AsyncSession) -> tuple[dict, Path]:
    from utils.mse_loop import prepare_mse_loop

    try:
        manifest, cache_dir = await prepare_mse_loop(Path(item.file_path), item.file_hash)
        for filename in ("manifest.json", "init.mp4", "segment.m4s"):
            await _record_thumbnail_cache(session, item.id, cache_dir / filename)
        return manifest, cache_dir
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        log.error("MSE loop preparation failed", media_id=item.id, error=str(exc))
        raise HTTPException(status_code=500, detail="Failed to prepare video for seamless looping") from exc


async def _video_playback_manifest(file_hash: str, session: AsyncSession):
    from utils import video_playback

    item = await _find_loop_media(session, file_hash)
    source = Path(item.file_path)
    if not video_playback.needs_streaming(item.duration, source.stat().st_size):
        manifest, _ = await _prepare_loop_media(item, session)
        return await _manifest_with_face_position(manifest, item, session)
    try:
        manifest = await asyncio.to_thread(video_playback.describe, source, file_hash)
        (video_playback.cache_dir(file_hash) / "cancelled").unlink(missing_ok=True)
        await video_playback.register_cache(session, item.id, file_hash, manifest)
        await session.commit()
        # Players start at full quality; asking for its init also starts that encode.
        init = await video_playback.part(source, file_hash, manifest["renditions"][-1]["id"], "init.mp4")
        manifest = {**manifest, "mime_type": video_playback.mime_type(init.read_bytes(), manifest["has_audio"])}
        return await _manifest_with_face_position(manifest, item, session)
    except (ValueError, RuntimeError, OSError) as exc:
        log.warning("Video playback preparation failed", error=type(exc).__name__)
        raise HTTPException(500, "Failed to prepare video playback") from exc


async def _video_playback_part(file_hash: str, rendition: str, part_name: str, request: Request, session: AsyncSession):
    from utils import video_playback
    item = await _find_loop_media(session, file_hash)
    source = Path(item.file_path)
    try:
        if part_name == "index.m3u8":
            from fastapi.responses import PlainTextResponse
            from fractions import Fraction
            from urllib.parse import urlencode
            manifest = await asyncio.to_thread(video_playback.describe, source, file_hash)
            if rendition == "auto":
                query = urlencode({key: request.query_params[key] for key in ("profile", "pin", "cv") if key in request.query_params})
                suffix = f"?{query}" if query else ""
                lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
                init = await video_playback.part(source, file_hash, manifest["renditions"][-1]["id"], "init.mp4")
                codecs = video_playback.mime_type(init.read_bytes(), manifest["has_audio"]).split('"')[1]
                fps = float(Fraction(manifest["fps"]))
                # HLS clients start on the first listed variant: list full quality first.
                for variant in reversed(manifest["renditions"]):
                    average = variant["video_bitrate"] + (128_000 if manifest["has_audio"] else 0)
                    lines += [f'#EXT-X-STREAM-INF:BANDWIDTH={variant["bandwidth"]},AVERAGE-BANDWIDTH={average},RESOLUTION={variant["width"]}x{variant["height"]},FRAME-RATE={fps:.3f},CODECS="{codecs}"', f'../{variant["id"]}/index.m3u8{suffix}']
                return PlainTextResponse("\n".join(lines) + "\n", media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
            if rendition not in {r["id"] for r in manifest["renditions"]}:
                raise ValueError("Unknown rendition")
            query = urlencode({key: request.query_params[key] for key in ("profile", "pin", "cv") if key in request.query_params})
            return PlainTextResponse(video_playback.playlist(manifest, f"?{query}" if query else ""), media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
        await session.commit()
        path = await video_playback.part(source, file_hash, rendition, part_name)
    except ValueError as exc:
        raise HTTPException(404, "Video playback segment not found") from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(503, "Video playback segment preparation failed") from exc
    return FileResponse(path, media_type="video/mp4", headers=CACHE_HEADERS)


@router.get("/media/by-hash/{file_hash}/playback")
async def get_video_playback(file_hash: str, session: AsyncSession = Depends(get_db_session)):
    return await _video_playback_manifest(file_hash, session)


@router.get("/media/by-hash/{file_hash}/playback/v1/{rendition}/{part_name}")
async def get_video_playback_part(file_hash: str, rendition: str, part_name: str, request: Request, session: AsyncSession = Depends(get_db_session)):
    return await _video_playback_part(file_hash, rendition, part_name, request, session)


@router.get("/media/by-hash/{file_hash}/mse-loop")
async def get_mse_loop_manifest(
    file_hash: str,
    session: AsyncSession = Depends(get_db_session),
):
    item = await _find_loop_media(session, file_hash)
    manifest, _ = await _prepare_loop_media(item, session)
    return await _manifest_with_face_position(manifest, item, session)


async def _manifest_with_face_position(
    manifest: dict, item: MediaItem, session: AsyncSession
) -> dict:
    """Attach the thumbnail's face-crop framing to a loop manifest response.

    Computed per-request (not baked into the disk cache) because face data can
    arrive after the loop assets were prepared.
    """
    faces_data = await _get_faces_data(session, item.id)
    position = _face_crop_object_position(item, faces_data)
    if position:
        manifest = {**manifest, "face_object_position": position}
    return manifest


@router.get("/media/by-hash/{file_hash}/mse-loop/{part}")
async def get_mse_loop_part(
    file_hash: str,
    part: str,
    session: AsyncSession = Depends(get_db_session),
):
    if part not in {"init", "segment"}:
        raise HTTPException(status_code=404, detail="MSE loop part not found")
    item = await _find_loop_media(session, file_hash)
    _, cache_dir = await _prepare_loop_media(item, session)
    path = cache_dir / ("init.mp4" if part == "init" else "segment.m4s")
    return FileResponse(path, media_type="video/mp4", headers=CACHE_HEADERS)

@router.get("/media/by-hash/{file_hash}/file")
async def get_media_file(
    file_hash: str,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Serve the original media file (full-size image or video) by file hash.
    Used in slideshow mode to display full-quality media.

    Note: Uses file_hash for stable caching. If multiple files have same hash (duplicates),
    returns file for any one of them (they're identical anyway).
    """
    # Get any media item with this hash (duplicates will have same content)
    # Prefer available files over unavailable/deleted ones when there are duplicates
    # Note: We include soft-deleted (trashed) items because trashed files stay in place
    # and should be viewable until permanently deleted
    result = await session.execute(
        select(MediaItem)
        .where(MediaItem.file_hash == file_hash, MediaItem.ephemeral_run_id.is_(None))
        .order_by(
            # Prefer non-deleted files first
            MediaItem.deleted_at.asc().nulls_first(),
            # Then prefer available files (file_unavailable=False/NULL sorts before True)
            MediaItem.file_unavailable.asc().nulls_first()
        )
        .limit(1)
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    file_path = Path(item.file_path)

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Asset file not found on disk")

    # For directory-based media (e.g., .stimmalayout), serve the index.html
    if file_path.is_dir():
        index_path = file_path / 'index.html'
        if index_path.exists():
            return FileResponse(
                index_path,
                media_type='text/html',
                headers={
                    'Content-Disposition': content_disposition('inline', f'{file_path.name}.html'),
                    'Access-Control-Allow-Origin': '*',
                }
            )
        raise HTTPException(status_code=404, detail="Layout index.html not found")

    # Determine media type based on file format
    video_formats = {'mp4', 'webm', 'mov', 'avi', 'mkv', 'ogg'}
    if item.file_format.lower() in video_formats:
        media_type = f"video/{item.file_format.lower()}"
    else:
        # For images, try to determine correct MIME type
        format_map = {
            'jpg': 'image/jpeg',
            'jpeg': 'image/jpeg',
            'png': 'image/png',
            'gif': 'image/gif',
            'webp': 'image/webp',
            'bmp': 'image/bmp',
            'svg': 'image/svg+xml',
        }
        media_type = format_map.get(item.file_format.lower(), 'application/octet-stream')

    # Extract filename from path and set Content-Disposition header
    # This preserves the original filename when dragging/downloading from browser
    filename = file_path.name
    _ensure_readable(file_path)
    return FileResponse(
        file_path,
        media_type=media_type,
        headers={
            'Content-Disposition': content_disposition('inline', filename),
            'Access-Control-Allow-Origin': '*',
        }
    )


@router.get("/media/{media_id}/thumbnail")
async def get_thumbnail_by_media_id(
    request: Request,
    media_id: int,
    size: int = Query(512, ge=64, le=1024),
    mode: str = Query("crop", pattern="^(crop|fit)$"),
    theme: str = Query("dark"),
    session: AsyncSession = Depends(get_db_session)
):
    """Get thumbnail for a media item by media ID."""
    theme = theme if theme in ('dark', 'light') else 'dark'

    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id, MediaItem.ephemeral_run_id.is_(None))
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Native mobile proxies refuse redirects. Reuse the hash renderer and disk
    # cache, but keep this ID-based response revalidatable.
    response = await get_thumbnail(
        request=request, file_hash=item.file_hash, size=size, mode=mode,
        theme=theme, session=session,
    )
    response.headers.update(ID_KEYED_CACHE_HEADERS)
    return response


@router.get("/media/{media_id}/file")
async def get_file_by_media_id(
    media_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """Get full media file by media ID.

    Id-keyed, so no-cache (see ID_KEYED_CACHE_HEADERS): without an explicit
    Cache-Control, WebKit heuristically caches off Last-Modified, which a
    recycled id makes wrong.
    """
    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id, MediaItem.ephemeral_run_id.is_(None))
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    file_path = Path(item.file_path)

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Asset file not found on disk")

    # For directory-based media (e.g., .stimmalayout), serve the index.html
    if file_path.is_dir():
        index_path = file_path / 'index.html'
        if index_path.exists():
            return FileResponse(
                index_path,
                media_type='text/html',
                headers=ID_KEYED_CACHE_HEADERS
            )
        raise HTTPException(status_code=404, detail="Layout index.html not found")

    # Determine media type based on file format
    video_formats = {'mp4', 'webm', 'mov', 'avi', 'mkv', 'ogg'}
    if item.file_format.lower() in video_formats:
        media_type = f"video/{item.file_format.lower()}"
    else:
        format_map = {
            'jpg': 'image/jpeg',
            'jpeg': 'image/jpeg',
            'png': 'image/png',
            'gif': 'image/gif',
            'webp': 'image/webp',
            'bmp': 'image/bmp',
            'svg': 'image/svg+xml',
        }
        media_type = format_map.get(item.file_format.lower(), 'application/octet-stream')

    _ensure_readable(file_path)
    return FileResponse(
        file_path,
        media_type=media_type,
        headers=ID_KEYED_CACHE_HEADERS
    )


@router.get("/media/{media_id}/layout-html")
async def get_layout_html(
    media_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """Get self-contained HTML for a .stimmalayout bundle with images inlined as data URIs."""
    import base64
    import mimetypes
    import re as re_mod

    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id, MediaItem.ephemeral_run_id.is_(None))
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")
    if item.file_format != 'stimmalayout':
        raise HTTPException(status_code=400, detail="Not a layout asset")

    bundle_dir = Path(item.file_path)
    index_path = bundle_dir / 'index.html'
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Layout index.html not found")

    from utils.local_render import inline_bundle_html
    html_content = inline_bundle_html(bundle_dir)

    from fastapi.responses import HTMLResponse
    return HTMLResponse(content=html_content, headers={'Access-Control-Allow-Origin': '*'})


async def _print_shop_response(session: AsyncSession, media_id: int, build) -> StreamingResponse:
    """Builds a press-ready PDF with ``build()`` and sends it as a download."""
    from media_actions import EXPORTED, record_and_commit
    from print_shop import PrintShopError
    from scalable_image_worker import ScalableImageTimeoutError, ScalableImageWorkerError

    try:
        result = await build()
    except PrintShopError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ScalableImageTimeoutError as exc:
        log.warning("Print-shop export timed out", media_id=media_id, error=str(exc))
        raise HTTPException(status_code=504, detail="Export timed out. Try a lower resolution.")
    except ScalableImageWorkerError as exc:
        log.warning("Print-shop export failed", media_id=media_id, error_type=exc.error_type, error=str(exc))
        raise HTTPException(status_code=422, detail="Unable to make a press-ready PDF of this print.")
    await record_and_commit(session, EXPORTED, [media_id])
    return StreamingResponse(
        io.BytesIO(result.data),
        media_type="application/pdf",
        headers={
            "Content-Disposition": content_disposition("attachment", result.filename),
            "Access-Control-Allow-Origin": "*",
            "X-Export-Trim": f"{result.trim_in[0]:g}x{result.trim_in[1]:g}in",
            "X-Export-Bleed": f"{result.bleed_in:g}in",
        },
    )


class LayoutExportOptions(BaseModel):
    format: str = "pdf"  # "pdf", "print-pdf", "png", "html"
    # PNG options — scale multiplier OR explicit width (height derived from aspect ratio)
    scale: Optional[float] = None  # e.g. 1.0, 2.0, 3.0
    width: Optional[int] = None    # explicit pixel width
    # Print-shop PDF options: bleed in inches (default 0.125) and crop marks.
    bleed: Optional[float] = None
    crop_marks: bool = True


@router.post("/media/{media_id}/layout-export")
async def export_layout(
    media_id: int,
    request: LayoutExportOptions = LayoutExportOptions(),
    session: AsyncSession = Depends(get_db_session),
):
    """Export a .stimmalayout bundle as PDF, PNG, or self-contained HTML."""
    import math
    import re as re_mod
    import base64
    import mimetypes
    import tempfile
    from pathlib import Path as PathLib

    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id, MediaItem.ephemeral_run_id.is_(None))
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")
    if item.file_format != 'stimmalayout':
        raise HTTPException(status_code=400, detail="Not a layout asset")

    bundle_dir = PathLib(item.file_path)
    index_path = bundle_dir / 'index.html'
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Layout index.html not found")
    from media_actions import EXPORTED, record_and_commit

    html_content = index_path.read_text(encoding='utf-8')

    # Parse layout dimensions
    layout_width = 800
    layout_height = None
    w_match = re_mod.search(r'data-stimma-width="(\d+)"', html_content)
    h_match = re_mod.search(r'data-stimma-height="(\d+|auto)"', html_content)
    if w_match:
        layout_width = int(w_match.group(1))
    if h_match and h_match.group(1) != 'auto':
        layout_height = int(h_match.group(1))

    base_name = bundle_dir.stem.replace('.stimmalayout', '') or f"layout-{media_id}"

    fmt = request.format.lower()

    if fmt == "print-pdf":
        from print_shop_export import layout_print_pdf

        return await _print_shop_response(
            session, media_id,
            lambda: layout_print_pdf(item, bleed_in=request.bleed, crop_marks=request.crop_marks),
        )

    if fmt == "html":
        from utils.local_render import inline_bundle_html
        inlined = inline_bundle_html(bundle_dir)
        await record_and_commit(session, EXPORTED, [media_id])

        filename = f"{base_name}.html"
        return StreamingResponse(
            io.BytesIO(inlined.encode('utf-8')),
            media_type='text/html',
            headers={
                'Content-Disposition': content_disposition('attachment', filename),
                'Access-Control-Allow-Origin': '*',
            }
        )

    # PDF and PNG both go through WeasyPrint
    try:
        from weasyprint import HTML as WeasyprintHTML, CSS
    except ImportError:
        raise HTTPException(status_code=500, detail="WeasyPrint not available")

    try:
        base_url = str(bundle_dir.resolve())
        reset_css = CSS(string=(
            "body { margin: 0 !important; padding: 0 !important;"
            " display: block !important; position: relative !important;"
            " overflow: hidden !important; }"
            " body > *:first-child { position: absolute !important;"
            " top: 0 !important; left: 0 !important;"
            " width: 100% !important; height: 100% !important;"
            " overflow: hidden !important; }"
        ))

        if layout_height is None:
            # Auto-height: measure content
            measure_css = CSS(string=f"@page {{ size: {layout_width}px 100000px; margin: 0; }}")
            doc = WeasyprintHTML(string=html_content, base_url=base_url).render(
                stylesheets=[measure_css, reset_css],
                presentational_hints=True,
            )
            page_box = doc.pages[0]._page_box
            content_height = layout_width
            if hasattr(page_box, "children") and page_box.children:
                html_box = page_box.children[0]
                content_height = math.ceil(html_box.height)
            layout_height = max(1, content_height)

        page_css = CSS(string=f"@page {{ size: {layout_width}px {layout_height}px; margin: 0; }}")

        if fmt == "pdf":
            pdf_bytes = WeasyprintHTML(string=html_content, base_url=base_url).write_pdf(
                stylesheets=[page_css, reset_css],
                presentational_hints=True,
            )
            filename = f"{base_name}.pdf"
            await record_and_commit(session, EXPORTED, [media_id])
            return StreamingResponse(
                io.BytesIO(pdf_bytes),
                media_type='application/pdf',
                headers={
                    'Content-Disposition': content_disposition('attachment', filename),
                    'Access-Control-Allow-Origin': '*',
                }
            )

        elif fmt == "png":
            import pypdfium2 as pdfium

            # Determine render scale
            if request.width:
                render_scale = request.width / layout_width
            elif request.scale:
                render_scale = request.scale
            else:
                render_scale = 2.0  # default 2x

            pdf_bytes = WeasyprintHTML(string=html_content, base_url=base_url).write_pdf(
                stylesheets=[page_css, reset_css],
                presentational_hints=True,
            )
            pdf = pdfium.PdfDocument(pdf_bytes)
            page = pdf[0]
            bitmap = page.render(scale=render_scale)
            img = bitmap.to_pil()

            buf = io.BytesIO()
            img.save(buf, format='PNG')
            buf.seek(0)

            filename = f"{base_name}.png"
            await record_and_commit(session, EXPORTED, [media_id])
            return StreamingResponse(
                buf,
                media_type='image/png',
                headers={
                    'Content-Disposition': content_disposition('attachment', filename),
                    'Access-Control-Allow-Origin': '*',
                }
            )

        else:
            raise HTTPException(status_code=400, detail=f"Unsupported format: {fmt}")

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Layout export failed for {media_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Export failed: {str(e)}")


class ScalableExportOptions(BaseModel):
    format: str = "png"  # "png", "jpeg", "webp"
    dpi: Optional[float] = None
    scale: Optional[float] = None
    width: Optional[int] = None
    height: Optional[int] = None
    long_edge: Optional[int] = None
    bits: int = 8  # 8 or 16 (PNG only)
    quality: int = 92  # 1..100 (JPEG / WebP)
    background: str = "white"
    # An edited print: render only its base, which the app replays the edits over.
    print_base: bool = False
    # Print-shop PDF ("print-pdf"): bleed in inches (default 0.125) and crop marks.
    bleed: Optional[float] = None
    crop_marks: bool = True


@router.post("/media/{media_id}/scalable-export")
async def export_scalable_image(
    media_id: int,
    request: ScalableExportOptions = ScalableExportOptions(),
    session: AsyncSession = Depends(get_db_session),
):
    """Re-render a print at target DPI, scale, or dimensions without leaking source."""
    from media_actions import EXPORTED, record_and_commit
    from routes.scalable_images import load_scalable_source_or_http
    from scalable_image_bundle import merge_scalable_props
    from scalable_image_worker import (
        DEFAULT_EXPORT_TIMEOUT,
        ScalableImageTimeoutError,
        ScalableImageWorkerError,
        max_edge_for_format,
        run_scalable_worker,
    )

    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id, MediaItem.ephemeral_run_id.is_(None))
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Media item not found")

    fmt = (request.format or "png").lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt == "print-pdf":
        from core.profile_context import get_current_profile
        from print_shop_export import scalable_print_pdf
        from scalable_image_bundle import load_print_edits

        edits = await load_print_edits(session, media_id, get_current_profile())
        loaded = None if edits else await load_scalable_source_or_http(session, media_id)
        return await _print_shop_response(
            session, media_id,
            lambda: scalable_print_pdf(session, item, loaded, bleed_in=request.bleed,
                                       crop_marks=request.crop_marks, dpi=request.dpi, edits=edits),
        )
    if fmt not in ("png", "jpeg", "webp"):
        raise HTTPException(status_code=400, detail=f"Unsupported export format: {request.format}")
    if request.bits not in (8, 16):
        raise HTTPException(status_code=400, detail="PNG bit depth must be 8 or 16")
    if not (1 <= request.quality <= 100):
        raise HTTPException(status_code=400, detail="Quality must be between 1 and 100")

    edge_limit = max_edge_for_format(fmt)
    size_specs = [
        x for x in (request.dpi, request.scale, request.long_edge, request.width or request.height)
        if x is not None
    ]
    if len(size_specs) > 1:
        raise HTTPException(
            status_code=400,
            detail="Specify only one sizing mode: dpi, scale, long_edge, or width/height",
        )
    if request.dpi is not None and not (36.0 <= request.dpi <= 1200.0):
        raise HTTPException(status_code=400, detail="DPI must be between 36 and 1200")
    if request.scale is not None and not (0.25 <= request.scale <= 16.0):
        raise HTTPException(status_code=400, detail="Scale must be between 0.25 and 16")
    for dim_name, dim_val in (("width", request.width), ("height", request.height), ("long_edge", request.long_edge)):
        if dim_val is not None and not (16 <= dim_val <= edge_limit):
            raise HTTPException(status_code=400, detail=f"{dim_name} must be between 16 and {edge_limit}")

    from core.profile_context import get_current_profile
    from scalable_image_bundle import load_print_edits

    edits = await load_print_edits(session, media_id, get_current_profile())
    size_item = item
    if edits is not None:
        if not request.print_base:
            raise HTTPException(
                status_code=409,
                detail="This print has edits from the image editor. Export it from the app to keep them.",
            )
        size_item = await session.get(MediaItem, edits.print_media_id) or item
        loaded = await load_scalable_source_or_http(session, edits.print_media_id)
    else:
        loaded = await load_scalable_source_or_http(session, media_id)

    bundle = loaded.bundle
    worker_width = request.width
    worker_height = request.height
    worker_dpi = request.dpi
    worker_long_edge = request.long_edge

    if request.scale is not None:
        base_w = size_item.width or int(round(float(bundle.get("document_width") or 1024)))
        worker_width = max(16, int(round(base_w * request.scale)))
        if worker_width > edge_limit:
            raise HTTPException(
                status_code=400,
                detail=f"Requested export dimensions exceed the maximum supported size ({edge_limit:,} px per side, 100 MP total).",
            )
    elif not size_specs:
        if bundle.get("physical") and bundle.get("default_dpi"):
            worker_dpi = float(bundle["default_dpi"])
        elif size_item.width:
            worker_width = int(size_item.width)
        else:
            worker_long_edge = 1280

    # Strip media-ref wrappers from non-image props; image props ride in staged_images.
    clean_props, staged_images, _ = merge_scalable_props(loaded)

    ext = {"png": ".png", "jpeg": ".jpg", "webp": ".webp"}[fmt]
    media_type = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}[fmt]
    stem = Path(item.original_filename or item.file_path or f"image-{media_id}").stem
    if worker_dpi is not None:
        suffix = f"-{int(round(worker_dpi))}dpi"
    elif request.scale is not None and request.scale != 1.0:
        scale_label = f"{request.scale:g}x"
        suffix = f"-{scale_label}"
    elif worker_width is not None:
        suffix = f"-{worker_width}px"
    else:
        suffix = ""
    filename = f"{stem}{suffix}{ext}"

    try:
        with tempfile.TemporaryDirectory(prefix="stimma-scalable-export-") as tmp_dir:
            tmp_root = Path(tmp_dir).resolve()
            out_path = tmp_root / f"export{ext}"
            worker_resp = await run_scalable_worker(
                {
                    "program_source": bundle["program_source"],
                    "filename": bundle.get("filename") or "program.py",
                    "program_name": bundle.get("program_name"),
                    "props": clean_props,
                    "staged_images": staged_images,
                    "pinned_fonts": loaded.pinned_fonts,
                    "seed": bundle.get("seed"),
                    "t": bundle.get("t"),
                    "width": worker_width,
                    "height": worker_height,
                    "dpi": worker_dpi,
                    "long_edge": worker_long_edge,
                    "format": fmt,
                    "bits": request.bits,
                    "quality": request.quality,
                    "background": request.background,
                    "facts": False,
                    "output_path": str(out_path),
                    "output_root": str(tmp_root),
                },
                timeout=DEFAULT_EXPORT_TIMEOUT,
            )
            data = await asyncio.to_thread(out_path.read_bytes)
    except ScalableImageTimeoutError as exc:
        log.warning("Print export timed out", media_id=media_id, error=str(exc))
        raise HTTPException(
            status_code=504,
            detail="Export timed out. Try a smaller resolution or lower DPI.",
        )
    except ScalableImageWorkerError as exc:
        log.warning(
            "Print export failed",
            media_id=media_id,
            error_type=exc.error_type,
            error=str(exc),
        )
        msg = str(exc)
        if "exceeds maximum edge limit" in msg or "exceeds maximum pixel limit" in msg:
            raise HTTPException(
                status_code=400,
                detail=f"Requested export dimensions exceed the maximum supported size ({edge_limit:,} px per side, 100 MP total).",
            )
        raise HTTPException(
            status_code=422,
            detail="Unable to render this print with the requested export settings.",
        )

    await record_and_commit(session, EXPORTED, [media_id])
    headers = {
        "Content-Disposition": content_disposition("attachment", filename),
        "Access-Control-Allow-Origin": "*",
        "X-Export-Width": str(worker_resp["width"]),
        "X-Export-Height": str(worker_resp["height"]),
    }
    if worker_resp.get("dpi") is not None:
        headers["X-Export-DPI"] = f"{worker_resp['dpi']:g}"
    return StreamingResponse(io.BytesIO(data), media_type=media_type, headers=headers)


@router.get("/thumbnail/{file_hash}")
async def get_thumbnail(
    request: Request,
    file_hash: str,
    size: int = Query(512, ge=64, le=1024),
    mode: str = Query("crop", pattern="^(crop|fit)$"),
    theme: str = Query("dark"),
    session: AsyncSession = Depends(get_db_session)
):
    """
    Get thumbnail for a media item by file hash.
    Generates thumbnails with shortest side = requested size (default 512px) on-the-fly with caching.
    For videos, extracts first frame.
    Uses thread pool for parallel generation.
    If faces are detected, crops thumbnail to include all faces.

    Note: Uses file_hash for stable caching. If multiple files have same hash (duplicates),
    returns thumbnail for any one of them (they're identical anyway).
    """
    theme = theme if theme in ('dark', 'light') else 'dark'

    # Get any media item with this hash (duplicates will have same content)
    # Prefer available files over unavailable/deleted ones when there are duplicates
    # Note: We include soft-deleted (trashed) items because trashed files stay in place
    # and should be viewable until permanently deleted
    result = await session.execute(
        select(MediaItem)
        .where(MediaItem.file_hash == file_hash, MediaItem.ephemeral_run_id.is_(None))
        .order_by(
            # Prefer non-deleted files first
            MediaItem.deleted_at.asc().nulls_first(),
            # Then prefer available files (file_unavailable=False/NULL sorts before True)
            MediaItem.file_unavailable.asc().nulls_first()
        )
        .limit(1)
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    media_id = item.id
    file_path = item.file_path
    file_format = item.file_format

    if await _media_has_active_delete_operation(session, media_id):
        raise HTTPException(status_code=404, detail="Asset is being permanently deleted")

    face_count = await _get_face_count(session, media_id)

    # Create cache directory from settings (computed via app_dirs)
    settings = get_settings()
    cache_dir = settings.get_thumbnail_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)

    cache_key = _thumbnail_cache_key(item, size, mode, face_count, theme)

    # Check for cached thumbnail (PNG for transparent images, JPG otherwise)
    cache_path_png = _sharded_cache_path(cache_dir, cache_key, "png")
    cache_path_jpg = _sharded_cache_path(cache_dir, cache_key, "jpg")

    cors_headers = {'Access-Control-Allow-Origin': '*'}
    if cache_path_png.exists():
        await _record_thumbnail_cache(session, media_id, cache_path_png)
        return FileResponse(cache_path_png, media_type="image/png", headers=cors_headers)
    if cache_path_jpg.exists():
        await _record_thumbnail_cache(session, media_id, cache_path_jpg)
        return FileResponse(cache_path_jpg, media_type="image/jpeg", headers=cors_headers)

    # Determine if source might have transparency (PNG format)
    # SVG thumbnails keep their alpha (see _generate_browser_thumbnail_to_cache)
    might_have_alpha = file_format.lower() in ('png', 'svg')
    cache_path = cache_path_png if might_have_alpha else cache_path_jpg

    # Ensure shard subdirectory exists
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    # Resolve palette for synthetic thumbnails
    palette = THEME_PALETTES.get(theme, THEME_PALETTES['dark'])

    # Generate thumbnail. Layouts go through the async browser-render path; everything
    # else runs in the thread pool.
    browser_render_status = None
    if not _source_path_exists(file_path, file_format):
        raise HTTPException(status_code=404, detail="Asset file not found on disk")
    normalized_content = await _normalized_thumbnail_content(session, item)
    await session.rollback()
    if file_format.lower() in BROWSER_RENDERED_FORMATS:
        browser_render_status = await _generate_browser_thumbnail_to_cache(
            file_path, file_format, cache_path, size, palette=palette,
        )
        success = browser_render_status == BROWSER_THUMB_OK
    else:
        faces_data = await _get_faces_data(session, media_id) if mode == "crop" and face_count > 0 else None
        try:
            success = await _generate_thumbnail_in_pool(
                request,
                cache_key,
                file_path,
                file_format,
                cache_path,
                size,
                faces_data,
                palette,
                mode,
                normalized_content,
            )
        except ThumbnailRequestAbandoned:
            # Every client waiting on this thumbnail disconnected (scrolled
            # past, closed the view) — nobody is listening for this response.
            raise HTTPException(
                status_code=503,
                detail="Thumbnail request abandoned",
                headers={"Retry-After": "1"},
            )
        except ContainerMembersPending:
            # Set/grid member files aren't on disk yet (still staging or
            # ingesting). Serve a retryable 503 rather than caching the
            # placeholder — otherwise the stale placeholder would stick even
            # after the members land, since the container-json mtime (the only
            # freshness signal in the cache key) never changes.
            raise HTTPException(
                status_code=503,
                detail="Container members not ready yet",
                headers={"Retry-After": "1"},
            )

    if not success:
        await _raise_if_thumbnail_deleted_after_generation(session, media_id, file_path, file_format, cache_path)
        # Check if another thread succeeded while we were generating
        if cache_path_png.exists():
            await _record_thumbnail_cache(session, media_id, cache_path_png)
            return FileResponse(cache_path_png, media_type="image/png", headers=cors_headers)
        if cache_path_jpg.exists():
            await _record_thumbnail_cache(session, media_id, cache_path_jpg)
            return FileResponse(cache_path_jpg, media_type="image/jpeg", headers=cors_headers)
        if browser_render_status == BROWSER_THUMB_TRANSIENT:
            # local renderer was busy/unconnected — the same layout will render
            # fine shortly. Signal a retry instead of a hard failure so the
            # client refetches rather than showing a permanent broken image.
            raise HTTPException(
                status_code=503,
                detail="Layout thumbnail not ready yet",
                headers={"Retry-After": "1", **cors_headers},
            )
        raise HTTPException(status_code=500, detail="Failed to generate thumbnail")

    # Return with correct media type
    media_type = "image/png" if might_have_alpha else "image/jpeg"
    await _raise_if_thumbnail_deleted_after_generation(session, media_id, file_path, file_format, cache_path)
    await _record_thumbnail_cache(session, media_id, cache_path)
    return FileResponse(cache_path, media_type=media_type, headers=cors_headers)


@router.get("/media/{media_id}/lineage")
async def get_media_lineage(
    media_id: int,
    include_ancestors: bool = Query(False, description="Include full ancestor tree (recursive)"),
    include_descendants: bool = Query(False, description="Include full descendant tree (recursive)"),
    max_depth: int = Query(50, ge=1, le=100, description="Maximum recursion depth for ancestor/descendant queries"),
    session: AsyncSession = Depends(get_db_session)
):
    """
    Get source images (parents) and derivatives (children) for a media item.

    Returns:
    - sources: List of immediate source media items
    - derivatives: List of immediate derivative media items
    - ancestors: (if include_ancestors=true) Full ancestor tree
    - descendants: (if include_descendants=true) Full descendant tree
    """
    from asset_association_service import classify_media_assets

    # Get sources (what was used to create this media)
    sources_result = await session.execute(
        select(MediaLineage)
        .where(MediaLineage.media_id == media_id)
        .order_by(MediaLineage.source_order)
    )
    sources = sources_result.scalars().all()

    # Get derivatives (what was created from this media)
    derivatives_result = await session.execute(
        select(MediaLineage)
        .where(MediaLineage.source_media_id == media_id)
        .order_by(MediaLineage.created_at.desc())
    )
    derivatives = derivatives_result.scalars().all()

    # Classify all referenced IDs by canonical Asset state in one pass.
    # Only live-Asset payloads are returned as full entries; trashed Assets and
    # bare contextual Media surface as typed stubs (sources) or are dropped
    # (derivatives).
    referenced_ids = {s.source_media_id for s in sources if s.source_media_id}
    referenced_ids.update(d.media_id for d in derivatives)
    classification = await classify_media_assets(session, referenced_ids)

    # Build response with resolved media items
    source_data = []
    source_ids = set()  # Track IDs we've already added

    for s in sources:
        item = {
            "order": s.source_order,
            "task_type": s.task_type,
        }
        if s.source_media_id:
            kind = classification.get(s.source_media_id)
            if kind == "asset":
                media = (await session.execute(
                    select(MediaItem).where(MediaItem.id == s.source_media_id)
                )).scalar_one_or_none()
                if media:
                    item["type"] = "internal"
                    item["media"] = media.to_dict()
                    source_ids.add(media.id)
                else:
                    item["type"] = "deleted"
                    item["media_id"] = s.source_media_id
            elif kind is None:
                item["type"] = "deleted"
                item["media_id"] = s.source_media_id
            else:
                # trashed / expired / revision / intermediate / unavailable
                item["type"] = kind
                item["media_id"] = s.source_media_id
        else:
            item["type"] = "external"
            item["file_path"] = s.source_file_path
        source_data.append(item)

    derivative_data = []
    derivative_ids = set()  # Track IDs we've already added

    for d in derivatives:
        if classification.get(d.media_id) != "asset":
            continue
        media = (await session.execute(
            select(MediaItem).where(MediaItem.id == d.media_id)
        )).scalar_one_or_none()
        if media:
            derivative_data.append({
                "media": media.to_dict(),
                "task_type": d.task_type,
                "relationship_type": getattr(d, 'relationship_type', 'derived'),
                "created_at": d.created_at.isoformat()
            })
            derivative_ids.add(media.id)

    result = {
        "media_id": media_id,
        "sources": source_data,
        "derivatives": derivative_data
    }

    log.debug(f"Lineage for {media_id}: {len(source_data)} sources, {len(derivative_data)} derivatives")

    # Optional: Get full ancestor tree using recursive query
    if include_ancestors:
        from sqlalchemy import text
        ancestors_query = text("""
            WITH RECURSIVE ancestors(media_id, source_media_id, source_file_path, task_type, depth) AS (
                -- Base case: immediate parents
                SELECT ml.media_id, ml.source_media_id, ml.source_file_path, ml.task_type, 1
                FROM media_lineage ml
                WHERE ml.media_id = :start_id AND ml.source_media_id IS NOT NULL

                UNION ALL

                -- Recursive case: parents of parents
                SELECT ml.media_id, ml.source_media_id, ml.source_file_path, ml.task_type, a.depth + 1
                FROM media_lineage ml
                INNER JOIN ancestors a ON ml.media_id = a.source_media_id
                WHERE ml.source_media_id IS NOT NULL AND a.depth < :max_depth
            )
            SELECT DISTINCT source_media_id, depth, task_type
            FROM ancestors
            ORDER BY depth
        """)
        ancestors_result = await session.execute(
            ancestors_query, {"start_id": media_id, "max_depth": max_depth}
        )
        ancestor_rows = ancestors_result.fetchall()

        ancestor_classes = await classify_media_assets(
            session, {row[0] for row in ancestor_rows}
        )
        ancestors_data = []
        for row in ancestor_rows:
            source_id, depth, task_type = row
            if ancestor_classes.get(source_id) != "asset":
                continue
            media_result = await session.execute(
                select(MediaItem).where(MediaItem.id == source_id)
            )
            media = media_result.scalar_one_or_none()
            if media:
                ancestors_data.append({
                    "media": media.to_dict(),
                    "depth": depth,
                    "task_type": task_type
                })
        result["ancestors"] = ancestors_data

    # Optional: Get full descendant tree using recursive query
    if include_descendants:
        from sqlalchemy import text
        descendants_query = text("""
            WITH RECURSIVE descendants(media_id, source_media_id, task_type, relationship_type, depth) AS (
                -- Base case: immediate children
                SELECT ml.media_id, ml.source_media_id, ml.task_type, COALESCE(ml.relationship_type, 'derived'), 1
                FROM media_lineage ml
                WHERE ml.source_media_id = :start_id

                UNION ALL

                -- Recursive case: children of children
                SELECT ml.media_id, ml.source_media_id, ml.task_type, COALESCE(ml.relationship_type, 'derived'), d.depth + 1
                FROM media_lineage ml
                INNER JOIN descendants d ON ml.source_media_id = d.media_id
                WHERE d.depth < :max_depth
            )
            SELECT DISTINCT media_id, depth, task_type, relationship_type
            FROM descendants
            ORDER BY depth
        """)
        descendants_result = await session.execute(
            descendants_query, {"start_id": media_id, "max_depth": max_depth}
        )
        descendant_rows = descendants_result.fetchall()

        descendant_classes = await classify_media_assets(
            session, {row[0] for row in descendant_rows}
        )
        descendants_data = []
        for row in descendant_rows:
            child_id, depth, task_type, rel_type = row
            if descendant_classes.get(child_id) != "asset":
                continue
            media_result = await session.execute(
                select(MediaItem).where(MediaItem.id == child_id)
            )
            media = media_result.scalar_one_or_none()
            if media:
                descendants_data.append({
                    "media": media.to_dict(),
                    "depth": depth,
                    "task_type": task_type,
                    "relationship_type": rel_type or 'derived'
                })
        result["descendants"] = descendants_data

    from utils.lineage import expand_media_lineage
    await expand_media_lineage(session, (
        entry["media"] for group in ("sources", "derivatives", "ancestors", "descendants")
        for entry in result.get(group, []) if "media" in entry
    ))
    return result


@router.get("/media/{media_id}/lineage/tree")
async def get_media_lineage_tree(
    media_id: int,
    max_depth: int = Query(50, ge=1, le=100, description="Maximum recursion depth"),
    max_nodes: int = Query(400, ge=10, le=1000, description="Maximum nodes before truncation"),
    scope: str = Query("all", pattern="^(all|direct)$", description="'direct' = the item, its ancestors and what was made directly from it; 'all' = the whole connected graph"),
    session: AsyncSession = Depends(get_db_session)
):
    """
    Get the lineage graph around a media item.

    `scope=all` walks the connected lineage component outward from the focus in
    rings (parents and children of every discovered node), so siblings and
    cousins — other results generated from the same sources — are included.

    `scope=direct` keeps to the focus's own line: every ancestor, plus the
    nearest browser-visible results made from it. Descent passes through
    intermediates and older versions but stops at the first visible result, and
    never fans out from an ancestor into siblings.

    Which nodes appear follows the Asset browser:
    - Nodes that would appear in All Assets right now are always kept.
    - Everything else (trashed, expired, old revisions, bare/contextual Media)
      is kept only when it sits on a provenance path leading down to a visible
      node. Hidden leaves — rejected drafts, abandoned intermediates — are
      dropped entirely.
    - Lineage rows pointing at permanently deleted media are never followed.

    Kept older versions and intermediates carry their full payload, so the graph
    can show them. Only steps with nothing to show (trashed, expired, missing
    file, one-shot run output) come back as `placeholder: true`.

    A max_nodes budget bounds the graph; the closest nodes to the focus win,
    with browser-visible nodes admitted first within a ring. `truncated: true`
    reports that the budget was hit.
    """
    from asset_association_service import classify_media_assets, media_compatibility_projections

    # Verify focus media exists
    focus_result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id)
    )
    focus_media = focus_result.scalar_one_or_none()
    if not focus_media:
        raise HTTPException(status_code=404, detail="Media item not found")

    classification = await classify_media_assets(session, [media_id])

    visited = {media_id}
    all_edges = []  # (child_id, parent_id, task_type, relationship_type, source_order)
    seen_edge_keys = set()
    truncated = False

    def _record_edge(ml):
        key = (ml.source_media_id, ml.media_id)
        if key not in seen_edge_keys:
            seen_edge_keys.add(key)
            all_edges.append((ml.media_id, ml.source_media_id, ml.task_type,
                              getattr(ml, 'relationship_type', 'derived') or 'derived',
                              ml.source_order or 0))

    async def _walk(parents: bool, children: bool, stop_at_visible: bool = False):
        """Ring-by-ring BFS from the focus, following the given directions."""
        nonlocal truncated
        frontier = {media_id}
        for _ in range(max_depth):
            if not frontier:
                break
            if len(visited) >= max_nodes:
                truncated = True
                break
            frontier = await _expand_ring(frontier, parents, children)
            if stop_at_visible:
                frontier = {mid for mid in frontier if classification[mid] != "asset"}

    async def _expand_ring(frontier: set, parents: bool, children: bool) -> set:
        nonlocal truncated
        frontier_list = list(frontier)
        parent_rows = (await session.execute(
            select(MediaLineage).where(
                MediaLineage.media_id.in_(frontier_list),
                MediaLineage.source_media_id.is_not(None)
            )
        )).scalars().all() if parents else []
        child_rows = (await session.execute(
            select(MediaLineage).where(
                MediaLineage.source_media_id.in_(frontier_list)
            )
        )).scalars().all() if children else []

        candidates = {ml.source_media_id for ml in parent_rows} | {ml.media_id for ml in child_rows}
        candidates -= visited
        new_classes = await classify_media_assets(session, candidates)
        # Rows referencing permanently deleted media are dangling provenance;
        # never walk or render them.
        candidates = {cid for cid in candidates if cid in new_classes}
        classification.update(new_classes)

        budget = max_nodes - len(visited)
        if len(candidates) > budget:
            truncated = True
            # Admit browser-visible nodes first, then most recent first.
            admitted = set(sorted(
                candidates,
                key=lambda cid: (classification[cid] != "asset", -cid),
            )[:budget])
        else:
            admitted = candidates

        for ml in parent_rows:
            pid = ml.source_media_id
            if pid in visited or pid in admitted:
                _record_edge(ml)
        for ml in child_rows:
            cid = ml.media_id
            if cid in visited or cid in admitted:
                _record_edge(ml)

        visited.update(admitted)
        return admitted

    if scope == "direct":
        # Ancestors first: they get the budget before descendants do.
        await _walk(parents=True, children=False)
        await _walk(parents=False, children=True, stop_at_visible=True)
    else:
        await _walk(parents=True, children=True)

    # Final sweep: edges between visited nodes that ring expansion may have
    # missed (both endpoints discovered through different neighbors).
    if visited:
        sweep_rows = (await session.execute(
            select(MediaLineage).where(
                MediaLineage.media_id.in_(list(visited)),
                MediaLineage.source_media_id.in_(list(visited))
            )
        )).scalars().all()
        for ml in sweep_rows:
            _record_edge(ml)

    live_ids = {mid for mid in visited if classification.get(mid) == "asset"}

    # Hidden nodes are kept only when a browser-visible node (or the focus) is
    # reachable strictly downstream of them — they carry provenance into
    # something the user can still see. Hidden leaves are dropped.
    parents_of = {}
    for child_id, parent_id, *_ in all_edges:
        parents_of.setdefault(child_id, []).append(parent_id)
    seeds = set(live_ids)
    if media_id in classification:
        seeds.add(media_id)
    kept = set(seeds)
    queue = list(seeds)
    while queue:
        nid = queue.pop()
        for pid in parents_of.get(nid, []):
            if pid in visited and pid not in kept:
                kept.add(pid)
                queue.append(pid)

    kept_edges = [
        e for e in all_edges
        if e[0] in kept and e[1] in kept
    ]

    # Compute depth via BFS from focus over kept edges
    children_of = {}
    parents_of = {}
    for child_id, parent_id, *_ in kept_edges:
        children_of.setdefault(parent_id, []).append(child_id)
        parents_of.setdefault(child_id, []).append(parent_id)

    depth_map = {media_id: 0}
    queue = [media_id]
    while queue:
        nid = queue.pop(0)
        for pid in parents_of.get(nid, []):
            if pid not in depth_map:
                depth_map[pid] = depth_map[nid] - 1
                queue.append(pid)
    queue = [media_id]
    bfs_visited = {media_id}
    while queue:
        nid = queue.pop(0)
        for cid in children_of.get(nid, []):
            if cid not in bfs_visited:
                bfs_visited.add(cid)
                if cid not in depth_map:
                    depth_map[cid] = depth_map[nid] + 1
                queue.append(cid)

    # Full payloads for everything that can be shown; minimal ones for the rest.
    # One-shot run output is never served, and a missing file has no picture.
    contextual_ids = {
        mid for mid in kept - {media_id}
        if classification.get(mid) in ("intermediate", "revision")
    }
    projected_ids = live_ids | ({media_id} & kept) | contextual_ids
    media_items = {}
    if projected_ids:
        media_result = await session.execute(
            select(MediaItem).where(MediaItem.id.in_(list(projected_ids)))
        )
        media_rows = []
        for item in media_result.scalars().all():
            if item.id in contextual_ids and (item.file_unavailable or item.ephemeral_run_id is not None):
                if item.file_unavailable:
                    classification[item.id] = "unavailable"
                continue
            media_rows.append(item)
        media_items = {
            item["media_id"]: item
            for item in await media_compatibility_projections(session, media_rows)
        }

    placeholder_ids = kept - set(media_items.keys())
    placeholder_formats = {}
    if placeholder_ids:
        fmt_rows = (await session.execute(
            select(MediaItem.id, MediaItem.file_format).where(
                MediaItem.id.in_(list(placeholder_ids))
            )
        )).all()
        placeholder_formats = dict(fmt_rows)

    nodes = []
    for mid in kept:
        kind = classification.get(mid, "intermediate")
        if mid in media_items:
            nodes.append({
                "id": mid,
                "media": media_items[mid],
                "depth": depth_map.get(mid, 0),
                "kind": kind,
            })
        else:
            nodes.append({
                "id": mid,
                "media": {"id": mid, "file_format": placeholder_formats.get(mid)},
                "depth": depth_map.get(mid, 0),
                "kind": kind,
                "placeholder": True,
            })

    edges = [
        {
            "source_id": parent_id,
            "target_id": child_id,
            "task_type": task_type,
            "relationship_type": rel_type,
            "source_order": source_order
        }
        for child_id, parent_id, task_type, rel_type, source_order in kept_edges
    ]

    log.debug(
        f"Lineage tree for {media_id}: {len(nodes)} nodes ({len(placeholder_ids)} placeholders), "
        f"{len(edges)} edges, truncated={truncated}"
    )

    return {
        "focus_media_id": media_id,
        "nodes": nodes,
        "edges": edges,
        "truncated": truncated
    }


# ============================================================================
# New db_guid-based routes for profile-safe URLs
# These routes include the database GUID in the path, making URLs globally unique
# and preventing cross-profile caching issues
# ============================================================================

@router.get("/db/{db_guid}/thumbnail/{file_hash}")
async def get_thumbnail_by_db_guid(
    request: Request,
    db_guid: str,
    file_hash: str,
    size: int = Query(512, ge=64, le=1024),
    mode: str = Query("crop", pattern="^(crop|fit)$"),
    theme: str = Query("dark"),
    session: AsyncSession = Depends(get_db_session_by_guid)
):
    """
    Get thumbnail by db_guid and file hash.
    This is the preferred endpoint as the URL is globally unique.
    """
    theme = theme if theme in ('dark', 'light') else 'dark'

    # Query is same as get_thumbnail but session is from db_guid lookup
    result = await session.execute(
        select(MediaItem)
        .where(MediaItem.file_hash == file_hash, MediaItem.ephemeral_run_id.is_(None))
        .order_by(
            MediaItem.deleted_at.asc().nulls_first(),
            MediaItem.file_unavailable.asc().nulls_first()
        )
        .limit(1)
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    media_id = item.id
    file_path = item.file_path
    file_format = item.file_format

    if await _media_has_active_delete_operation(session, media_id):
        raise HTTPException(status_code=404, detail="Asset is being permanently deleted")

    face_count = await _get_face_count(session, media_id)

    # Create cache directory from settings
    settings = get_settings()
    cache_dir = settings.get_thumbnail_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)

    cache_key = _thumbnail_cache_key(item, size, mode, face_count, theme, db_guid)

    cache_path_png = _sharded_cache_path(cache_dir, cache_key, "png")
    cache_path_jpg = _sharded_cache_path(cache_dir, cache_key, "jpg")

    if cache_path_png.exists():
        await _record_thumbnail_cache(session, media_id, cache_path_png)
        return FileResponse(cache_path_png, media_type="image/png", headers=CACHE_HEADERS)
    if cache_path_jpg.exists():
        await _record_thumbnail_cache(session, media_id, cache_path_jpg)
        return FileResponse(cache_path_jpg, media_type="image/jpeg", headers=CACHE_HEADERS)

    # SVG thumbnails keep their alpha (see _generate_browser_thumbnail_to_cache)
    might_have_alpha = file_format.lower() in ('png', 'svg')
    cache_path = cache_path_png if might_have_alpha else cache_path_jpg

    # Ensure shard subdirectory exists
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    # Resolve palette for synthetic thumbnails
    palette = THEME_PALETTES.get(theme, THEME_PALETTES['dark'])

    browser_render_status = None
    if not _source_path_exists(file_path, file_format):
        raise HTTPException(status_code=404, detail="Asset file not found on disk")
    normalized_content = await _normalized_thumbnail_content(session, item)
    await session.rollback()
    if file_format.lower() in BROWSER_RENDERED_FORMATS:
        browser_render_status = await _generate_browser_thumbnail_to_cache(
            file_path, file_format, cache_path, size, palette=palette,
        )
        success = browser_render_status == BROWSER_THUMB_OK
    else:
        faces_data = await _get_faces_data(session, media_id) if mode == "crop" and face_count > 0 else None
        try:
            success = await _generate_thumbnail_in_pool(
                request,
                cache_key,
                file_path,
                file_format,
                cache_path,
                size,
                faces_data,
                palette,
                mode,
                normalized_content,
            )
        except ThumbnailRequestAbandoned:
            # Every client waiting on this thumbnail disconnected (scrolled
            # past, closed the view) — nobody is listening for this response.
            raise HTTPException(
                status_code=503,
                detail="Thumbnail request abandoned",
                headers={"Retry-After": "1"},
            )
        except ContainerMembersPending:
            # Set/grid member files aren't on disk yet (still staging or
            # ingesting). Serve a retryable 503 rather than caching the
            # placeholder — otherwise the stale placeholder would stick even
            # after the members land, since the container-json mtime (the only
            # freshness signal in the cache key) never changes.
            raise HTTPException(
                status_code=503,
                detail="Container members not ready yet",
                headers={"Retry-After": "1"},
            )

    if not success:
        await _raise_if_thumbnail_deleted_after_generation(session, media_id, file_path, file_format, cache_path)
        # Check if another thread succeeded while we were generating
        if cache_path_png.exists():
            await _record_thumbnail_cache(session, media_id, cache_path_png)
            return FileResponse(cache_path_png, media_type="image/png", headers=CACHE_HEADERS)
        if cache_path_jpg.exists():
            await _record_thumbnail_cache(session, media_id, cache_path_jpg)
            return FileResponse(cache_path_jpg, media_type="image/jpeg", headers=CACHE_HEADERS)
        if browser_render_status == BROWSER_THUMB_TRANSIENT:
            # local renderer momentarily busy/unconnected — retryable, not a hard
            # failure. Client should refetch rather than show a broken image.
            raise HTTPException(
                status_code=503,
                detail="Layout thumbnail not ready yet",
                headers={"Retry-After": "1", **CACHE_HEADERS},
            )
        raise HTTPException(status_code=500, detail="Failed to generate thumbnail")

    media_type = "image/png" if might_have_alpha else "image/jpeg"
    await _raise_if_thumbnail_deleted_after_generation(session, media_id, file_path, file_format, cache_path)
    await _record_thumbnail_cache(session, media_id, cache_path)
    return FileResponse(cache_path, media_type=media_type, headers=CACHE_HEADERS)


@router.get("/db/{db_guid}/media/by-hash/{file_hash}/playback")
async def get_video_playback_by_guid(db_guid: str, file_hash: str, session: AsyncSession = Depends(get_db_session_by_guid)):
    return await _video_playback_manifest(file_hash, session)


@router.get("/db/{db_guid}/media/by-hash/{file_hash}/playback/v1/{rendition}/{part_name}")
async def get_video_playback_part_by_guid(db_guid: str, file_hash: str, rendition: str, part_name: str, request: Request, session: AsyncSession = Depends(get_db_session_by_guid)):
    return await _video_playback_part(file_hash, rendition, part_name, request, session)


@router.get("/db/{db_guid}/media/by-hash/{file_hash}/mse-loop")
async def get_mse_loop_manifest_by_db_guid(
    db_guid: str,
    file_hash: str,
    session: AsyncSession = Depends(get_db_session_by_guid),
):
    item = await _find_loop_media(session, file_hash)
    manifest, _ = await _prepare_loop_media(item, session)
    return await _manifest_with_face_position(manifest, item, session)


@router.get("/db/{db_guid}/media/by-hash/{file_hash}/mse-loop/{part}")
async def get_mse_loop_part_by_db_guid(
    db_guid: str,
    file_hash: str,
    part: str,
    session: AsyncSession = Depends(get_db_session_by_guid),
):
    if part not in {"init", "segment"}:
        raise HTTPException(status_code=404, detail="MSE loop part not found")
    item = await _find_loop_media(session, file_hash)
    _, cache_dir = await _prepare_loop_media(item, session)
    path = cache_dir / ("init.mp4" if part == "init" else "segment.m4s")
    return FileResponse(path, media_type="video/mp4", headers=CACHE_HEADERS)


@router.get("/db/{db_guid}/media/by-hash/{file_hash}/file")
async def get_media_file_by_db_guid(
    db_guid: str,
    file_hash: str,
    session: AsyncSession = Depends(get_db_session_by_guid)
):
    """
    Serve original media file by db_guid and file hash.
    This is the preferred endpoint as the URL is globally unique.
    """
    result = await session.execute(
        select(MediaItem)
        .where(MediaItem.file_hash == file_hash, MediaItem.ephemeral_run_id.is_(None))
        .order_by(
            MediaItem.deleted_at.asc().nulls_first(),
            MediaItem.file_unavailable.asc().nulls_first()
        )
        .limit(1)
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    file_path = Path(item.file_path)

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Asset file not found on disk")

    # For directory-based media (e.g., .stimmalayout), serve the index.html
    if file_path.is_dir():
        index_path = file_path / 'index.html'
        if index_path.exists():
            return FileResponse(
                index_path,
                media_type='text/html',
                headers={**CACHE_HEADERS, 'Content-Disposition': content_disposition('inline', f'{file_path.name}.html')}
            )
        raise HTTPException(status_code=404, detail="Layout index.html not found")

    video_formats = {'mp4', 'webm', 'mov', 'avi', 'mkv'}
    audio_formats = {
        'mp3': 'audio/mpeg',
        'wav': 'audio/wav',
        'flac': 'audio/flac',
        'aac': 'audio/aac',
        'm4a': 'audio/mp4',
        'ogg': 'audio/ogg',
    }
    fmt = item.file_format.lower()
    if fmt in video_formats:
        media_type = f"video/{fmt}"
    elif fmt in audio_formats:
        media_type = audio_formats[fmt]
    else:
        format_map = {
            'jpg': 'image/jpeg',
            'jpeg': 'image/jpeg',
            'png': 'image/png',
            'gif': 'image/gif',
            'webp': 'image/webp',
            'bmp': 'image/bmp',
            'svg': 'image/svg+xml',
        }
        media_type = format_map.get(fmt, 'application/octet-stream')

    filename = file_path.name
    headers = {
        **CACHE_HEADERS,
        'Content-Disposition': content_disposition('inline', filename)
    }
    _ensure_readable(file_path)
    return FileResponse(file_path, media_type=media_type, headers=headers)


_IMAGE_MEDIA_TYPES = {
    'jpg': 'image/jpeg',
    'jpeg': 'image/jpeg',
    'png': 'image/png',
    'gif': 'image/gif',
    'webp': 'image/webp',
    'bmp': 'image/bmp',
}


async def _serve_image_variant(
    request: Request,
    session: AsyncSession,
    db_guid: str | None,
    file_hash: str,
    tier: str,
    headers: dict,
):
    """Serve a named image variant, or the original when the variant would not help.

    Answers with bytes, never a redirect: the mobile proxy refuses redirects.
    """
    from utils import image_variants as variants

    if tier not in variants.VARIANT_TIERS:
        raise HTTPException(status_code=404, detail="Unknown image variant")

    result = await session.execute(
        select(MediaItem)
        .where(MediaItem.file_hash == file_hash, MediaItem.ephemeral_run_id.is_(None))
        .order_by(
            MediaItem.deleted_at.asc().nulls_first(),
            MediaItem.file_unavailable.asc().nulls_first()
        )
        .limit(1)
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")
    fmt = (item.file_format or '').lower()
    if not variants.is_image_format(fmt):
        raise HTTPException(status_code=404, detail="Image variants exist only for images")

    media_id = item.id
    file_path = item.file_path
    source = Path(file_path)
    if not source.is_file():
        raise HTTPException(status_code=404, detail="Asset file not found on disk")
    if await _media_has_active_delete_operation(session, media_id):
        raise HTTPException(status_code=404, detail="Asset is being permanently deleted")

    def original(transient: bool = False):
        _ensure_readable(source)
        response_headers = {**headers, 'Content-Disposition': content_disposition('inline', source.name)}
        if transient:
            # A fallback after a failure must not be cached as the variant.
            response_headers['Cache-Control'] = 'no-store'
            response_headers.pop('X-Stimma-Media-Cacheable', None)
        return FileResponse(
            source,
            media_type=_IMAGE_MEDIA_TYPES.get(fmt, 'application/octet-stream'),
            headers=response_headers,
        )

    if variants.variant_serves_original(tier, fmt, item.width, item.height, item.file_size):
        return original()

    cache_dir = get_settings().get_thumbnail_cache_dir()
    cache_key = variants.variant_cache_key(db_guid, file_hash, tier)

    def respond(path: Path):
        ext = path.suffix.lstrip('.')
        return FileResponse(path, media_type=variants.MEDIA_TYPES[ext], headers=headers)

    cached = variants.existing_variant(cache_dir, cache_key, tier)
    if cached is not None:
        await _record_thumbnail_cache(session, media_id, cached)
        return respond(cached)

    # Index every candidate path before generating, so a permanent delete
    # racing this request still purges whatever gets written.
    for path in variants.variant_cache_paths(cache_dir, cache_key, tier):
        await _record_thumbnail_cache(session, media_id, path)
    await session.rollback()

    failed = False
    try:
        eager = variants.eager_jobs.get(cache_key)
        if eager is not None and eager.started.is_set() and not eager.future.done():
            # Eager generation for this image is already running: join it.
            # One still queued is not waited for; this request builds it now
            # and the eager job then finds the file.
            path = await asyncio.wrap_future(eager.future)
        else:
            path = await _run_pooled_job(
                request,
                f"variant:{cache_key}",
                _heavy_thumbnail_pool,
                variants.generate_variant_sync,
                (file_path, tier, cache_dir, cache_key),
                file_path,
            )
    except ThumbnailRequestAbandoned:
        raise HTTPException(status_code=503, detail="Variant request abandoned", headers={"Retry-After": "1"})
    except HTTPException:
        raise
    except Exception as exc:
        # A source Pillow cannot re-encode is still a valid original.
        log.warning(f"Image variant {tier} failed for media {media_id}; serving original: {type(exc).__name__}")
        path = None
        failed = True

    if path is None:
        return original(transient=failed)
    await _raise_if_thumbnail_deleted_after_generation(session, media_id, file_path, fmt, path)
    return respond(path)


@router.get("/db/{db_guid}/media/by-hash/{file_hash}/variant/{tier}")
async def get_image_variant_by_db_guid(
    request: Request,
    db_guid: str,
    file_hash: str,
    tier: str,
    session: AsyncSession = Depends(get_db_session_by_guid),
):
    """Serve a delivery variant (`screen` or `full`) of an image by hash.

    Content-addressed, so cached immutably like the by-hash original.
    """
    return await _serve_image_variant(request, session, db_guid, file_hash, tier, CACHE_HEADERS)


@router.get("/media/by-hash/{file_hash}/variant/{tier}")
async def get_image_variant(
    request: Request,
    file_hash: str,
    tier: str,
    session: AsyncSession = Depends(get_db_session),
):
    """Profile-scoped twin of the db_guid variant route (used before db_guid loads)."""
    try:
        db_guid = get_database_registry().get_db_guid(get_current_profile())
    except Exception:
        db_guid = None
    return await _serve_image_variant(
        request, session, db_guid, file_hash, tier,
        {'X-Content-Type-Options': 'nosniff', 'Access-Control-Allow-Origin': '*'},
    )


@router.get("/db/{db_guid}/media/{media_id}/file")
async def get_file_by_media_id_and_db_guid(
    db_guid: str,
    media_id: int,
    session: AsyncSession = Depends(get_db_session_by_guid)
):
    """
    Get full media file by db_guid and media ID.
    This is the preferred endpoint as the URL is globally unique.

    Served with ID_KEYED_CACHE_HEADERS: unique is not the same as stable, since
    media ids get recycled after a permanent delete.
    """
    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id, MediaItem.ephemeral_run_id.is_(None))
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    file_path = Path(item.file_path)

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Asset file not found on disk")

    # For directory-based media (e.g., .stimmalayout), serve the index.html
    if file_path.is_dir():
        index_path = file_path / 'index.html'
        if index_path.exists():
            return FileResponse(
                index_path,
                media_type='text/html',
                headers={**ID_KEYED_CACHE_HEADERS, 'Content-Disposition': content_disposition('inline', f'{file_path.name}.html')}
            )
        raise HTTPException(status_code=404, detail="Layout index.html not found")

    video_formats = {'mp4', 'webm', 'mov', 'avi', 'mkv'}
    audio_formats = {
        'mp3': 'audio/mpeg',
        'wav': 'audio/wav',
        'flac': 'audio/flac',
        'aac': 'audio/aac',
        'm4a': 'audio/mp4',
        'ogg': 'audio/ogg',
    }
    fmt = item.file_format.lower()
    if fmt in video_formats:
        media_type = f"video/{fmt}"
    elif fmt in audio_formats:
        media_type = audio_formats[fmt]
    else:
        format_map = {
            'jpg': 'image/jpeg',
            'jpeg': 'image/jpeg',
            'png': 'image/png',
            'gif': 'image/gif',
            'webp': 'image/webp',
            'bmp': 'image/bmp',
            'svg': 'image/svg+xml',
        }
        media_type = format_map.get(fmt, 'application/octet-stream')

    filename = file_path.name
    headers = {
        **ID_KEYED_CACHE_HEADERS,
        'Content-Disposition': content_disposition('inline', filename)
    }
    _ensure_readable(file_path)
    return FileResponse(file_path, media_type=media_type, headers=headers)


@router.get("/db/{db_guid}/media/{media_id}/thumbnail")
async def get_thumbnail_by_media_id_and_db_guid(
    request: Request,
    db_guid: str,
    media_id: int,
    size: int = Query(512, ge=64, le=1024),
    mode: str = Query("crop", pattern="^(crop|fit)$"),
    theme: str = Query("dark"),
    session: AsyncSession = Depends(get_db_session_by_guid)
):
    """Get thumbnail by db_guid and media ID."""
    theme = theme if theme in ('dark', 'light') else 'dark'

    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id, MediaItem.ephemeral_run_id.is_(None))
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Serve bytes directly for mobile's redirect-refusing proxy, using the same
    # profile session and content-addressed disk cache as the hash route.
    response = await get_thumbnail_by_db_guid(
        request=request, db_guid=db_guid, file_hash=item.file_hash, size=size,
        mode=mode, theme=theme, session=session,
    )
    response.headers.update(ID_KEYED_CACHE_HEADERS)
    return response


@router.get("/db/{db_guid}/media/{media_id}/thumbnail-path")
async def get_thumbnail_path_by_media_id(
    request: Request,
    db_guid: str,
    media_id: int,
    size: int = Query(128, ge=64, le=1024),
    mode: str = Query("crop", pattern="^(crop|fit)$"),
    theme: str = Query("dark"),
    session: AsyncSession = Depends(get_db_session_by_guid)
):
    """
    Get the file system path to a thumbnail (for native drag preview).
    Returns the path to an existing thumbnail, or generates one if needed.
    """
    theme = theme if theme in ('dark', 'light') else 'dark'

    result = await session.execute(
        select(MediaItem).where(MediaItem.id == media_id, MediaItem.ephemeral_run_id.is_(None))
    )
    item = result.scalar_one_or_none()

    if not item:
        raise HTTPException(status_code=404, detail="Asset not found")

    media_id = item.id
    file_path = item.file_path
    file_format = item.file_format

    if await _media_has_active_delete_operation(session, media_id):
        raise HTTPException(status_code=404, detail="Asset is being permanently deleted")

    face_count = await _get_face_count(session, media_id)

    # Compute cache path (must match get_thumbnail_by_db_guid so the caches are shared)
    settings = get_settings()
    cache_dir = settings.get_thumbnail_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)

    cache_key = _thumbnail_cache_key(item, size, mode, face_count, theme, db_guid)

    cache_path_png = _sharded_cache_path(cache_dir, cache_key, "png")
    cache_path_jpg = _sharded_cache_path(cache_dir, cache_key, "jpg")

    # Return existing thumbnail path
    if cache_path_png.exists():
        await _record_thumbnail_cache(session, media_id, cache_path_png)
        return {"path": str(cache_path_png)}
    if cache_path_jpg.exists():
        await _record_thumbnail_cache(session, media_id, cache_path_jpg)
        return {"path": str(cache_path_jpg)}

    # Generate thumbnail
    # SVG thumbnails keep their alpha (see _generate_browser_thumbnail_to_cache)
    might_have_alpha = file_format.lower() in ('png', 'svg')
    cache_path = cache_path_png if might_have_alpha else cache_path_jpg

    # Ensure shard subdirectory exists
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    # Resolve palette for synthetic thumbnails
    palette = THEME_PALETTES.get(theme, THEME_PALETTES['dark'])

    if not _source_path_exists(file_path, file_format):
        raise HTTPException(status_code=404, detail="Asset file not found on disk")
    normalized_content = await _normalized_thumbnail_content(session, item)
    await session.rollback()
    if file_format.lower() in BROWSER_RENDERED_FORMATS:
        success = await _generate_browser_thumbnail_to_cache(
            file_path, file_format, cache_path, size, palette=palette,
        ) == BROWSER_THUMB_OK
    else:
        faces_data = await _get_faces_data(session, media_id) if mode == "crop" and face_count > 0 else None
        try:
            success = await _generate_thumbnail_in_pool(
                request,
                cache_key,
                file_path,
                file_format,
                cache_path,
                size,
                faces_data,
                palette,
                mode,
                normalized_content,
            )
        except ThumbnailRequestAbandoned:
            # Every client waiting on this thumbnail disconnected (scrolled
            # past, closed the view) — nobody is listening for this response.
            raise HTTPException(
                status_code=503,
                detail="Thumbnail request abandoned",
                headers={"Retry-After": "1"},
            )
        except ContainerMembersPending:
            # Set/grid member files aren't on disk yet (still staging or
            # ingesting). Serve a retryable 503 rather than caching the
            # placeholder — otherwise the stale placeholder would stick even
            # after the members land, since the container-json mtime (the only
            # freshness signal in the cache key) never changes.
            raise HTTPException(
                status_code=503,
                detail="Container members not ready yet",
                headers={"Retry-After": "1"},
            )

    if not success:
        await _raise_if_thumbnail_deleted_after_generation(session, media_id, file_path, file_format, cache_path)
        if cache_path_png.exists():
            await _record_thumbnail_cache(session, media_id, cache_path_png)
            return {"path": str(cache_path_png)}
        if cache_path_jpg.exists():
            await _record_thumbnail_cache(session, media_id, cache_path_jpg)
            return {"path": str(cache_path_jpg)}
        raise HTTPException(status_code=500, detail="Failed to generate thumbnail")

    await _raise_if_thumbnail_deleted_after_generation(session, media_id, file_path, file_format, cache_path)
    await _record_thumbnail_cache(session, media_id, cache_path)
    return {"path": str(cache_path)}


# ============================================================================
# Bulk Download
# ============================================================================

import mimetypes
import zipfile
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime


from typing import Optional, Dict, Any
import subprocess
import tempfile
import shutil


# Shared by every export, so several requests at once stay within the same bounds.
_EXPORT_IMAGE_WORKERS = 4
_export_image_pool = ThreadPoolExecutor(_EXPORT_IMAGE_WORKERS, thread_name_prefix="export-image")
_export_ffmpeg_pool = ThreadPoolExecutor(2, thread_name_prefix="export-ffmpeg")

# Deflating these again costs seconds and saves nothing.
_COMPRESSED_SUFFIXES = frozenset({
    '.png', '.jpg', '.jpeg', '.webp', '.gif', '.heic', '.heif', '.avif',
    '.mp4', '.m4v', '.webm', '.mov', '.mkv', '.avi',
    '.mp3', '.aac', '.m4a', '.ogg', '.opus', '.flac', '.zip', '.pdf',
})


def _zip_compression(name: str) -> int:
    return zipfile.ZIP_STORED if Path(name).suffix.lower() in _COMPRESSED_SUFFIXES else zipfile.ZIP_DEFLATED


def _zip_path(zf: zipfile.ZipFile, path: Path, name: str) -> None:
    """Add a file, or a directory with everything in it, as ``name``."""
    if path.is_dir():
        for child in sorted(path.rglob('*')):
            if child.is_file():
                _zip_path(zf, child, f"{name}/{child.relative_to(path).as_posix()}")
    else:
        zf.write(path, name, compress_type=_zip_compression(name))


async def _media_in_order(session: AsyncSession, media_ids: List[int]) -> List[MediaItem]:
    """The requested items that exist, in the order asked for."""
    from utils.sql_chunks import sql_in_chunks

    found = {}
    for chunk in sql_in_chunks(dict.fromkeys(media_ids)):
        for item in await session.scalars(select(MediaItem).where(MediaItem.id.in_(chunk))):
            found[item.id] = item
    return [found[media_id] for media_id in dict.fromkeys(media_ids) if media_id in found]


class BulkDownloadRequest(BaseModel):
    media_ids: List[int]


class ResizeOptions(BaseModel):
    mode: str  # "max_dimension", "exact", "scale"
    max_dimension: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    scale: Optional[float] = None


class ExportOptions(BaseModel):
    format: Optional[str] = None  # "jpeg", "png", "webp", "mp4", "webm", "mp3", "wav", "flac"
    quality: Optional[int] = None  # 1-100
    resize: Optional[ResizeOptions] = None
    video_resolution: Optional[str] = None  # "2160", "1080", "720"
    strip_metadata: Optional[bool] = False


class ExportRequest(BaseModel):
    media_ids: List[int]
    options: ExportOptions = ExportOptions()


def _unique_zip_name(name: str, used: dict[str, int]) -> str:
    """Return ``name`` or the next free ``stem_N.ext`` and reserve it in ``used``.

    ``used`` maps every emitted name to the next suffix to try for it.
    """
    candidate = name
    if candidate in used:
        path = Path(name)
        n = used[name]
        while (candidate := f"{path.stem}_{n}{path.suffix}") in used:
            n += 1
        used[name] = n + 1
    used[candidate] = 1
    return candidate


@router.post("/media/download")
async def bulk_download_media(
    request: BulkDownloadRequest,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Download one or more media files.

    - If 1 item: returns the file directly
    - If multiple items: returns a zip file containing all media
    """
    if not request.media_ids:
        raise HTTPException(status_code=400, detail="No media IDs provided")

    # Fetch all requested media items (including trashed items so we can download from trash)
    items = await _media_in_order(session, request.media_ids)

    if not items:
        raise HTTPException(status_code=404, detail="No media items found")

    # Check all files exist
    valid_items = []
    for item in items:
        file_path = Path(item.file_path)
        if file_path.exists():
            valid_items.append(item)
        else:
            log.warning(f"File not found for download: {item.file_path}")

    if not valid_items:
        raise HTTPException(status_code=404, detail="No media files found on disk")
    from media_actions import EXPORTED, record_and_commit

    # Single file: return directly; directory payloads use the zip path below.
    single_directory = len(valid_items) == 1 and Path(valid_items[0].file_path).is_dir()
    if len(valid_items) == 1 and not single_directory:
        item = valid_items[0]
        file_path = Path(item.file_path)

        video_formats = {'mp4', 'webm', 'mov', 'avi', 'mkv', 'ogg'}
        if item.file_format.lower() in video_formats:
            media_type = f"video/{item.file_format.lower()}"
        else:
            format_map = {
                'jpg': 'image/jpeg',
                'jpeg': 'image/jpeg',
                'png': 'image/png',
                'gif': 'image/gif',
                'webp': 'image/webp',
                'bmp': 'image/bmp',
                'svg': 'image/svg+xml',
            }
            media_type = format_map.get(item.file_format.lower(), 'application/octet-stream')

        filename = file_path.name
        await record_and_commit(session, EXPORTED, [item.id])
        return FileResponse(
            file_path,
            media_type=media_type,
            headers={
                'Content-Disposition': content_disposition('attachment', filename),
                'Access-Control-Allow-Origin': '*',
            }
        )

    # Multiple files: create zip stream
    tmp_dir = tempfile.mkdtemp(prefix='stimma-download-')
    zip_path = Path(tmp_dir) / 'download.zip'

    zipped_ids = []

    def generate_zip():
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            used_names: dict[str, int] = {}  # Every entry name already written

            for item in valid_items:
                file_path = Path(item.file_path)
                if not file_path.exists():
                    continue
                zipped_ids.append(item.id)

                # Handle duplicate filenames by adding a suffix
                base_name = _unique_zip_name(file_path.name, used_names)

                _zip_path(zf, file_path, base_name)

    try:
        await asyncio.to_thread(generate_zip)
        await record_and_commit(session, EXPORTED, zipped_ids)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        zip_filename = (f"{Path(valid_items[0].file_path).name}.zip" if single_directory
                        else f"stimma-download-{timestamp}.zip")
        headers = {
            'Content-Disposition': content_disposition('attachment', zip_filename),
            'Content-Length': str(zip_path.stat().st_size),
        }
        if single_directory:
            headers['Access-Control-Allow-Origin'] = '*'
        return TemporaryFileResponse(
            zip_path, media_type="application/zip", headers=headers,
            cleanup_dir=tmp_dir,
        )
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


# ============================================================================
# Drag-out metadata payload (hybrid: Python prepares format-specific payload
# strings/bytes here, Tauri Rust side splices them into the source file at
# byte level — avoids PIL pixel re-encode which costs ~500ms on a 1MP PNG and
# multi-seconds on larger images, causing a multi-second drag-start stall).
# ============================================================================

_DRAG_FORMATS = {'png', 'jpg', 'jpeg'}


@router.post("/db/{db_guid}/media/{media_id}/exportable-snapshot")
async def get_exportable_metadata_payload(
    db_guid: str,
    media_id: int,
    session: AsyncSession = Depends(get_db_session_by_guid),
):
    """Return the bits Tauri-side needs to embed A1111 + Stimma metadata into
    the source file at drag time. Pure-string payload — no image work here.

    Response shape:
      { source_path, format, a1111, stimma_json, jpeg_exif_hex, destination_path }

    `format` is "png" or "jpeg"; "passthrough" indicates nothing to embed —
    caller drags the original file as-is. `jpeg_exif_hex` is populated for
    JPEG only and contains the full EXIF block (piexif.dump output) as hex.
    """
    result = await session.execute(select(MediaItem).where(MediaItem.id == media_id))
    item = result.scalar_one_or_none()
    if not item or item.deleted_at is not None or item.deletion_pending_at is not None:
        raise HTTPException(status_code=404, detail="Asset not found")

    src_path = Path(item.file_path)
    if not src_path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")

    fmt = (item.file_format or '').lower()
    gen_metadata = metadata_embed.load_generation_metadata(item.generation_metadata)

    if fmt not in _DRAG_FORMATS or gen_metadata is None:
        return {"source_path": str(src_path), "format": "passthrough"}

    input_hashes = await _resolve_input_hash_lookup(session, [item])
    a1111 = metadata_embed.build_a1111_string(gen_metadata)
    sidecar = metadata_embed.build_stimma_sidecar(gen_metadata, input_hashes)
    stimma_json = json.dumps(sidecar, separators=(",", ":"))

    payload = {
        "source_path": str(src_path),
        "format": "jpeg" if fmt in ("jpg", "jpeg") else "png",
        "a1111": a1111,
        "stimma_json": stimma_json,
    }
    if payload["format"] == "jpeg":
        exif_bytes = metadata_embed.build_jpeg_exif(a1111, sidecar)
        payload["jpeg_exif_hex"] = exif_bytes.hex()
    from drag_snapshots import reserve_snapshot
    try:
        destination = await reserve_snapshot(session, media_id, payload["format"])
    except ValueError:
        raise HTTPException(status_code=404, detail="Asset not found") from None
    payload["destination_path"] = str(destination)
    return payload


# ============================================================================
# Export with conversion
# ============================================================================

async def _resolve_input_hash_lookup(
    session: AsyncSession,
    items: list,
) -> dict:
    """Collect file_hashes for any source_input media_ids referenced by the items."""
    import json as _json
    needed: set[int] = set()
    for item in items:
        raw = getattr(item, 'generation_metadata', None)
        if not raw:
            continue
        try:
            parsed = _json.loads(raw)
        except (TypeError, ValueError):
            continue
        for src in (parsed.get('source_inputs') or []):
            mid = src.get('media_id') if isinstance(src, dict) else None
            if isinstance(mid, int):
                needed.add(mid)
    if not needed:
        return {}
    from utils.sql_chunks import sql_in_chunks

    hashes: dict[int, str] = {}
    for chunk in sql_in_chunks(needed):
        rows = await session.execute(
            select(MediaItem.id, MediaItem.file_hash).where(MediaItem.id.in_(chunk))
        )
        for row in rows:
            if row.file_hash:
                hashes[row.id] = row.file_hash
    return hashes


def _convert_image(
    file_path: Path,
    options: ExportOptions,
    generation_metadata_json: Optional[str] = None,
    input_hash_lookup: Optional[dict] = None,
) -> tuple[io.BytesIO, str, str]:
    """Convert an image according to export options. Returns (buffer, filename, media_type).

    When `options.strip_metadata` is False and `generation_metadata_json` is provided,
    embeds A1111-style `parameters` plus a `stimma` JSON sidecar (PNG tEXt chunks for
    PNG; EXIF UserComment + ImageDescription for JPEG). See metadata_embed module.
    """
    img = Image.open(file_path)
    img = ImageOps.exif_transpose(img)

    # Handle RGBA for formats that don't support it
    target_format = options.format or file_path.suffix.lstrip('.').lower()
    if target_format in ('jpeg', 'jpg') and img.mode in ('RGBA', 'LA', 'P'):
        background = Image.new('RGB', img.size, (255, 255, 255))
        if img.mode == 'P':
            img = img.convert('RGBA')
        background.paste(img, mask=img.split()[-1] if 'A' in img.mode else None)
        img = background

    # Resize
    if options.resize:
        r = options.resize
        if r.mode == 'max_dimension' and r.max_dimension:
            img.thumbnail((r.max_dimension, r.max_dimension), Image.LANCZOS)
        elif r.mode == 'exact' and r.width and r.height:
            img = img.resize((r.width, r.height), Image.LANCZOS)
        elif r.mode == 'scale' and r.scale:
            new_w = max(1, int(img.width * r.scale))
            new_h = max(1, int(img.height * r.scale))
            img = img.resize((new_w, new_h), Image.LANCZOS)

    # Strip metadata by clearing the info dict (EXIF, ICC, etc.)
    if options.strip_metadata:
        img.info = {}
        if hasattr(img, '_exif'):
            img._exif = None

    # Save to buffer
    buffer = io.BytesIO()
    save_kwargs = {}

    format_map = {
        'jpeg': ('JPEG', 'image/jpeg', '.jpg'),
        'jpg': ('JPEG', 'image/jpeg', '.jpg'),
        'png': ('PNG', 'image/png', '.png'),
        'webp': ('WEBP', 'image/webp', '.webp'),
    }

    pil_format, media_type, ext = format_map.get(target_format, ('PNG', 'image/png', '.png'))

    if pil_format == 'PNG':
        from utils.image_ops import png_compatible
        img = png_compatible(img)

    if pil_format in ('JPEG', 'WEBP'):
        save_kwargs['quality'] = options.quality or 85

    # Build A1111 + Stimma metadata when not stripping and we have generation data.
    gen_metadata = None
    if not options.strip_metadata and generation_metadata_json:
        gen_metadata = metadata_embed.load_generation_metadata(generation_metadata_json)

    if gen_metadata and pil_format == 'PNG':
        a1111 = metadata_embed.build_a1111_string(gen_metadata)
        sidecar = metadata_embed.build_stimma_sidecar(gen_metadata, input_hash_lookup)
        save_kwargs['pnginfo'] = metadata_embed.attach_png_metadata(img, a1111, sidecar)
    elif gen_metadata and pil_format == 'JPEG':
        a1111 = metadata_embed.build_a1111_string(gen_metadata)
        sidecar = metadata_embed.build_stimma_sidecar(gen_metadata, input_hash_lookup)
        save_kwargs['exif'] = metadata_embed.build_jpeg_exif(a1111, sidecar, img.info.get('exif'))

    img.save(buffer, format=pil_format, **save_kwargs)
    buffer.seek(0)

    filename = file_path.stem + ext
    return buffer, filename, media_type


def _convert_video(file_path: Path, options: ExportOptions, tmp_dir: str) -> tuple[Path, str, str]:
    """Convert a video using ffmpeg. Returns (output_path, filename, media_type)."""
    target_format = options.format or file_path.suffix.lstrip('.').lower()

    format_info = {
        'mp4': ('mp4', 'video/mp4', '.mp4'),
        'webm': ('webm', 'video/webm', '.webm'),
    }
    container, media_type, ext = format_info.get(target_format, ('mp4', 'video/mp4', '.mp4'))

    output_filename = file_path.stem + ext
    output_path = Path(tmp_dir) / output_filename

    cmd = ['ffmpeg', '-y', '-i', str(file_path)]

    # Video codec
    if container == 'mp4':
        cmd += ['-c:v', 'libx264', '-preset', 'medium']
    elif container == 'webm':
        cmd += ['-c:v', 'libvpx-vp9']

    # Quality (CRF)
    if options.quality:
        # Map 1-100 quality to CRF (lower CRF = higher quality)
        # CRF range: 0-51 for x264, 0-63 for VP9
        if container == 'mp4':
            crf = max(0, min(51, int(51 - (options.quality / 100 * 41))))
            cmd += ['-crf', str(crf)]
        elif container == 'webm':
            crf = max(0, min(63, int(63 - (options.quality / 100 * 53))))
            cmd += ['-crf', str(crf), '-b:v', '0']

    # Resolution
    if options.video_resolution and options.video_resolution != 'original':
        height = int(options.video_resolution)
        cmd += ['-vf', f'scale=-2:{height}']

    # Audio
    if container == 'mp4':
        cmd += ['-c:a', 'aac']
    elif container == 'webm':
        cmd += ['-c:a', 'libopus']

    cmd.append(str(output_path))

    result = subprocess.run(cmd, capture_output=True, timeout=600)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.decode()[:500]}")

    return output_path, output_filename, media_type


def _convert_audio(file_path: Path, options: ExportOptions, tmp_dir: str) -> tuple[Path, str, str]:
    """Convert an audio file using ffmpeg. Returns (output_path, filename, media_type)."""
    target_format = options.format or file_path.suffix.lstrip('.').lower()

    format_info = {
        'mp3': ('mp3', 'audio/mpeg', '.mp3'),
        'wav': ('wav', 'audio/wav', '.wav'),
        'flac': ('flac', 'audio/flac', '.flac'),
    }
    container, media_type, ext = format_info.get(target_format, ('mp3', 'audio/mpeg', '.mp3'))

    output_filename = file_path.stem + ext
    output_path = Path(tmp_dir) / output_filename

    cmd = ['ffmpeg', '-y', '-i', str(file_path)]

    if container == 'mp3':
        # Map quality 1-100 to bitrate
        bitrate = options.quality * 3.2 if options.quality else 256
        bitrate = max(64, min(320, int(bitrate)))
        cmd += ['-c:a', 'libmp3lame', '-b:a', f'{bitrate}k']
    elif container == 'wav':
        cmd += ['-c:a', 'pcm_s16le']
    elif container == 'flac':
        cmd += ['-c:a', 'flac']

    cmd.append(str(output_path))

    result = subprocess.run(cmd, capture_output=True, timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.decode()[:500]}")

    return output_path, output_filename, media_type


IMAGE_EXPORT_FORMATS = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'tiff', 'heic', 'heif'}
VIDEO_EXPORT_FORMATS = {'mp4', 'webm', 'mov', 'avi', 'mkv', 'ogg'}
AUDIO_EXPORT_FORMATS = {'mp3', 'wav', 'flac', 'aac', 'm4a', 'ogg'}


@dataclass
class PreparedExport:
    """One item ready to send: its bytes, or a path to them (a folder for directory-based media)."""
    filename: str
    media_type: str
    data: Optional[bytes] = None
    path: Optional[Path] = None
    cleanup_dir: Optional[str] = None  # Holds a converted file; the caller removes it.


def _keeps_original(options: ExportOptions) -> bool:
    return not (
        options.format or options.resize or options.strip_metadata
        or options.video_resolution not in (None, 'original')
    )


def _as_is(file_path: Path) -> PreparedExport:
    media_type = mimetypes.guess_type(file_path.name)[0] or 'application/octet-stream'
    return PreparedExport(file_path.name, media_type, path=file_path)


def _copy_image(item: MediaItem, container: str, options: ExportOptions, input_hashes: dict) -> PreparedExport:
    """A PNG or JPEG with its metadata changed and its pixels untouched."""
    file_path = Path(item.file_path)
    filename = file_path.name
    if options.format:
        filename = file_path.stem + ('.png' if container == 'png' else '.jpg')
    prepared = PreparedExport(filename, f'image/{container}')
    gen_metadata = metadata_embed.load_generation_metadata(item.generation_metadata)
    if options.strip_metadata:
        prepared.data = metadata_embed.strip_image_bytes(file_path.read_bytes(), container)
    elif gen_metadata:
        prepared.data = metadata_embed.embed_in_image_bytes(
            file_path.read_bytes(), container,
            metadata_embed.build_a1111_string(gen_metadata),
            metadata_embed.build_stimma_sidecar(gen_metadata, input_hashes),
        )
    else:
        prepared.path = file_path
    return prepared


def _changes_pixels(file_path: Path, options: ExportOptions) -> bool:
    """Whether a conversion to the same format would resize the picture, or turn it to match its EXIF orientation."""
    with Image.open(file_path) as img:
        r = options.resize
        same_size = (
            not r
            # A longest side only ever shrinks, so smaller pictures in a batch stay as they are.
            or (r.mode == 'max_dimension' and max(img.size) <= (r.max_dimension or 0))
            or (r.mode == 'exact' and img.size == (r.width, r.height))
            or (r.mode == 'scale' and r.scale == 1)
        )
        return not same_size or img.getexif().get(0x0112, 1) != 1


def prepare_export(item: MediaItem, options: ExportOptions, input_hashes: dict) -> PreparedExport:
    """Produce one exported item, re-encoding only when its pixels have to change."""
    file_path = Path(item.file_path)
    if file_path.is_dir():
        return PreparedExport(file_path.name, 'application/zip', path=file_path)

    fmt = (item.file_format or '').lower()
    container = metadata_embed.image_container(file_path)
    if container == 'jpeg' and options.quality and not options.format:
        options = options.model_copy(update={'format': 'jpeg'})

    if _keeps_original(options):
        if container:
            try:
                return _copy_image(item, container, options, input_hashes)
            except Exception as e:
                log.warning(f"Exporting {file_path.name} without metadata: {e}")
        return _as_is(file_path)

    if fmt in IMAGE_EXPORT_FORMATS:
        target = {'jpg': 'jpeg'}.get(options.format, options.format) or container
        # A JPEG quality asks for a new encode.
        if container and target == container and not (container == 'jpeg' and options.quality):
            try:
                if not _changes_pixels(file_path, options):
                    return _copy_image(item, container, options, input_hashes)
            except Exception as e:
                log.warning(f"Re-encoding {file_path.name}: {e}")
        buf, filename, media_type = _convert_image(file_path, options, item.generation_metadata, input_hashes)
        return PreparedExport(filename, media_type, data=buf.getvalue())

    convert = _ffmpeg_converter(item, options)
    if not convert:
        return _as_is(file_path)
    tmp_dir = tempfile.mkdtemp(prefix='stimma-export-')
    try:
        output_path, filename, media_type = convert(file_path, options, tmp_dir)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return PreparedExport(filename, media_type, path=output_path, cleanup_dir=tmp_dir)


def _ffmpeg_converter(item: MediaItem, options: ExportOptions):
    """The function that converts this video or audio, or None when nothing about it changes."""
    fmt = (item.file_format or '').lower()
    if fmt in VIDEO_EXPORT_FORMATS and (options.format or options.video_resolution not in (None, 'original')):
        return _convert_video
    if fmt in AUDIO_EXPORT_FORMATS and options.format:
        return _convert_audio
    return None


def _submit_export(item: MediaItem, options: ExportOptions, input_hashes: dict) -> "Future[PreparedExport]":
    pool = _export_ffmpeg_pool if _ffmpeg_converter(item, options) else _export_image_pool
    return pool.submit(prepare_export, item, options, input_hashes)


def _write_export_zip(zip_path: Path, items: List[MediaItem], options: ExportOptions, input_hashes: dict) -> List[int]:
    """Zip the items in order, preparing a few ahead. Returns the ids that made it in."""
    exported_ids = []
    used_names: dict[str, int] = {}
    waiting = deque(items)
    ahead: deque = deque()  # Bounded, so only a few pictures are ever in memory.
    try:
        with zipfile.ZipFile(zip_path, 'w') as zf:
            while waiting or ahead:
                while waiting and len(ahead) < _EXPORT_IMAGE_WORKERS:
                    item = waiting.popleft()
                    ahead.append((item, _submit_export(item, options, input_hashes)))
                item, future = ahead.popleft()
                file_path = Path(item.file_path)
                try:
                    prepared = future.result()
                except Exception as e:
                    if not file_path.exists():
                        continue
                    log.warning(f"Failed to convert {file_path.name}: {e}")
                    prepared = _as_is(file_path)
                try:
                    name = _unique_zip_name(prepared.filename, used_names)
                    if prepared.data is not None:
                        zf.writestr(name, prepared.data, compress_type=_zip_compression(name))
                    else:
                        _zip_path(zf, prepared.path, name)
                finally:
                    if prepared.cleanup_dir:
                        shutil.rmtree(prepared.cleanup_dir, ignore_errors=True)
                exported_ids.append(item.id)
    finally:
        for _, future in ahead:
            future.add_done_callback(_discard_export)
            future.cancel()
    return exported_ids


def _discard_export(future: Future) -> None:
    if not future.cancelled() and not future.exception() and future.result().cleanup_dir:
        shutil.rmtree(future.result().cleanup_dir, ignore_errors=True)


@router.post("/media/export")
async def export_media(
    request: ExportRequest,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Export media with optional format conversion, resize, and metadata stripping.

    One file comes back as itself. Several, or one directory-based item, come back as a zip.
    """
    if not request.media_ids:
        raise HTTPException(status_code=400, detail="No media IDs provided")

    items = await _media_in_order(session, request.media_ids)
    if not items:
        raise HTTPException(status_code=404, detail="No media items found")

    valid_items = []
    for item in items:
        if Path(item.file_path).exists():
            valid_items.append(item)
        else:
            log.warning(f"File not found for export: {item.file_path}")

    if not valid_items:
        raise HTTPException(status_code=404, detail="No media files found on disk")

    from telemetry import get_telemetry_client
    get_telemetry_client().track("media_exported", {"count": len(valid_items)})
    from media_actions import EXPORTED, record_and_commit

    opts = request.options
    input_hashes = await _resolve_input_hash_lookup(session, valid_items)
    single_directory = len(valid_items) == 1 and Path(valid_items[0].file_path).is_dir()

    if len(valid_items) == 1 and not single_directory:
        future = _submit_export(valid_items[0], opts, input_hashes)
        try:
            prepared = await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            future.add_done_callback(_discard_export)
            raise
        try:
            await record_and_commit(session, EXPORTED, [valid_items[0].id])
            headers = {
                'Content-Disposition': content_disposition('attachment', prepared.filename),
                'Access-Control-Allow-Origin': '*',
            }
            if prepared.data is not None:
                return Response(prepared.data, media_type=prepared.media_type, headers=headers)
            if prepared.cleanup_dir:
                return TemporaryFileResponse(
                    prepared.path, media_type=prepared.media_type, headers=headers, cleanup_dir=prepared.cleanup_dir,
                )
            return FileResponse(prepared.path, media_type=prepared.media_type, headers=headers)
        except BaseException:
            if prepared.cleanup_dir:
                shutil.rmtree(prepared.cleanup_dir, ignore_errors=True)
            raise

    tmp_dir = tempfile.mkdtemp(prefix='stimma-export-')
    zip_path = Path(tmp_dir) / 'export.zip'
    try:
        exported_ids = await asyncio.to_thread(_write_export_zip, zip_path, valid_items, opts, input_hashes)
        await record_and_commit(session, EXPORTED, exported_ids)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        zip_filename = (f"{Path(valid_items[0].file_path).name}.zip" if single_directory
                        else f"stimma-export-{timestamp}.zip")
        return TemporaryFileResponse(
            zip_path,
            media_type="application/zip",
            headers={
                'Content-Disposition': content_disposition('attachment', zip_filename),
                'Content-Length': str(zip_path.stat().st_size)
            },
            cleanup_dir=tmp_dir,
        )
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


CACHE_CHECK_LIVE_MAX_HASHES = 5000


class CacheCheckLiveRequest(BaseModel):
    hashes: List[str] = []


@router.post("/db/{db_guid}/cache/check-live")
async def check_live_media_hashes(
    db_guid: str,
    body: CacheCheckLiveRequest,
    session: AsyncSession = Depends(get_db_session_by_guid),
):
    """Return which locally cached file_hashes are still live in this profile DB.

    Active and in-Trash items remain live; only permanently deleted (or
    deletion-pending) items are absent. Paired with ``deletion_epoch`` so
    clients reconcile offline permanent deletions without any server tombstone
    log of deleted IDs or hashes.
    """
    from fastapi.responses import JSONResponse
    from deletion_epoch import get_deletion_epoch
    from utils.sql_chunks import sql_in_chunks

    if len(body.hashes) > CACHE_CHECK_LIVE_MAX_HASHES:
        raise HTTPException(
            status_code=400,
            detail=f"At most {CACHE_CHECK_LIVE_MAX_HASHES} hashes per request",
        )

    unique_hashes = list(dict.fromkeys(h for h in body.hashes if isinstance(h, str) and h))
    live_set: set[str] = set()
    # pysqlite does not issue BEGIN before SELECT, so explicitly open a deferred
    # read transaction to pin one SQLite WAL snapshot across all hash chunks
    # and the deletion_epoch read.
    conn = await session.connection()
    await conn.exec_driver_sql("BEGIN")
    try:
        for chunk in sql_in_chunks(unique_hashes):
            live_set.update(
                await session.scalars(
                    select(MediaItem.file_hash)
                    .where(
                        MediaItem.file_hash.in_(chunk),
                        MediaItem.deletion_pending_at.is_(None),
                    )
                    .distinct()
                )
            )
        epoch = await get_deletion_epoch(session)
    finally:
        await session.rollback()

    live_ordered = [h for h in unique_hashes if h in live_set]
    return JSONResponse(
        content={"live": live_ordered, "deletion_epoch": epoch},
        headers={"Cache-Control": "no-store"},
    )

