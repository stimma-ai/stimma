import hashlib
import io
import json
import os
import sqlite3
import threading
import time
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import piexif
import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from rich.console import Console

import prompt_history_rewrite
from metadata_embed import build_jpeg_exif
from prompt_history_rewrite import (
    ReplacementPlan,
    RewriteError,
    Rule,
    rewrite_database,
    rewrite_jpeg_bytes,
    rewrite_png_bytes,
    run_rewrite,
    scan_database,
)


def _quiet_console() -> Console:
    return Console(file=io.StringIO(), force_terminal=False)


def _make_png(path: Path, prompt: str) -> bytes:
    metadata = PngInfo()
    metadata.add_text("parameters", f"{prompt}\nSteps: 20")
    metadata.add_text("Comment", f"{prompt} compressed note", zip=True)
    metadata.add_itxt(
        "stimma",
        json.dumps({"parameters": {"prompt": prompt}}, separators=(",", ":")),
        zip=True,
    )
    exif = build_jpeg_exif(
        f"{prompt}\nSteps: 20",
        {"source": "stimma", "version": 1, "parameters": {"prompt": prompt}},
    )
    image = Image.new("RGB", (3, 2), (12, 34, 56))
    image.save(path, pnginfo=metadata, exif=exif)
    return path.read_bytes()


def _make_lineage_png(path: Path, source_hash: str) -> bytes:
    metadata = PngInfo()
    metadata.add_text(
        "stimma",
        json.dumps(
            {"parameters": {"prompt": "ordinary descendant", "image": f"sha256:{source_hash}"}},
            separators=(",", ":"),
        ),
    )
    Image.new("RGB", (2, 2), (77, 88, 99)).save(path, pnginfo=metadata)
    return path.read_bytes()


def _jpeg_scan_data(data: bytes) -> bytes:
    offset = 2
    while offset < len(data):
        assert data[offset] == 0xFF
        start = offset
        while data[offset] == 0xFF:
            offset += 1
        marker = data[offset]
        offset += 1
        if marker == 0xDA:
            return data[start:]
        if marker in {0x01, *range(0xD0, 0xDA)}:
            continue
        length = int.from_bytes(data[offset:offset + 2], "big")
        offset += length
    raise AssertionError("JPEG has no scan")


def test_replacement_plan_is_simultaneous_and_longest_first():
    plan = ReplacementPlan([Rule("cat", "dog"), Rule("catalog", "index")])

    assert plan.replace("catalog cat")[0] == "index dog"


def test_replacement_plan_rejects_reintroduced_search_term():
    with pytest.raises(RewriteError, match="replacement contains a search term"):
        ReplacementPlan([Rule("private", "still-private")])


def test_rewrite_database_updates_all_text_cells_and_vacuums(tmp_path):
    database = tmp_path / "state.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, prompt TEXT, payload TEXT, raw BLOB)")
        connection.execute(
            "INSERT INTO events(prompt, payload, raw) VALUES (?, ?, ?)",
            ("private prompt", '{"lineage":"private ancestor"}', b"private binary"),
        )
    plan = ReplacementPlan([Rule("private", "clean")])

    dry_run = scan_database(database, plan)
    assert dry_run.occurrences == 3
    before_bytes = database.read_bytes()
    wal_path = Path(f"{database}-wal")
    if wal_path.exists():
        before_bytes += wal_path.read_bytes()
    assert b"private" in before_bytes

    result = rewrite_database(database, plan)

    assert result.occurrences == 3
    assert not Path(f"{database}-wal").exists()
    assert not Path(f"{database}-shm").exists()
    with closing(sqlite3.connect(database)) as connection, connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        row = connection.execute("SELECT prompt, payload, raw FROM events").fetchone()
    assert row == ("clean prompt", '{"lineage":"clean ancestor"}', b"clean binary")
    assert scan_database(database, plan).occurrences == 0
    assert b"private" not in database.read_bytes()

def test_rewrite_database_merges_colliding_tags_and_markers(tmp_path):
    database = tmp_path / "stimma_v1.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE tags (id INTEGER PRIMARY KEY, tag_text TEXT NOT NULL UNIQUE);
            CREATE TABLE media_tags (
                media_id INTEGER NOT NULL, tag_id INTEGER NOT NULL,
                PRIMARY KEY (media_id, tag_id)
            );
            CREATE TABLE asset_tags (
                id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL,
                tag_id INTEGER NOT NULL, deleted_at DATETIME
            );
            CREATE UNIQUE INDEX asset_tags_live
                ON asset_tags(asset_id, tag_id) WHERE deleted_at IS NULL;
            CREATE TABLE markers (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
            CREATE TABLE media_markers (
                media_id INTEGER NOT NULL, marker_id INTEGER NOT NULL,
                source TEXT, PRIMARY KEY (media_id, marker_id)
            );
            CREATE TABLE asset_markers (
                id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL,
                marker_id INTEGER NOT NULL, deleted_at DATETIME
            );
            CREATE UNIQUE INDEX asset_markers_live
                ON asset_markers(asset_id, marker_id) WHERE deleted_at IS NULL;

            INSERT INTO tags VALUES (1, 'private tag'), (2, 'clean tag');
            INSERT INTO media_tags VALUES (10, 1), (10, 2), (11, 1);
            INSERT INTO asset_tags VALUES (1, 20, 1, NULL), (2, 20, 2, NULL);
            INSERT INTO markers VALUES (1, 'private marker'), (2, 'clean marker');
            INSERT INTO media_markers VALUES (10, 1, 'manual'), (10, 2, 'manual');
            INSERT INTO asset_markers VALUES (1, 20, 1, NULL), (2, 20, 2, NULL);
            """
        )

    result = rewrite_database(
        database, ReplacementPlan([Rule("private", "clean")])
    )

    assert result.occurrences == 2
    with closing(sqlite3.connect(database)) as connection, connection:
        assert connection.execute("SELECT id, tag_text FROM tags").fetchall() == [
            (2, "clean tag")
        ]
        assert connection.execute(
            "SELECT media_id, tag_id FROM media_tags ORDER BY media_id"
        ).fetchall() == [(10, 2), (11, 2)]
        assert connection.execute("SELECT id, name FROM markers").fetchall() == [
            (2, "clean marker")
        ]
        assert connection.execute(
            "SELECT media_id, marker_id FROM media_markers"
        ).fetchall() == [(10, 2)]
        live_asset_tags = connection.execute(
            "SELECT id, tag_id FROM asset_tags WHERE deleted_at IS NULL"
        ).fetchall()
        live_asset_markers = connection.execute(
            "SELECT id, marker_id FROM asset_markers WHERE deleted_at IS NULL"
        ).fetchall()
    assert live_asset_tags == [(2, 2)]
    assert live_asset_markers == [(2, 2)]


def test_png_text_and_itxt_are_rewritten_without_touching_pixels(tmp_path):
    source = tmp_path / "source.png"
    original = _make_png(source, "private subject")
    plan = ReplacementPlan([Rule("private", "clean")])

    rewritten, count = rewrite_png_bytes(original, plan)
    destination = tmp_path / "rewritten.png"
    destination.write_bytes(rewritten)

    assert count == 5
    with Image.open(source) as before, Image.open(destination) as after:
        assert list(before.getdata()) == list(after.getdata())
        assert after.info["parameters"] == "clean subject\nSteps: 20"
        assert after.info["Comment"] == "clean subject compressed note"
        assert json.loads(after.info["stimma"])["parameters"]["prompt"] == "clean subject"
        exif_dict = piexif.load(after.info["exif"])
        combined_exif = (
            exif_dict["Exif"][piexif.ExifIFD.UserComment]
            + exif_dict["Exif"][piexif.ExifIFD.MakerNote]
        )
        assert b"private" not in combined_exif
        assert combined_exif.count(b"clean subject") == 2


def test_png_trailing_bytes_are_preserved(tmp_path):
    source = tmp_path / "source.png"
    trailing = b"nonstandard-encoder-trailer\x00\xff"
    original = _make_png(source, "private subject") + trailing

    rewritten, count = rewrite_png_bytes(
        original, ReplacementPlan([Rule("private", "clean")])
    )

    assert count == 5
    assert rewritten.endswith(trailing)
    destination = tmp_path / "rewritten.png"
    destination.write_bytes(rewritten)
    with Image.open(destination) as image:
        assert image.info["parameters"].startswith("clean subject")


def test_jpeg_exif_is_rewritten_without_reencoding_scan_data(tmp_path):
    source = tmp_path / "source.jpg"
    sidecar = {
        "source": "stimma",
        "version": 1,
        "parameters": {"prompt": "private subject"},
    }
    exif = build_jpeg_exif("private subject\nSteps: 20", sidecar)
    Image.new("RGB", (4, 3), (90, 80, 70)).save(source, quality=91, exif=exif)
    original = source.read_bytes()

    rewritten, count = rewrite_jpeg_bytes(
        original, ReplacementPlan([Rule("private", "clean")])
    )

    assert count == 2
    assert _jpeg_scan_data(rewritten) == _jpeg_scan_data(original)
    exif_dict = piexif.load(rewritten)
    user_comment = exif_dict["Exif"][piexif.ExifIFD.UserComment]
    maker_note = exif_dict["Exif"][piexif.ExifIFD.MakerNote]
    assert b"clean subject" in user_comment
    assert b"clean subject" in maker_note
    assert b"private" not in user_comment + maker_note


def test_apply_rewrites_database_and_managed_png_only(tmp_path):
    data_dir = tmp_path / "sandbox"
    profile_dir = data_dir / "profile-one"
    profile_dir.mkdir(parents=True)
    database = profile_dir / "stimma_v1.db"

    staging_png = tmp_path / "payload.png"
    original_bytes = _make_png(staging_png, "private subject")
    original_hash = hashlib.sha256(original_bytes).hexdigest()
    original_key = f"sha256/{original_hash[:2]}/{original_hash[2:4]}/{original_hash}"
    object_path = profile_dir / "objects" / original_key
    object_path.parent.mkdir(parents=True)
    object_path.write_bytes(original_bytes)
    compatibility_path = profile_dir / "objects" / "media" / "1" / "payload.png"
    compatibility_path.parent.mkdir(parents=True)
    os.link(object_path, compatibility_path)

    descendant_staging = tmp_path / "descendant.png"
    descendant_bytes = _make_lineage_png(descendant_staging, original_hash)
    descendant_hash = hashlib.sha256(descendant_bytes).hexdigest()
    descendant_key = (
        f"sha256/{descendant_hash[:2]}/{descendant_hash[2:4]}/{descendant_hash}"
    )
    descendant_object = profile_dir / "objects" / descendant_key
    descendant_object.parent.mkdir(parents=True, exist_ok=True)
    descendant_object.write_bytes(descendant_bytes)
    descendant_compatibility = profile_dir / "objects" / "media" / "2" / "descendant.png"
    descendant_compatibility.parent.mkdir(parents=True)
    os.link(descendant_object, descendant_compatibility)

    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE storage_objects (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                object_key TEXT UNIQUE,
                external_path TEXT,
                expected_hash TEXT NOT NULL,
                file_size INTEGER,
                verified_at DATETIME
            );
            CREATE TABLE media_items (
                id INTEGER PRIMARY KEY,
                file_path TEXT NOT NULL,
                file_hash TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                raw_metadata TEXT,
                generation_metadata TEXT,
                storage_object_id INTEGER
            );
            """
        )
        connection.execute(
            "INSERT INTO storage_objects VALUES (1, 'managed', ?, NULL, ?, ?, NULL)",
            (original_key, original_hash, len(original_bytes)),
        )
        connection.execute(
            "INSERT INTO media_items VALUES (1, ?, ?, ?, ?, ?, 1)",
            (
                "@data/" + compatibility_path.relative_to(data_dir).as_posix(),
                original_hash,
                len(original_bytes),
                "private raw prompt",
                '{"prompt":"private subject","lineage":["private ancestor"]}',
            ),
        )
        connection.execute(
            "INSERT INTO storage_objects VALUES (2, 'managed', ?, NULL, ?, ?, NULL)",
            (descendant_key, descendant_hash, len(descendant_bytes)),
        )
        connection.execute(
            "INSERT INTO media_items VALUES (2, ?, ?, ?, NULL, ?, 2)",
            (
                str(descendant_compatibility),
                descendant_hash,
                len(descendant_bytes),
                json.dumps({"source_fingerprint": f"sha256:{original_hash}"}),
            ),
        )

    flow_program = profile_dir / "flows" / "7" / "program.py"
    flow_program.parent.mkdir(parents=True)
    flow_program.write_text('prompt = "private flow prompt"\n', encoding="utf-8")

    plan = ReplacementPlan([Rule("private", "clean")])
    dry_run = run_rewrite(data_dir, plan, apply=False, console=_quiet_console())

    assert dry_run.occurrences == 8
    assert object_path.exists()
    assert "private" in flow_program.read_text()
    expected_image_times_ns = (
        1_700_000_000_123_456_789,
        1_700_000_100_987_654_321,
    )
    os.utime(object_path, ns=expected_image_times_ns)
    original_object_stat = object_path.stat()

    result = run_rewrite(data_dir, plan, apply=True, console=_quiet_console())

    assert result.occurrences == 8
    with closing(sqlite3.connect(database)) as connection, connection:
        media = connection.execute(
            "SELECT file_hash, file_size, raw_metadata, generation_metadata "
            "FROM media_items WHERE id=1"
        ).fetchone()
        storage = connection.execute(
            "SELECT object_key, expected_hash, file_size FROM storage_objects WHERE id=1"
        ).fetchone()
        descendant_media = connection.execute(
            "SELECT file_hash, generation_metadata FROM media_items WHERE id=2"
        ).fetchone()
        descendant_storage = connection.execute(
            "SELECT object_key, expected_hash FROM storage_objects WHERE id=2"
        ).fetchone()
    assert "private" not in media[2] + media[3]
    assert media[0] == storage[1]
    assert media[1] == storage[2]
    assert storage[0].endswith(media[0])
    rewritten_object = profile_dir / "objects" / storage[0]
    assert rewritten_object.exists()
    assert not object_path.exists()
    assert compatibility_path.samefile(rewritten_object)
    rewritten_object_stat = rewritten_object.stat()
    assert rewritten_object_stat.st_atime_ns == original_object_stat.st_atime_ns
    assert rewritten_object_stat.st_mtime_ns == original_object_stat.st_mtime_ns
    assert hashlib.sha256(rewritten_object.read_bytes()).hexdigest() == media[0]
    with Image.open(rewritten_object) as image:
        assert "private" not in image.info["parameters"]
        assert "clean" in image.info["parameters"]
    assert descendant_media[0] == descendant_hash
    assert descendant_media[0] == descendant_storage[1]
    assert original_hash in descendant_media[1]
    assert descendant_object.read_bytes() == descendant_bytes
    assert descendant_compatibility.samefile(descendant_object)
    assert flow_program.read_text() == 'prompt = "private flow prompt"\n'
    assert run_rewrite(data_dir, plan, apply=False, console=_quiet_console()).occurrences == 0


def test_read_only_scan_uses_multiple_workers(tmp_path, monkeypatch):
    data_dir = tmp_path / "sandbox"
    profile_dir = data_dir / "profile"
    profile_dir.mkdir(parents=True)
    with closing(sqlite3.connect(profile_dir / "stimma_v1.db")) as connection, connection:
        connection.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    original = prompt_history_rewrite.scan_database
    for index in range(16):
        directory = data_dir / f"profile-{index}"
        directory.mkdir()
        with closing(sqlite3.connect(directory / "stimma_v1.db")) as connection, connection:
            connection.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
            connection.execute("INSERT INTO notes (body) VALUES ('private prompt')")

    lock = threading.Lock()
    active = 0
    max_active = 0

    def tracked_scan(path, plan):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.02)
            return original(path, plan)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(
        prompt_history_rewrite, "scan_database", tracked_scan
    )

    result = run_rewrite(
        data_dir,
        ReplacementPlan([Rule("private", "clean")]),
        apply=False,
        workers=4,
        console=_quiet_console(),
    )

    assert result.occurrences == 16
    assert max_active > 1


@pytest.fixture
def managed_install(tmp_path):
    data = tmp_path / "install"
    profile = data / "profile"
    profile.mkdir(parents=True)
    db = profile / "stimma_v1.db"
    from alembic import command
    from utils.migrations import get_alembic_config

    command.upgrade(get_alembic_config(str(db)), "head")
    return data, db


def add_library_item(db, raw, suffix, original):
    digest = hashlib.sha256(raw).hexdigest()
    key = prompt_history_rewrite.object_key(digest)
    obj = db.parent / "objects" / key
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(raw)
    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        storage_id = conn.execute(
            "INSERT INTO storage_objects(kind, object_key, expected_hash, file_size, state, created_at) "
            "VALUES ('managed', ?, ?, ?, 'available', ?) RETURNING id",
            (key, digest, len(raw), timestamp),
        ).fetchone()[0]
        compat = db.parent / "objects" / "media" / str(storage_id) / f"image.{suffix}"
        compat.parent.mkdir(parents=True)
        os.link(obj, compat)
        media_id = conn.execute(
            "INSERT INTO media_items(file_path, file_hash, file_size, file_format, width, height, megapixels, indexed_date, "
            "extracted_prompt, generation_metadata, storage_object_id) "
            "VALUES (?, ?, ?, ?, 2, 2, 0.000004, ?, ?, ?, ?) RETURNING id",
            ("@data/" + compat.relative_to(db.parent.parent).as_posix(), digest, len(raw),
             suffix, timestamp, original, json.dumps({"source": "stimma", "tool_id": "test:tool", "prompt": original}), storage_id),
        ).fetchone()[0]
        asset_id = conn.execute(
            "INSERT INTO assets(title, asset_type, created_at, updated_at) "
            "VALUES ('test item', ?, ?, ?) RETURNING id",
            ("image" if suffix == "png" else "video", timestamp, timestamp),
        ).fetchone()[0]
        revision_id = conn.execute(
            "INSERT INTO asset_revisions(asset_id, revision_number, primary_media_id, created_at) "
            "VALUES (?, 1, ?, ?) RETURNING id", (asset_id, media_id, timestamp),
        ).fetchone()[0]
        conn.execute("UPDATE assets SET current_revision_id=? WHERE id=?", (revision_id, asset_id))
        conn.execute(
            "INSERT INTO media_owners(media_id, root_kind, root_id, role, created_at) "
            "VALUES (?, 'asset_revision', ?, 'primary', ?)",
            (media_id, str(revision_id), timestamp),
        )
    return obj, compat, media_id


def test_legacy_and_fresh_install_search_media_and_export(managed_install, tmp_path):
    from routes.media_files import ExportOptions, _convert_image

    data, db = managed_install
    old_prompt = "Joséquietphrase"
    png = tmp_path / "legacy.png"
    embedded = PngInfo()
    embedded.add_text("prompt", json.dumps({"node": {"text": old_prompt}}))
    Image.new("RGB", (2, 2), "red").save(png, pnginfo=embedded)
    source_bytes = png.read_bytes()
    obj, compat, media_id = add_library_item(db, source_bytes, "png", old_prompt)
    fresh_png = tmp_path / "fresh.png"
    Image.new("RGB", (2, 2), "blue").save(fresh_png)
    untouched, fresh, fresh_id = add_library_item(db, fresh_png.read_bytes(), "png", old_prompt)
    workspace = db.parent / "chats" / "1" / "workspace"
    workspace.mkdir(parents=True)
    user_db = workspace / "notes.db"
    with closing(sqlite3.connect(user_db)) as conn, conn:
        conn.execute("CREATE TABLE notes (body TEXT)")
        conn.execute("INSERT INTO notes VALUES (?)", (old_prompt,))
    workspace_bytes = user_db.read_bytes()
    cache = tmp_path / "cache"
    cached = cache / "drag_snapshots" / "cached.png"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(source_bytes)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO media_lineage(media_id, source_media_id, source_order, task_type, relationship_type) "
            "VALUES (?, ?, 0, 'image-to-image', 'derived')",
            (media_id, fresh_id),
        )
        assert prompt_history_rewrite.library_search_hit(conn, old_prompt)

    plan = ReplacementPlan([Rule(old_prompt, "neutralphrase")])
    run_rewrite(data, plan, apply=True, cache_dir=cache, console=_quiet_console())
    assert not cached.exists()
    assert user_db.read_bytes() == workspace_bytes
    assert not obj.exists()
    assert png.read_bytes() == source_bytes
    assert fresh.samefile(untouched)
    assert fresh.read_bytes() == fresh_png.read_bytes()
    with closing(sqlite3.connect(db)) as conn:
        assert not prompt_history_rewrite.library_search_hit(conn, old_prompt)
        assert prompt_history_rewrite.library_search_hit(conn, "neutralphrase")
        metadata, digest = conn.execute(
            "SELECT generation_metadata, file_hash FROM media_items WHERE id=?", (media_id,)
        ).fetchone()
        assert conn.execute("SELECT media_id, source_media_id FROM media_lineage").fetchone() == (media_id, fresh_id)
    assert hashlib.sha256(compat.read_bytes()).hexdigest() == digest
    with Image.open(compat) as image:
        assert json.loads(image.text["prompt"])["node"]["text"] == "neutralphrase"
        assert image.getpixel((0, 0)) == (255, 0, 0)
    exported, _, _ = _convert_image(compat, ExportOptions(format="png"), metadata)
    with Image.open(exported) as image:
        assert "neutralphrase" in image.text["parameters"]
        assert all(old_prompt not in value for value in image.text.values())
    assert old_prompt.encode() not in db.read_bytes()
    assert run_rewrite(data, plan, apply=False, console=_quiet_console()).occurrences == 0


@pytest.mark.parametrize("after_commit", [False, True])
def test_managed_rewrite_recovers_either_side_of_commit(managed_install, tmp_path, monkeypatch, after_commit):
    data, db = managed_install
    png = tmp_path / "legacy.png"
    original = _make_png(png, "private subject")
    obj, compat, media_id = add_library_item(db, original, "png", "private subject")
    plan = ReplacementPlan([Rule("private", "clean")])
    if after_commit:
        normal_relink = prompt_history_rewrite.relink

        def interrupt(*args):
            raise OSError("interrupted relink")

        monkeypatch.setattr(prompt_history_rewrite, "relink", interrupt)
    else:
        # Abort the SQLite update after the new bytes were staged.
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "CREATE TRIGGER interrupt_rekey BEFORE UPDATE OF object_key ON storage_objects "
                "BEGIN SELECT raise(ABORT, 'interrupted storage update'); END"
            )
    with pytest.raises((OSError, sqlite3.IntegrityError), match="interrupted"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())
    assert obj.read_bytes() == original
    with closing(sqlite3.connect(db)) as conn, conn:
        current_key = conn.execute(
            "SELECT s.object_key FROM storage_objects s JOIN media_items m ON m.storage_object_id=s.id WHERE m.id=?",
            (media_id,),
        ).fetchone()[0]
        current = db.parent / "objects" / current_key
        assert current.is_file()
        assert hashlib.sha256(current.read_bytes()).hexdigest() == current.name
        conn.execute("DROP TRIGGER IF EXISTS interrupt_rekey")
    if after_commit:
        monkeypatch.setattr(prompt_history_rewrite, "relink", normal_relink)
    run_rewrite(data, plan, apply=True, console=_quiet_console())
    assert not obj.exists()
    with Image.open(compat) as image:
        assert image.info["parameters"].startswith("clean subject")
    assert not prompt_history_rewrite.recovery_path(db).exists()


def test_mp4_rewrites_container_prompt_without_reencoding(managed_install, tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe are required")
    data, db = managed_install
    mp4 = tmp_path / "input.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:d=0.2",
         "-c:v", "libx264", "-movflags", "use_metadata_tags",
         "-metadata", 'prompt={"text":"redactphrase"}', str(mp4)],
        check=True, capture_output=True,
    )
    obj, compat, _ = add_library_item(db, mp4.read_bytes(), "mp4", "redactphrase")

    def packets(path):
        return subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_packets", "-show_data_hash", "SHA256",
             "-show_entries", "packet=data_hash", "-of", "csv=p=0", str(path)]
        )

    before = packets(compat)
    plan = ReplacementPlan([Rule("redactphrase", "neutralphrase")])
    run_rewrite(data, plan, apply=True, console=_quiet_console())
    assert not obj.exists()
    assert packets(compat) == before
    assert b"redactphrase" not in compat.read_bytes()
    assert b"neutralphrase" in compat.read_bytes()



def test_pixel_bytes_do_not_count_as_prompt_metadata(tmp_path):
    path = tmp_path / "pixels.png"
    Image.new("RGB", (1, 1), (99, 97, 116)).save(path, compress_level=0)
    assert b"cat" in path.read_bytes()
    assert not prompt_history_rewrite.scan_managed_payload(
        path, ReplacementPlan([Rule("cat", "dog")])
    ).occurrences


def test_head_schema_structural_columns_and_unique_indexes(managed_install):
    _data, db = managed_install
    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn:
        classified = {
            (table, column): is_structural
            for table, column, is_structural in prompt_history_rewrite._iter_classified_columns(conn)
        }
        for col_spec in (
            ("asset_migration_state", "report_digest"),
            ("delete_operation_items", "sidecar_objects"),
            ("media_elements", "carrier"),
        ):
            assert classified[col_spec] is True

        # Every UNIQUE index in head must cover only structural columns or
        # the explicitly merged normalized vocabularies.
        allowed_unique = {("tags", "tag_text"), ("markers", "name")}
        for (table,) in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ):
            for idx in conn.execute(f'PRAGMA index_list("{table}")'):
                if not idx[2]:
                    continue
                cols = [r[2] for r in conn.execute(f'PRAGMA index_info("{idx[1]}")') if r[2] is not None]
                for col in cols:
                    assert classified.get((table, col), True) or (table, col) in allowed_unique, (
                        f"UNIQUE column {table}.{col} is not protected as structural"
                    )

        # Populate runtime + scoped chat rows whose structural fields contain
        # the search term alongside prompt text, and verify only prompt text rewrites.
        with conn:
            chat_id = conn.execute(
                "INSERT INTO chats(name, scope_kind, scope_key, scope_state, created_at, updated_at) "
                "VALUES ('token chat', 'token_scope', 'token_key', ?, ?, ?) RETURNING id",
                (json.dumps({"fresh": True, "seed": "token seed"}), timestamp, timestamp),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO runtime_jobs(chat_id, generation, tool_use_id, tool_name, args_hash, "
                "intent_id, state, decision, args_json, receipt, started_at) "
                "VALUES (?, 1, 'tu-token', 'token_tool', 'h', 'int-token', 'done', 'token_dec', ?, ?, ?)",
                (
                    chat_id,
                    json.dumps({"prompt": "token prompt"}),
                    json.dumps({"content": [{"type": "text", "text": "token receipt"}], "is_error": False, "delivered": True}),
                    timestamp,
                ),
            )
            conn.execute(
                "INSERT INTO runtime_jobs(chat_id, generation, tool_use_id, tool_name, args_hash, "
                "intent_id, state, decision, args_json, receipt, started_at) "
                "VALUES (?, 2, 'tu-pending', 'call_tool', 'h2', 'int-pending', 'admitted', 'none', ?, NULL, ?)",
                (
                    chat_id,
                    json.dumps({"tool_id": "provider:token_tool", "prompt": "token pending"}),
                    timestamp,
                ),
            )
            conn.execute(
                "INSERT INTO runtime_jobs(chat_id, generation, tool_use_id, tool_name, args_hash, "
                "intent_id, state, decision, args_json, receipt, started_at) "
                "VALUES (?, 3, 'tu-delegate', 'delegate', 'h3', 'int-delegate', 'done', 'none', ?, NULL, ?)",
                (
                    chat_id,
                    json.dumps({
                        "continuation": {
                            "tool_name": "read_file",
                            "file_path": "/tmp/token/doc.txt",
                            "delegate_state": {"prompt": "continuation token"},
                        }
                    }),
                    timestamp,
                ),
            )
            conn.execute(
                "INSERT INTO runtime_intents(chat_id, intent_id, state, created_at) "
                "VALUES (?, 'ri-token', 'token_state', ?)",
                (chat_id, timestamp),
            )
            conn.execute(
                "INSERT INTO runtime_pauses(chat_id, kind, tool_use_id, tool_name, args_json, args_hash, state, answer, created_at) "
                "VALUES (?, 'token_kind', 'tu-token', 'token_tool', ?, 'h', 'resolved', 'token answer', ?)",
                (chat_id, json.dumps({"question": "token question"}), timestamp),
            )
            conn.execute(
                "INSERT INTO runtime_pauses(chat_id, kind, tool_use_id, tool_name, args_json, args_hash, state, answer, created_at) "
                "VALUES (?, 'permission', 'tu-open', 'call_tool', ?, 'h2', 'open', NULL, ?)",
                (chat_id, json.dumps({"tool_id": "provider:token_tool", "path": "/tmp/token/file"}), timestamp),
            )
            conn.execute(
                "INSERT INTO runtime_inputs(chat_id, kind, input_uid, payload, state, created_at) "
                "VALUES (?, 'token_kind', 'uid-token', ?, 'token_state', ?)",
                (
                    chat_id,
                    json.dumps({
                        "message_text": "token followup",
                        "workspace_files": ["/tmp/token/file.png"],
                    }),
                    timestamp,
                ),
            )
            conn.execute(
                "INSERT INTO runtime_sessions(chat_id, driver, model, vendor_session_id, transcript_files, "
                "binding, transcript_revision, last_anchor, fork_source, state, created_at, updated_at) "
                "VALUES (?, 'token_driver', 'token_model', 'vs-token', ?, 'token_binding', 'token_rev', "
                "'token_anchor', ?, 'token_state', ?, ?)",
                (
                    chat_id,
                    json.dumps(["/tmp/token/session.jsonl"]),
                    json.dumps({"source_workspace": "/tmp/token/ws"}),
                    timestamp,
                    timestamp,
                ),
            )

    rewrite_database(
        db,
        ReplacementPlan([
            Rule("token", "clean"),
            Rule("fresh", "recent"),
            Rule("message_text", "note_text"),
            Rule("continuation", "followup_step"),
            Rule("delegate_state", "other_state"),
        ]),
        vacuum=False,
    )

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT name, scope_kind, scope_state FROM chats WHERE id=?", (chat_id,)).fetchone() == (
            "clean chat",
            "token_scope",
            '{"fresh":true,"seed":"clean seed"}',
        )
        assert conn.execute(
            "SELECT tool_name, state, decision, args_json, receipt FROM runtime_jobs WHERE chat_id=? ORDER BY generation",
            (chat_id,),
        ).fetchall() == [
            (
                "token_tool",
                "done",
                "token_dec",
                '{"prompt":"clean prompt"}',
                '{"content":[{"type":"text","text":"clean receipt"}],"is_error":false,"delivered":true}',
            ),
            (
                "call_tool",
                "admitted",
                "none",
                json.dumps({"tool_id": "provider:token_tool", "prompt": "token pending"}),
                None,
            ),
            (
                "delegate",
                "done",
                "none",
                '{"continuation":{"tool_name":"read_file","file_path":"/tmp/token/doc.txt","delegate_state":{"prompt":"followup_step clean"}}}',
                None,
            ),
        ]
        assert conn.execute("SELECT state FROM runtime_intents WHERE chat_id=?", (chat_id,)).fetchone() == (
            "token_state",
        )
        assert conn.execute(
            "SELECT kind, tool_name, state, args_json, answer FROM runtime_pauses WHERE chat_id=? ORDER BY id",
            (chat_id,),
        ).fetchall() == [
            (
                "token_kind",
                "token_tool",
                "resolved",
                '{"question":"clean question"}',
                "clean answer",
            ),
            (
                "permission",
                "call_tool",
                "open",
                json.dumps({"tool_id": "provider:token_tool", "path": "/tmp/token/file"}),
                None,
            ),
        ]
        assert conn.execute(
            "SELECT kind, input_uid, state, payload FROM runtime_inputs WHERE chat_id=?", (chat_id,)
        ).fetchone() == (
            "token_kind",
            "uid-token",
            "token_state",
            '{"message_text":"clean followup","workspace_files":["/tmp/token/file.png"]}',
        )
        assert conn.execute(
            "SELECT driver, model, transcript_files, binding, transcript_revision, last_anchor, fork_source, state "
            "FROM runtime_sessions WHERE chat_id=?",
            (chat_id,),
        ).fetchone() == (
            "token_driver",
            "token_model",
            json.dumps(["/tmp/token/session.jsonl"]),
            "token_binding",
            "token_rev",
            "token_anchor",
            json.dumps({"source_workspace": "/tmp/token/ws"}),
            "token_state",
        )


def test_matched_media_sidecar_fails_before_mutating_database(managed_install, tmp_path):
    data, db = managed_install
    png = tmp_path / "base.png"
    Image.new("RGB", (2, 2), "green").save(png)
    _obj, _compat, media_id = add_library_item(db, png.read_bytes(), "png", "secretprompt")

    sidecar_bytes = json.dumps({"source": "print('secretprompt')"}).encode("utf-8")
    sidecar_hash = hashlib.sha256(sidecar_bytes).hexdigest()
    sidecar_key = prompt_history_rewrite.object_key(sidecar_hash)
    sidecar_path = db.parent / "objects" / sidecar_key
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    sidecar_path.write_bytes(sidecar_bytes)

    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        sidecar_storage_id = conn.execute(
            "INSERT INTO storage_objects(kind, object_key, expected_hash, file_size, state, created_at) "
            "VALUES ('managed', ?, ?, ?, 'available', ?) RETURNING id",
            (sidecar_key, sidecar_hash, len(sidecar_bytes), timestamp),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO media_sidecars(media_id, storage_object_id, identity_key, format, format_version, "
            "descriptor_json, info_json, created_at) VALUES (?, ?, ?, 'scalable_image.source', 1, '{}', '{}', ?)",
            (media_id, sidecar_storage_id, sidecar_hash, timestamp),
        )

    plan = ReplacementPlan([Rule("secretprompt", "cleanprompt")])
    with pytest.raises(RewriteError, match="opaque companion"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT extracted_prompt FROM media_items WHERE id=?", (media_id,)
        ).fetchone() == ("secretprompt",)
    assert sidecar_path.read_bytes() == sidecar_bytes


def test_dedup_target_invalid_compat_path_fails_before_mutating_database(managed_install, tmp_path):
    data, db = managed_install
    source_png = tmp_path / "source.png"
    source_bytes = _make_png(source_png, "secretphrase")
    plan = ReplacementPlan([Rule("secretphrase", "cleanphrase")])
    rewritten_bytes, _ = rewrite_png_bytes(source_bytes, plan)

    _src_obj, _src_compat, src_media_id = add_library_item(db, source_bytes, "png", "secretphrase")
    _dst_obj, _dst_compat, dst_media_id = add_library_item(db, rewritten_bytes, "png", "already clean")
    outside = tmp_path / "outside.png"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE media_items SET file_path=? WHERE id=?", (str(outside), dst_media_id))

    with pytest.raises(RewriteError, match="compatibility path outside its library"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT extracted_prompt FROM media_items WHERE id=?", (src_media_id,)
        ).fetchone() == ("secretphrase",)


def test_compat_path_beneath_regular_file_rejected_before_mutating_database(managed_install, tmp_path):
    data, db = managed_install
    source_png = tmp_path / "source.png"
    source_bytes = _make_png(source_png, "secretphrase")
    plan = ReplacementPlan([Rule("secretphrase", "cleanphrase")])
    rewritten_bytes, _ = rewrite_png_bytes(source_bytes, plan)

    _src_obj, _src_compat, src_media_id = add_library_item(db, source_bytes, "png", "secretphrase")
    _dst_obj, dst_compat, dst_media_id = add_library_item(db, rewritten_bytes, "png", "already clean")
    blocker = db.parent / "objects" / "media" / "blocker_file"
    blocker.write_bytes(b"not a dir")
    dst_compat.unlink()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE media_items SET file_path=? WHERE id=?",
            (str(blocker / "image.png"), dst_media_id),
        )

    with pytest.raises(RewriteError, match="beneath a non-directory"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT extracted_prompt FROM media_items WHERE id=?", (src_media_id,)
        ).fetchone() == ("secretphrase",)


def test_preserved_runtime_field_match_rejected_before_mutating_database(managed_install):
    data, db = managed_install
    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        chat_id = conn.execute(
            "INSERT INTO chats(name, created_at, updated_at) VALUES ('secretphrase chat', ?, ?) RETURNING id",
            (timestamp, timestamp),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO runtime_inputs(chat_id, kind, input_uid, payload, state, created_at) "
            "VALUES (?, 'steer', 'uid-1', ?, 'queued', ?)",
            (
                chat_id,
                json.dumps({
                    "message_text": "secretphrase prompt",
                    "workspace_files": ["/tmp/secretphrase/a.png"],
                }),
                timestamp,
            ),
        )

    plan = ReplacementPlan([Rule("secretphrase", "cleanphrase")])
    with pytest.raises(RewriteError, match="preserved value"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT name FROM chats WHERE id=?", (chat_id,)).fetchone() == (
            "secretphrase chat",
        )


def test_numeric_json_seed_in_resolved_pause_rejected_before_mutating_database(managed_install):
    data, db = managed_install
    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        chat_id = conn.execute(
            "INSERT INTO chats(name, created_at, updated_at) VALUES ('873615204 chat', ?, ?) RETURNING id",
            (timestamp, timestamp),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO runtime_pauses(chat_id, kind, tool_use_id, tool_name, args_json, args_hash, state, created_at) "
            "VALUES (?, 'permission', 'tu-1', 'call_tool', ?, 'h', 'resolved', ?)",
            (chat_id, json.dumps({"seed": 873615204}), timestamp),
        )

    plan = ReplacementPlan([Rule("873615204", "111111111")])
    with pytest.raises(RewriteError, match="preserved value"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT name FROM chats WHERE id=?", (chat_id,)).fetchone() == (
            "873615204 chat",
        )


@pytest.mark.parametrize(
    ("tool_name", "args", "term", "replacement"),
    [
        ("read_file", {"file_path": "/tmp/secretdir/notes.txt"}, "secretdir", "cleandir"),
        ("show", {"role": "intermediate", "paths": ["drafts/secretdir/notes.png"]}, "secretdir", "cleandir"),
        ("skill", {"action": "invoke", "name": "secretdir/variations"}, "secretdir", "cleandir"),
        ("library", {"sort_by": "secretdir_desc"}, "secretdir", "cleandir"),
        ("bash", {"command": "cat drafts/secretdir/notes.txt"}, "secretdir", "cleandir"),
    ],
)
def test_protected_runtime_arg_rejected_before_mutating_database(
    managed_install, tool_name, args, term, replacement
):
    data, db = managed_install
    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        chat_id = conn.execute(
            "INSERT INTO chats(name, created_at, updated_at) VALUES (?, ?, ?) RETURNING id",
            (f"{term} chat", timestamp, timestamp),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO runtime_jobs(chat_id, generation, tool_use_id, tool_name, args_hash, "
            "intent_id, state, decision, args_json, started_at) "
            "VALUES (?, 1, 'tu-1', ?, 'h', 'int-1', 'done', 'none', ?, ?)",
            (chat_id, tool_name, json.dumps(args), timestamp),
        )

    plan = ReplacementPlan([Rule(term, replacement)])
    with pytest.raises(RewriteError, match="preserved value"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT name FROM chats WHERE id=?", (chat_id,)).fetchone() == (
            f"{term} chat",
        )
        assert conn.execute(
            "SELECT args_json FROM runtime_jobs WHERE tool_name=?", (tool_name,)
        ).fetchone() == (json.dumps(args),)


def test_case_sensitive_fts_residual_rejected_before_mutating_database(managed_install, tmp_path):
    data, db = managed_install
    png = tmp_path / "clementine.png"
    Image.new("RGB", (2, 2), "orange").save(png)
    add_library_item(db, png.read_bytes(), "png", "clementine studio")
    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        chat_id = conn.execute(
            "INSERT INTO chats(name, created_at, updated_at) VALUES ('Clementine chat', ?, ?) RETURNING id",
            (timestamp, timestamp),
        ).fetchone()[0]

    plan = ReplacementPlan([Rule("Clementine", "Marigold")])
    with pytest.raises(RewriteError, match="media_text_search would still return"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT name FROM chats WHERE id=?", (chat_id,)).fetchone() == (
            "Clementine chat",
        )


def test_blob_prompt_fts_hit_rejected_before_mutating_database(managed_install, tmp_path):
    data, db = managed_install
    png = tmp_path / "blob.png"
    Image.new("RGB", (2, 2), "orange").save(png)
    _obj, _compat, media_id = add_library_item(db, png.read_bytes(), "png", "neutral")
    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE media_items SET extracted_prompt = CAST(? AS BLOB) WHERE id=?",
            (b"ClemXntine studio", media_id),
        )
        chat_id = conn.execute(
            "INSERT INTO chats(name, created_at, updated_at) VALUES ('ClemXntine chat', ?, ?) RETURNING id",
            (timestamp, timestamp),
        ).fetchone()[0]

    plan = ReplacementPlan([Rule("ClemXntine", "clementine"), Rule("Clementine", "Marigold")])
    with pytest.raises(RewriteError, match="media_text_search would still return"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT name FROM chats WHERE id=?", (chat_id,)).fetchone() == (
            "ClemXntine chat",
        )


def test_non_utf8_blob_fts_hit_rejected_before_mutating_database(managed_install, tmp_path):
    data, db = managed_install
    png = tmp_path / "rawblob.png"
    Image.new("RGB", (2, 2), "orange").save(png)
    _obj, _compat, media_id = add_library_item(db, png.read_bytes(), "png", "neutral")
    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE media_items SET extracted_prompt = ? WHERE id=?",
            (b"clementine\xff studio", media_id),
        )
        chat_id = conn.execute(
            "INSERT INTO chats(name, created_at, updated_at) VALUES ('Clementine chat', ?, ?) RETURNING id",
            (timestamp, timestamp),
        ).fetchone()[0]

    plan = ReplacementPlan([Rule("Clementine", "Marigold")])
    with pytest.raises(RewriteError, match="media_text_search would still return"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT name FROM chats WHERE id=?", (chat_id,)).fetchone() == (
            "Clementine chat",
        )


def test_streaming_png_and_jpeg_scans_match_full_rewriter_and_skip_pixels(tmp_path):
    png_path = tmp_path / "pre_idat.png"
    png_bytes = _make_png(png_path, "private subject")

    plan = ReplacementPlan([Rule("private", "clean")])
    assert prompt_history_rewrite.inspect_or_stage_file(png_path, plan) == rewrite_png_bytes(png_bytes, plan)[1] == 5

    jpg_path = tmp_path / "photo.jpg"
    exif = build_jpeg_exif("private subject\nSteps: 20", {"prompt": "private subject"})
    Image.new("RGB", (64, 64), (40, 50, 60)).save(jpg_path, quality=95, exif=exif)
    jpg_bytes = jpg_path.read_bytes()
    assert prompt_history_rewrite.inspect_or_stage_file(jpg_path, plan) == rewrite_jpeg_bytes(jpg_bytes, plan)[1] == 2

    # Non-matching large PNG stops at the first IDAT without reading pixel data.
    clean_png = tmp_path / "clean.png"
    Image.new("RGB", (512, 512), (10, 20, 30)).save(clean_png)
    assert prompt_history_rewrite.inspect_or_stage_file(clean_png, plan) == 0


def test_mp4_scan_skips_ffprobe_when_non_mdat_boxes_have_no_match(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe are required")
    clean_mp4 = tmp_path / "clean.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:d=0.2",
         "-c:v", "libx264", "-movflags", "use_metadata_tags",
         "-metadata", 'prompt={"text":"ordinary video"}', str(clean_mp4)],
        check=True, capture_output=True,
    )
    matching_mp4 = tmp_path / "matching.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:d=0.2",
         "-c:v", "libx264", "-movflags", "use_metadata_tags",
         "-metadata", 'prompt={"text":"Jos\\u00e9phrase"}', str(matching_mp4)],
        check=True, capture_output=True,
    )

    plan = ReplacementPlan([Rule("Joséphrase", "cleanphrase")])
    calls = []
    real_mp4_metadata = prompt_history_rewrite.mp4_metadata

    def tracked(path, p):
        calls.append(path)
        return real_mp4_metadata(path, p)

    monkeypatch.setattr(prompt_history_rewrite, "mp4_metadata", tracked)

    assert prompt_history_rewrite.inspect_or_stage_file(clean_mp4, plan) == 0
    assert calls == []
    assert prompt_history_rewrite.inspect_or_stage_file(matching_mp4, plan) == 1
    assert calls == [matching_mp4]


def test_png_scan_skips_recompress_exif_and_json_on_non_matching_chunks(tmp_path, monkeypatch):
    png_path = tmp_path / "realistic.png"
    info = PngInfo()
    info.add_text("workflow", json.dumps({"1": {"text": 'line 1\nline 2 "quoted"'}}))
    info.add_text("Comment", "compressed note with no hit", zip=True)
    info.add_itxt("stimma", json.dumps({"prompt": 'hello\n"world"'}), zip=True)
    exif = build_jpeg_exif("hello\nSteps: 20", {"prompt": "hello\nworld"})
    Image.new("RGB", (4, 4), (1, 2, 3)).save(png_path, pnginfo=info, exif=exif)

    plan = ReplacementPlan([Rule("nomatchterm", "clean")])
    monkeypatch.setattr(
        prompt_history_rewrite.zlib,
        "compress",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not compress during scan")),
    )
    monkeypatch.setattr(
        prompt_history_rewrite.piexif,
        "load",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not parse EXIF on non-match")),
    )
    monkeypatch.setattr(
        prompt_history_rewrite.json,
        "loads",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not parse JSON without \\u escape")),
    )

    assert prompt_history_rewrite.inspect_or_stage_file(png_path, plan) == 0


def test_png_scan_still_catches_unicode_escaped_json_in_itxt_and_text(tmp_path):
    png_path = tmp_path / "escaped.png"
    info = PngInfo()
    info.add_text("prompt", '{"text":"\\u0063at"}')
    info.add_itxt("stimma", '{"text":"Jos\\u00e9"}', zip=True)
    Image.new("RGB", (2, 2), (5, 6, 7)).save(png_path, pnginfo=info)

    assert prompt_history_rewrite.inspect_or_stage_file(
        png_path, ReplacementPlan([Rule("cat", "dog")])
    ) == 1
    assert prompt_history_rewrite.inspect_or_stage_file(
        png_path, ReplacementPlan([Rule("José", "clean")])
    ) == 1


def test_real_directory_compat_path_rejected_before_mutating_database(managed_install, tmp_path):
    data, db = managed_install
    source_png = tmp_path / "source.png"
    source_bytes = _make_png(source_png, "secretphrase")
    _src_obj, src_compat, src_media_id = add_library_item(db, source_bytes, "png", "secretphrase")
    src_compat.unlink()
    src_compat.mkdir()

    plan = ReplacementPlan([Rule("secretphrase", "cleanphrase")])
    with pytest.raises(RewriteError, match="directory compatibility path"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT extracted_prompt FROM media_items WHERE id=?", (src_media_id,)
        ).fetchone() == ("secretphrase",)


def test_png_scan_skips_json_parse_for_unrelated_unicode_escapes(tmp_path, monkeypatch):
    png_path = tmp_path / "emdash.png"
    workflow_json = json.dumps(
        {"1": {"text": "cinematic — lighting’s glow… 😀", "path": "C:\\Users\\demo"}},
        ensure_ascii=True,
    )
    assert "\\u2014" in workflow_json
    info = PngInfo()
    info.add_text("workflow", workflow_json)
    info.add_itxt("stimma", workflow_json, zip=True)
    Image.new("RGB", (4, 4), (1, 2, 3)).save(png_path, pnginfo=info)

    monkeypatch.setattr(
        prompt_history_rewrite.json,
        "loads",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not parse JSON for unrelated \\u escapes")),
    )
    for ignore_case in (False, True):
        plan = ReplacementPlan([Rule("nomatchterm", "clean"), Rule("otherterm", "safe")], ignore_case=ignore_case)
        assert not plan.may_match_text(workflow_json)
        assert prompt_history_rewrite.inspect_or_stage_file(png_path, plan) == 0


def test_unicode_escape_and_case_insensitive_fast_match_accuracy(tmp_path):
    png_path = tmp_path / "unicode_hits.png"
    info = PngInfo()
    info.add_text("workflow", '{"text":"\\u0043at and Jos\\u00c9 and \\u2014"}')
    Image.new("RGB", (2, 2), (5, 6, 7)).save(png_path, pnginfo=info)

    assert prompt_history_rewrite.inspect_or_stage_file(
        png_path, ReplacementPlan([Rule("cat", "dog")], ignore_case=True)
    ) == 1
    assert prompt_history_rewrite.inspect_or_stage_file(
        png_path, ReplacementPlan([Rule("josé", "clean")], ignore_case=True)
    ) == 1
    assert prompt_history_rewrite.inspect_or_stage_file(
        png_path, ReplacementPlan([Rule("—", "-")], ignore_case=True)
    ) == 1
    # Unicode casefold edge case: 'ß' must not false-positive for ASCII 'ss' under re.IGNORECASE.
    plan_ss = ReplacementPlan([Rule("ss", "zz")], ignore_case=True)
    assert not plan_ss.has_match("straße")


def test_parallel_scan_uses_process_pool_for_large_managed_libraries(managed_install, tmp_path):
    data, db = managed_install
    hit_bytes_a = _make_png(tmp_path / "hit_a.png", "SecretTerm alpha")
    hit_bytes_b = _make_png(tmp_path / "hit_b.png", "secretterm beta")

    # Seed 68 distinct non-matching managed PNGs + 2 matching ones (>= 64 triggers ProcessPoolExecutor).
    for idx in range(68):
        img = tmp_path / f"clean_{idx}.png"
        payload = _make_png(img, f"studio lighting — portrait #{idx}")
        add_library_item(db, payload, "png", f"studio lighting — portrait #{idx}")
    add_library_item(db, hit_bytes_a, "png", "SecretTerm alpha")
    add_library_item(db, hit_bytes_b, "png", "secretterm beta")

    plan = ReplacementPlan([Rule("secretterm", "cleanterm")], ignore_case=True)
    summary = run_rewrite(data, plan, apply=False, workers=4, console=_quiet_console())
    assert summary.file_report.occurrences == 10
    assert len(summary.file_report.locations) == 2
    assert summary.database_report.occurrences == 4

    # Verify RewriteError propagates cleanly across worker processes.
    corrupt_path = Path(summary.file_report.locations[0].location)
    corrupt_path.write_bytes(prompt_history_rewrite.PNG_HEADER + b"\x00\x00\x00\x01tEXt")
    with pytest.raises(RewriteError, match="Truncated PNG"):
        run_rewrite(data, plan, apply=False, workers=4, console=_quiet_console())


def test_parallel_chunked_database_scan_aggregates_columns_and_skips_binary_blobs(tmp_path):
    data_dir = tmp_path / "install"
    profile_dir = data_dir / "profile"
    profile_dir.mkdir(parents=True)
    db = profile_dir / "stimma_v1.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE items (
                id INTEGER PRIMARY KEY,
                embedding BLOB,
                raw_metadata TEXT,
                prompt TEXT,
                notes TEXT
            );
            CREATE TABLE kv_norowid (
                k TEXT PRIMARY KEY,
                val TEXT
            ) WITHOUT ROWID;
            """
        )
        # Insert 5,000 rows spanning multiple rowid chunks with binary BLOBs + 3 matches across chunks.
        binary_blob = b"\x00\x01secretterm\x00\xff"
        utf8_blob = b"secretterm in utf8 blob"
        rows = []
        for idx in range(1, 5001):
            prompt = f"portrait #{idx} — studio"
            notes = None
            blob = binary_blob
            if idx in (5, 2500, 4995):
                prompt = f"SecretTerm portrait #{idx}"
            if idx == 3000:
                blob = utf8_blob
                notes = "note with secretterm"
            rows.append((idx, blob, '{"meta":"ok"}', prompt, notes))
        conn.executemany("INSERT INTO items VALUES (?, ?, ?, ?, ?)", rows)
        conn.execute("INSERT INTO kv_norowid VALUES ('k1', 'secretterm in without-rowid')")

    plan = ReplacementPlan([Rule("secretterm", "cleanterm")], ignore_case=True)
    summary = run_rewrite(data_dir, plan, apply=False, workers=4, console=_quiet_console())
    by_loc = {item.location: (item.occurrences, item.values) for item in summary.database_report.locations}
    assert by_loc == {
        "profile/stimma_v1.db:items.embedding": (1, 1),
        "profile/stimma_v1.db:items.notes": (1, 1),
        "profile/stimma_v1.db:items.prompt": (3, 3),
        "profile/stimma_v1.db:kv_norowid.val": (1, 1),
    }
    by_rule = {item.location: item.rule_counts for item in summary.database_report.locations}
    assert by_rule["profile/stimma_v1.db:items.prompt"] == {"secretterm": 3}
    assert any("«SecretTerm»" in s for item in summary.database_report.locations for s in item.samples)


def test_diagnostics_report_per_rule_context_profiles_and_preflight_blockers(tmp_path):
    data_dir = tmp_path / "install"
    for prof in ("profile-a", "profile-b"):
        pdir = data_dir / prof
        pdir.mkdir(parents=True)
        db = pdir / "stimma_v1.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE media_items (
                    id INTEGER PRIMARY KEY,
                    file_path TEXT,
                    generation_metadata TEXT
                );
                CREATE TABLE cached_provider_tools (
                    id INTEGER PRIMARY KEY,
                    tool_id TEXT,
                    parameter_schema TEXT
                );
                """
            )
            conn.execute(
                "INSERT INTO media_items VALUES (1, 'objects/media/sam_dir/photo.png', ?)",
                (json.dumps({"sampler": "euler", "prompt": "portrait of Zara"}),),
            )
            conn.execute(
                "INSERT INTO cached_provider_tools VALUES (1, 'comfy:sampler', ?)",
                (json.dumps({"sampler_name": "euler"}),),
            )

    plan = ReplacementPlan([Rule("sam", "bob"), Rule("zara", "clara")], ignore_case=True)
    summary = run_rewrite(data_dir, plan, apply=False, workers=2, console=_quiet_console())
    locs = {item.location for item in summary.database_report.locations}
    assert "profile-a/stimma_v1.db:cached_provider_tools.parameter_schema" in locs
    assert "profile-b/stimma_v1.db:cached_provider_tools.parameter_schema" in locs
    # Dry-run surfaces preflight blockers with exact rule, profile DB, column, rowid, and snippet.
    assert any(
        "profile-a/stimma_v1.db" in b
        and "'sam'" in b
        and "media_items.file_path" in b
        and "rowid=1" in b
        and "«sam»" in b
        for b in summary.preflight_blockers
    )
    assert any(
        "'sam'" in b and "cached_provider_tools.tool_id" in b
        for b in summary.preflight_blockers
    )
    # Apply fails with the full diagnostic listing before mutating anything.
    with pytest.raises(RewriteError, match="preserved structural value") as exc_info:
        run_rewrite(data_dir, plan, apply=True, workers=2, console=_quiet_console())
    err = str(exc_info.value)
    assert "'sam'" in err
    assert "media_items.file_path" in err
    assert "cached_provider_tools.tool_id" in err
    assert "«sam»" in err

    # Verify CLI rendering escapes Rich brackets cleanly and shows per-rule breakdown + blockers.
    buf = io.StringIO()
    con = Console(file=buf, width=160, force_terminal=False)
    prompt_history_rewrite._print_summary(con, summary, apply=False, plan=plan)
    rendered = buf.getvalue()
    assert "Per-rule breakdown" in rendered
    assert "profile-a/stimma_v1.db:cached_provider_tools.parameter_schema" in rendered
    assert "Preflight blockers" in rendered
    assert "«sam»" in rendered


def test_runtime_receipt_base64_image_and_unicode_escapes_do_not_block_rewrite(managed_install):
    data, db = managed_install
    timestamp = "2026-01-01 00:00:00"
    receipt_json = json.dumps(
        {
            "content": [
                {"type": "text", "text": "portrait — abcd studio"},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": "/9j/4AAQSkZJRgABAQAAAQABaBcD2014==",
                    },
                },
            ],
            "is_error": False,
            "delivered": True,
        },
        ensure_ascii=True,
    )
    assert "\\u2014" in receipt_json
    with closing(sqlite3.connect(db)) as conn, conn:
        chat_id = conn.execute(
            "INSERT INTO chats(name, created_at, updated_at) VALUES ('abcd chat', ?, ?) RETURNING id",
            (timestamp, timestamp),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO runtime_jobs(chat_id, generation, tool_use_id, tool_name, args_hash, "
            "intent_id, state, decision, args_json, receipt, started_at) "
            "VALUES (?, 1, 'tu-1', 'view_image', 'h', 'int-1', 'done', 'none', '{}', ?, ?)",
            (chat_id, receipt_json, timestamp),
        )

    # 'abcd' hits both text and base64 image data; '2014' matches raw '\\u2014' escape text only.
    plan = ReplacementPlan([Rule("abcd", "wxyz"), Rule("2014", "9999")], ignore_case=True)
    dry = run_rewrite(data, plan, apply=False, console=_quiet_console())
    assert dry.preflight_blockers == []

    run_rewrite(data, plan, apply=True, console=_quiet_console())
    with closing(sqlite3.connect(db)) as conn:
        stored = json.loads(conn.execute("SELECT receipt FROM runtime_jobs").fetchone()[0])
    assert stored["content"][0]["text"] == "portrait — wxyz studio"
    assert stored["content"][1]["source"]["data"] == "/9j/4AAQSkZJRgABAQAAAQABaBcD2014=="


def test_media_text_search_phrase_check_ignores_split_words_and_trailing_s_false_positives(
    managed_install, tmp_path
):
    data, db = managed_install
    png_a = tmp_path / "a.png"
    png_b = tmp_path / "b.png"
    Image.new("RGB", (2, 2), "blue").save(png_a)
    Image.new("RGB", (2, 2), "green").save(png_b)
    # Contains split words ('johnathan' + 'blacksmith') and stem ('julep') — NOT 'John Smith' or 'Jules'.
    add_library_item(db, png_a.read_bytes(), "png", "johnathan holding a blacksmith hammer and mint julep")
    add_library_item(db, png_b.read_bytes(), "png", "portrait of John Smith and Jules")

    plan = ReplacementPlan(
        [Rule("John Smith", "Alex Doe"), Rule("Jules", "Sam")],
        ignore_case=True,
    )
    dry = run_rewrite(data, plan, apply=False, console=_quiet_console())
    assert dry.preflight_blockers == []

    run_rewrite(data, plan, apply=True, console=_quiet_console())
    with closing(sqlite3.connect(db)) as conn:
        prompts = [
            row[0] for row in conn.execute("SELECT extracted_prompt FROM media_items ORDER BY id")
        ]
    assert prompts == [
        "johnathan holding a blacksmith hammer and mint julep",
        "portrait of Alex Doe and Sam",
    ]


def test_terminal_runtime_args_rewrites_prompt_code_and_custom_parameters(managed_install):
    data, db = managed_install
    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        chat_id = conn.execute(
            "INSERT INTO chats(name, created_at, updated_at) VALUES ('secretterm chat', ?, ?) RETURNING id",
            (timestamp, timestamp),
        ).fetchone()[0]
        rows = [
            (1, "tu-1", "run_code", "int-1", json.dumps({"code": "stimma.generate(prompt='secretterm portrait')"})),
            (2, "tu-2", "call_tool", "int-2", json.dumps({"tool_id": "comfy:flux", "parameters": {"positive": "secretterm scene", "negative": "blurry"}})),
            (3, "tu-3", "library", "int-3", json.dumps({"action": "tag", "tags": ["secretterm"], "collection_name": "secretterm set"})),
        ]
        for gen, tu_id, tool_name, intent_id, args_json in rows:
            conn.execute(
                "INSERT INTO runtime_jobs(chat_id, generation, tool_use_id, tool_name, args_hash, "
                "intent_id, state, decision, args_json, started_at) "
                "VALUES (?, ?, ?, ?, 'h', ?, 'done', 'none', ?, ?)",
                (chat_id, gen, tu_id, tool_name, intent_id, args_json, timestamp),
            )

    plan = ReplacementPlan([Rule("secretterm", "cleanterm")], ignore_case=True)
    dry = run_rewrite(data, plan, apply=False, console=_quiet_console())
    assert dry.preflight_blockers == []

    run_rewrite(data, plan, apply=True, console=_quiet_console())
    with closing(sqlite3.connect(db)) as conn:
        stored = [
            json.loads(row[0])
            for row in conn.execute("SELECT args_json FROM runtime_jobs ORDER BY generation")
        ]
    assert stored[0] == {"code": "stimma.generate(prompt='cleanterm portrait')"}
    assert stored[1] == {"tool_id": "comfy:flux", "parameters": {"positive": "cleanterm scene", "negative": "blurry"}}
    assert stored[2] == {"action": "tag", "tags": ["cleanterm"], "collection_name": "cleanterm set"}


def test_word_boundary_and_pipe_punctuation_in_fts_and_text(managed_install, tmp_path):
    data, db = managed_install
    png_a = tmp_path / "a.png"
    png_b = tmp_path / "b.png"
    Image.new("RGB", (2, 2), "red").save(png_a)
    Image.new("RGB", (2, 2), "blue").save(png_b)
    add_library_item(db, png_a.read_bytes(), "png", "shot on iPhone 14, page 19 layout, age 190")
    add_library_item(db, png_b.read_bytes(), "png", "portrait |14, age 19 studio")

    plan = ReplacementPlan(
        [Rule("|14", "|99"), Rule("age 19", "adult")],
        ignore_case=True,
        word_boundary=True,
    )
    dry = run_rewrite(data, plan, apply=False, console=_quiet_console())
    assert dry.preflight_blockers == []

    run_rewrite(data, plan, apply=True, console=_quiet_console())
    with closing(sqlite3.connect(db)) as conn:
        prompts = [
            row[0] for row in conn.execute("SELECT extracted_prompt FROM media_items ORDER BY id")
        ]
    assert prompts == [
        "shot on iPhone 14, page 19 layout, age 190",
        "portrait |99, adult studio",
    ]


def test_filename_rewrite_renames_managed_compat_and_external_files_and_updates_db(
    managed_install, tmp_path
):
    data, db = managed_install
    managed_png = _make_png(tmp_path / "managed.png", "age 19 portrait")
    _obj, orig_compat, managed_id = add_library_item(db, managed_png, "png", "age 19 portrait")
    named_compat = orig_compat.with_name("age 19_portrait.png")
    orig_compat.rename(named_compat)

    ext_dir = tmp_path / "external"
    ext_dir.mkdir()
    ext_file = ext_dir / "age 19_shot.png"
    ext_bytes = _make_png(ext_file, "clean prompt")
    ext_hash = hashlib.sha256(ext_bytes).hexdigest()

    named_rel = named_compat.relative_to(db.parent).as_posix()
    expected_new_rel = named_compat.with_name("adult_portrait.png").relative_to(db.parent).as_posix()

    timestamp = "2026-01-01 00:00:00"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE media_items SET file_path=?, original_filename=? WHERE id=?",
            (named_rel, "age 19_portrait.png", managed_id),
        )
        ext_storage_id = conn.execute(
            "INSERT INTO storage_objects(kind, external_path, expected_hash, file_size, state, created_at) "
            "VALUES ('external', ?, ?, ?, 'available', ?) RETURNING id",
            (str(ext_file), ext_hash, len(ext_bytes), timestamp),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO media_items(file_path, original_filename, file_hash, file_size, file_format, "
            "width, height, megapixels, indexed_date, storage_object_id, extracted_prompt) "
            "VALUES (?, ?, ?, ?, 'png', 2, 2, 0.000004, ?, ?, 'clean prompt')",
            (str(ext_file), "age 19_shot.png", ext_hash, len(ext_bytes), timestamp, ext_storage_id),
        )

    plan = ReplacementPlan(
        [Rule("age 19", "adult")],
        ignore_case=True,
        word_boundary=True,
    )
    dry = run_rewrite(data, plan, apply=False, console=_quiet_console())
    assert dry.preflight_blockers == []

    run_rewrite(data, plan, apply=True, console=_quiet_console())
    new_compat = named_compat.with_name("adult_portrait.png")
    new_ext = ext_dir / "adult_shot.png"
    assert not named_compat.exists()
    assert new_compat.exists()
    assert not ext_file.exists()
    assert new_ext.exists()

    with closing(sqlite3.connect(db)) as conn:
        managed_row = conn.execute(
            "SELECT file_path, original_filename FROM media_items WHERE id=?", (managed_id,)
        ).fetchone()
        ext_storage_row = conn.execute(
            "SELECT external_path FROM storage_objects WHERE id=?", (ext_storage_id,)
        ).fetchone()
        ext_media_row = conn.execute(
            "SELECT file_path, original_filename FROM media_items WHERE storage_object_id=?",
            (ext_storage_id,),
        ).fetchone()
    assert managed_row == (expected_new_rel, "adult_portrait.png")
    assert ext_storage_row == (str(new_ext),)
    assert ext_media_row == (str(new_ext), "adult_shot.png")


def test_filename_rename_collision_rejected_in_preflight(managed_install, tmp_path):
    data, db = managed_install
    png_bytes = _make_png(tmp_path / "img.png", "clean prompt")
    _obj, orig_compat, media_id = add_library_item(db, png_bytes, "png", "clean prompt")
    src = orig_compat.with_name("age 19_dup.png")
    orig_compat.rename(src)
    existing_target = orig_compat.with_name("adult_dup.png")
    existing_target.write_bytes(b"already here")

    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE media_items SET file_path=? WHERE id=?",
            (src.relative_to(db.parent).as_posix(), media_id),
        )

    plan = ReplacementPlan([Rule("age 19", "adult")], ignore_case=True, word_boundary=True)
    dry = run_rewrite(data, plan, apply=False, console=_quiet_console())
    assert any("already exists on disk" in b for b in dry.preflight_blockers)
    with pytest.raises(RewriteError, match="already exists on disk"):
        run_rewrite(data, plan, apply=True, console=_quiet_console())
    assert src.exists()
    assert existing_target.read_bytes() == b"already here"
