"""Regression proof for upgrading a populated pre-retirement profile."""
import hashlib
import json
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from database import GenerationJob, ManagedArtifact
from providers.transfer_cache import cleanup_at_startup, retire_legacy_receipts
from utils.migrations import get_alembic_config


@pytest.mark.asyncio
async def test_retire_receipts_and_clear_only_transfer_scratch(tmp_path, monkeypatch):
    data, cache = tmp_path / "data", tmp_path / "cache"
    monkeypatch.setenv("STIMMA_DATA_DIR", str(data))
    monkeypatch.setenv("STIMMA_CACHE_DIR", str(cache))
    profile_dir = data / "default"
    profile_dir.mkdir(parents=True)
    staging = profile_dir / "staging/generated"
    database = profile_dir / "stimma_v1.db"
    config = get_alembic_config(str(database))
    command.upgrade(config, "elements01")
    obj = profile_dir / "objects" / "kept"
    obj.parent.mkdir()
    obj.write_bytes(b"durable sidecar")
    key = hashlib.sha256(b"cloud:provider:job-guid-1").hexdigest()[:32]
    receipt = staging / ".stp-receipts" / key / ("a" * 64)
    receipt.mkdir(parents=True)
    (receipt / "result.json").write_text("{}")
    short_key = hashlib.sha256(b"cloud:job-guid-1").hexdigest()[:32]
    other_prefix = staging / ".stp-receipts" / short_key / ("c" * 64)
    other_prefix.mkdir(parents=True)
    (other_prefix / "result.json").write_text("{}")
    (receipt / "render_0.png").write_bytes(b"interrupted")
    (receipt / "state_0_0.bin").symlink_to(obj)
    external = tmp_path / "source"
    external.mkdir()
    (external / ".stp-receipts").symlink_to(obj.parent, target_is_directory=True)
    historical = tmp_path / "removed-source" / ".stp-receipts" / key / ("b" * 64)
    historical.mkdir(parents=True)
    (historical / "hashes.json").write_text("{}")
    (historical / "render_0.png").write_bytes(b"render")
    (historical / "user-notes.txt").write_text("mine")
    foreign = historical.parent.parent / ("f" * 32) / ("e" * 64)
    foreign.mkdir(parents=True)
    (foreign / "render_0.png").write_bytes(b"other install")
    for name in ("provider-assets", "generation-transfers", "models"):
        (cache / name).mkdir(parents=True)
        (cache / name / "data").touch()

    (cache / "uploads").symlink_to(historical.parents[2], target_is_directory=True)

    engine = create_engine(f"sqlite:///{database}")
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO _meta(key,value) VALUES ('db_guid','guid')"))
        for job_id in (1, 2):
            conn.execute(GenerationJob.__table__.insert().values(
                id=job_id, status="queued", generator_type="cloud", generator_name="cloud",
                model_name="m", parameters="{}", tool_id="cloud:provider:t", folder_path=str(staging),
            ))
        conn.execute(ManagedArtifact.__table__.insert().values(
            owner_kind="media", owner_id="1", artifact_kind="generation_receipt_file",
            locator=str(historical / "render_0.png")))
        for kind in ("generation_receipt", "generation_receipt_file", "ingest_source"):
            conn.execute(ManagedArtifact.__table__.insert().values(
                owner_kind="media", owner_id="1", artifact_kind=kind, locator=str(receipt)))
    command.upgrade(config, "head")
    with engine.connect() as conn:
        pending = json.loads(conn.scalar(text("SELECT value FROM _meta WHERE key='remove_stp_receipts_v1'")))
        assert {key, short_key} <= set(pending["@data/default/staging/generated"])
        assert conn.execute(text("SELECT status FROM generation_jobs ORDER BY id")).scalars().all() == ["failed", "queued"]
        assert conn.execute(text("SELECT artifact_kind FROM managed_artifacts")).scalars().all() == ["ingest_source"]
    engine.dispose()

    async_engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    db = SimpleNamespace(async_session_maker=async_sessionmaker(async_engine))
    registry = SimpleNamespace(get_database=lambda _: db)
    settings = SimpleNamespace(
        profiles=[SimpleNamespace(id="default", folders=[SimpleNamespace(path=external)], legacy_managed_roots=[])],
        get_upload_directory=lambda: str(data / "uploads"),
    )
    try:
        cleanup_at_startup()
        from providers import transfer_cache
        discard = transfer_cache._discard_external_receipts

        def simulate_read_only_source(path, keys):
            if path == historical.parent.parent:
                raise PermissionError("read-only source")
            discard(path, keys)

        with monkeypatch.context() as patch:
            patch.setattr(transfer_cache, "_discard_external_receipts", simulate_read_only_source)
            await retire_legacy_receipts(settings, registry)
        assert (external / ".stp-receipts").is_symlink()
        await retire_legacy_receipts(settings, registry)
        assert not (staging / ".stp-receipts").exists()
        assert (external / ".stp-receipts").is_symlink()
        assert not (historical / "render_0.png").exists()
        assert not (historical / "hashes.json").exists()
        assert (historical / "user-notes.txt").read_text() == "mine"
        assert obj.read_bytes() == b"durable sidecar"
        assert (foreign / "render_0.png").read_bytes() == b"other install"
        assert set(cache.iterdir()) == {cache / "models", cache / "uploads"}
        async with async_engine.connect() as conn:
            assert not (await conn.execute(text("SELECT 1 FROM _meta WHERE key='remove_stp_receipts_v1'"))).first()
        await retire_legacy_receipts(settings, registry)
    finally:
        await async_engine.dispose()

def test_locked_scratch_does_not_block_other_cleanup(tmp_path, monkeypatch):
    from providers import transfer_cache

    monkeypatch.setenv("STIMMA_CACHE_DIR", str(tmp_path))
    locked = tmp_path / "generation-transfers"
    locked.mkdir()
    other = tmp_path / "provider-assets"
    other.mkdir()
    discard = transfer_cache._discard

    def simulate_lock(path):
        if path == locked:
            raise PermissionError("locked")
        discard(path)

    with monkeypatch.context() as patch:
        patch.setattr(transfer_cache, "_discard", simulate_lock)
        cleanup_at_startup()
    assert locked.exists()
    assert not other.exists()
    cleanup_at_startup()
    assert not locked.exists()

def test_symlink_loop_is_ineligible_for_private_cleanup(tmp_path, monkeypatch):
    from providers.transfer_cache import private_receipt_parent

    monkeypatch.setenv("STIMMA_CACHE_DIR", str(tmp_path))
    uploads = tmp_path / "uploads"
    uploads.symlink_to(uploads)
    assert not private_receipt_parent(uploads)
