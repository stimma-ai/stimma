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
