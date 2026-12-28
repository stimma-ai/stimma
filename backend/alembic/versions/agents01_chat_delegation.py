"""Persistent child chats and their individual assignments."""
from alembic import op
import sqlalchemy as sa

revision = "agents01"
down_revision = "queuepos01"
branch_labels = None
depends_on = None


def upgrade():
    db = sa.inspect(op.get_bind())
    if "parent_chat_id" not in {c["name"] for c in db.get_columns("chats")}:
        # SQLite supports an inline, nullable reference without rebuilding chats.
        op.execute("ALTER TABLE chats ADD COLUMN parent_chat_id INTEGER REFERENCES chats(id) ON DELETE SET NULL")
        op.create_index("ix_chats_parent_chat_id", "chats", ["parent_chat_id"])
    if not db.has_table("chat_tasks"):
        op.create_table(
            "chat_tasks",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("chat_id", sa.Integer(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
            sa.Column("requester_id", sa.Integer(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
            sa.Column("start_item_id", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("requested_model", sa.String()),
            sa.Column("model_slug", sa.String()),
            sa.Column("pause_id", sa.Integer()),
            sa.Column("result", sa.Text()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime()),
            sa.Column("deleted_at", sa.DateTime()),
            sqlite_autoincrement=True,
        )
        op.create_index("ix_chat_tasks_requester_id", "chat_tasks", ["requester_id"])
        op.create_index("ix_chat_tasks_chat_id", "chat_tasks", ["chat_id"])
        op.create_index("uq_chat_active_task", "chat_tasks", ["chat_id"], unique=True,
                        sqlite_where=sa.text("finished_at IS NULL AND deleted_at IS NULL"))


def downgrade():
    op.drop_table("chat_tasks")
    op.drop_index("ix_chats_parent_chat_id", table_name="chats")
    op.drop_column("chats", "parent_chat_id")
