"""The dead user_tools.model_slug column goes; saved tools and their ids stay."""
from alembic import command
from sqlalchemy import create_engine, inspect, text

from utils.migrations import get_alembic_config


def test_dropping_the_flow_model_column_keeps_saved_tools(tmp_path):
    database = tmp_path / "stimma_v1.db"
    config = get_alembic_config(str(database))
    command.upgrade(config, "runtime01")
    engine = create_engine(f"sqlite:///{database}")
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO user_tools (id, name, program_text, model_slug, created_at, updated_at) "
            "VALUES (7, 'Saved', 'x = 1', 'cloud:some-model', '2026-01-01', '2026-01-01')"))

    command.upgrade(config, "dropflowslug01")
    assert "model_slug" not in {c["name"] for c in inspect(engine).get_columns("user_tools")}
    with engine.begin() as conn:
        assert conn.execute(text("SELECT id, name, program_text FROM user_tools")).all() == [(7, "Saved", "x = 1")]
        # AUTOINCREMENT survives: a new tool never reuses a saved one's id.
        conn.execute(text("DELETE FROM user_tools WHERE id = 7"))
        conn.execute(text("INSERT INTO user_tools (name, program_text, created_at, updated_at) "
                          "VALUES ('Next', 'y = 2', '2026-01-02', '2026-01-02')"))
        assert conn.execute(text("SELECT id FROM user_tools")).scalar_one() == 8

    command.downgrade(config, "runtime01")
    assert "model_slug" in {c["name"] for c in inspect(engine).get_columns("user_tools")}
    engine.dispose()
