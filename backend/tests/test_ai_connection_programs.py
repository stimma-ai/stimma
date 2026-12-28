"""Claude and Antigravity plan connections behind /api/ai/connections.

The vendor programs are small fake scripts (``tests/helpers/fake_plan_programs.py``)
and downloads come from a local HTTP server, so nothing here reaches the
network or a real account.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from ai_connections import connection, picker, programs, sessions
from ai_connections import antigravity as agy_mod
from ai_connections import claude as claude_mod
from tests.helpers import fake_plan_programs as fakes

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake programs are POSIX scripts")

CLAUDE = claude_mod.provider
AGY = agy_mod.provider


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class Downloads:
    """A local file server standing in for the vendors' download sites."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.hits: list[str] = []
        files, hits = self.files, self.hits

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                hits.append(self.path)
                body = files.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()

    def claude_release(self, version: str, body: bytes, *, checksum: str | None = None):
        key = CLAUDE.platform_key()
        binary = "claude"
        self.files[f"/{claude_mod.CHANNEL}"] = version.encode() + b"\n"
        self.files[f"/{version}/manifest.json"] = json.dumps({"version": version, "platforms": {key: {
            "binary": binary, "checksum": checksum or hashlib.sha256(body).hexdigest(), "size": len(body)}}}).encode()
        self.files[f"/{version}/{key}/{binary}"] = body

    def agy_release(self, version: str, body: bytes):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo("antigravity")
            info.size = len(body)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(body))
        payload = buf.getvalue()
        path = f"/antigravity-cli/{version}-1/cli.tar.gz"
        self.files[path] = payload
        self.files[f"/manifests/{AGY.platform_key()}.json"] = json.dumps({
            "version": version, "url": self.base + path, "sha512": hashlib.sha512(payload).hexdigest()}).encode()


@pytest.fixture
def downloads():
    server = Downloads()
    yield server
    server.close()


def _reset(provider):
    provider._status_cache = None
    provider._refreshing = None
    provider._models_cache.clear()
    provider._latest_known = None


@pytest.fixture
def world(monkeypatch, tmp_path, downloads):
    """An isolated Stimma data dir, an empty PATH and home, and fake download sites."""
    data = tmp_path / "data"
    home = tmp_path / "home"
    fakebin = tmp_path / "bin"
    for d in (data, home, fakebin):
        d.mkdir()
    monkeypatch.setenv("STIMMA_DATA_DIR", str(data))
    monkeypatch.setenv("STIMMA_HARNESS_ISOLATED", "1")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("FAKE_PROGRAM_LOG", str(tmp_path / "runs.jsonl"))
    fakes.let_controls_through(monkeypatch)
    # Nothing in these tests may open a real browser.
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
        monkeypatch.delenv(name, raising=False)
    for opener in ("xdg-open", "open"):
        (fakebin / opener).write_text(f"#!/bin/sh\necho \"$1\" >> {tmp_path / 'opened.txt'}\n")
        (fakebin / opener).chmod(0o755)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-reach-the-program")
    monkeypatch.setenv("GEMINI_API_KEY", "should-not-reach-the-program")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(connection, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(CLAUDE, "download_base", downloads.base)
    monkeypatch.setattr(AGY, "manifest_base", downloads.base + "/manifests")
    monkeypatch.setattr(AGY, "download_prefix", downloads.base + "/antigravity-cli/")
    programs._version_cache.clear()
    for provider in (CLAUDE, AGY):
        _reset(provider)
    sessions.clear()
    # The model pickers and profile roles are covered in test_ai_connection_picker.
    picker_calls = []

    async def plan_connected(kind, models):
        picker_calls.append(("connected", kind, [m.id for m in models]))

    monkeypatch.setattr(picker, "plan_connected", plan_connected)
    monkeypatch.setattr(picker, "sync_models", lambda kind, models: picker_calls.append(("sync", kind)))
    monkeypatch.setattr(picker, "remove_models", lambda kind: picker_calls.append(("removed", kind)))

    class World:
        pass

    w = World()
    w.picker_calls = picker_calls
    w.data, w.home, w.bin, w.tmp = data, home, fakebin, tmp_path
    w.downloads = downloads
    w.runs = lambda: [json.loads(line) for line in (tmp_path / "runs.jsonl").read_text().splitlines()] \
        if (tmp_path / "runs.jsonl").exists() else []
    yield w
    sessions.clear()
    for provider in (CLAUDE, AGY):
        _reset(provider)


def install_managed(provider, kind: str, version: str = "9.1.0") -> Path:
    path = provider.managed.path_for(version)
    fakes.write(path, kind, version)
    provider.managed.activate(version)
    return path


@pytest.fixture
async def client(world):
    from routes.ai_connections import router

    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def wait_phase(client, session_id: str, phases: tuple[str, ...], timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        body = (await client.get(f"/api/ai/connections/sessions/{session_id}")).json()
        if body["phase"] in phases:
            return body
        if time.monotonic() > deadline:
            raise AssertionError(f"session stuck in {body}")
        await asyncio.sleep(0.05)


# ---------------------------------------------------------------------------
# Pure logic
# ---------------------------------------------------------------------------


class TestModelLists:
    def test_claude_ids_parse_to_series_and_version(self):
        assert claude_mod.parse_model_id("claude-opus-5-5") == ("opus", (5, 5))
        assert claude_mod.parse_model_id("claude-3-5-sonnet-20241022") == ("sonnet", (3, 5))
        assert claude_mod.parse_model_id("claude-opus-4-1-20250805[1m]") == ("opus", (4, 1))

    def test_claude_keeps_newest_per_series_with_defaults(self):
        raw = [
            {"value": "default", "resolvedModel": "claude-opus-5-5", "description": "Use the default"},
            {"value": "opus", "resolvedModel": "claude-opus-5-5", "description": "Opus 5.5 · Best",
             "supportsEffort": True, "supportedEffortLevels": ["low", "high"]},
            {"value": "claude-opus-4-1", "description": "Opus 4.1 · Legacy"},
            {"value": "haiku", "resolvedModel": "claude-haiku-5-5", "description": "Haiku 5.5 · Fast",
             "supportsEffort": False, "supportedEffortLevels": ["low"]},
            {"value": "sonnet", "resolvedModel": "claude-sonnet-5-5", "displayName": "Sonnet"},
        ]
        models = claude_mod.reduce_models(raw)
        assert [(m.id, m.name, m.series) for m in models] == [
            ("claude-opus-5-5", "Opus 5.5", "opus"),
            ("claude-haiku-5-5", "Haiku 5.5", "haiku"),
            ("claude-sonnet-5-5", "Sonnet 5.5", "sonnet"),
        ]
        assert models[0].efforts == ["low", "high"] and models[0].default_for == ["agent"]
        assert models[1].efforts == [] and models[1].default_for == ["fast"]

    def test_antigravity_folds_efforts_and_keeps_gemini_only(self):
        text = (
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n"
            "gemini-4-neon-low\tGemini 4 Neon (Low)\n"
            "gemini-3-neon-high\tGemini 3 Neon (High)\n"
            "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n"
            "gemini-4-carbon-low\tGemini 4 Carbon (Low)\n"
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
            "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
        )
        models = agy_mod.reduce_models(agy_mod.parse_models_text(text))
        assert [(m.id, m.name, m.series, m.efforts) for m in models] == [
            ("gemini-4-neon", "Gemini 4 Neon", "neon", ["low", "high", "xhigh"]),
            ("gemini-4-hydrogen", "Gemini 4 Hydrogen", "hydrogen", ["medium"]),
            ("gemini-4-carbon", "Gemini 4 Carbon", "carbon", ["low"]),
        ]
        assert models[0].default_for == ["agent"] and models[1].default_for == ["fast"]

    def test_antigravity_usage_reads_sign_in_and_limits(self):
        assert agy_mod.parse_usage("", "Error: Please sign in to view account usage.").signed_in is False
        ok = json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_fraction": 0,
                                                   "reset_time": "2026-12-04T02:58:24Z"}]},
            {"name": "Claude and GPT models", "buckets": [{"window": "weekly", "remaining_fraction": 0}]},
        ]}}})
        acct = agy_mod.parse_usage(ok, "")
        assert acct.signed_in and acct.limit.window == "5-hour" and acct.limit.resets_at == "2026-12-04T02:58:24Z"
        assert agy_mod.parse_usage("garbage", "boom") is None


class TestPrograms:
    def test_versions_compare_numerically(self):
        assert programs.is_newer("2.1.10", "2.1.9")
        assert not programs.is_newer("2.1.9", "2.1.10")
        assert programs.is_newer("2.1.0", "2.1.0-rc1")
        assert programs.is_newer("1.0.0", None)
        assert not programs.is_newer(None, "1.0.0")

    def test_finds_sign_in_address_in_terminal_output(self):
        out = ("If the browser didn't open, visit: \x1b]8;;https://claude.com/cai/oauth/authorize?a=1\x07"
               "\x1b[94mhttps://claude.com/cai/oauth/authorize?a=1\x1b[39m\x1b]8;;\x07\r\n")
        assert programs.find_url(out, ("oauth",)) == "https://claude.com/cai/oauth/authorize?a=1"

    def test_isolated_when_asked_or_headless(self, monkeypatch):
        monkeypatch.delenv("STIMMA_HARNESS_ISOLATED", raising=False)
        import headless_runtime

        monkeypatch.setattr(headless_runtime, "ENABLED", False)
        assert not programs.isolated()
        monkeypatch.setenv("STIMMA_HARNESS_ISOLATED", "1")
        assert programs.isolated()
        monkeypatch.delenv("STIMMA_HARNESS_ISOLATED")
        monkeypatch.setattr(headless_runtime, "ENABLED", True)
        monkeypatch.setattr(headless_runtime, "ROOT", Path("/volume"))
        assert programs.isolated() and programs.programs_root() == Path("/volume/programs")

    def test_windows_records_the_address_with_a_batch_file(self, monkeypatch, tmp_path):
        # Claude Code on Windows runs $BROWSER when set, else rundll32 (which
        # opens the browser before Stimma sees the address).
        monkeypatch.setattr(programs, "data_root", lambda: tmp_path)
        monkeypatch.setattr(programs.sys, "platform", "win32")
        env = programs.without_browser({"PATH": "C:\\Windows"}, tmp_path / "url.txt")
        recorder = tmp_path / "ai-connections-bin" / "record-browser.cmd"
        assert env["BROWSER"] == str(recorder) and env["PATH"] == "C:\\Windows"
        assert env["STIMMA_AUTH_URL_FILE"] == str(tmp_path / "url.txt")
        body = recorder.read_bytes()
        assert body.startswith(b"@echo off\r\n") and b"echo(!u!" in body and b"\n" not in body.replace(b"\r\n", b"")


class TestManagedInstall:
    async def test_claude_install_verifies_and_switches_atomically(self, world):
        body = fakes.script("claude", "9.2.0").encode()
        world.downloads.claude_release("9.2.0", body)
        seen = []
        release = await CLAUDE.latest_release()
        path = await CLAUDE.managed.install(release, seen.append)
        assert path.read_bytes() == body and os.access(path, os.X_OK)
        assert CLAUDE.managed.current_version() == "9.2.0" and seen[-1] == 100
        assert not list((CLAUDE.managed.dir / "versions").glob(".partial-*"))

    async def test_claude_install_rejects_a_bad_checksum(self, world):
        world.downloads.claude_release("9.2.0", b"tampered", checksum="0" * 64)
        release = await CLAUDE.latest_release()
        with pytest.raises(programs.ConnectionError_) as err:
            await CLAUDE.managed.install(release)
        assert err.value.code == "install_failed"
        assert CLAUDE.managed.current_version() is None

    async def test_antigravity_install_unpacks_the_tarball(self, world):
        body = fakes.script("agy", "1.9.0").encode()
        world.downloads.agy_release("1.9.0", body)
        release = await AGY.latest_release()
        assert release.algorithm == "sha512" and release.archive_member == "antigravity"
        path = await AGY.managed.install(release)
        assert path.name == "agy" and path.read_bytes() == body

    async def test_antigravity_rejects_a_foreign_download_address(self, world):
        world.downloads.files[f"/manifests/{AGY.platform_key()}.json"] = json.dumps({
            "version": "1.9.0", "url": "https://elsewhere.example/agy.tar.gz", "sha512": "a" * 128}).encode()
        with pytest.raises(programs.ConnectionError_):
            await AGY.latest_release()

    async def test_update_swaps_to_newer_version_between_sessions(self, world):
        install_managed(CLAUDE, "claude", "9.1.0")
        world.downloads.claude_release("9.3.0", fakes.script("claude", "9.3.0").encode())
        sessions.register(connection.Session(kind="claude", phase="signing_in"))
        await CLAUDE.update_managed()
        assert CLAUDE.managed.current_version() == "9.1.0", "never mid-session"
        sessions.clear()
        await CLAUDE.update_managed()
        assert CLAUDE.managed.current_version() == "9.3.0"
        assert CLAUDE.managed.path_for("9.1.0").exists(), "the previous version stays for running processes"

    async def test_update_leaves_programs_stimma_never_installed(self, world):
        world.downloads.claude_release("9.3.0", b"x")
        await CLAUDE.update_managed()
        assert CLAUDE.managed.current_version() is None and world.downloads.hits == []


# ---------------------------------------------------------------------------
# Routes: Claude
# ---------------------------------------------------------------------------


class TestClaudeRoutes:
    async def test_overview_lists_every_kind_and_survives_other_providers(self, client, monkeypatch):
        import ai_connections

        real = ai_connections.get_provider

        def flaky(kind):
            if kind == "chatgpt":
                raise ImportError("not built yet")
            return real(kind)

        monkeypatch.setattr("routes.ai_connections.get_provider", flaky)
        body = (await client.get("/api/ai/connections")).json()
        assert body["headless"] is False
        assert set(body["connections"]) == {"claude", "chatgpt", "antigravity"}
        assert body["connections"]["claude"]["state"] == "not_installed"
        assert body["connections"]["chatgpt"]["state"] == "error"
        assert (await client.post("/api/ai/connections/chatgpt/connect")).status_code == 503
        assert (await client.get("/api/ai/connections/nope/models")).status_code == 404
        assert (await client.get("/api/ai/connections/sessions/missing")).status_code == 404

    async def test_connect_installs_then_signs_in(self, client, world, monkeypatch):
        world.downloads.claude_release("9.2.0", fakes.script("claude", "9.2.0").encode())
        monkeypatch.setenv("FAKE_BROWSER_COMPLETES", "1")
        session = (await client.post("/api/ai/connections/claude/connect")).json()
        assert session["kind"] == "claude"
        done = await wait_phase(client, session["id"], ("done", "error"))
        assert done["phase"] == "done", done
        status = (await client.get("/api/ai/connections")).json()["connections"]["claude"]
        assert status["state"] == "connected"
        assert status["program"] == {"name": "Claude Code", "source": "managed", "version": "9.2.0",
                                     "update_available": False}
        assert status["account"] == "person@example.com" and status["plan"] == "Max"

    async def test_desktop_sign_in_captures_address_and_takes_a_pasted_code(self, client, world):
        install_managed(CLAUDE, "claude")
        session = (await client.post("/api/ai/connections/claude/connect")).json()
        deadline = time.monotonic() + 10
        while True:
            body = (await client.get(f"/api/ai/connections/sessions/{session['id']}")).json()
            if body["auth_url"] and "redirect_uri=local" in body["auth_url"]:
                break
            assert time.monotonic() < deadline, body
            await asyncio.sleep(0.05)
        assert body["terminal"] is False
        assert body["message"] == "Complete sign-in in your browser."
        body = await wait_phase(client, session["id"], ("waiting_for_input",))
        assert body["input"] == {"kind": "code", "prompt": "If the page shows a code, paste it here."}
        assert "redirect_uri=local" in body["auth_url"], "the page that returns to Claude Code stays first"
        again = (await client.post("/api/ai/connections/claude/connect")).json()
        assert again["id"] == session["id"], "one sign-in at a time"
        await client.post(f"/api/ai/connections/sessions/{session['id']}/input", json={"text": " good-code \n"})
        assert (await wait_phase(client, session["id"], ("done", "error")))["phase"] == "done"

        login = next(r for r in world.runs() if r["argv"][:2] == ["auth", "login"])
        env = login["env"]
        assert env["CLAUDE_CONFIG_DIR"] == str(CLAUDE.managed.home)
        assert env["DISABLE_UPDATES"] == "1" and env["ANTHROPIC_API_KEY"] is None
        assert env["CLAUDE_AGENT_SDK_CLIENT_APP"].startswith("stimma")
        assert env["BROWSER"].endswith("record-browser")
        assert env["PATH"].split(os.pathsep)[0].endswith("ai-connections-bin")
        assert not (world.tmp / "opened.txt").exists(), "Stimma never opens a browser; the app does"

    async def test_sign_in_offers_the_code_box_when_the_browser_opens_another_way(self, client, world, monkeypatch):
        # A browser opened without the stand-in: only the printed address is
        # known, and its page always ends with a code to paste back.
        from ai_connections import claude

        monkeypatch.setattr(claude, "PRINTED_URL_GRACE", 0.2)
        monkeypatch.setenv("FAKE_OPENS_BROWSER_ITSELF", "1")
        install_managed(CLAUDE, "claude")
        session = (await client.post("/api/ai/connections/claude/connect")).json()
        body = await wait_phase(client, session["id"], ("waiting_for_input", "done", "error"))
        assert body["phase"] == "waiting_for_input", body
        assert body["auth_url"] == "https://claude.com/cai/oauth/authorize?code=true&state=fake"
        assert body["input"]["kind"] == "code"
        body = (await client.post(f"/api/ai/connections/sessions/{session['id']}/input",
                                  json={"text": "good-code"})).json()
        assert body["phase"] == "signing_in" and body["input"] is None
        assert (await wait_phase(client, session["id"], ("done", "error")))["phase"] == "done"

    async def test_wrong_code_ends_in_a_plain_error(self, client, world):
        install_managed(CLAUDE, "claude")
        session = (await client.post("/api/ai/connections/claude/connect")).json()
        await asyncio.sleep(0.3)
        await client.post(f"/api/ai/connections/sessions/{session['id']}/input", json={"text": "nope"})
        body = await wait_phase(client, session["id"], ("done", "error"))
        assert body["phase"] == "error"
        assert body["error"] == {"code": "sign_in_failed", "message": "Sign-in didn't finish. Try again."}

    async def test_cancel_stops_the_sign_in(self, client, world):
        install_managed(CLAUDE, "claude")
        session = (await client.post("/api/ai/connections/claude/connect")).json()
        await asyncio.sleep(0.3)
        body = (await client.post(f"/api/ai/connections/sessions/{session['id']}/cancel")).json()
        assert body["phase"] == "cancelled"
        await asyncio.sleep(0.2)
        assert (await client.get(f"/api/ai/connections/sessions/{session['id']}")).json()["phase"] == "cancelled"
        status = (await client.get("/api/ai/connections")).json()["connections"]["claude"]
        assert status["state"] == "signed_out"

    async def test_models_and_isolated_sign_out(self, client, world):
        install_managed(CLAUDE, "claude")
        (CLAUDE.managed.home / "fake-login.json").write_text("{}")
        session = (await client.post("/api/ai/connections/claude/connect")).json()
        assert (await wait_phase(client, session["id"], ("done",)))["phase"] == "done"
        models = (await client.get("/api/ai/connections/claude/models")).json()["models"]
        assert [(m["id"], m["default_for"]) for m in models] == [
            ("claude-opus-9-1", ["agent"]), ("claude-sonnet-9-0", []), ("claude-haiku-9-0", ["fast"])]
        assert models[0]["name"] == "Opus 9.1" and models[0]["efforts"] == ["low", "medium", "high", "max"]
        assert world.picker_calls[0] == (
            "connected", "claude", ["claude-opus-9-1", "claude-sonnet-9-0", "claude-haiku-9-0"])
        status = (await client.post("/api/ai/connections/claude/sign-out")).json()
        assert status["state"] == "signed_out"
        assert ("removed", "claude") in world.picker_calls
        assert any(r["argv"] == ["auth", "logout"] for r in world.runs())
        assert not (CLAUDE.managed.home / "fake-login.json").exists()

    async def test_on_a_desktop_stimma_installs_its_own_claude_code_beside_the_users(self, client, world,
                                                                                     monkeypatch):
        """Not isolated: the user's own Claude Code is never run or read; Stimma installs and signs in its own."""
        from agent_runtime.testing.folder_watch import untouched

        monkeypatch.delenv("STIMMA_HARNESS_ISOLATED")
        monkeypatch.setenv("FAKE_BROWSER_COMPLETES", "1")
        world.downloads.claude_release("9.2.0", fakes.script("claude", "9.2.0").encode())
        user_cfg = world.home / ".claude"
        fakes.write(world.bin / "claude", "claude", "9.0.5")             # on PATH
        fakes.write(world.home / ".local" / "bin" / "claude", "claude", "9.0.6")
        user_cfg.mkdir()
        (user_cfg / "fake-login.json").write_text("{}")   # signed in to their own Claude Code
        (user_cfg / "settings.json").write_text("{}")
        with untouched(user_cfg) as watch:
            before = (await client.get("/api/ai/connections")).json()["connections"]["claude"]
            assert before["state"] == "not_installed"
            session = (await client.post("/api/ai/connections/claude/connect")).json()
            assert (await wait_phase(client, session["id"], ("done", "error")))["phase"] == "done"
            status = (await client.get("/api/ai/connections")).json()["connections"]["claude"]
            assert status["state"] == "connected"
            assert status["program"]["source"] == "managed" and status["program"]["version"] == "9.2.0"
            assert (CLAUDE.managed.home / "fake-login.json").exists(), "signed in in Stimma's own folder"
            status = (await client.post("/api/ai/connections/claude/sign-out")).json()
            assert status["state"] == "signed_out"
        runs = world.runs()
        managed = str(CLAUDE.managed.path_for("9.2.0"))
        assert runs and all(r["program"] == managed for r in runs), "only Stimma's copy ever ran"
        assert any(r["argv"][:2] == ["auth", "login"] for r in runs), "a sign-in of its own, not the user's"
        assert any(r["argv"] == ["auth", "logout"] for r in runs), "signing out of Stimma signs its folder out"
        assert not (CLAUDE.managed.home / "fake-login.json").exists()
        assert all(r["env"]["CLAUDE_CONFIG_DIR"] == str(CLAUDE.managed.home) for r in runs)
        assert all(r["env"]["DISABLE_UPDATES"] == "1" for r in runs), "Stimma updates its own copy"
        assert watch.seen == [] and not watch.changed, "the user's Claude Code folder was never read or changed"

    def test_headless_sign_in_runs_in_a_shared_terminal(self, world, monkeypatch):
        from starlette.testclient import TestClient

        from routes.ai_connections import router

        import headless_runtime

        monkeypatch.setattr(headless_runtime, "ENABLED", True)
        monkeypatch.setattr(headless_runtime, "ROOT", world.tmp / "volume")
        install_managed(CLAUDE, "claude")
        assert str(CLAUDE.managed.dir).startswith(str(world.tmp / "volume"))
        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as tc:
            assert tc.get("/api/ai/connections").json()["headless"] is True
            session = tc.post("/api/ai/connections/claude/connect").json()
            deadline = time.monotonic() + 10
            while not tc.get(f"/api/ai/connections/sessions/{session['id']}").json()["terminal"]:
                assert time.monotonic() < deadline
                time.sleep(0.05)
            with tc.websocket_connect(f"/api/ai/connections/sessions/{session['id']}/terminal") as ws:
                ws.send_text(json.dumps({"resize": [120, 40]}))
                seen = b""
                while b"Paste code here" not in seen:
                    seen += ws.receive_bytes()
                ws.send_bytes(b"good-code\r")
                while b"Login successful" not in seen:
                    seen += ws.receive_bytes()
            deadline = time.monotonic() + 10
            while (body := tc.get(f"/api/ai/connections/sessions/{session['id']}").json())["phase"] != "done":
                assert time.monotonic() < deadline, body
                time.sleep(0.05)
            assert body["auth_url"].startswith("https://claude.com/cai/oauth/authorize")
            login = next(r for r in world.runs() if r["argv"][:2] == ["auth", "login"])
            assert login["env"]["BROWSER"].endswith("record-browser"), "nothing tries to open a browser on a server"


# ---------------------------------------------------------------------------
# Routes: Antigravity
# ---------------------------------------------------------------------------


class TestAntigravityRoutes:
    async def test_code_sign_in_status_models_and_sign_out(self, client, world, monkeypatch):
        install_managed(AGY, "agy", "1.9.0")
        session = (await client.post("/api/ai/connections/antigravity/connect")).json()
        body = await wait_phase(client, session["id"], ("waiting_for_input", "error"))
        assert body["input"] == {"kind": "code", "prompt": "Paste the code from the Google sign-in page."}
        assert body["auth_url"] == "https://accounts.google.com/o/oauth2/auth?client_id=fake&state=fake"
        await client.post(f"/api/ai/connections/sessions/{session['id']}/input", json={"text": "good-code"})
        assert (await wait_phase(client, session["id"], ("done", "error")))["phase"] == "done"

        status = (await client.get("/api/ai/connections")).json()["connections"]["antigravity"]
        assert status["state"] == "connected" and status["account"] == "person@example.com"
        assert status["program"]["source"] == "managed" and status["limit"] is None

        models = (await client.get("/api/ai/connections/antigravity/models")).json()["models"]
        assert [(m["id"], m["efforts"], m["default_for"]) for m in models] == [
            ("gemini-5-neon", ["low", "high"], ["agent"]), ("gemini-5-hydrogen", ["medium"], ["fast"])]

        login = next(r for r in world.runs() if r["argv"][:2] == ["acp", "--login"])
        assert login["argv"][2:] == ["--gemini-dir", str(AGY.managed.home / ".gemini")]
        assert login["env"]["PATH"].split(os.pathsep)[0].endswith("ai-connections-bin")
        assert not (world.tmp / "opened.txt").exists(), "agy's xdg-open only records the address"
        assert login["env"]["HOME"] == str(AGY.managed.home)
        assert login["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true" and login["env"]["GEMINI_API_KEY"] is None
        if sys.platform.startswith("linux"):
            assert login["env"]["DBUS_SESSION_BUS_ADDRESS"] == "disabled:"

        status = (await client.post("/api/ai/connections/antigravity/sign-out")).json()
        assert status["state"] == "signed_out"
        init = next(r for r in world.runs() if r.get("client"))
        assert init["client"]["name"] == "stimma" and init["client"]["title"] == "Stimma"
        assert any(r.get("method") == "logout" for r in world.runs())

    async def test_on_the_users_own_sign_in_everything_runs_on_stimmas_folder(self, client, world, monkeypatch):
        """Not isolated: sign-in, status and models use Stimma's agy folder, never the user's own."""
        monkeypatch.setenv("STIMMA_HARNESS_ISOLATED", "0")
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
        fakes.write(world.bin / "agy", "agy", "1.9.0")
        users = world.home / ".gemini" / "antigravity-cli"
        users.mkdir(parents=True)
        (users / "fake-login").write_text("the user's own")  # signed in on their own agy folder only
        stimma = AGY.stimma_home()
        assert stimma == world.data / "programs" / "antigravity-cli" / "chat-home"
        session = (await client.post("/api/ai/connections/antigravity/connect")).json()
        await wait_phase(client, session["id"], ("waiting_for_input",))
        await client.post(f"/api/ai/connections/sessions/{session['id']}/input", json={"text": "good-code"})
        assert (await wait_phase(client, session["id"], ("done", "error")))["phase"] == "done"
        status = (await client.get("/api/ai/connections")).json()["connections"]["antigravity"]
        assert status["state"] == "connected" and status["account"] == "person@example.com"

        login = next(r for r in world.runs() if r["argv"][:2] == ["acp", "--login"])
        assert login["argv"][2:] == ["--gemini-dir", str(stimma / ".gemini")]
        usage = [r for r in world.runs() if r["argv"][:1] == ["usage"]]
        assert usage and all(r["env"]["HOME"] == str(stimma) for r in usage)
        if sys.platform.startswith("linux"):
            # The desktop session stays, so agy finds a keyring sign-in where there is one.
            assert login["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
        assert (stimma / ".gemini" / "antigravity-cli" / "fake-login").exists()
        assert sorted(p.name for p in users.iterdir()) == ["fake-login"], "the user's folder is untouched"
        # Signed out in Stimma's folder: that's the status, whatever the user's own folder holds.
        (stimma / ".gemini" / "antigravity-cli" / "fake-login").unlink()
        AGY.forget_account()
        status = (await client.get("/api/ai/connections")).json()["connections"]["antigravity"]
        assert status["state"] == "signed_out"

    async def test_wrong_code_is_an_error(self, client, world):
        install_managed(AGY, "agy", "1.9.0")
        session = (await client.post("/api/ai/connections/antigravity/connect")).json()
        await wait_phase(client, session["id"], ("waiting_for_input",))
        await client.post(f"/api/ai/connections/sessions/{session['id']}/input", json={"text": "bad"})
        body = await wait_phase(client, session["id"], ("done", "error"))
        assert body["phase"] == "error" and body["error"]["code"] == "sign_in_failed"

    async def test_reports_a_hit_plan_limit(self, client, world, monkeypatch):
        install_managed(AGY, "agy", "1.9.0")
        monkeypatch.setenv("FAKE_AGY_LIMIT", "1")
        (AGY.managed.home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        (AGY.managed.home / ".gemini" / "antigravity-cli" / "fake-login").write_text("x")
        session = (await client.post("/api/ai/connections/antigravity/connect")).json()
        assert (await wait_phase(client, session["id"], ("done", "error")))["phase"] == "done"
        status = (await client.get("/api/ai/connections")).json()["connections"]["antigravity"]
        assert status["limit"] == {"resets_at": "2026-12-08T06:04:40Z", "window": "weekly"}
