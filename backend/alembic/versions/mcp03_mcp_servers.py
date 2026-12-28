"""MCP servers the agent can use.

Revision ID: mcp03
Revises: agents01
"""

from alembic import op
import sqlalchemy as sa

revision = "mcp03"
down_revision = "agents01"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("mcp_servers"):
        return
    op.create_table(
        "mcp_servers",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("transport", sa.String(), nullable=False),
        sa.Column("url", sa.Text()),
        sa.Column("command_json", sa.Text()),
        sa.Column("connection_id", sa.String(), nullable=False),
        sa.Column("secret_names_json", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("tools_json", sa.Text(), nullable=False),
        sa.Column("permissions_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("deleted_at", sa.DateTime()),
    )


def downgrade():
    op.drop_table("mcp_servers")
