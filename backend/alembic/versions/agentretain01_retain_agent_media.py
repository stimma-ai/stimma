"""Retain implicit inputs by result identity and recover evidenced agent drafts."""
import json

from alembic import op
from sqlalchemy import text

revision = "agentretain01"
down_revision = "retirestp01"
branch_labels = None
depends_on = None


def upgrade():
    db = op.get_bind()
    # The discriminator is written by the import path even when the workspace
    # file has its own generation history. Other lineage remains weak.
    source = """json_extract(CASE WHEN json_valid(m.generation_metadata)
                THEN m.generation_metadata END, '$.source')"""
    implicit = f"{source} = 'agent_v2_tool_input'"
    insert = """INSERT OR IGNORE INTO media_owners
        (media_id, root_kind, root_id, role, created_at)"""
    db.exec_driver_sql(f"""
        CREATE TRIGGER retain_implicit_lineage AFTER INSERT ON media_lineage
        WHEN NEW.relationship_type = 'derived' AND NEW.source_media_id IS NOT NULL
             AND NEW.media_id != NEW.source_media_id
        BEGIN
            SELECT RAISE(ABORT, 'Implicit source is being deleted') FROM media_items m
              WHERE m.id = NEW.source_media_id AND m.deletion_pending_at IS NOT NULL AND {implicit};
            {insert}
            SELECT m.id, 'agent_input_result', CAST(NEW.media_id AS TEXT), 'input', CURRENT_TIMESTAMP
            FROM media_items m WHERE m.id = NEW.source_media_id AND {implicit};
        END
    """)
    db.exec_driver_sql(f"""
        {insert}
        SELECT m.id, 'agent_input_result', CAST(l.media_id AS TEXT), 'input', CURRENT_TIMESTAMP
        FROM media_lineage l JOIN media_items m ON m.id = l.source_media_id
        JOIN media_items result ON result.id = l.media_id
        WHERE l.relationship_type = 'derived' AND l.media_id != m.id AND m.deletion_pending_at IS NULL AND {implicit}
    """)
    # Some older results have the canonical direct source list but no lineage
    # row. Only integer identities in source_inputs qualify (never a basename,
    # hash match, nested ancestor trace, or text scraped from a transcript).
    db.exec_driver_sql(f"""
        {insert}
        SELECT m.id, 'agent_input_result', CAST(r.id AS TEXT), 'input', CURRENT_TIMESTAMP
        FROM media_items r JOIN json_each(CASE WHEN json_valid(r.generation_metadata)
            THEN r.generation_metadata END, '$.source_inputs') input
        JOIN media_items m ON m.id = json_extract(CASE WHEN input.type = 'object'
            THEN input.value END, '$.media_id')
        WHERE json_type(CASE WHEN input.type = 'object' THEN input.value END, '$.media_id') = 'integer'
          AND m.id != r.id AND m.deletion_pending_at IS NULL AND {implicit}
    """)
    from utils.background_tasks import generation_input_media_ids
    implicit_ids = set(db.scalars(text(f"""SELECT m.id FROM media_items m
        WHERE m.deletion_pending_at IS NULL AND {implicit}""")))
    if implicit_ids:
        for job_id, raw in db.exec_driver_sql(
            "SELECT id, parameters FROM generation_jobs WHERE status != 'completed'"
        ):
            try:
                params = json.loads(raw or "{}")
            except (ValueError, TypeError):
                continue
            if isinstance(params, dict) and not params.get("_scrubbed"):
                for mid in implicit_ids.intersection(generation_input_media_ids(params, include_inspiration=False)):
                    db.exec_driver_sql(f"{insert} VALUES (?, 'agent_input_job', ?, 'input', CURRENT_TIMESTAMP)",
                                       (mid, str(job_id)))

    # Recover a draft only from a direct row link or a typed create tool's
    # structured return in the same chat. A prior retention edge (including a
    # retired one) may represent a deliberate promotion/release.
    db.exec_driver_sql(f"""
        WITH evidence AS (
            SELECT m.id AS media_id, c.chat_id FROM media_items m
              JOIN chat_items c ON c.id = m.chat_item_id
            UNION
            SELECT m.id, r.chat_id FROM chat_items r
              JOIN chat_items c ON c.chat_id = r.chat_id AND c.tool_call_id = r.tool_call_id
              JOIN media_items m ON m.id = json_extract(CASE WHEN json_valid(r.tool_result)
                    THEN r.tool_result END, '$.media_id')
             WHERE r.item_type = 'tool_result' AND c.item_type = 'tool_call'
               AND c.tool_name IN ('create_layout', 'create_svg')
               AND json_type(CASE WHEN json_valid(r.tool_result) THEN r.tool_result END, '$.media_id') = 'integer'
               AND {source} = 'agent_v2_' || c.tool_name
        )
        {insert}
        SELECT m.id, 'chat', CAST(e.chat_id AS TEXT), 'intermediate', CURRENT_TIMESTAMP
        FROM evidence e JOIN chats ON chats.id = e.chat_id JOIN media_items m ON m.id = e.media_id
        WHERE {source} IN ('agent_v2_create_layout', 'agent_v2_create_svg', 'agent_v2_run_code')
          AND m.deletion_pending_at IS NULL AND m.deleted_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM media_owners o WHERE o.media_id = m.id
                          AND o.root_kind = 'chat' AND o.root_id = CAST(e.chat_id AS TEXT))
          AND NOT EXISTS (SELECT 1 FROM asset_revisions a WHERE a.primary_media_id = m.id)
    """)


def downgrade():
    op.execute("DROP TRIGGER IF EXISTS retain_implicit_lineage")
    op.execute("DELETE FROM media_owners WHERE root_kind IN ('agent_input_result','agent_input_job','agent_input_call')")
