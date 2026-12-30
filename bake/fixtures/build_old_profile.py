#!/usr/bin/env python3
"""Build a realistic populated old-schema Stimma data directory for bake runs.

Upgrades two profile SQLite databases (default + secondary) only up to a pinned
older Alembic revision well before current head, seeds representative records
and dummy media files, and leaves SQLite WAL mode active so startup always
exercises real migrations, safety snapshots, fsync, and exclusive-lock checks.
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

# Pinned 15+ migrations behind current head so migration machinery always runs
# even on releases that add zero new migrations.
DEFAULT_OLD_REVISION = "collections01"

DEFAULT_MARKERS = (
    {
        "name": "favorite",
        "icon_svg": "heroicons:heart",
        "color": "#ef4444",
    },
    {
        "name": "library",
        "icon_svg": "heroicons:bookmark",
        "color": "#3b82f6",
    },
)


def _build_old_config() -> dict:
    """Return a pinned old-schema config accepted by prior releases and current HEAD.

    Avoid loading the candidate checkout's config.default.yaml: newly added
    top-level sections (such as ``speech``) fail Pydantic's ``extra="forbid"``
    validation when an older release boots before upgrading.
    """
    return {
        "profiles": [
            {
                "id": "default",
                "name": "Default",
                "folders": [],
                "cloud_chat_models": False,
                "markers": [dict(marker) for marker in DEFAULT_MARKERS],
            },
            {
                "id": "bake-secondary",
                "name": "Bake Secondary",
                "folders": [],
                "cloud_chat_models": False,
                "markers": [dict(marker) for marker in DEFAULT_MARKERS],
            },
        ],
        "llms": {
            "agent": {"source": "auto"},
            "agent-fast": {"source": "auto"},
        },
        "clip": {
            "model": "ViT-g-14",
            "pretrained": "laion2b_s12b_b42k",
        },
        "face_detection": {
            "enabled": True,
            "min_confidence": 0.5,
            "max_faces": 10,
            "parallelism": 2,
            "similarity_threshold": 0.65,
        },
        "server": {
            "host": "127.0.0.1",
            "port": 8000,
            "log_level": "INFO",
        },
    }


def seed_profile(backend_dir: Path, profile_dir: Path, profile_id: str, revision: str) -> dict:
    from alembic import command
    from alembic.config import Config as AlembicConfig

    profile_dir.mkdir(parents=True, exist_ok=True)
    db_path = profile_dir / "stimma_v1.db"
    config = AlembicConfig(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(config, revision)

    media_dir = profile_dir / "media" / "bake"
    media_dir.mkdir(parents=True, exist_ok=True)
    # Valid 1x1 PNG bytes so media probes / thumbnails see a real image.
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    sample_file = media_dir / f"{profile_id}-sample.png"
    sample_file.write_bytes(png_bytes)
    file_hash = hashlib.sha256(png_bytes + profile_id.encode("utf-8")).hexdigest()

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    project_name = f"Bake Project ({profile_id})"
    collection_name = f"Bake Collection ({profile_id})"
    chat_name = f"Bake Chat ({profile_id})"
    media_prompt = f"Bake fixture landscape for {profile_id}"

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        if "projects" in tables:
            conn.execute(
                "INSERT INTO projects (name, created_at, updated_at) VALUES (?, ?, ?)",
                (project_name, now, now),
            )

        if "collections" in tables:
            conn.execute(
                "INSERT INTO collections (name, created_at, updated_at) VALUES (?, ?, ?)",
                (collection_name, now, now),
            )

        if "chats" in tables:
            conn.execute(
                "INSERT INTO chats (name, created_at, updated_at) VALUES (?, ?, ?)",
                (chat_name, now, now),
            )

        if "media_items" in tables:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(media_items)")}
            row_data = {
                "file_path": str(sample_file),
                "file_hash": file_hash,
                "file_size": len(png_bytes),
                "file_format": "png",
                "width": 1,
                "height": 1,
                "megapixels": 0.000001,
                "indexed_date": now,
                "generation_prompt": media_prompt,
            }
            insert_cols = [col for col in row_data if col in cols]
            placeholders = ", ".join("?" for _ in insert_cols)
            conn.execute(
                f"INSERT INTO media_items ({', '.join(insert_cols)}) VALUES ({placeholders})",
                tuple(row_data[col] for col in insert_cols),
            )

        conn.commit()
        current_rev = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]

    return {
        "profile_id": profile_id,
        "db_path": str(db_path),
        "seeded_revision": current_rev,
        "project_name": project_name,
        "collection_name": collection_name,
        "chat_name": chat_name,
        "media_prompt": media_prompt,
        "sample_file": str(sample_file),
    }


def build_fixture(data_dir: Path, backend_dir: Path, revision: str = DEFAULT_OLD_REVISION) -> dict:
    import yaml

    data_dir.mkdir(parents=True, exist_ok=True)
    profiles = []
    for profile_id in ("default", "bake-secondary"):
        profiles.append(seed_profile(backend_dir, data_dir / profile_id, profile_id, revision))

    cfg = _build_old_config()
    (data_dir / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    manifest = {
        "schema": 1,
        "revision": revision,
        "data_dir": str(data_dir),
        "profiles": profiles,
    }
    (data_dir / "bake-fixture-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a populated old-schema Stimma data dir.")
    parser.add_argument("--data-dir", required=True, help="Target STIMMA_DATA_DIR to populate")
    parser.add_argument("--revision", default=DEFAULT_OLD_REVISION, help="Pinned older Alembic revision")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    backend_dir = repo_root / "backend"
    sys.path.insert(0, str(backend_dir))
    manifest = build_fixture(Path(args.data_dir).resolve(), backend_dir, args.revision)
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
