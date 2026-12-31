"""Record which edit stack made each version.

An Asset can hold several image editor stacks, one per version they were
started on, so a version has to say which stack it came from. Until now an
Asset had one stack: its editor-made versions are the ones saved from that
stack's base.

An autosave another version was made from becomes one like any other, so the
edits in it can be reached.

Revision ID: editstack01
Revises: speech01
"""
from alembic import op
import sqlalchemy as sa

revision = "editstack01"
down_revision = "speech01"
branch_labels = None
depends_on = None


def upgrade():
    # A database built from the current models already has the column.
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("asset_revisions")}
    if "working_document_id" not in columns:
        op.add_column("asset_revisions", sa.Column("working_document_id", sa.Integer(), nullable=True))
    op.execute(
        """
        UPDATE asset_revisions SET working_document_id = (
            SELECT w.id FROM working_documents w
            WHERE w.asset_id = asset_revisions.asset_id
              AND w.editor_type = 'image-stack'
              AND w.deleted_at IS NULL
              AND w.base_revision_id = asset_revisions.parent_revision_id
            ORDER BY w.id LIMIT 1
        )
        WHERE working_document_id IS NULL
          AND parent_revision_id IS NOT NULL
          AND (autosave = 1 OR primary_media_id IN (
              SELECT id FROM media_items WHERE tool_id = 'builtin:stimma:image-editor'
          ))
        """
    )
    op.execute(
        """
        UPDATE asset_revisions SET autosave = 0, note = 'Image editor save'
        WHERE autosave = 1 AND deleted_at IS NULL AND id IN (
            SELECT parent_revision_id FROM asset_revisions
            WHERE parent_revision_id IS NOT NULL AND deleted_at IS NULL
        )
        """
    )


def downgrade():
    op.drop_column("asset_revisions", "working_document_id")
