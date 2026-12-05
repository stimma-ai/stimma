"""Scoped chats: chats opened and ended by the code that owns them.

Revision ID: scopedchats01
Revises: dropflowslug01

A scoped chat is an ordinary runtime chat that a screen (the tool screen's
assistant) or backend code opens for a key of its own, and ends when it is
done with it or after an idle time. It is never listed with the user's chats.
"""
from alembic import op
import sqlalchemy as sa

revision = "scopedchats01"
down_revision = "dropflowslug01"
branch_labels = None
depends_on = None

COLUMNS = (
    ("scope_kind", sa.String()),
    ("scope_key", sa.String()),
    ("scope_touched_at", sa.DateTime()),
    ("scope_state", sa.Text()),
)


def upgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("chats")}
    for name, kind in COLUMNS:
        if name not in existing:
            op.add_column("chats", sa.Column(name, kind, nullable=True))
    indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("chats")}
    for name in ("scope_kind", "scope_key"):
        if f"ix_chats_{name}" not in indexes:
            op.create_index(f"ix_chats_{name}", "chats", [name])


def downgrade():
    for name in ("scope_kind", "scope_key"):
        op.drop_index(f"ix_chats_{name}", table_name="chats")
    for name, _kind in reversed(COLUMNS):
        op.drop_column("chats", name)
