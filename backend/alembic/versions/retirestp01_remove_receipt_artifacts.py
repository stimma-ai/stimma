"""Discard legacy STP transport receipts, including interrupted downloads."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path

from alembic import op
import sqlalchemy as sa

revision = "retirestp01"
down_revision = "elements01"
branch_labels = None
depends_on = None

_RECEIPTS = ".stp-receipts"
_KINDS = "('generation_receipt', 'generation_receipt_file')"


def upgrade():
    bind = op.get_bind()
    profile_dir = Path(bind.engine.url.database).resolve().parent
    data_dir = profile_dir.parent
    # A queued job with an existing result envelope already ran remotely.
    # Keep it out of automatic dispatch when discarding its transfer state.
    guid = bind.scalar(sa.text("SELECT value FROM _meta WHERE key='db_guid'"))
    keys = defaultdict(set)
    jobs = list(bind.execute(sa.text(
        "SELECT id, folder_path, tool_id, status FROM generation_jobs"
    )))
    for job_id, folder, tool_id, status in jobs:
        if not tool_id or not guid:
            continue
        parent = Path(folder)
        if parent.parts[:1] == ("@data",):
            parent = data_dir.joinpath(*parent.parts[1:])
        elif parent.parts[:1] == ("@cache",):
            from app_dirs import get_cache_dir
            parent = get_cache_dir().joinpath(*parent.parts[1:])
        else:
            parent = profile_dir / parent
        candidates = {
            hashlib.sha256(f"{tool_id[:pos]}:job-{guid}-{job_id}".encode()).hexdigest()[:32]
            for pos, char in enumerate(tool_id) if char == ":"
        }
        keys[folder].update(candidates)
        if status == "queued" and any(
            result for key in candidates for result in (parent / _RECEIPTS / key).glob("*/result.json")
        ):
            bind.execute(sa.text(
                "UPDATE generation_jobs SET status='failed', completed_at=CURRENT_TIMESTAMP, "
                "error='Interrupted generation download' WHERE id=:id"
            ), {"id": job_id})

    # Startup removes the trees after all profile migrations commit. Leave a
    # retry marker until the filesystem work finishes, including after a crash.
    # Retain exact historical parents just long enough for startup to clean
    # them. A former generation folder may no longer be a configured Source.
    for locator in bind.scalars(sa.text(
        f"SELECT DISTINCT locator FROM managed_artifacts WHERE artifact_kind IN {_KINDS}"
    )):
        for ancestor in Path(locator).parents:
            if ancestor.parent.name == _RECEIPTS:
                keys[str(ancestor.parent.parent)].add(ancestor.name)
                break
    bind.execute(sa.text("INSERT OR REPLACE INTO _meta (key, value) "
                         "VALUES ('remove_stp_receipts_v1', :parents)"),
                 {"parents": json.dumps({folder: sorted(values) for folder, values in keys.items()})})
    bind.execute(sa.text(f"DELETE FROM managed_artifacts WHERE artifact_kind IN {_KINDS}"))


def downgrade():
    op.execute("DELETE FROM _meta WHERE key='remove_stp_receipts_v1'")
