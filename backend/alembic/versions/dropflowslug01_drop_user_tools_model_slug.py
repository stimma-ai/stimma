"""Drop user_tools.model_slug.

Saved tools and flows used to record the model their ``llm()`` steps ran on.
Flows and run_code no longer call a model, and nothing reads or writes the
column. A native column drop keeps the table's AUTOINCREMENT and indexes.

Revision ID: dropflowslug01
Revises: runtime01
"""
from alembic import op
import sqlalchemy as sa

revision = "dropflowslug01"
down_revision = "runtime01"
branch_labels = None
depends_on = None


def _columns() -> set[str] | None:
    inspector = sa.inspect(op.get_bind())
    if "user_tools" not in inspector.get_table_names():
        return None
    return {column["name"] for column in inspector.get_columns("user_tools")}


def upgrade():
    columns = _columns()
    if columns is not None and "model_slug" in columns:
        op.drop_column("user_tools", "model_slug")


def downgrade():
    columns = _columns()
    if columns is not None and "model_slug" not in columns:
        op.add_column("user_tools", sa.Column("model_slug", sa.String(), nullable=True))
