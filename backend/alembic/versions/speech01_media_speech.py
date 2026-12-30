"""Speech: what is said in audio and video, with a time for each word.

Media with sound starts out pending, everything else skipped, so an existing
library is worked through like any other background step.

Revision ID: speech01
Revises: turnmark01
"""
from alembic import op
import sqlalchemy as sa

revision = "speech01"
down_revision = "turnmark01"
branch_labels = None
depends_on = None

# What may have sound in it, as file_format spells it.
SOUND = ("mp4", "webm", "mov", "avi", "mkv", "ogg", "mp3", "wav", "flac", "aac", "m4a")


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("media_speech"):
        op.create_table(
            "media_speech",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("media_id", sa.Integer(), sa.ForeignKey("media_items.id", ondelete="CASCADE"), nullable=False),
            sa.Column("outcome", sa.String(), nullable=False),
            sa.Column("text", sa.Text(), nullable=False, server_default=""),
            sa.Column("words", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("language", sa.String(), nullable=True),
            sa.Column("words_from", sa.String(), nullable=False, server_default="sound"),
            sa.Column("engine", sa.String(), nullable=False),
            sa.Column("engine_version", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sqlite_autoincrement=True,
        )
    if "ix_media_speech_media_id" not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("media_speech")}:
        op.create_index("ix_media_speech_media_id", "media_speech", ["media_id"], unique=True)

    have = {c["name"] for c in inspector.get_columns("media_items")}
    if "speech_status" not in have:
        op.add_column("media_items", sa.Column("speech_status", sa.String(), nullable=False, server_default="skipped"))
    # Also when the column is there already: an upgrade cut off right after adding it left everything skipped.
    media = sa.table("media_items", sa.column("speech_status"), sa.column("file_format"))
    op.execute(media.update().where(media.c.speech_status == "skipped", sa.func.lower(media.c.file_format).in_(SOUND))
               .values(speech_status="pending"))
    for name, kind, extra in (
        ("speech_config_version", sa.String(), {}),
        ("speech_processed_at", sa.DateTime(), {}),
        ("speech_error", sa.String(), {}),
        ("speech_retry_count", sa.Integer(), {"server_default": "0"}),
    ):
        if name not in have:
            op.add_column("media_items", sa.Column(name, kind, nullable=not extra, **extra))
    if "ix_media_items_speech_status" not in {i["name"] for i in inspector.get_indexes("media_items")}:
        op.create_index("ix_media_items_speech_status", "media_items", ["speech_status"])


def downgrade():
    op.drop_index("ix_media_items_speech_status", table_name="media_items")
    for name in ("speech_retry_count", "speech_error", "speech_processed_at", "speech_config_version", "speech_status"):
        op.drop_column("media_items", name)
    op.drop_index("ix_media_speech_media_id", table_name="media_speech")
    op.drop_table("media_speech")
