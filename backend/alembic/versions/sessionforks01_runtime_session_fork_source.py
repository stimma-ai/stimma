"""Runtime session fork_source column for deferred native session forks.

Revision ID: sessionforks01
Revises: scopedchats01

When a chat is branched, a pending_fork RuntimeSession row records the source
vendor session, workspace, and optional message anchor so the first turn in the
branched chat can natively fork the vendor session (or fall back cleanly to
seeding when the provider/binding/history changed).
"""
from alembic import op
import sqlalchemy as sa

revision = "sessionforks01"
down_revision = "scopedchats01"
branch_labels = None
depends_on = None


def upgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("runtime_sessions")}
    if "fork_source" not in existing:
        op.add_column("runtime_sessions", sa.Column("fork_source", sa.Text(), nullable=True))


def downgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("runtime_sessions")}
    if "fork_source" in existing:
        op.drop_column("runtime_sessions", "fork_source")
