"""Storing face detection results.

Two processes detect faces in library media: the background worker, and the app
when an agent asks for faces the worker hasn't reached. Whichever finishes first
wins, so face ids already handed out stay valid.
"""

from datetime import datetime
from typing import Any, Mapping, Sequence

from sqlalchemy import and_, delete, not_, update

from database import Face, MediaItem


def needs_faces(media_id: int, version: str):
    """The media, unless it already has results for this config version."""
    return and_(
        MediaItem.id == media_id,
        not_(and_(
            MediaItem.face_detection_status == "completed",
            MediaItem.face_detection_config_version.is_not(None),
            MediaItem.face_detection_config_version == version,
        )),
    )


async def store_faces(
    session_maker, media_id: int, faces: Sequence[Mapping[str, Any]], version: str
) -> bool:
    """Replace the media's faces and mark detection completed, in one transaction.

    Returns False, storing nothing, when the media is gone or already has
    results for this config version.
    """
    async with session_maker() as session:
        # The update comes first: it takes SQLite's write lock, so the check
        # and the writes below can't interleave with the other process.
        claimed = await session.execute(
            update(MediaItem)
            .where(needs_faces(media_id, version))
            .values(
                face_detection_status="completed",
                face_detection_config_version=version,
                face_detection_processed_at=datetime.utcnow(),
                face_detection_error=None,
            )
            .execution_options(synchronize_session=False)
        )
        if not claimed.rowcount:
            await session.rollback()
            return False
        await session.execute(delete(Face).where(Face.media_id == media_id))
        for data in faces:
            bbox = data["bbox"]
            face = Face(
                media_id=media_id,
                bbox_x=float(bbox["x"]), bbox_y=float(bbox["y"]),
                bbox_width=float(bbox["width"]), bbox_height=float(bbox["height"]),
                confidence=float(data["confidence"]),
                landmarks=data.get("landmarks"),
            )
            if data.get("embedding") is not None:
                face.set_embedding(data["embedding"])
            session.add(face)
        await session.commit()
        return True
