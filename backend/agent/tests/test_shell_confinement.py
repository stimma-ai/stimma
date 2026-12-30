"""The agent's programs can't reach Stimma's own files, and normal work still runs.

Everything here runs real commands against made-up files in a temporary data
folder; nothing is mocked except where Stimma thinks its data lives.
"""

import asyncio
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.v2 import confine_exec, shell_confinement
from agent.v2.shell_confinement import PRIVATE_NOTE, confined_command, private_roots, program_environment
from agent.v2.tools.bash import bash

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="programs are not confined on Windows")

TOKEN = "synthetic-sign-in-token"
ROW = "synthetic-database-row"


def _method_works(method: str) -> bool:
    code = (
        "import sys, json; sys.path.insert(0, sys.argv[1]); import confine_exec as c;"
        "sys.exit(0 if c.confine(json.loads(sys.argv[2])) else 1)"
    )
    policy = {"private": [], "writable": [], "readonly": [], "ports": [], "methods": [method]}
    folder = str(Path(confine_exec.__file__).parent)
    return subprocess.run([sys.executable, "-I", "-S", "-c", code, folder, json.dumps(policy)]).returncode == 0


# "default" is whatever this computer uses, and is never skipped: a computer
# that can't confine the shell fails these tests.
@pytest.fixture(params=["default", "namespace", "landlock"] if sys.platform.startswith("linux") else ["default"])
def install(request, tmp_path, monkeypatch):
    """A made-up Stimma install with the current chat's workspace in it."""
    if request.param != "default":
        if not _method_works(request.param):
            pytest.skip(f"this computer has no {request.param} support")
        monkeypatch.setattr(shell_confinement, "_LINUX_METHODS", (request.param,))

    tmp_path = tmp_path.resolve()
    data, cache = tmp_path / "install" / "data", tmp_path / "install" / "cache"
    profile = data / "default"
    workspace = profile / "projects" / "3" / "chats" / "7" / "workspace"
    project = profile / "projects" / "3" / "workspace"
    other_chat = profile / "chats" / "8" / "workspace"
    for folder in (workspace, project, other_chat, cache, data / "second-profile", tmp_path / "home"):
        folder.mkdir(parents=True)
    (data / "auth_tokens.json").write_text(TOKEN)
    (data / "config.yaml").write_text(TOKEN)
    (cache / "secret.json").write_text(TOKEN)
    (other_chat / "notes.txt").write_text(TOKEN)
    for database in (profile / "stimma_v1.db", data / "second-profile" / "stimma_v1.db"):
        with sqlite3.connect(database) as db:
            db.execute("pragma synchronous = off")
            db.execute("create table t (v text)")
            db.execute("insert into t values (?)", (ROW,))
        db.close()

    monkeypatch.setenv("STIMMA_DATA_DIR", str(data))
    monkeypatch.setenv("STIMMA_CACHE_DIR", str(cache))
    from core.profile_context import set_current_profile
    set_current_profile("default")
    return SimpleNamespace(
        root=tmp_path, data=data, cache=cache, profile=profile, workspace=workspace, project=project,
        other_chat=other_chat, token=data / "auth_tokens.json", database=profile / "stimma_v1.db")


async def _run(install, command, **kwargs):
    return await bash(
        command, workspace_dir=str(install.workspace), project_workspace_dir=str(install.project), **kwargs)


def _python(code: str) -> str:
    return f"{sys.executable} -c '{code}'"


# -- Stimma's own files ------------------------------------------------------

@pytest.mark.asyncio
async def test_token_config_cache_and_other_chats_cannot_be_read(install):
    for path in (install.token, install.data / "config.yaml", install.cache / "secret.json",
                 install.other_chat / "notes.txt"):
        assert path.read_text() == TOKEN
        result = await _run(install, f"cat {path}")
        assert TOKEN not in result
        assert PRIVATE_NOTE in result
    assert TOKEN not in await _run(install, "cat ../../../../../chats/8/workspace/notes.txt")
    for folder in (install.data, install.profile, install.other_chat.parent.parent):
        assert "stimma_v1" not in (listing := await _run(install, f"ls {folder}")) and "8" not in listing.split()


@pytest.mark.asyncio
async def test_profile_databases_cannot_be_opened_or_changed(install):
    for database in (install.database, install.data / "second-profile" / "stimma_v1.db"):
        before = database.read_bytes()
        result = await _run(install, _python(
            f'import sqlite3; print(sqlite3.connect("{database}").execute("select v from t").fetchall())'))
        assert ROW not in result and "Error" in result
        await _run(install, _python(f'import os; os.truncate("{database}", 0)'))
        await _run(install, f"echo damage >> {database}; rm -f {database}; mv {database} taken.db")
        assert database.read_bytes() == before


@pytest.mark.asyncio
async def test_private_folders_cannot_be_written(install):
    await _run(install, f"echo x > {install.data}/new; echo x > {install.token}; mkdir {install.profile}/chats/9")
    assert install.token.read_text() == TOKEN
    assert not (install.data / "new").exists()
    assert not (install.profile / "chats" / "9").exists()


@pytest.mark.asyncio
async def test_links_do_not_lead_to_private_files(install):
    result = await _run(install, f"ln -s {install.token} soft; cat soft; ln {install.token} hard; cat hard")
    assert TOKEN not in result
    # Repointing a link Stimma made doesn't add its target.
    assert TOKEN not in await _run(install, f"rm -f skills; ln -s {install.data} skills; cat skills/config.yaml")


@pytest.mark.asyncio
async def test_child_and_detached_programs_are_covered(install):
    marker = install.workspace / "done"
    await _run(install, f"(cat {install.token} > stolen; touch done) >/dev/null 2>&1 </dev/null & disown")
    for _ in range(100):
        if marker.exists():
            break
        await asyncio.sleep(0.05)
    assert marker.exists()
    assert (install.workspace / "stolen").read_text() == ""


@pytest.mark.asyncio
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux paths")
async def test_proc_and_new_namespaces_do_not_lead_back(install):
    me = os.getpid()
    fd = os.open(install.token, os.O_RDONLY)
    os.set_inheritable(fd, True)
    try:
        result = await _run(install, (
            f"cat /proc/{me}/root{install.token}; cat /proc/{me}/cwd/x; cat /proc/{me}/fd/{fd}; cat <&{fd}; "
            f"tr '\\0' '\\n' < /proc/{me}/environ; "
            f"unshare -Urm sh -c 'umount {install.data}; cat {install.token}'; "
            f"nsenter -t {me} -U -m --preserve-credentials cat {install.token}"))
    finally:
        os.close(fd)
    assert TOKEN not in result
    assert "PYTEST_CURRENT_TEST" not in result


@pytest.mark.asyncio
async def test_unix_sockets_are_refused(install):
    import socket
    import tempfile

    # The keyring, the service manager and container daemons listen on these.
    with tempfile.TemporaryDirectory(dir="/tmp") as folder, socket.socket(socket.AF_UNIX) as server:
        path = f"{folder}/s"
        server.bind(path)
        server.listen()
        code = f'import socket; s = socket.socket(socket.AF_UNIX); s.connect("{path}"); print("connected")'
        assert "connected" in subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True).stdout
        result = await _run(install, _python(code))
    assert "PermissionError" in result and not result.startswith("connected")


@pytest.mark.asyncio
async def test_backend_port_is_refused_and_other_local_servers_work(install, monkeypatch):
    if sys.platform.startswith("linux") and confine_exec.landlock_abi() < 4:
        pytest.skip("this kernel can't refuse ports")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"answered")

        def log_message(self, *args):
            pass

    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        backend, other = (server.server_port for server in servers)
        monkeypatch.setattr("core.listener._port", backend)
        for host in ("127.0.0.1", "localhost"):
            assert "answered" not in await _run(install, f"curl -sS http://{host}:{backend}/")
        assert "answered" in await _run(install, f"curl -sS http://127.0.0.1:{other}/")
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


@pytest.mark.asyncio
async def test_secrets_are_not_in_the_environment(install, monkeypatch):
    for name in ("STIMMA_SUPERVISOR_TOKEN", "GEMINI_API_KEY", "HF_TOKEN", "AWS_SECRET_ACCESS_KEY", "DB_PASSWORD"):
        monkeypatch.setenv(name, TOKEN)
    monkeypatch.setenv("ORDINARY_SETTING", "kept")
    result = await _run(install, "env")
    assert TOKEN not in result and "STIMMA_" not in result
    assert "ORDINARY_SETTING=kept" in result and "PATH=" in result


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS keychain")
async def test_keychain_is_refused(install):
    keychain = install.workspace / "made-up.keychain"
    read = f"security find-generic-password -s made-up-service -w {keychain}"
    subprocess.run(["security", "create-keychain", "-p", "x", str(keychain)], check=True)
    try:
        subprocess.run(["security", "add-generic-password", "-s", "made-up-service", "-a", "a", "-w", TOKEN,
                        str(keychain)], check=True)
        assert TOKEN in subprocess.run(read.split(), capture_output=True, text=True).stdout
        assert TOKEN not in await _run(install, read)
    finally:
        subprocess.run(["security", "delete-keychain", str(keychain)], check=False)


def test_a_library_on_another_disk_is_private(install):
    disk = install.root / "disk"
    disk.mkdir()
    (install.profile / "objects").symlink_to(disk)
    assert disk in private_roots()


@pytest.mark.asyncio
async def test_server_folder_keeps_only_its_programs(install, monkeypatch):
    server = install.root / "install"
    (server / "backups").mkdir()
    (server / "backups" / "config.yaml").write_text(TOKEN)
    (server / "app").mkdir()
    (server / "app" / "tool").write_text("bundled program")
    monkeypatch.setenv("STIMMA_HEADLESS_ROOT", str(server))
    assert TOKEN not in await _run(install, f"cat {server}/backups/config.yaml")
    assert "bundled program" in await _run(install, f"cat {server}/app/tool")
    await _run(install, f"echo changed > {server}/app/tool; echo x > {server}/app/new")
    assert (server / "app" / "tool").read_text() == "bundled program"
    assert not (server / "app" / "new").exists()


@pytest.mark.asyncio
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux mechanisms")
async def test_shell_is_refused_when_nothing_can_confine_it(install, monkeypatch):
    monkeypatch.setattr(shell_confinement, "_LINUX_METHODS", ())
    result = await _run(install, "touch ran; echo ran")
    assert confine_exec.UNAVAILABLE in result
    assert not (install.workspace / "ran").exists()
    # Programs whose arguments are already checked still run.
    optional = confined_command(["echo", "ran"], install.workspace, required=False)
    assert subprocess.run(optional, capture_output=True, text=True).stdout == "ran\n"


# -- normal work -------------------------------------------------------------

@pytest.mark.asyncio
async def test_workspace_project_temp_and_the_users_files_work(install):
    from agent.v2.tools._workspace_files import ensure_skills_mount

    ensure_skills_mount(install.workspace)
    own = install.root / "home"
    (own / "photo.txt").write_text("mine")
    result = await _run(install, (
        "set -e; pwd; mkdir -p a/b; echo one > a/b/f; mv a/b/f a/g; cat a/g; rm -r a; "
        f"cp {own}/photo.txt {install.project}/p; mv {install.project}/p q; cat q; echo; echo out > {own}/new; "
        "echo skill > skills/mine.md; yes | head -1; "
        + _python("import asyncio; asyncio.run(asyncio.sleep(0))") + "; echo finished"))
    assert result.split()[0] == str(install.workspace)
    assert "finished" in result, result
    assert (own / "new").read_text() == "out\n"
    assert (install.profile / "stimpacks" / "mine.md").read_text() == "skill\n"


@pytest.mark.asyncio
async def test_temp_files_work(install, tmp_path_factory):
    # Landlock allows no new entries in the folders that lead to a private one,
    # and here Stimma's data is itself in the temp folder.
    folder = "/dev/shm" if sys.platform.startswith("linux") else "/tmp"
    assert "temp" in await _run(install, f"t=$(mktemp {folder}/stimma.XXXXXX) && echo temp > $t && cat $t && rm $t")


async def _appears(path):
    async with asyncio.timeout(10):
        while not path.exists():
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_timeout_and_cancellation_end_the_whole_command(install):
    beat = "(while true; do date +%s%N >> beat; sleep 0.05; done) & wait"
    beats = install.workspace / "beat"

    async def stopped():
        await asyncio.sleep(0.3)
        size = beats.stat().st_size
        await asyncio.sleep(0.3)
        return beats.stat().st_size == size

    started = time.monotonic()
    assert "timed out after 1s" in await _run(install, beat, timeout=1)
    assert time.monotonic() - started < 10
    assert await stopped()

    beats.unlink()
    task = asyncio.create_task(_run(install, beat))
    await _appears(beats)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await stopped()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["cancel", "shutdown"])
async def test_programs_left_by_a_finished_shell_are_ended(install, how):
    from agent.v2.tools.bash import stop_running_commands

    beats = install.workspace / "beat"
    # The shell exits at once; the loop keeps its output open.
    task = asyncio.create_task(_run(install, "(while true; do echo x >> beat; sleep 0.05; done) &"))
    await _appears(beats)
    await asyncio.sleep(0.3)
    if how == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        stop_running_commands()
        await asyncio.wait_for(task, 5)
    await asyncio.sleep(0.2)
    size = beats.stat().st_size
    await asyncio.sleep(0.3)
    assert beats.stat().st_size == size


@pytest.mark.asyncio
async def test_background_program_runs_until_shutdown(install):
    from agent.v2.tools import bash as bash_tool

    beats = install.workspace / "beat"
    await _run(install, "(while true; do echo x >> beat; sleep 0.05; done) > /dev/null 2>&1 &")
    await _appears(beats)
    # Still there for the next command, which must not drop it from tracking.
    await _run(install, "true")
    size = beats.stat().st_size
    await asyncio.sleep(0.3)
    assert beats.stat().st_size > size
    bash_tool.stop_running_commands()
    await asyncio.sleep(0.2)
    size = beats.stat().st_size
    await asyncio.sleep(0.3)
    assert beats.stat().st_size == size


def test_launcher_imports_on_windows():
    code = (
        "import ctypes, runpy, sys\n"
        "def refuse(*a, **k): raise TypeError('no name')\n"
        "ctypes.CDLL = refuse; sys.platform = 'win32'\n"
        f"runpy.run_path({confine_exec.__file__!r}, run_name='imported')\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.asyncio
@pytest.mark.skipif(not (shutil.which("magick") or shutil.which("convert")), reason="ImageMagick is not installed")
async def test_imagemagick_works(install):
    tool = "magick" if shutil.which("magick") else "convert"
    await _run(install, f"{tool} -size 8x8 xc:red a.png")
    assert (install.workspace / "a.png").read_bytes().startswith(b"\x89PNG")


@pytest.mark.asyncio
@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg is not installed")
async def test_ffmpeg_from_the_shell_and_run_code(install):
    from agent.v2.code_runtime import StimmaSDK

    await _run(install, "ffmpeg -v error -f lavfi -i color=c=red:s=64x64:d=0.2 shell.mp4")
    assert (install.workspace / "shell.mp4").stat().st_size > 0

    sdk = object.__new__(StimmaSDK)
    sdk.workspace_dir, sdk.project_workspace_dir, sdk.session = install.workspace, install.project, None
    probe = await sdk.ffprobe("-v", "error", "-show_entries", "stream=width", "-of", "csv=p=0", "shell.mp4")
    assert probe.stdout.strip() == "64"
    # A path the argument check doesn't recognize as one.
    leak = await sdk.ffprobe("-v", "error", "-f", "data", "-show_data", "-show_packets",
                             f"file:{install.token}", check=False)
    assert leak.returncode != 0 and "synthetic" not in leak.stdout


def test_program_environment_drops_only_stimma_and_secret_names(monkeypatch):
    monkeypatch.setenv("KEYBOARD_LAYOUT", "us")
    monkeypatch.setenv("OPENAI_API_KEY_2", "x")
    env = program_environment()
    assert "KEYBOARD_LAYOUT" in env and "OPENAI_API_KEY_2" not in env and "HOME" in env


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
async def test_ffmpeg_records_what_it_made_from_inside_the_workspace(install):
    from agent.v2.source_ledger import file_digest, read_ledger
    result = await _run(install, "ffmpeg -v error -f lavfi -i color=c=red:size=64x48 -frames:v 1 in.png"
                                 " && ffmpeg -v error -i in.png -vf negate out.png")
    assert "no output" in result, result
    made = file_digest(install.workspace / "out.png")
    source = file_digest(install.workspace / "in.png")
    assert read_ledger(install.workspace)["files"] == {source: {"sources": []}, made: {"sources": [source]}}
