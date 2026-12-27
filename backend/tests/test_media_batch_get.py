"""Tests for POST /api/media/batch-get."""

from datetime import datetime, timezone
from httpx import AsyncClient
from sqlalchemy import update

from database import MediaItem
from tests.helpers.media import create_media_item


async def test_batch_get_empty(client: AsyncClient):
    response = await client.post("/api/media/batch-get", json={"media_ids": []})
    assert response.status_code == 200
    assert response.json() == {"items": {}}


async def test_batch_get_returns_matching_and_omits_missing(client: AsyncClient, db_session):
    async with db_session() as session:
        m1 = await create_media_item(session, file_format="mp4")
        m2 = await create_media_item(session, file_format="png")
        m3 = await create_media_item(session, file_format="mp4")
        await session.commit()

    ids = [m1.id, m3.id, 999999, m1.id]
    response = await client.post("/api/media/batch-get", json={"media_ids": ids})
    assert response.status_code == 200
    items = response.json()["items"]
    assert set(items.keys()) == {str(m1.id), str(m3.id)}
    assert items[str(m1.id)]["file_hash"] == m1.file_hash
    assert items[str(m3.id)]["file_hash"] == m3.file_hash
    assert "sidecars" in items[str(m1.id)]
    assert str(m2.id) not in items


async def test_batch_get_respects_trashed_and_deletion_barrier(
    client: AsyncClient, db_session
):
    async with db_session() as session:
        m_trashed = await create_media_item(session, file_format="mp4")
        m_pending = await create_media_item(session, file_format="mp4")
        m_live = await create_media_item(session, file_format="mp4")

        now = datetime.now(timezone.utc)
        await session.execute(
            update(MediaItem).where(MediaItem.id == m_trashed.id).values(deleted_at=now)
        )
        await session.execute(
            update(MediaItem).where(MediaItem.id == m_pending.id).values(deletion_pending_at=now)
        )
        await session.commit()

    # Without include_trashed: only live item returned
    res_default = await client.post(
        "/api/media/batch-get",
        json={"media_ids": [m_trashed.id, m_pending.id, m_live.id], "include_trashed": False},
    )
    assert res_default.status_code == 200
    assert set(res_default.json()["items"].keys()) == {str(m_live.id)}

    # With include_trashed: trashed item included, deletion_pending still excluded
    res_trashed = await client.post(
        "/api/media/batch-get",
        json={"media_ids": [m_trashed.id, m_pending.id, m_live.id], "include_trashed": True},
    )
    assert res_trashed.status_code == 200
    assert set(res_trashed.json()["items"].keys()) == {str(m_trashed.id), str(m_live.id)}
