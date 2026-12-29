"""Runtime turn marks: which chats had a turn under way, so a restart can pick it up.

Revision ID: turnmark01
Revises: mcp03
"""
from alembic import op
import sqlalchemy as sa

revision = "turnmark01"
down_revision = "mcp03"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("runtime_turn_marks"):
        return
    op.create_table(
        "runtime_turn_marks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("chat_id", sa.Integer(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
        sa.Column("opened_at", sa.DateTime(), nullable=False),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column("resumes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stopped_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("chat_id", name="uq_runtime_turn_marks_chat"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_runtime_turn_marks_deleted_at", "runtime_turn_marks", ["deleted_at"])


def downgrade():
    op.drop_table("runtime_turn_marks")
