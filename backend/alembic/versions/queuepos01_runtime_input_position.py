"""Runtime input position column for persisted user-reorderable chat queue.

Revision ID: queuepos01
Revises: sessionforks01

Queued follow-up messages persist as RuntimeInput rows (kind="followup").
The optional position column lets users reorder queued items without
rewriting primary keys; NULL falls back to id ordering.
"""
from alembic import op
import sqlalchemy as sa

revision = "queuepos01"
down_revision = "sessionforks01"
branch_labels = None
depends_on = None


def upgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("runtime_inputs")}
    if "position" not in existing:
        op.add_column("runtime_inputs", sa.Column("position", sa.Integer(), nullable=True))


def downgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("runtime_inputs")}
    if "position" in existing:
        op.drop_column("runtime_inputs", "position")
