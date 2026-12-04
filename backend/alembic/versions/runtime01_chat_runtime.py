"""Chat runtime: jobs, pauses, inputs and vendor sessions.

Revision ID: runtime01
Revises: agentretain01

The chat runtime runs agent turns through a vendor's harness (Claude Code
first). It owns every long or side-effecting tool call and its result
receipt (runtime_jobs), each generation those calls submit (runtime_intents),
the chat's waits on the user (runtime_pauses), a durable input queue per chat
(runtime_inputs) and the harness sessions it can resume (runtime_sessions).
"""
from alembic import op
import sqlalchemy as sa

revision = "runtime01"
down_revision = "agentretain01"
branch_labels = None
depends_on = None


def _chat():
    return sa.Column("chat_id", sa.Integer(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False)


def upgrade():
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "runtime_jobs" not in existing:
        op.create_table(
            "runtime_jobs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            _chat(),
            sa.Column("generation", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tool_use_id", sa.String(), nullable=True),
            sa.Column("tool_name", sa.String(), nullable=False),
            sa.Column("args_hash", sa.String(), nullable=False),
            sa.Column("intent_id", sa.String(), nullable=False, unique=True),
            sa.Column("state", sa.String(), nullable=False, server_default="admitted"),
            sa.Column("decision", sa.String(), nullable=False, server_default="none"),
            sa.Column("bg_id", sa.String(), nullable=True),
            sa.Column("args_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("receipt", sa.Text(), nullable=True),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("settled_at", sa.DateTime(), nullable=True),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sqlite_autoincrement=True,
        )
        for column in ("chat_id", "tool_use_id", "state", "deleted_at"):
            op.create_index(f"ix_runtime_jobs_{column}", "runtime_jobs", [column])
    if "runtime_intents" not in existing:
        op.create_table(
            "runtime_intents",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            _chat(),
            sa.Column("job_id", sa.Integer(), sa.ForeignKey("runtime_jobs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("intent_id", sa.String(), nullable=False, unique=True),
            sa.Column("generation_job_id", sa.Integer(), nullable=True),
            sa.Column("state", sa.String(), nullable=False, server_default="submitting"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("settled_at", sa.DateTime(), nullable=True),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sqlite_autoincrement=True,
        )
        for column in ("chat_id", "job_id", "generation_job_id", "state", "deleted_at"):
            op.create_index(f"ix_runtime_intents_{column}", "runtime_intents", [column])
    if "runtime_pauses" not in existing:
        op.create_table(
            "runtime_pauses",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            _chat(),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("tool_use_id", sa.String(), nullable=False),
            sa.Column("tool_name", sa.String(), nullable=False),
            sa.Column("args_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("args_hash", sa.String(), nullable=False),
            sa.Column("state", sa.String(), nullable=False, server_default="open"),
            sa.Column("answer", sa.Text(), nullable=True),
            sa.Column("job_id", sa.Integer(), sa.ForeignKey("runtime_jobs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("claimed_at", sa.DateTime(), nullable=True),
            sa.Column("resolved_at", sa.DateTime(), nullable=True),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sqlite_autoincrement=True,
        )
        for column in ("chat_id", "state", "deleted_at"):
            op.create_index(f"ix_runtime_pauses_{column}", "runtime_pauses", [column])
    if "runtime_inputs" not in existing:
        op.create_table(
            "runtime_inputs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            _chat(),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("input_uid", sa.String(), nullable=False),
            sa.Column("payload", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("state", sa.String(), nullable=False, server_default="queued"),
            sa.Column("generation", sa.Integer(), nullable=True),
            sa.Column("source_item_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("consumed_at", sa.DateTime(), nullable=True),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("chat_id", "input_uid", name="uq_runtime_inputs_chat_uid"),
            sqlite_autoincrement=True,
        )
        for column in ("chat_id", "state", "deleted_at"):
            op.create_index(f"ix_runtime_inputs_{column}", "runtime_inputs", [column])
    if "runtime_sessions" not in existing:
        op.create_table(
            "runtime_sessions",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            _chat(),
            sa.Column("driver", sa.String(), nullable=False),
            sa.Column("model", sa.String(), nullable=True),
            sa.Column("vendor_session_id", sa.String(), nullable=True),
            sa.Column("transcript_files", sa.Text(), nullable=True),
            sa.Column("binding", sa.String(), nullable=True),
            sa.Column("transcript_revision", sa.String(), nullable=True),
            sa.Column("persist", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("token_hash", sa.String(), nullable=True),
            sa.Column("context_version_sent", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_anchor", sa.String(), nullable=True),
            sa.Column("state", sa.String(), nullable=False, server_default="active"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sqlite_autoincrement=True,
        )
        for column in ("chat_id", "deleted_at"):
            op.create_index(f"ix_runtime_sessions_{column}", "runtime_sessions", [column])


def downgrade():
    for table in ("runtime_sessions", "runtime_inputs", "runtime_pauses", "runtime_intents", "runtime_jobs"):
        op.drop_table(table)
