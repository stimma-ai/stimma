"""
Upload service for library-integrated file uploads.

This service handles uploading files directly into the library with immediate
database record creation and synchronous metadata extraction. Background
processing (CLIP, captions, etc.) is triggered asynchronously.
"""

import os
import hashlib
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple, List
from PIL import Image

import app_dirs
from config_version import get_config_version_manager
from database import MediaItem
from database_registry import get_database_registry
from core.logging import get_logger
from core.app import get_process_pending_event
from core.profile_context import get_current_profile
from media_scanner import VIDEO_EXTENSIONS
from project_service import attach_media_to_project

log = get_logger(__name__)


class UploadError(Exception):
    """Error during file upload."""
    pass


class UploadService:
    """Service for uploading files to the library."""

    ALLOWED_IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
    ALLOWED_VIDEO_EXTENSIONS = {'.mp4', '.webm', '.mov', '.avi', '.mkv'}
    # Mirrors media_scanner.AUDIO_EXTENSIONS
    ALLOWED_AUDIO_EXTENSIONS = {'.mp3', '.wav', '.flac', '.aac', '.m4a', '.ogg'}
    # Mirrors media_scanner.VECTOR_EXTENSIONS
    ALLOWED_VECTOR_EXTENSIONS = {'.svg'}
    ALLOWED_EXTENSIONS = (
        ALLOWED_IMAGE_EXTENSIONS | ALLOWED_VIDEO_EXTENSIONS
        | ALLOWED_AUDIO_EXTENSIONS | ALLOWED_VECTOR_EXTENSIONS
    )

    def __init__(self, profile_id: str = None):
        self.profile_id = profile_id or get_current_profile()

    def get_managed_staging_destination(self, original_filename: str) -> Path:
        """Return an app-owned staging path that watched-folder ingestion cannot see."""
        dest_dir = app_dirs.get_managed_staging_dir(self.profile_id, "uploads")
        dest_dir.mkdir(parents=True, exist_ok=True)
        ext = Path(original_filename).suffix.lower()
        return dest_dir / f"{uuid.uuid4().hex}{ext}"

    def validate_file(self, filename: str, *, staged: bool = False) -> str:
        """Validate file extension and return the normalized extension.

        Raises:
            UploadError: If file type is not allowed.
        """
        ext = Path(filename).suffix.lower()
        # Loose files (fonts, JSON, PDFs, etc.) may be retained for a package
        # or layout without becoming standalone library Assets.
        if staged and ext:
            return ext
        if ext not in self.ALLOWED_EXTENSIONS:
            raise UploadError(
                f"File type '{ext}' not allowed. "
                f"Allowed types: {', '.join(sorted(self.ALLOWED_EXTENSIONS))}"
            )
        return ext

    def _compute_file_hash(self, file_path: Path) -> str:
        """Compute SHA256 hash of file."""
        sha256 = hashlib.sha256()
        with open(file_path, 'rb') as f:
            for chunk in iter(lambda: f.read(65536), b''):
                sha256.update(chunk)
        return sha256.hexdigest()

    def _get_image_dimensions(self, file_path: Path) -> Tuple[int, int, Optional[bool]]:
        """Get image dimensions and alpha-channel presence, honoring EXIF orientation."""
        try:
            from PIL import ImageOps
            from utils.image_ops import has_alpha_channel
            with Image.open(file_path) as img:
                has_alpha = has_alpha_channel(img)
                rotated = ImageOps.exif_transpose(img)
                width, height = rotated.size
            return width, height, has_alpha
        except Exception as e:
            log.warning(f"Failed to get image dimensions for {file_path}: {e}")
            return 0, 0, None

    def _sanitize_svg_bytes(self, file_content: bytes) -> Tuple[bytes, Tuple[int, int]]:
        """Return sanitized SVG bytes plus the document's nominal size.

        An .svg media item is self-contained by invariant, and an upload is the
        one path where arbitrary markup arrives — so it is normalized before it
        is ever written. Doing this pre-write keeps the stored bytes, the content
        hash, and the file size describing the same thing.
        """
        from utils.svg_doc import DEFAULT_SIZE, prepare_text

        try:
            clean, doc = prepare_text(file_content.decode('utf-8-sig'))
            if doc.removed:
                log.info(f"Sanitized uploaded SVG: removed {', '.join(doc.removed)}")
            return clean.encode('utf-8'), (doc.width, doc.height)
        except Exception as e:
            log.warning(f"Failed to sanitize uploaded SVG: {e}")
            return file_content, (DEFAULT_SIZE, DEFAULT_SIZE)

    def _get_video_dimensions(self, file_path: Path) -> Tuple[int, int, Optional[float]]:
        """Get video width, height and length in seconds using ffprobe.

        The length comes from the video stream, or from the container when the
        stream doesn't carry one (common for WebM/MKV).
        """
        import json
        import subprocess
        try:
            result = subprocess.run(
                ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                 '-show_entries', 'stream=width,height,duration:format=duration',
                 '-of', 'json', str(file_path)],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0 and result.stdout.strip():
                probe = json.loads(result.stdout)
                stream = (probe.get('streams') or [{}])[0]
                duration = None
                for raw in (stream.get('duration'), (probe.get('format') or {}).get('duration')):
                    try:
                        duration = float(raw)
                        if duration > 0:
                            break
                        duration = None
                    except (TypeError, ValueError):
                        continue
                return int(stream.get('width') or 0), int(stream.get('height') or 0), duration
        except Exception as e:
            log.warning(f"Failed to get video dimensions for {file_path}: {e}")
        return 0, 0, None

    def _compute_content_hash(self, content: bytes) -> str:
        """Compute SHA256 hash of content bytes."""
        return hashlib.sha256(content).hexdigest()

    async def upload_file(
        self,
        file_content: bytes,
        original_filename: str,
        project_id: Optional[int] = None,
        materialize_asset: bool = True,
    ) -> Tuple[MediaItem, str]:
        """
        Upload a file to the library and create a database record.

        This method:
        1. Validates the file type
        2. Checks if file already exists by hash (deduplication)
        3. Writes to private app staging before managed ingest
        4. Computes dimensions synchronously
        5. Creates MediaItem database record
        6. Signals ingestion worker for background processing

        Args:
            file_content: The file bytes to save
            original_filename: Original name of the uploaded file

        Returns:
            Tuple of (MediaItem, file_path as string)

        Raises:
            UploadError: If file validation or save fails
        """
        # Validate file type
        ext = self.validate_file(original_filename, staged=not materialize_asset)

        # Sanitize SVG before anything hashes or measures the bytes, so the
        # stored file, its hash, and its size all describe the same document.
        svg_size = None
        if ext in self.ALLOWED_VECTOR_EXTENSIONS:
            file_content, svg_size = self._sanitize_svg_bytes(file_content)

        # Media identity is per import/save operation. Byte deduplication happens
        # below Media at StorageObject, so identical uploads still produce
        # distinct provenance-bearing Media identities.
        file_hash = self._compute_content_hash(file_content)

        # Uploads never pass through a watched source. The scanner could import
        # that provisional file as a second Asset before managed ingest wins.
        dest_path = self.get_managed_staging_destination(original_filename)

        try:
            # Write file to disk
            with open(dest_path, 'wb') as f:
                f.write(file_content)

            # Get file stats
            stat_info = os.stat(dest_path)

            # Compute hash
            file_hash = self._compute_file_hash(dest_path)

            # Determine media kind
            is_video = ext in self.ALLOWED_VIDEO_EXTENSIONS
            is_audio = ext in self.ALLOWED_AUDIO_EXTENSIONS
            is_vector = ext in self.ALLOWED_VECTOR_EXTENSIONS
            file_format = ext.lstrip('.')

            # Get dimensions (audio has none)
            duration = None
            audio_sample_rate = None
            audio_channels = None
            audio_bit_depth = None
            audio_bitrate = None
            audio_codec = None
            has_alpha = None
            if is_audio:
                width, height = 0, 0
                # Audio has no visual dimensions but has audio-specific metadata.
                # Extract it inline (same extractor as the scan/ingestion and
                # generation paths) so uploaded audio is a first-class media item
                # with duration + sample rate + channels + codec. Uploads set
                # metadata_status='completed', so the background metadata pass
                # never backfills this — it must happen here.
                try:
                    from media_scanner import get_audio_metadata
                    audio_meta = get_audio_metadata(dest_path)
                    duration = audio_meta.get('duration')
                    audio_sample_rate = audio_meta.get('sample_rate')
                    audio_channels = audio_meta.get('channels')
                    audio_bit_depth = audio_meta.get('bit_depth')
                    audio_bitrate = audio_meta.get('bitrate')
                    audio_codec = audio_meta.get('codec')
                except Exception as e:
                    log.warning(f"Failed to extract audio metadata from upload {dest_path}: {e}")
                has_alpha = False
            elif is_video:
                width, height, duration = self._get_video_dimensions(dest_path)
                has_alpha = False
            elif is_vector:
                # Size came from the sanitize pass above. Uploads set
                # metadata_status='completed', so nothing backfills this later.
                width, height = svg_size
                has_alpha = True
            elif ext in self.ALLOWED_IMAGE_EXTENSIONS:
                width, height, has_alpha = self._get_image_dimensions(dest_path)
            else:
                width, height = 0, 0

            megapixels = (width * height) / 1_000_000

            # Extract raw metadata from external images (ComfyUI, A1111, etc.)
            raw_metadata = None
            extracted_prompt = None
            generation_metadata = None
            if ext in self.ALLOWED_IMAGE_EXTENSIONS:
                try:
                    from exif_extractor import extract_prompt_from_exif, parse_external_metadata
                    raw_metadata, extracted_prompt = extract_prompt_from_exif(dest_path)
                    if raw_metadata:
                        log.info(f"Extracted raw metadata from upload: {len(raw_metadata)} chars")
                        # Parse structured parameters from external metadata
                        parsed = parse_external_metadata(raw_metadata)
                        if parsed:
                            import json as _json
                            generation_metadata = _json.dumps(parsed)
                            log.info(f"Parsed external generation metadata from upload")
                except Exception as e:
                    log.warning(f"Failed to extract metadata from upload {dest_path}: {e}")

            # Create database record
            db = get_database_registry().get_database(self.profile_id)
            async with db.async_session_maker() as session:
                from sqlalchemy import select
                from sqlalchemy.exc import IntegrityError

                media_item = MediaItem(
                    file_path=str(dest_path),
                    file_hash=file_hash,
                    file_size=stat_info.st_size,
                    file_format=file_format,
                    original_filename=original_filename,
                    created_date=datetime.utcfromtimestamp(stat_info.st_ctime),
                    modified_date=datetime.utcfromtimestamp(stat_info.st_mtime),
                    indexed_date=datetime.utcnow(),
                    metadata_status='completed',
                    metadata_processed_at=datetime.utcnow(),
                    metadata_config_version=get_config_version_manager().get_version('metadata'),
                    width=width,
                    height=height,
                    has_alpha=has_alpha,
                    megapixels=megapixels,
                    duration=duration,
                    audio_sample_rate=audio_sample_rate,
                    audio_channels=audio_channels,
                    audio_bit_depth=audio_bit_depth,
                    audio_bitrate=audio_bitrate,
                    audio_codec=audio_codec,
                    raw_metadata=raw_metadata,
                    extracted_prompt=extracted_prompt,
                    generation_metadata=generation_metadata,
                )

                session.add(media_item)
                try:
                    await session.flush()
                    from asset_service import create_asset_from_media
                    from storage_service import stage_managed_media
                    await stage_managed_media(
                        session,
                        media=media_item,
                        profile_id=self.profile_id,
                        remove_source=True,
                    )
                    if materialize_asset:
                        await create_asset_from_media(
                            session,
                            media_id=media_item.id,
                            origin_type="upload",
                        )
                    else:
                        from asset_service import acquire_media_owner
                        await acquire_media_owner(
                            session,
                            media_id=media_item.id,
                            root_kind="upload",
                            root_id=media_item.id,
                            role="provisional",
                            idempotency_key=f"upload:{media_item.id}:provisional",
                        )
                    await session.commit()
                    await session.refresh(media_item)
                    if project_id is not None:
                        await attach_media_to_project(session, project_id, media_item.id)
                        await session.commit()
                    try:
                        from storage_service import cleanup_staged_source
                        await cleanup_staged_source(session, media_id=media_item.id)
                    except Exception as exc:
                        log.warning(f"Deferred upload-source cleanup: {type(exc).__name__}")
                    log.info(f"Created media item {media_item.id} for upload: {dest_path}")
                    # Large uploads get their `screen` delivery variant built in
                    # the background; never blocks or fails the upload.
                    from utils.image_variants import schedule_eager_screen_for_media
                    schedule_eager_screen_for_media(db, [media_item.id])
                except IntegrityError:
                    # File already exists - fetch existing record
                    await session.rollback()
                    result = await session.execute(
                        select(MediaItem).where(MediaItem.file_path == str(dest_path))
                        .order_by(MediaItem.id.desc()).limit(1)
                    )
                    media_item = result.scalar_one_or_none()
                    if media_item is None:
                        raise UploadError(f"Failed to create or find media item for {dest_path}")
                    if project_id is not None:
                        await attach_media_to_project(session, project_id, media_item.id)
                        await session.commit()

                # Signal ingestion worker for background processing (CLIP, captions, etc.)
                process_pending_event = get_process_pending_event()
                if process_pending_event:
                    process_pending_event.set()

                return media_item, media_item.file_path

        except UploadError:
            raise
        except Exception as e:
            # Clean up file on failure
            if dest_path.exists():
                dest_path.unlink()
            log.error(f"Upload failed for {original_filename}: {e}")
            raise UploadError(f"Upload failed: {e}")

    async def upload_multiple(
        self,
        files: List[Tuple[bytes, str]],
    ) -> List[dict]:
        """
        Upload multiple files to the library.

        Args:
            files: List of (file_content, original_filename) tuples

        Returns:
            List of result dicts with keys:
                - filename: Original filename
                - status: "success" or "error"
                - path: File path (if success)
                - media_id: MediaItem ID (if success)
                - file_hash: File hash (if success)
                - width, height: Dimensions (if success)
                - error: Error message (if error)
        """
        results = []

        for content, filename in files:
            try:
                media_item, path = await self.upload_file(content, filename)
                results.append({
                    "filename": filename,
                    "status": "success",
                    "path": path,
                    "media_id": media_item.id,
                    "file_hash": media_item.file_hash,
                    "width": media_item.width,
                    "height": media_item.height,
                })
            except Exception as e:
                results.append({
                    "filename": filename,
                    "status": "error",
                    "error": str(e),
                })

        return results


# Convenience function for creating service with current profile
def get_upload_service(profile_id: str = None) -> UploadService:
    """Get an UploadService for the given or current profile."""
    return UploadService(profile_id)
