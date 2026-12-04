"""Plan model lists: the newest model in each series, from each plan's live list.

The live lists are recorded-shape fixtures (``tests/fixtures/plan_models``):
Claude Code's ``initialize`` response, ChatGPT's ``/v1/models`` and
``agy models``. The series list comes from a local HTTP server standing in for
Stimma Cloud. Nothing here reaches the network or a real account.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from ai_connections import antigravity as agy_mod
from ai_connections import chatgpt as chatgpt_conn
from ai_connections import claude as claude_mod
from ai_connections import connection, model_series, picker, programs, sessions
from config import LLMProviderConfig, LLMProviderModelConfig
from tests.helpers import fake_plan_programs as fakes

FIXTURES = Path(__file__).parent / "fixtures" / "plan_models"
CLAUDE = claude_mod.provider
AGY = agy_mod.provider


def claude_fixture() -> list[dict]:
    return json.loads((FIXTURES / "claude_initialize.json").read_text())["models"]


def chatgpt_fixture() -> list[dict]:
    """``/v1/models`` as ``chatgpt_auth.fetch_models`` reads it: listed models only."""
    items = json.loads((FIXTURES / "chatgpt_models.json").read_text())["models"]
    return [{"id": i["slug"], "name": i["display_name"]} for i in items if i.get("visibility") == "list"]


def agy_fixture() -> list[tuple[str, str]]:
    return agy_mod.parse_models_text((FIXTURES / "agy_models.txt").read_text())


class CloudStandIn:
    """Serves the series list the way Stimma Cloud will."""

    def __init__(self):
        self.body: bytes | None = None
        self.status = 200
        self.hits = 0
        self.headers: list[dict] = []
        self.redirect_to: str | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.hits += 1
                outer.headers.append({k.lower(): v for k, v in self.headers.items()})
                if outer.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", outer.redirect_to)
                    self.end_headers()
                    return
                if outer.body is None or outer.status != 200:
                    self.send_response(outer.status if outer.status != 200 else 404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                self.wfile.write(outer.body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.url = f"{self.origin}/api/models/series.json"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def serve(self, manifest: dict) -> None:
        self.body = json.dumps(manifest).encode()

    def close(self):
        self.server.shutdown()


def bundled_with(kind: str, **changes) -> dict:
    manifest = model_series.load_bundled()
    manifest["plans"][kind].update(changes)
    return manifest


@pytest.fixture
def data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("STIMMA_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    model_series.store.reset()
    monkeypatch.setattr(model_series, "_background", None)
    yield tmp_path / "data"
    model_series.store.reset()


@pytest.fixture
def cloud(monkeypatch, data_dir):
    server = CloudStandIn()
    monkeypatch.setenv(model_series.URL_ENV, server.url)
    monkeypatch.setattr("privacy_lockdown.is_privacy_lockdown_enabled", lambda: False)
    yield server
    server.close()


# ---------------------------------------------------------------------------
# Recorded live lists, reduced with the bundled series list
# ---------------------------------------------------------------------------


class TestLiveLists:
    def test_claude_shows_newest_per_series_with_opus_and_haiku_defaults(self, data_dir):
        models = claude_mod.reduce_models(claude_fixture())
        assert [(m.id, m.name, m.series) for m in models] == [
            ("claude-opus-5-5", "Opus 5.5", "opus"),
            ("claude-sonnet-5-5", "Sonnet 5.5", "sonnet"),
            ("claude-haiku-5-5", "Haiku 5.5", "haiku"),
        ]
        assert models[0].default_for == ["agent"] and models[2].default_for == ["fast"]
        assert models[0].efforts == ["low", "medium", "high", "xhigh", "max"] and models[2].efforts == []

    def test_chatgpt_shows_listed_models_newest_per_series_with_sol_and_luna_defaults(self, data_dir):
        models = chatgpt_conn.to_models(chatgpt_fixture())
        assert [(m.id, m.series) for m in models] == [
            ("gpt-6.2-sol", "sol"), ("gpt-6.2-astra", "astra"), ("gpt-6.1-terra", "terra"), ("gpt-6-luna", "luna")]
        assert {m.series: m.default_for for m in models}["sol"] == ["agent"]
        assert {m.series: m.default_for for m in models}["luna"] == ["fast"]

    def test_antigravity_shows_gemini_only_with_neon_and_hydrogen_defaults(self, data_dir):
        models = agy_mod.reduce_models(agy_fixture())
        assert [(m.id, m.series, m.efforts) for m in models] == [
            ("gemini-4-neon", "neon", ["low", "high", "xhigh"]),
            ("gemini-4-hydrogen", "hydrogen", ["low", "medium"]),
            ("gemini-4-carbon", "carbon", ["low"]),
        ]
        assert models[0].default_for == ["agent"] and models[1].default_for == ["fast"]
        assert not any(m.id.startswith("claude") for m in models), "Antigravity's Claude models never show"

    def test_a_new_version_shows_without_a_new_stimma(self, data_dir):
        raw = claude_fixture() + [{"value": "claude-opus-5-6", "description": "Opus 5.6 · New"}]
        assert claude_mod.reduce_models(raw)[0].id == "claude-opus-5-6"
        entries = chatgpt_fixture() + [{"id": "gpt-7-sol", "name": "GPT-7 Sol"}, {"id": "gpt-7-nova", "name": "Nova"}]
        models = chatgpt_conn.to_models(entries)
        assert [m.id for m in models if m.series == "sol"] == ["gpt-7-sol"]
        assert "gpt-7-nova" in [m.id for m in models], "a new series shows until the series list says otherwise"
        rows = agy_fixture() + [("gemini-5-hydrogen-medium", "Gemini 5 Hydrogen (Medium)")]
        assert [m.id for m in agy_mod.reduce_models(rows) if m.series == "hydrogen"] == ["gemini-5-hydrogen"]


# ---------------------------------------------------------------------------
# The series list: overrides, retired models, parsing fallback
# ---------------------------------------------------------------------------


class TestSeriesList:
    def test_parsing_ids_when_the_list_says_nothing(self):
        assert model_series.parse_claude("claude-opus-5-5") == model_series.Series("opus", (5, 5))
        assert model_series.parse_claude("claude-3-5-sonnet-20241022") == model_series.Series("sonnet", (3, 5))
        assert model_series.parse_chatgpt("gpt-6.10-luna") == model_series.Series("luna", (6, 10))
        assert model_series.parse_chatgpt("gpt-6.2-sol-mini") is None
        assert model_series.parse_antigravity("gemini-4-neon-xhigh") == model_series.Series("neon", (4,))

    async def test_cloud_list_maps_ids_hides_retired_and_changes_defaults(self, cloud):
        cloud.serve(bundled_with(
            "claude",
            models={"claude-opus-next": {"series": "opus", "version": "6.0"}},
            retired=["claude-haiku-*"],
            defaults={"agent": ["sonnet"], "fast": ["sonnet"]},
        ))
        assert await model_series.store.refresh() is True
        raw = claude_fixture() + [{"value": "claude-opus-next", "description": "Opus · Preview"}]
        models = claude_mod.reduce_models(raw)
        assert [m.id for m in models] == ["claude-opus-next", "claude-sonnet-5-5"]
        assert models[1].default_for == ["agent", "fast"]

    async def test_fetched_list_is_cached_and_reused_until_old(self, cloud, data_dir):
        cloud.serve(bundled_with("chatgpt", retired=["gpt-6-luna"]))
        await model_series.refresh()
        assert cloud.hits == 1
        await model_series.refresh()
        assert cloud.hits == 1, "a fresh copy isn't fetched again"
        saved = json.loads((data_dir / "ai-connections-models.json").read_text())
        assert saved["manifest"]["data"]["plans"]["chatgpt"]["retired"] == ["gpt-6-luna"]
        model_series.store.reset()  # a restart: the saved copy is used, still fresh
        assert model_series.classify("chatgpt", "gpt-6-luna") is None
        await model_series.refresh()
        assert cloud.hits == 1

    async def test_unreachable_or_broken_cloud_falls_back_to_the_bundled_copy(self, cloud):
        cloud.status = 503
        await model_series.refresh()
        assert model_series.classify("chatgpt", "gpt-6-luna") == model_series.Series("luna", (6,))
        await model_series.refresh()
        assert cloud.hits == 1, "a failed fetch waits before trying again"
        cloud.status = 200
        cloud.serve({"schema": 99, "plans": {}})
        assert await model_series.store.refresh(force=True) is False
        assert model_series.classify("chatgpt", "gpt-6-luna") is not None

    async def test_callers_waiting_on_a_failed_fetch_dont_each_retry(self, cloud):
        cloud.status = 503
        await asyncio.gather(*(model_series.refresh() for _ in range(3)))
        assert cloud.hits == 1, "one fetch per wait after a failure"
        await model_series.refresh()
        assert cloud.hits == 1

    async def test_privacy_lockdown_never_fetches(self, cloud, monkeypatch):
        monkeypatch.setattr("privacy_lockdown.is_privacy_lockdown_enabled", lambda: True)
        cloud.serve(bundled_with("chatgpt", retired=["gpt-6-luna"]))
        await model_series.refresh()
        assert cloud.hits == 0

    @pytest.fixture
    def access(self, monkeypatch):
        monkeypatch.setenv("STIMMA_CLOUD_ACCESS_CLIENT_ID", "access-id")
        monkeypatch.setenv("STIMMA_CLOUD_ACCESS_CLIENT_SECRET", "access-secret")

    async def test_cloud_access_headers_go_only_to_stimma_cloud(self, cloud, access, monkeypatch):
        cloud.serve(model_series.load_bundled())
        monkeypatch.setenv("STIMMA_CLOUD_BASE_URL", "https://cloud.example")
        await model_series.store.refresh(force=True)
        assert cloud.hits == 1
        assert "cf-access-client-secret" not in cloud.headers[-1], "an overridden address is another host"

        monkeypatch.delenv(model_series.URL_ENV)
        monkeypatch.setenv("STIMMA_CLOUD_BASE_URL", cloud.origin)
        await model_series.store.refresh(force=True)
        assert cloud.headers[-1]["cf-access-client-secret"] == "access-secret"

    async def test_a_redirect_elsewhere_is_not_followed(self, cloud, access, monkeypatch):
        elsewhere = CloudStandIn()
        try:
            elsewhere.serve(bundled_with("chatgpt", retired=["gpt-6-luna"]))
            monkeypatch.delenv(model_series.URL_ENV)
            monkeypatch.setenv("STIMMA_CLOUD_BASE_URL", cloud.origin)
            cloud.redirect_to = elsewhere.url
            assert await model_series.store.refresh(force=True) is False
            assert cloud.hits == 1 and elsewhere.hits == 0
            assert model_series.classify("chatgpt", "gpt-6-luna") is not None
        finally:
            elsewhere.close()

    async def test_antigravity_rules_apply_to_the_base_model_of_each_effort(self, cloud):
        cloud.serve(bundled_with("antigravity", models={"gemini-4-carbon": {"hidden": True}}))
        await model_series.store.refresh(force=True)
        assert [m.id for m in agy_mod.reduce_models(agy_fixture())] == ["gemini-4-neon", "gemini-4-hydrogen"]
        cloud.serve(bundled_with("antigravity", retired=["gemini-4-hydrogen"]))
        await model_series.store.refresh(force=True)
        assert "gemini-4-hydrogen" not in [m.id for m in agy_mod.reduce_models(agy_fixture())]

    async def test_an_entry_cant_bring_in_a_model_the_plan_excludes(self, cloud):
        cloud.serve(bundled_with("antigravity", models={
            "claude-opus-5-5": {"series": "opus", "version": "5.5"},
            "gemini-4-carbon": {"series": "neon", "version": "9"},
        }))
        await model_series.store.refresh(force=True)
        models = agy_mod.reduce_models(agy_fixture())
        assert not any(m.id.startswith("claude") for m in models), "Antigravity shows Gemini models only"
        assert [m.id for m in models if m.series == "neon"] == ["gemini-4-carbon"], "entries still map series"

    async def test_antigravity_shows_gemini_only_whatever_the_series_list_says(self, cloud):
        manifest = model_series.load_bundled()
        manifest["plans"]["antigravity"] = {
            "models": {"claude-opus-5-5": {"series": "opus", "version": "5.5"}},
            "defaults": {"agent": ["opus", "neon"]},
        }
        cloud.serve(manifest)
        await model_series.store.refresh(force=True)
        assert "include" not in model_series.store.plan("antigravity")
        raw = [*agy_fixture(), ("claude-opus-5-5", "Claude Opus 5.5"), ("gpt-oss-120b", "GPT OSS")]
        models = agy_mod.reduce_models(raw)
        assert models and all(m.id.startswith("gemini-") for m in models)
        assert model_series.classify("antigravity", "claude-opus-5-5-high") is None

    def test_address_follows_the_cloud_setting_unless_overridden(self, monkeypatch):
        monkeypatch.delenv(model_series.URL_ENV, raising=False)
        monkeypatch.delenv("STIMMA_CLOUD_BASE_URL", raising=False)
        monkeypatch.delenv("STIMMA_CLOUD_URL", raising=False)
        monkeypatch.setattr("config.get_settings",
                            lambda: SimpleNamespace(cloud=SimpleNamespace(base_url="https://cloud.example/")))
        assert model_series.manifest_url() == "https://cloud.example/api/models/series.json"
        monkeypatch.setenv(model_series.URL_ENV, "off")
        assert model_series.manifest_url() is None

    def test_without_any_list_ids_are_parsed(self, data_dir, monkeypatch, tmp_path):
        monkeypatch.setattr(model_series, "BUNDLED_PATH", tmp_path / "missing.json")
        model_series.store.reset()
        models = claude_mod.reduce_models(claude_fixture())
        assert [m.series for m in models] == ["opus", "sonnet", "haiku"]
        assert all(not m.default_for for m in models)


# ---------------------------------------------------------------------------
# Claude: the Agent SDK's initialize response, and what shows without one
# ---------------------------------------------------------------------------


@pytest.fixture
def claude_world(monkeypatch, tmp_path, data_dir):
    if sys.platform == "win32":
        pytest.skip("fake programs are POSIX scripts")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("STIMMA_HARNESS_ISOLATED", "1")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAKE_PROGRAM_LOG", str(tmp_path / "runs.jsonl"))
    fakes.let_controls_through(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-reach-the-program")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")  # as when Stimma itself runs under Claude Code
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    programs._version_cache.clear()
    CLAUDE._status_cache = None
    CLAUDE._models_cache.clear()
    sessions.clear()
    path = CLAUDE.managed.path_for("9.1.0")
    fakes.write(path, "claude", "9.1.0")
    CLAUDE.managed.activate("9.1.0")
    (CLAUDE.managed.home / "fake-login.json").write_text("{}")
    runs = tmp_path / "runs.jsonl"
    yield SimpleNamespace(
        located=connection.Located(path, "managed", "9.1.0"),
        runs=lambda: [json.loads(line) for line in runs.read_text().splitlines()] if runs.exists() else [],
    )
    CLAUDE._status_cache = None
    CLAUDE._models_cache.clear()


class TestClaudeModelList:
    async def test_reads_the_initialize_response_through_the_agent_sdk(self, claude_world, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_INIT", str(FIXTURES / "claude_initialize.json"))
        models = await CLAUDE.fetch_models(claude_world.located)
        assert [m.id for m in models] == ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
        assert getattr(models, "live", True) is True
        init = next(r for r in claude_world.runs() if r.get("initialize"))
        assert "--setting-sources=" in init["argv"] and "--no-session-persistence" in init["argv"]
        assert not init["env"]["ANTHROPIC_API_KEY"], "Claude Code runs on the user's own login"
        assert init["env"]["CLAUDE_CONFIG_DIR"] == str(CLAUDE.managed.home)
        assert init["env"]["CLAUDE_CODE_ENTRYPOINT"] == "sdk-py"
        assert init["env"]["CLAUDE_AGENT_SDK_CLIENT_APP"].startswith("stimma")
        assert model_series.last_seen("claude") == claude_fixture()

    async def test_falls_back_to_the_last_list_seen_then_the_built_in_one(self, claude_world, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_INIT_FAILS", "1")
        models = await CLAUDE.fetch_models(claude_world.located)
        assert [(m.id, m.name, m.default_for) for m in models] == [
            ("opus", "Opus", ["agent"]), ("sonnet", "Sonnet", []), ("haiku", "Haiku", ["fast"])]
        assert models.live is False

        model_series.save_last_seen("claude", claude_fixture())
        models = await CLAUDE.fetch_models(claude_world.located)
        assert [m.id for m in models] == ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
        assert models.live is False

    async def test_a_fallback_list_is_not_kept_in_place_of_the_live_one(self, claude_world, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_INIT_FAILS", "1")
        programs.set_enabled("claude", True)
        assert [m.id for m in await CLAUDE.list_models()] == ["opus", "sonnet", "haiku"]
        monkeypatch.delenv("FAKE_CLAUDE_INIT_FAILS")
        monkeypatch.setenv("FAKE_CLAUDE_INIT", str(FIXTURES / "claude_initialize.json"))
        assert [m.id for m in await CLAUDE.list_models()][0] == "claude-opus-5-5"


class TestClaudeEnvironment:
    """Claude Code starts from an allowlist plus what the connection declares, never Stimma's environment."""

    PLANTED = {
        "ANTHROPIC_API_KEY": "CANARY-anthropic-key",
        "ANTHROPIC_CUSTOM_HEADERS": "x-canary: CANARY-header",
        "CLAUDE_CODE_OAUTH_TOKEN": "CANARY-oauth-token",
        "SECRET": "CANARY-unrelated-secret",
    }

    async def test_planted_variables_never_reach_claude_code(self, claude_world, monkeypatch):
        from ai_connections import claude_launch

        for key, value in self.PLANTED.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("LANG", "en_US.UTF-8")
        monkeypatch.setenv("FAKE_CLAUDE_INIT", str(FIXTURES / "claude_initialize.json"))
        assert await CLAUDE.read_account(claude_world.located)
        models = await CLAUDE.fetch_models(claude_world.located)
        assert models.live is True

        init = next(r for r in claude_world.runs() if r.get("initialize"))
        assert init["planted"] == {}, "nothing planted in Stimma's environment arrives"
        declared = CLAUDE.declared_env(claude_world.located)
        assert declared["CLAUDE_CONFIG_DIR"] == str(CLAUDE.managed.home)
        names = set(init["env_names"])
        assert set(declared) <= names and {"PATH", "HOME", "LANG"} <= names
        allowed = set(claude_launch.environment(declared)) | claude_launch.SDK_SETS
        assert names <= allowed, f"unexpected variables: {sorted(names - allowed)}"
        assert init["env"]["CLAUDE_CONFIG_DIR"] == str(CLAUDE.managed.home)
        assert init["env"]["DISABLE_UPDATES"] == "1"
        assert "--strict-mcp-config" in init["argv"] and "--setting-sources=" in init["argv"]
        assert "--mcp-config" not in init["argv"]
        # Commands run directly (auth status) get the same allowlist.
        assert all(r["env"]["ANTHROPIC_API_KEY"] is None for r in claude_world.runs())

    async def test_the_version_check_of_the_users_own_copy_gets_the_allowlist_too(self, claude_world, tmp_path,
                                                                                    monkeypatch):
        bin_dir = tmp_path / "home" / ".local" / "bin"
        fakes.write(bin_dir / "claude", "claude", "9.2.0")
        monkeypatch.setenv("STIMMA_HARNESS_ISOLATED", "0")
        monkeypatch.setattr(programs, "headless", lambda: False)
        monkeypatch.setenv("PATH", str(bin_dir))
        for key, value in self.PLANTED.items():
            monkeypatch.setenv(key, value)
        located = await CLAUDE.locate()
        assert located is not None and located.source == "own" and located.version == "9.2.0"
        probe = next(r for r in claude_world.runs() if r["argv"] == ["--version"])
        assert probe["planted"] == {}, "nothing planted in Stimma's environment reaches --version"
        assert not {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "SECRET"} & set(probe["env_names"])
        assert all(r["planted"] == {} for r in claude_world.runs())

    def test_environment_is_an_allowlist_plus_what_is_declared(self, monkeypatch):
        from ai_connections import claude_launch

        source = {"PATH": "/bin", "HOME": "/h", "LC_ALL": "C", "TMPDIR": "/t", "SECRET": "x",
                  "ANTHROPIC_API_KEY": "x", "CLAUDE_CONFIG_DIR": "/elsewhere", "SYSTEMROOT": "C:\\Windows"}
        monkeypatch.setattr(claude_launch.sys, "platform", "linux")
        env = claude_launch.environment({"CLAUDE_CONFIG_DIR": "/mine"}, source)
        assert env == {"PATH": "/bin", "HOME": "/h", "LC_ALL": "C", "TMPDIR": "/t", "CLAUDE_CONFIG_DIR": "/mine"}
        monkeypatch.setattr(claude_launch.sys, "platform", "win32")
        env = claude_launch.environment({}, {**source, "Path": "C:\\bin", "AppData": "C:\\a", "PATHEXT": ".EXE"})
        assert {"SYSTEMROOT", "Path", "AppData", "PATHEXT"} <= set(env)
        assert not {"SECRET", "ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR"} & set(env)

    async def test_an_sdk_that_inherits_the_environment_is_refused(self, monkeypatch):
        from claude_agent_sdk import ClaudeAgentOptions
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        from ai_connections import claude_launch

        monkeypatch.setenv("SECRET", "CANARY-unrelated-secret")
        monkeypatch.setattr(SubprocessCLITransport, "connect", _inheriting_connect)
        monkeypatch.setattr(claude_launch, "_TRANSPORT", None)
        client = claude_launch.client(ClaudeAgentOptions(cli_path=sys.executable), {})
        with pytest.raises(claude_launch.EnvironmentNotReplaced, match="SECRET"):
            await client._custom_transport.connect()
        assert getattr(client._custom_transport, "_process", None) is None
        monkeypatch.setattr(claude_launch, "_TRANSPORT", None)

    async def test_the_sdks_own_start_up_passes_only_allowlisted_names(self, monkeypatch, tmp_path):
        """Runs on every platform: the SDK's real start-up code, stopped just before the program starts."""
        import anyio
        from claude_agent_sdk import ClaudeAgentOptions

        from ai_connections import claude_launch

        for key, value in self.PLANTED.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("ALL_PROXY", "socks5://CANARY-proxy")
        monkeypatch.setenv("SSL_CERT_FILE", "/CANARY/cert.pem")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
        seen = {}

        class Stop(Exception):
            pass

        async def capture(*args, env=None, **kwargs):
            seen.update(env)
            raise Stop

        monkeypatch.setattr(anyio, "open_process", capture)
        monkeypatch.setattr(claude_launch, "_TRANSPORT", None)
        declared = {"CLAUDE_CONFIG_DIR": str(tmp_path), "DISABLE_UPDATES": "1"}
        options = ClaudeAgentOptions(cli_path=sys.executable, cwd=str(tmp_path), client_app="stimma")
        client = claude_launch.client(options, declared)
        with pytest.raises(Exception):
            await client._custom_transport.connect()
        assert seen, "the SDK reached the start of the program"
        assert not [v for v in seen.values() if "CANARY" in v]
        assert set(seen) <= set(claude_launch.environment(declared)) | claude_launch.SDK_SETS
        assert seen["CLAUDE_CONFIG_DIR"] == str(tmp_path) and seen["HTTPS_PROXY"] == "http://proxy.example:3128"
        assert seen["CLAUDE_CODE_ENTRYPOINT"] == "sdk-py"
        monkeypatch.setattr(claude_launch, "_TRANSPORT", None)

    async def test_an_sdk_adding_a_variable_of_its_own_is_refused(self, monkeypatch):
        from claude_agent_sdk import ClaudeAgentOptions
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        from ai_connections import claude_launch

        monkeypatch.setattr(SubprocessCLITransport, "connect", _adding_connect)
        monkeypatch.setattr(claude_launch, "_TRANSPORT", None)
        client = claude_launch.client(ClaudeAgentOptions(cli_path=sys.executable), {})
        with pytest.raises(claude_launch.EnvironmentNotReplaced, match="SOMETHING_NEW"):
            await client._custom_transport.connect()
        assert getattr(client._custom_transport, "_process", None) is None
        monkeypatch.setattr(claude_launch, "_TRANSPORT", None)

    async def test_an_sdk_that_starts_the_program_another_way_is_refused_before_it_starts(self, monkeypatch,
                                                                                           tmp_path):

        from claude_agent_sdk import ClaudeAgentOptions
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        from ai_connections import claude_launch

        marker = tmp_path / "started"
        monkeypatch.setitem(_STARTED, "marker", str(marker))
        monkeypatch.setattr(SubprocessCLITransport, "connect", _other_way_connect)
        monkeypatch.setattr(claude_launch, "_TRANSPORT", None)
        client = claude_launch.client(ClaudeAgentOptions(cli_path=sys.executable), {})
        with pytest.raises(claude_launch.EnvironmentNotReplaced, match="create_subprocess_exec"):
            await client._custom_transport.connect()
        assert not marker.exists(), "refused before anything started"
        monkeypatch.setattr(claude_launch, "_TRANSPORT", None)

    def test_the_installed_sdk_passes_the_start_up_check(self):
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        from ai_connections import claude_launch

        claude_launch._check_start_up_code(SubprocessCLITransport.connect.__code__)

    def test_options_env_and_session_store_are_refused(self):
        from claude_agent_sdk import ClaudeAgentOptions

        from ai_connections import claude_launch

        with pytest.raises(ValueError):
            claude_launch.client(ClaudeAgentOptions(env={"A": "1"}), {})


# Stand-ins for the SDK's start-up code. Module functions, like the SDK's own:
# their globals are what the transport replaces.
_STARTED: dict[str, str] = {}


async def _inheriting_connect(self):
    environ = sys.modules["os"].environ  # bypasses the environment the SDK is handed
    assert os
    self._process = await anyio.open_process([sys.executable, "-c", ""], env=dict(environ))


async def _adding_connect(self):
    env = {**os.environ, "SOMETHING_NEW": "1"}
    self._process = await anyio.open_process([sys.executable, "-c", ""], env=env)


async def _other_way_connect(self):
    env = dict(os.environ)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", f"open({_STARTED['marker']!r}, 'w').close()", env=env)
    await proc.wait()
    self._process = await anyio.open_process([sys.executable, "-c", ""], env=env)


class TestAntigravityModelList:
    async def test_falls_back_to_the_last_list_seen(self, data_dir, tmp_path):
        if sys.platform == "win32":
            pytest.skip("fake programs are POSIX scripts")
        broken = tmp_path / "agy"
        broken.write_text("#!/bin/sh\nexit 1\n")
        broken.chmod(0o755)
        located = connection.Located(broken, "own", "1.0.0")
        assert list(await AGY.fetch_models(located)) == []
        model_series.save_last_seen("antigravity", [list(r) for r in agy_fixture()])
        models = await AGY.fetch_models(located)
        assert [m.id for m in models] == ["gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon"]
        assert models.live is False


# ---------------------------------------------------------------------------
# Roles follow the newest model of their series
# ---------------------------------------------------------------------------


def _profile(roles: dict[str, str]):
    from config import ProfileAgentConfig

    agent = ProfileAgentConfig.model_validate({"models": {r: {"model": s} for r, s in roles.items()}})
    return SimpleNamespace(id="default", agent=agent)


class TestRolesFollowNewerModels:
    @pytest.fixture
    def settings(self, monkeypatch, data_dir):
        import routes.models as models_route

        settings = SimpleNamespace(llm_providers=[], profiles=[])
        saved = {}
        monkeypatch.setattr(models_route, "get_settings", lambda: settings)
        monkeypatch.setattr(models_route, "_save_providers",
                            lambda providers: setattr(settings, "llm_providers", providers))
        monkeypatch.setattr(picker, "save_profile_agents", saved.update)
        settings.saved = saved
        return settings

    def test_a_program_plans_roles_move_from_the_built_in_list_to_the_live_one(self, settings):
        fallback = claude_mod.reduce_models([{"value": "opus"}, {"value": "haiku"}])
        picker.sync_models("claude", fallback)
        settings.profiles = [_profile({"chat": "claude-plan:opus", "quick_task": "claude-plan:haiku",
                                       "flow": "local-box:qwen"})]
        picker.sync_models("claude", claude_mod.reduce_models(claude_fixture()))
        models = settings.saved["default"]["models"]
        assert models["chat"]["model"] == "claude-plan:claude-opus-5-5"
        assert models["quick_task"]["model"] == "claude-plan:claude-haiku-5-5"
        assert models["flow"]["model"] == "local-box:qwen"

    async def test_chatgpt_roles_follow_a_newer_version(self, settings):
        settings.llm_providers = [LLMProviderConfig(
            id="plan", kind="chatgpt", name="ChatGPT", base_url="https://api.openai.com/v1",
            models=[LLMProviderModelConfig(id="plan:gpt-6.1-sol", model_id="gpt-6.1-sol", name="Sol")],
        )]
        settings.profiles = [_profile({"chat": "plan:gpt-6.1-sol"})]
        await chatgpt_conn.sync_model_settings(chatgpt_fixture())
        assert settings.saved["default"]["models"]["chat"]["model"] == "plan:gpt-6.2-sol"

    def test_nothing_is_saved_when_no_role_named_a_replaced_model(self, settings):
        picker.sync_models("claude", claude_mod.reduce_models([{"value": "opus"}]))
        settings.profiles = [_profile({"chat": "auto"})]
        picker.sync_models("claude", claude_mod.reduce_models(claude_fixture()))
        assert settings.saved == {}


class TestOnlyFreshListsMoveRoles:
    @pytest.fixture
    def settings(self, monkeypatch, data_dir):
        import routes.models as models_route

        settings = SimpleNamespace(llm_providers=[], profiles=[])
        saved = {}
        monkeypatch.setattr(models_route, "get_settings", lambda: settings)
        monkeypatch.setattr(models_route, "_save_providers",
                            lambda providers: setattr(settings, "llm_providers", providers))
        monkeypatch.setattr(picker, "save_profile_agents", saved.update)
        settings.saved = saved
        return settings

    def test_a_fallback_list_never_rewrites_saved_models_or_choices(self, settings):
        picker.sync_models("claude", connection.ModelList(claude_mod.reduce_models(claude_fixture()), live=True))
        settings.profiles = [_profile({"chat": "claude-plan:claude-opus-5-5"})]
        fallback = connection.ModelList(claude_mod.reduce_models(CLAUDE.fallback_raw()), live=False)
        picker.sync_models("claude", fallback)
        assert settings.saved == {}
        assert [m.model_id for m in settings.llm_providers[0].models] == [
            "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
        saved_list = connection.ModelList(claude_mod.reduce_models(
            [i for i in claude_fixture() if "opus" not in i["value"]]), live=False)
        picker.sync_models("claude", saved_list)
        assert settings.saved == {}

    async def test_a_fallback_connection_fills_roles_from_the_saved_models(self, settings, monkeypatch):
        picker.sync_models("claude", connection.ModelList(claude_mod.reduce_models(claude_fixture()), live=True))
        filled = {}

        async def fill_roles(*, agent, fast, missing=None):
            filled.update(agent=agent, fast=fast)

        monkeypatch.setattr(picker, "fill_roles", fill_roles)
        fallback = connection.ModelList(claude_mod.reduce_models(CLAUDE.fallback_raw()), live=False)
        await picker.plan_connected("claude", fallback)
        assert filled == {"agent": "claude-plan:claude-opus-5-5", "fast": "claude-plan:claude-haiku-5-5"}

    def test_a_choice_never_moves_to_an_alias(self, settings):
        picker.sync_models("claude", claude_mod.reduce_models(claude_fixture()))
        settings.profiles = [_profile({"chat": "claude-plan:claude-opus-5-5"})]
        picker.sync_models("claude", claude_mod.reduce_models(CLAUDE.fallback_raw()), live=True)
        assert settings.saved == {}

    async def test_a_choice_never_moves_to_an_older_version(self, settings):
        settings.llm_providers = [LLMProviderConfig(
            id="plan", kind="chatgpt", name="ChatGPT", base_url="https://api.openai.com/v1",
            models=[LLMProviderModelConfig(id="plan:gpt-6.2-sol", model_id="gpt-6.2-sol", name="Sol")],
        )]
        settings.profiles = [_profile({"chat": "plan:gpt-6.2-sol"})]
        await chatgpt_conn.sync_model_settings([{"id": "gpt-6.1-sol", "name": "Sol"}])
        assert settings.saved == {}
        assert picker.newer_models("chatgpt", "plan", ["plan:gpt-6.2-sol"], [SimpleNamespace(id="gpt-6.1-sol")]) == {}
        assert picker.newer_models("chatgpt", "plan", ["plan:gpt-6.1-sol"],
                                   [SimpleNamespace(id="gpt-6.2-sol")]) == {"plan:gpt-6.1-sol": "plan:gpt-6.2-sol"}

    async def test_a_saved_chatgpt_list_never_moves_roles(self, settings):
        settings.llm_providers = [LLMProviderConfig(
            id="plan", kind="chatgpt", name="ChatGPT", base_url="https://api.openai.com/v1",
            models=[LLMProviderModelConfig(id="plan:gpt-6.1-sol", model_id="gpt-6.1-sol", name="Sol")],
        )]
        settings.profiles = [_profile({"chat": "plan:gpt-6.1-sol"})]
        await chatgpt_conn.sync_model_settings(chatgpt_fixture(), follow=False)
        assert settings.saved == {}

    async def test_a_cached_list_never_moves_roles_after_a_series_list_change(self, settings, claude_world,
                                                                              cloud, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_INIT", str(FIXTURES / "claude_initialize.json"))
        monkeypatch.setattr(picker, "series_list_changed", _no_resync)
        programs.set_enabled("claude", True)
        await CLAUDE.refresh_picker()
        settings.profiles = [_profile({"chat": "claude-plan:claude-opus-5-5"})]
        # The new series list counts Sonnet 5.5 as a newer Opus.
        cloud.serve(bundled_with("claude", models={"claude-sonnet-5-5": {"series": "opus", "version": "9"}}))
        assert await model_series.refresh(force=True) is True
        await CLAUDE.refresh_picker()
        assert len([r for r in claude_world.runs() if r.get("initialize")]) == 1, "served from the cache"
        assert [m.model_id for m in settings.llm_providers[0].models] == ["claude-sonnet-5-5", "claude-haiku-5-5"]
        assert settings.saved == {}, "a cached list never moves roles"
        CLAUDE._models_cache.clear()
        await CLAUDE.refresh_picker()
        assert settings.saved["default"]["models"]["chat"]["model"] == "claude-plan:claude-sonnet-5-5"

    async def test_a_plan_whose_every_model_is_retired_shows_none(self, settings, claude_world, cloud,
                                                                  monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_INIT", str(FIXTURES / "claude_initialize.json"))
        monkeypatch.setattr(picker, "series_list_changed", _no_resync)
        programs.set_enabled("claude", True)
        await CLAUDE.refresh_picker()
        assert len(settings.llm_providers[0].models) == 3
        cloud.serve(bundled_with("claude", retired=["claude-*"]))
        assert await model_series.refresh(force=True) is True
        await CLAUDE.refresh_picker()
        provider = settings.llm_providers[0]
        assert provider.models == [] and provider.enabled and not provider.deleted_at
        assert (await CLAUDE.status()).state == "connected"
        # A built-in list shown when the plan can't answer doesn't bring them back.
        CLAUDE._models_cache.clear()
        monkeypatch.setenv("FAKE_CLAUDE_INIT_FAILS", "1")
        await CLAUDE.refresh_picker()
        assert settings.llm_providers[0].models == []

    async def test_a_failed_claude_discovery_is_not_a_fresh_list(self, claude_world, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_INIT_FAILS", "1")
        programs.set_enabled("claude", True)
        model_series.save_last_seen("claude", claude_fixture())
        models = await CLAUDE.list_models()
        assert [m.id for m in models][0] == "claude-opus-5-5" and models.live is False


class TestSeriesListReachesThePicker:
    async def test_a_cached_live_list_is_reduced_with_the_series_list_in_use_now(self, claude_world, cloud,
                                                                                  monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_INIT", str(FIXTURES / "claude_initialize.json"))
        programs.set_enabled("claude", True)
        cloud.serve(model_series.load_bundled())
        assert [m.id for m in await CLAUDE.list_models()][-1] == "claude-haiku-5-5"
        cloud.serve(bundled_with("claude", retired=["claude-haiku-*"]))
        monkeypatch.setattr(picker, "series_list_changed", _no_resync)
        assert await model_series.refresh(force=True) is True
        models = await CLAUDE.list_models()
        assert [m.id for m in models] == ["claude-opus-5-5", "claude-sonnet-5-5"]
        assert models.live is False and models.current is True, "a cached list isn't one the plan just gave"
        assert len([r for r in claude_world.runs() if r.get("initialize")]) == 1, "the plan was asked once"

    async def test_the_picker_refresh_fetches_a_due_series_list_in_the_background(self, cloud, monkeypatch):
        import routes.models as models_route

        changed = []

        async def series_list_changed():
            changed.append(True)

        monkeypatch.setattr(picker, "series_list_changed", series_list_changed)
        cloud.serve(bundled_with("chatgpt", retired=["gpt-6-luna"]))
        monkeypatch.setattr(models_route, "_program_plans_refreshed", {})
        models_route._refresh_program_plans()
        assert model_series._background is not None
        await model_series._background
        assert cloud.hits == 1 and changed == [True]
        assert model_series.classify("chatgpt", "gpt-6-luna") is None

    async def test_chatgpt_sign_in_brings_the_series_list_up_to_date(self, cloud, monkeypatch):
        cloud.serve(bundled_with("chatgpt", retired=["gpt-6-luna"]))
        monkeypatch.setattr(picker, "series_list_changed", _no_resync)
        synced = []

        async def sync(entries, **kwargs):
            synced.append([m.id for m in chatgpt_conn.to_models(entries)])

        async def nothing_missing():
            return []

        async def connected(*args, **kwargs):
            pass

        account = SimpleNamespace(models=chatgpt_fixture())
        task = asyncio.get_running_loop().create_future()
        task.set_result(None)
        sign_in = SimpleNamespace(task=task, cancelled=False, account=account, error=None)
        monkeypatch.setattr(chatgpt_conn, "sync_model_settings", sync)
        monkeypatch.setattr(picker, "roles_without_model", nothing_missing)
        monkeypatch.setattr(picker, "plan_connected", connected)
        session = chatgpt_conn.Session(kind="chatgpt")
        sessions.register(session)
        await chatgpt_conn.provider._watch(session, sign_in)
        assert cloud.hits == 1 and synced and "gpt-6-luna" not in synced[0]

    async def test_program_plans_are_asked_again_after_a_while(self, data_dir, monkeypatch):
        import ai_connections
        import routes.models as models_route

        asked = []

        class Plan:
            async def refresh_picker(self):
                asked.append(True)

        refreshed = {}
        monkeypatch.setattr(models_route, "_program_plans_refreshed", refreshed)
        monkeypatch.setattr(ai_connections, "get_provider", lambda kind: Plan())
        monkeypatch.setattr(programs, "is_enabled", lambda kind: kind == "claude")
        for _ in range(2):
            models_route._refresh_program_plans()
            await asyncio.gather(*models_route._program_plan_refreshes)
        assert len(asked) == 1
        refreshed["claude"] -= models_route.PLAN_REFRESH_SECONDS
        models_route._refresh_program_plans()
        await asyncio.gather(*models_route._program_plan_refreshes)
        assert len(asked) == 2


async def _no_resync():
    pass


def test_bundled_list_is_valid():
    data = json.loads(model_series.BUNDLED_PATH.read_text())
    assert data["schema"] == model_series.SCHEMA
    assert set(data["plans"]) == {"claude", "chatgpt", "antigravity"}
    assert os.environ.get(model_series.URL_ENV) == "off", "tests never fetch the series list"
