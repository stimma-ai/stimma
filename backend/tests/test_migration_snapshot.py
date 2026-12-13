"""A failed SQLite DDL migration must leave a retryable database."""
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Timer

import pytest
from alembic import command

from utils.migrations import get_alembic_config, run_migrations_for_profile


def test_failed_migration_restores_schema_version_and_wal(tmp_path):
    # Use the real config/env, with temporary revision scripts selected by an ini.
    scripts = tmp_path / "alembic"
    scripts.mkdir()
    (scripts / "versions").mkdir()
    source_env = Path(__file__).parents[1] / "alembic" / "env.py"
    (scripts / "env.py").write_text(source_env.read_text())
    path = tmp_path / "profile.db"
    config = get_alembic_config(str(path))
    # The runner takes the same config path used by get_alembic_config.
    config.set_main_option("script_location", str(scripts))
    (scripts / "versions" / "base.py").write_text('''
from alembic import op
revision = "snapshot_base"
down_revision = None
def upgrade():
    op.execute("CREATE TABLE retained (value TEXT)")
def downgrade():
    pass
''')
    command.upgrade(config, "head")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("INSERT INTO retained VALUES ('original')")
        connection.commit()
    failing = scripts / "versions" / "next.py"
    failing.write_text('''
from alembic import op
revision = "snapshot_next"
down_revision = "snapshot_base"
def upgrade():
    op.execute("CREATE TABLE partial (id INTEGER)")
    op.execute("INSERT INTO nonexistent VALUES (1)")
def downgrade():
    pass
''')
    # Exercise the public runner without patching any DB or Alembic operations.
    import utils.migrations as migrations
    original_config = migrations.get_alembic_config
    try:
        migrations.get_alembic_config = lambda db_path: config
        with pytest.raises(Exception, match="nonexistent"):
            run_migrations_for_profile("test", str(path), exclusive_access=True)
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("SELECT value FROM retained").fetchall() == [("original",)]
            assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("snapshot_base",)
            assert connection.execute("SELECT name FROM sqlite_master WHERE name='partial'").fetchall() == []
        snapshot = path.with_name(path.name + ".pre-migration")
        assert not snapshot.exists()  # Recovery consumes the snapshot without copying it.
        assert not Path(f"{path}-wal").exists()
        assert not Path(f"{path}-shm").exists()
        failing.write_text(failing.read_text().replace('    op.execute("INSERT INTO nonexistent VALUES (1)")\n', ''))
        run_migrations_for_profile("test", str(path), exclusive_access=True)
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("snapshot_next",)
            assert connection.execute("SELECT value FROM retained").fetchall() == [("original",)]
        assert not snapshot.exists()  # Successful migration removes the safety snapshot.
        run_migrations_for_profile("test", str(path))
        assert not snapshot.exists()
        assert list(tmp_path.glob("*.pre-migration")) == []

        fresh = tmp_path / "fresh.db"
        fresh_config = original_config(str(fresh))
        fresh_config.set_main_option("script_location", str(scripts))
        migrations.get_alembic_config = lambda db_path: fresh_config
        run_migrations_for_profile("fresh", str(fresh), exclusive_access=True)
        assert not fresh.with_name(fresh.name + ".pre-migration").exists()
    finally:
        migrations.get_alembic_config = original_config


def test_failed_migration_restores_with_less_than_two_databases_free(tmp_path, monkeypatch):
    import utils.migrations as migrations
    from types import SimpleNamespace

    path = tmp_path / "profile.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE retained (value TEXT)")
        connection.execute("INSERT INTO retained VALUES ('original')")
        connection.commit()
    size = path.stat().st_size
    monkeypatch.setattr(migrations.shutil, "disk_usage", lambda _: SimpleNamespace(free=int(size * 1.5)))

    def fail_upgrade(*args):
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE partial (id INTEGER)")
        raise RuntimeError("failed upgrade")

    def no_room_for_copy(*args):
        raise OSError("no space for another database copy")

    monkeypatch.setattr(migrations.command, "upgrade", fail_upgrade)
    monkeypatch.setattr(migrations.shutil, "copyfileobj", no_room_for_copy)
    with pytest.raises(RuntimeError, match="failed upgrade"):
        run_migrations_for_profile("test", str(path), exclusive_access=True)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT value FROM retained").fetchall() == [("original",)]
        assert not connection.execute("SELECT name FROM sqlite_master WHERE name='partial'").fetchall()
    assert not path.with_name(path.name + ".pre-migration").exists()


@pytest.mark.parametrize("exclusive_access", [False, True])
def test_held_wal_connection_prevents_migration_and_preserves_snapshot(tmp_path, monkeypatch, exclusive_access):
    import utils.migrations as migrations

    monkeypatch.setattr(migrations, "_EXCLUSIVE_ACCESS_TIMEOUT_SECONDS", 0.05)
    path = tmp_path / "profile.db"
    with closing(sqlite3.connect(path)) as held:
        held.execute("PRAGMA journal_mode=WAL")
        held.execute("CREATE TABLE retained (value TEXT)")
        held.commit()
        upgraded = []
        monkeypatch.setattr(migrations.command, "upgrade", lambda *args: upgraded.append(True))
        with pytest.raises(RuntimeError, match="Stop.*restart"):
            run_migrations_for_profile("test", str(path), exclusive_access=exclusive_access)
        assert not upgraded
        snapshot = path.with_name(path.name + ".pre-migration")
        assert snapshot.exists()
        held.execute("INSERT INTO retained VALUES ('still original')")
        held.commit()
        assert held.execute("SELECT value FROM retained").fetchall() == [("still original",)]
        with closing(sqlite3.connect(snapshot)) as connection:
            assert connection.execute("SELECT value FROM retained").fetchall() == []


def test_migration_waits_for_transient_wal_connection(tmp_path, monkeypatch):
    import utils.migrations as migrations

    path = tmp_path / "profile.db"
    with closing(sqlite3.connect(path, check_same_thread=False)) as held:
        held.execute("PRAGMA journal_mode=WAL")
        held.execute("CREATE TABLE retained (value TEXT)")
        held.execute("INSERT INTO retained VALUES ('original')")
        held.commit()

        release = Timer(0.1, held.close)
        require_exclusive_access = migrations._require_exclusive_access

        def wait_for_access(path, exclusive_access):
            # Release only after the exclusive-access check starts, so an
            # immediate refusal cannot pass by racing the snapshot backup.
            release.start()
            require_exclusive_access(path, exclusive_access)

        def upgrade(config, revision):
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("CREATE TABLE migrated (id INTEGER)")

        monkeypatch.setattr(migrations, "_require_exclusive_access", wait_for_access)
        monkeypatch.setattr(migrations.command, "upgrade", upgrade)
        try:
            run_migrations_for_profile("test", str(path), exclusive_access=True)
        finally:
            release.join()

    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT value FROM retained").fetchall() == [("original",)]
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='migrated'").fetchone() == ("migrated",)
    assert not path.with_name(path.name + ".pre-migration").exists()


def test_stale_pre_migration_snapshot_removed_when_already_at_head(tmp_path):
    import utils.migrations as migrations

    scripts = tmp_path / "alembic"
    scripts.mkdir()
    (scripts / "versions").mkdir()
    source_env = Path(__file__).parents[1] / "alembic" / "env.py"
    (scripts / "env.py").write_text(source_env.read_text())
    path = tmp_path / "profile.db"
    config = get_alembic_config(str(path))
    config.set_main_option("script_location", str(scripts))
    (scripts / "versions" / "base.py").write_text('''
from alembic import op
revision = "stale_head"
down_revision = None
def upgrade():
    op.execute("CREATE TABLE retained (value TEXT)")
def downgrade():
    pass
''')
    command.upgrade(config, "head")
    stale = path.with_name(path.name + ".pre-migration")
    stale.write_bytes(b"stale-snapshot")

    original_config = migrations.get_alembic_config
    try:
        migrations.get_alembic_config = lambda db_path: config
        run_migrations_for_profile("test", str(path), exclusive_access=True)
        assert not stale.exists()
    finally:
        migrations.get_alembic_config = original_config



def test_snapshot_flushes_through_a_writable_handle(tmp_path, monkeypatch):
    # Windows rejects fsync on read-only handles (EBADF), which stopped every
    # migrating Windows profile from starting. Model that rule on any OS.
    import fcntl
    import os

    import utils.migrations as migrations

    real_fsync = os.fsync

    def windows_fsync(fd):
        if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
            raise OSError(9, "Bad file descriptor")
        real_fsync(fd)

    scripts = tmp_path / "alembic"
    (scripts / "versions").mkdir(parents=True)
    (scripts / "env.py").write_text((Path(__file__).parents[1] / "alembic" / "env.py").read_text())
    path = tmp_path / "profile.db"
    config = get_alembic_config(str(path))
    config.set_main_option("script_location", str(scripts))
    (scripts / "versions" / "base.py").write_text('''
from alembic import op
revision = "flush_base"
down_revision = None
def upgrade():
    op.execute("CREATE TABLE retained (value TEXT)")
def downgrade():
    pass
''')
    command.upgrade(config, "head")
    (scripts / "versions" / "next.py").write_text('''
from alembic import op
revision = "flush_next"
down_revision = "flush_base"
def upgrade():
    op.execute("CREATE TABLE added (id INTEGER)")
def downgrade():
    pass
''')
    monkeypatch.setattr(migrations, "get_alembic_config", lambda db_path: config)
    monkeypatch.setattr(migrations.os, "fsync", windows_fsync)
    run_migrations_for_profile("test", str(path), exclusive_access=True)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("flush_next",)


def _two_step_scripts(tmp_path, second_body):
    scripts = tmp_path / "alembic"
    (scripts / "versions").mkdir(parents=True)
    (scripts / "env.py").write_text((Path(__file__).parents[1] / "alembic" / "env.py").read_text())
    path = tmp_path / "profile.db"
    config = get_alembic_config(str(path))
    config.set_main_option("script_location", str(scripts))
    (scripts / "versions" / "base.py").write_text('''
from alembic import op
revision = "marker_base"
down_revision = None
def upgrade():
    op.execute("CREATE TABLE retained (value TEXT)")
def downgrade():
    pass
''')
    command.upgrade(config, "head")
    (scripts / "versions" / "next.py").write_text(f'''
from alembic import op
from pathlib import Path
revision = "marker_next"
down_revision = "marker_base"
def upgrade():
    Path({str(tmp_path / "saw_marker")!r}).write_text(str(Path({str(path) + ".migrating"!r}).exists()))
{second_body}
def downgrade():
    pass
''')
    return path, config


@pytest.mark.parametrize("fails", [False, True])
def test_schema_upgrade_is_marked_only_while_it_may_be_partial(tmp_path, monkeypatch, fails):
    import utils.migrations as migrations
    body = '    op.execute("INSERT INTO nonexistent VALUES (1)")' if fails else '    op.execute("CREATE TABLE added (id INTEGER)")'
    path, config = _two_step_scripts(tmp_path, body)
    monkeypatch.setattr(migrations, "get_alembic_config", lambda db_path: config)
    if fails:
        with pytest.raises(Exception, match="nonexistent"):
            run_migrations_for_profile("test", str(path), exclusive_access=True)
    else:
        run_migrations_for_profile("test", str(path), exclusive_access=True)
    assert (tmp_path / "saw_marker").read_text() == "True"
    # Finished or rolled back: nothing is left partly migrated.
    assert not Path(f"{path}.migrating").exists()


def test_refusing_an_open_database_leaves_it_unmarked(tmp_path, monkeypatch):
    import utils.migrations as migrations
    path, config = _two_step_scripts(tmp_path, '    op.execute("CREATE TABLE added (id INTEGER)")')
    monkeypatch.setattr(migrations, "get_alembic_config", lambda db_path: config)
    monkeypatch.setattr(migrations, "_EXCLUSIVE_ACCESS_TIMEOUT_SECONDS", 0.2)
    holder = sqlite3.connect(path)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("SELECT 1 FROM retained").fetchall()
    try:
        with pytest.raises(RuntimeError, match="Cannot safely migrate"):
            run_migrations_for_profile("test", str(path), exclusive_access=True)
    finally:
        holder.close()
    assert not (tmp_path / "saw_marker").exists()
    assert not Path(f"{path}.migrating").exists()
    run_migrations_for_profile("test", str(path), exclusive_access=True)
    assert (tmp_path / "saw_marker").read_text() == "True"
    assert not Path(f"{path}.migrating").exists()


def test_stale_marker_is_cleared_once_the_schema_is_current(tmp_path, monkeypatch):
    import utils.migrations as migrations
    path, config = _two_step_scripts(tmp_path, '    op.execute("CREATE TABLE added (id INTEGER)")')
    monkeypatch.setattr(migrations, "get_alembic_config", lambda db_path: config)
    run_migrations_for_profile("test", str(path), exclusive_access=True)
    Path(f"{path}.migrating").write_bytes(b"")
    run_migrations_for_profile("test", str(path))
    assert not Path(f"{path}.migrating").exists()
