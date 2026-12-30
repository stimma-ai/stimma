"""Exercise the migrated schema: ORM create_all can hide lost AUTOINCREMENT."""
from datetime import datetime

from alembic import command
import pytest
from sqlalchemy import MetaData, Table, create_engine, inspect

from database import (
    Base, CachedProviderTool, Chat, ChatItem, DeleteOperation, DeleteOperationItem,
    GenerationJob, MediaItem, Preset,
)
from utils.migrations import get_alembic_config

# Indexes created by migrations after the identity repair.
ADDED_LATER = {"idx_chat_items_chat_id", "idx_chat_items_chat_type", "ix_media_items_speech_status"}
# These columns were deliberately removed by retirevlm01; all other fields,
# indexes, identities, and references must survive the full migration chain.
RETIRED_MEDIA_COLUMNS = {
    "keywords", "vlm_caption", "vlm_caption_config_version", "vlm_caption_status",
    "vlm_caption_processed_at", "vlm_caption_error", "vlm_caption_retry_count",
    "vlm_extract_config_version", "vlm_extract_status", "vlm_extract_processed_at",
    "vlm_extract_error", "vlm_extract_retry_count", "llm_keywords_config_version",
    "llm_keywords_status", "llm_keywords_processed_at", "llm_keywords_error",
    "llm_keywords_retry_count",
}


def test_migrations_preserve_non_reusable_ids(tmp_path):
    path = tmp_path / "identity.db"
    command.upgrade(get_alembic_config(str(path)), "head")
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as connection:
            missing = []
            for table in Base.metadata.tables.values():
                if not table.dialect_options["sqlite"]["autoincrement"]:
                    continue
                schema = connection.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE name=?", (table.name,)
                ).scalar()
                if schema and "AUTOINCREMENT" not in schema.upper():
                    missing.append(table.name)
            assert not missing, f"Migrations removed AUTOINCREMENT from: {missing}"

            for table, values in (
                (MediaItem.__table__, dict(
                    file_path="generated.png", file_hash="new-content", file_size=100,
                    file_format="png", width=64, height=64, megapixels=0.004,
                )),
                (GenerationJob.__table__, dict(
                    status="queued", generator_type="test", generator_name="test",
                    model_name="test", parameters="{}", folder_path="staging",
                )),
            ):
                first = connection.execute(table.insert().values(**values)).inserted_primary_key[0]
                connection.execute(table.delete().where(table.c.id == first))
                second = connection.execute(table.insert().values(**values)).inserted_primary_key[0]
                assert second > first, f"{table.name} recycled a deleted identity"
    finally:
        engine.dispose()


@pytest.mark.parametrize("already_autoincrement", [False, True])
def test_identity_repair_preserves_existing_data_and_high_water(tmp_path, already_autoincrement):
    path = tmp_path / "existing.db"
    config = get_alembic_config(str(path))
    engine = create_engine(f"sqlite:///{path}")
    if already_autoincrement:
        Base.metadata.create_all(engine)
        command.stamp(config, "sv01")
    else:
        command.upgrade(config, "sv01")
    tables = (MediaItem, GenerationJob, ChatItem, Preset, CachedProviderTool)
    values = dict(
        file_path="generated.png", file_hash="retained-content", file_size=100,
        file_format="png", width=64, height=64, megapixels=0.004,
    )
    try:
        with engine.begin() as connection:
            connection.execute(Preset.__table__.insert().values(id=3, name="Saved", tool_id="test:tool"))
            # The table as it was at this revision, without the columns added since.
            media_then = Table("media_items", MetaData(), autoload_with=connection)
            connection.execute(media_then.insert().values(id=7, preset_id=3, indexed_date=datetime(2026, 1, 1), **values))
            connection.execute(GenerationJob.__table__.insert().values(
                id=11, result_media_id=7, preset_id=3, status="completed", generator_type="test",
                generator_name="test", model_name="test", parameters="{}", folder_path="staging",
            ))
            connection.execute(Chat.__table__.insert().values(id=17, name="Chat"))
            connection.execute(ChatItem.__table__.insert().values(
                id=19, chat_id=17, media_id=7, item_type="generated_media",
            ))
            connection.execute(CachedProviderTool.__table__.insert().values(
                id=23, full_tool_id="test:tool", tool_id="tool", provider_id="test", name="Tool",
            ))
            operation_id = connection.execute(DeleteOperation.__table__.insert().values(
                kind="asset", profile_id="default", status="completed",
            )).inserted_primary_key[0]
            connection.execute(DeleteOperationItem.__table__.insert().values(
                operation_id=operation_id, media_id=999, state="done",
            ))
            # A deleted high ID must remain reserved even when no row holds it.
            if already_autoincrement:
                connection.execute(MediaItem.__table__.insert().values(id=1000, **values))
                connection.exec_driver_sql("DELETE FROM media_items WHERE id=1000")
            connection.exec_driver_sql("CREATE TABLE identity_audit (media_id INTEGER)")
            connection.exec_driver_sql("""
                CREATE TRIGGER audit_media_identity AFTER INSERT ON media_items
                BEGIN INSERT INTO identity_audit VALUES (NEW.id); END
            """)
            rows_before = {
                model.__tablename__: connection.exec_driver_sql(
                    f'SELECT * FROM "{model.__tablename__}" ORDER BY id'
                ).mappings().all()
                for model in tables
            }
            inspector = inspect(connection)
            indexes_before = {model.__tablename__: inspector.get_indexes(model.__tablename__) for model in tables}
            fks_before = {model.__tablename__: inspector.get_foreign_keys(model.__tablename__) for model in tables}

        command.upgrade(config, "head")
        with engine.begin() as connection:
            inspector = inspect(connection)
            for model in tables:
                name = model.__tablename__
                rows_after = connection.exec_driver_sql(f'SELECT * FROM "{name}" ORDER BY id').mappings().all()
                # All retained fields and rows must keep exactly the same value.
                retired = RETIRED_MEDIA_COLUMNS if name == "media_items" else set()
                assert len(rows_after) == len(rows_before[name])
                for before, after_row in zip(rows_before[name], rows_after):
                    retained = {key: value for key, value in before.items() if key not in retired}
                    assert {key: after_row[key] for key in retained} == retained
                # Only indexes for explicitly retired columns may disappear.
                after = [i for i in inspector.get_indexes(name) if i["name"] not in ADDED_LATER]
                assert after == [
                    i for i in indexes_before[name]
                    if i["name"] not in ADDED_LATER and not set(i["column_names"]) & retired
                ]
                by_columns = lambda fk: tuple(fk["constrained_columns"])
                assert sorted(inspector.get_foreign_keys(name), key=by_columns) == sorted(fks_before[name], key=by_columns)
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            media_id = connection.execute(MediaItem.__table__.insert().values(**values)).inserted_primary_key[0]
            assert media_id > (1000 if already_autoincrement else 999)
            assert connection.exec_driver_sql("SELECT media_id FROM identity_audit").scalar_one() == media_id
    finally:
        engine.dispose()
