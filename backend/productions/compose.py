"""One video from several clips the person picked: a program with a shot for each, in their order."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from database import MediaItem
from productions import bundle as B

STILL_SECONDS = 3.0
MAX_CLIPS = 200
# Small clips are shown in a frame at least this large on its short side, so the words over them are sharp.
LEAST_SIDE = 720


def _shape(take: dict[str, Any]) -> str:
    ratio = take["width"] / take["height"]
    return "wide" if ratio > 1.1 else "tall" if ratio < 0.9 else "square"


async def compose_bundle(session: AsyncSession, media_ids: list[int]) -> dict[str, Any]:
    """The stored form of a video that plays ``media_ids`` one after another.

    The frame is the shape most clips have (stills count when there is no clip). Raises ``ValueError`` when one of
    them is neither a clip nor a still.
    """
    ids = list(dict.fromkeys(int(i) for i in media_ids))
    if not ids or len(ids) > MAX_CLIPS:
        raise ValueError(f"Pick between 1 and {MAX_CLIPS} clips.")
    slots: dict[str, Any] = {}
    lines: list[str] = []
    for n, media_id in enumerate(ids, 1):
        media = await session.get(MediaItem, media_id)
        if media is None or media.deleted_at is not None:
            raise ValueError("One of the clips is no longer available.")
        take = await B.take_record(media, take_id="t1", label=None, marks=None, session=session)
        if take["kind"] not in ("clip", "still") or not take["width"] or not take["height"]:
            raise ValueError("A video can be made from videos and pictures.")
        name = f"shot-{n}"
        slots[name] = {"kind": take["kind"], "takes": [take]}
        lines.append(f'    p.shot("{name}", "{name}"' + (f", dur={STILL_SECONDS:g})" if take["kind"] == "still" else ")"))
    takes = [s["takes"][0] for s in slots.values()]
    # The shape most of the clips have; the first of those sets the size.
    clips = [t for t in takes if t["kind"] == "clip"] or takes
    shapes = [_shape(t) for t in clips]
    lead = clips[shapes.index(max(shapes, key=shapes.count))]
    short = min(lead["width"], lead["height"])
    grow = max(1.0, LEAST_SIDE / short)
    meta = B.clip_frame({**lead, "width": round(lead["width"] * grow), "height": round(lead["height"] * grow)})
    return {
        "filename": "video.py",
        "program_source": B.program_head(meta) + "\n".join(lines) + "\n",
        "meta": meta,
        "edits": B.empty_edits(),
        "slots": slots,
    }
