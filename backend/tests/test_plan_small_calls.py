"""Small calls (titles, quick tasks, Fluent, Improve, the tool screen's assistant) on plans.

A Claude or Antigravity plan model in the Fast slot answers through one short
session of the plan's own program. These tests run stand-ins for both
programs (the environment-recording fake Claude Code, the scripted ACP agent)
through the real settings, resolver and ``llm`` entry points. No account,
plan or network is involved.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import app_dirs
import config
import config_writer
from agent_runtime import plan_pacing, small_calls
from ai_connections import claude_launch, programs
from config import LLMProviderConfig
from core.profile_context import ProfileScope
from tests.helpers import fake_plan_programs as fakes

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake programs are POSIX scripts")

CLAUDE_ID = "claude-plan"
HAIKU = f"{CLAUDE_ID}:claude-haiku-9-0"
OPUS = f"{CLAUDE_ID}:claude-opus-9-1"
AGY_ID = "antigravity-plan"
HYDROGEN = f"{AGY_ID}:gemini-5-hydrogen"
NEON = f"{AGY_ID}:gemini-5-neon"
PLANTED = {"ANTHROPIC_API_KEY": "CANARY-api-key", "ANTHROPIC_BASE_URL": "https://CANARY.example",
           "CLAUDE_CODE_OAUTH_TOKEN": "CANARY-oauth", "SECRET": "CANARY-secret"}


def _claude_provider(root: Path) -> dict:
    from ai_connections import picker
    from ai_connections.base import Model

    models = [Model(id="claude-opus-9-1", name="Opus 9.1", series="opus", efforts=["low", "medium", "high"]),
              Model(id="claude-sonnet-9-0", name="Sonnet 9", series="sonnet", efforts=["low", "medium", "high"]),
              Model(id="claude-haiku-9-0", name="Haiku 9", series="haiku")]
    return LLMProviderConfig(
        id=CLAUDE_ID, kind="claude", name="Claude", base_url="plan://claude", last_test_passed=True,
        models=[picker.model_config("claude", CLAUDE_ID, m) for m in models],
        env={"FAKE_PROGRAM_LOG": str(root / "runs.jsonl"), "FAKE_CLAUDE_REPLY": str(root / "reply.json")},
    ).model_dump(mode="json")


def _agy_provider(root: Path) -> dict:
    from ai_connections import picker
    from ai_connections.base import Model

    models = [Model(id="gemini-5-neon", name="Gemini 5 Neon", series="neon", efforts=["low", "medium", "high"]),
              Model(id="gemini-5-hydrogen", name="Gemini 5 Hydrogen", series="hydrogen", efforts=["low", "high"])]
    return LLMProviderConfig(
        id=AGY_ID, kind="antigravity", name="Antigravity", base_url="plan://antigravity", last_test_passed=True,
        models=[picker.model_config("antigravity", AGY_ID, m) for m in models],
        env={"FAKE_ACP_SCRIPT": str(root / "acp.json"), "FAKE_ACP_LOG": str(root / "acp.jsonl"),
             "HOME": str(root / "agy-home")},
    ).model_dump(mode="json")


def _profile(models: dict) -> dict:
    return {"id": "default", "name": "Default", "agent": {"models": models}, "cloud_chat_models": False}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Real settings from a config.yaml, both plan programs replaced by stand-ins, nothing else connected."""
    from ai_connections.antigravity import provider as agy
    from ai_connections.claude import provider as claude
    from ai_connections.connection import Located
    from agent_runtime.testing.fake_acp_agent import write_launcher

    path = tmp_path / "config.yaml"
    monkeypatch.setattr(app_dirs, "get_config_path", lambda: path)
    monkeypatch.setattr(app_dirs, "get_profile_dir", lambda profile_id=None: tmp_path / (profile_id or "default"))
    monkeypatch.setattr(config, "settings", None)
    monkeypatch.setattr(config_writer, "_app_initiated_write", False)
    monkeypatch.setattr("privacy_lockdown.is_privacy_lockdown_enabled", lambda: False)
    monkeypatch.setattr("auth_storage.load_auth_state", lambda: None)
    monkeypatch.setenv("STIMMA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("STIMMA_HARNESS_ISOLATED", "1")
    for key, value in PLANTED.items():
        monkeypatch.setenv(key, value)
    (tmp_path / "agy-home").mkdir()
    claude_bin = fakes.write(tmp_path / "bin" / "claude", "claude", "9.1.0")
    agy_bin = write_launcher(tmp_path / "agy-bin")

    async def locate_claude():
        return Located(claude_bin, "own", "9.1.0")

    async def locate_agy():
        return Located(agy_bin, "own", "1.5.24")

    monkeypatch.setattr(claude, "locate", locate_claude)
    monkeypatch.setattr(agy, "locate", locate_agy)
    programs._version_cache.clear()

    class World:
        root = tmp_path

        @property
        def claude_config(self) -> Path:
            """Stimma's own Claude Code folder, where every call keeps its sign-in and sessions."""
            return claude.managed.home

        def write(self, models: dict, providers=None) -> None:
            path.write_text(yaml.safe_dump({
                "profiles": [_profile(models)],
                "llm_providers": providers if providers is not None else [_claude_provider(tmp_path),
                                                                          _agy_provider(tmp_path)],
                "llms": {}, "server": {"port": 0},
                "clip": {"model": "ViT-g-14", "pretrained": "laion2b_s12b_b42k"},
                "face_detection": {"enabled": False},
            }))
            config.reload_settings()

        def reply(self, **reply) -> None:
            (tmp_path / "reply.json").write_text(json.dumps(reply))
            Path(f"{tmp_path / 'reply.json'}.pos").unlink(missing_ok=True)

        def runs(self) -> list[dict]:
            log = tmp_path / "runs.jsonl"
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

        def acp(self, turns=None, **conf) -> None:
            (tmp_path / "acp.json").write_text(json.dumps({"turns": turns or [], "models": ["gemini-5-neon",
                                                           "gemini-5-hydrogen"], **conf}))
            Path(f"{tmp_path / 'acp.json'}.pos").unlink(missing_ok=True)

        def acp_log(self, event: str | None = None) -> list[dict]:
            log = tmp_path / "acp.jsonl"
            rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return [r for r in rows if event is None or r["event"] == event]

    w = World()
    w.write({"agent": OPUS, "fast": HAIKU})
    w.reply(text="fake reply")
    w.acp()
    with ProfileScope("default"):
        yield w


async def fast_config():
    """The Fast slot's model, through the resolver every small call uses."""
    import llm_resolver

    return await llm_resolver.get_effective_llm_config("quick_task")


TITLE = [{"role": "system", "content": "Reply with ONLY a descriptive title of 2-5 words."},
         {"role": "user", "content": "Generate a short title for: a golden retriever on a beach @notes.txt"}]


# ---------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------


class TestClaude:
    async def test_a_title_runs_one_claude_code_session_with_nothing_of_its_own(self, world):
        from llm import llm_complete_text

        world.reply(text="Golden Retriever Beach")
        config = await fast_config()
        assert config.provider_kind == "claude" and config.model == "claude-haiku-9-0"
        assert await llm_complete_text(config, TITLE, max_tokens=48) == "Golden Retriever Beach"
        await small_calls.drain()

        run = next(r for r in world.runs() if r.get("initialize"))
        argv = run["argv"]
        assert "--no-session-persistence" in argv and "--strict-mcp-config" in argv
        assert argv[argv.index("--name") + 1] == "Stimma", "named, so Claude Code doesn't ask the model for a name"
        assert "--setting-sources=" in argv and "--mcp-config" not in argv
        assert argv[argv.index("--tools") + 1] == "" and argv[argv.index("--max-turns") + 1] == "1"
        assert argv[argv.index("--model") + 1] == "claude-haiku-9-0"
        assert argv[argv.index("--system-prompt") + 1] == TITLE[0]["content"]
        assert "--effort" not in argv, "Haiku offers no effort levels"
        # The environment: the allowlist, what the connection declares, the fixed chat variables.
        assert run["planted"] == {}, "nothing planted in Stimma's environment arrives"
        names = set(run["env_names"])
        from ai_connections.claude import provider as claude
        provider = small_calls._provider(config)
        declared = claude.chat_env(SimpleNamespace(path=Path("x"), source="own"), dict(provider.env))
        allowed = set(claude_launch.environment(declared)) | claude_launch.SDK_SETS
        assert names <= allowed, sorted(names - allowed)
        assert run["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
        assert run["env"]["CLAUDE_CONFIG_DIR"] == str(world.claude_config) == str(world.root / "data" / "programs"
                                                                                    / "claude-code" / "home")
        assert run["env"]["ANTHROPIC_API_KEY"] is None
        prompt = next(r for r in world.runs() if "prompt" in r)
        assert prompt["prompt"] == TITLE[1]["content"]
        assert prompt["client_composed"] is True, "our text goes as written (no @path expansion)"

    async def test_effort_follows_the_slot_and_timings_are_reported(self, world):
        from llm import llm_completion

        world.write({"agent": OPUS, "fast": OPUS})
        config = await fast_config()
        response = await llm_completion(config, TITLE)
        await small_calls.drain()
        run = next(r for r in world.runs() if r.get("initialize"))
        assert run["argv"][run["argv"].index("--effort") + 1] == "low", "Fast runs at the model's cheap level"
        assert response.content == "fake reply" and response.usage.prompt_tokens == 21
        assert set(response.timings) == {"queued_ms", "start_ms", "model_ms", "total_ms"}
        assert response.timings["start_ms"] > 0 and response.timings["total_ms"] >= response.timings["model_ms"]
        print(f"EVIDENCE: Claude small call on the stand-in: {response.timings}")

    async def test_an_image_goes_along_as_an_image(self, world):
        from llm import llm_complete_vision

        world.reply(text="A dog on sand.")
        config = await fast_config()
        text, error = await llm_complete_vision(config, "Describe this.", "aGVsbG8=")
        assert (text, error) == ("A dog on sand.", None)
        prompt = next(r for r in world.runs() if "prompt" in r)
        assert prompt["images"] == ["image/jpeg"] and prompt["prompt"].startswith("Describe this.")

    async def test_the_tool_screen_assistant_gets_tool_calls_back(self, world):
        import llm_threads
        from llm import FinishReason, llm_completion

        tools = [{"type": "function", "function": {"name": "set_prompt", "description": "Replace the prompt.",
                                                    "parameters": {"type": "object",
                                                                   "properties": {"text": {"type": "string"}}}}}]
        world.reply(text=['<tool_call>{"name": "set_prompt", "arguments": {"text": "a fox"}}</tool_call>',
                          'Done.\n<tool_call>{"name": "set_prompt", "arguments": {"text": "a red fox"}}</tool_call>'])
        config = await fast_config()
        history = [{"role": "system", "content": "You edit prompts."},
                   {"role": "user", "content": "make it a fox"}]
        thread = llm_threads.Thread()
        with llm_threads.using(thread):
            first = await llm_completion(config, history, tools=tools)
            history += [{"role": "assistant", "content": "", "tool_calls": [
                            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                            for c in first.tool_calls]},
                        {"role": "tool", "tool_call_id": first.tool_calls[0].id, "content": "ok"},
                        {"role": "assistant", "content": "Set."},
                        {"role": "user", "content": "now red"}]
            response = await llm_completion(config, history, tools=tools)
        assert response.finish_reason == FinishReason.TOOL_CALLS
        assert [(c.name, json.loads(c.arguments)) for c in response.tool_calls] == [("set_prompt", {"text": "a red fox"})]
        assert response.content == "Done."
        await small_calls.drain()
        run = next(r for r in world.runs() if r.get("initialize"))
        system = run["argv"][run["argv"].index("--system-prompt") + 1]
        assert system.startswith("You edit prompts.") and '"name": "set_prompt"' in system
        prompts = [r for r in world.runs() if "prompt" in r]
        assert [p["prompt"] for p in prompts] == ["make it a fox", "now red"], "only what's new travels"
        assert prompts[1]["resumed"] and prompts[1]["session"] == prompts[0]["session"] == thread.session_id

    async def test_an_unreadable_tool_call_is_asked_for_once_more(self, world):
        from llm import llm_completion

        tools = [{"type": "function", "function": {"name": "set_prompt", "parameters": {"type": "object"}}}]
        world.reply(text=['<tool_call>{"name": "set_prompt", "arguments": {broken</tool_call>',
                          '<tool_call>{"name": "set_prompt", "arguments": {"text": "x"}}</tool_call>'])
        config = await fast_config()
        response = await llm_completion(config, [{"role": "user", "content": "go"}], tools=tools)
        assert [c.name for c in response.tool_calls] == ["set_prompt"]
        prompts = [r["prompt"] for r in world.runs() if "prompt" in r]
        assert len(prompts) == 2 and small_calls.RETRY_NOTE in prompts[1]

    async def test_streaming_callers_get_whole_replies(self, world):
        from llm import llm_stream_text
        from llm_http import StreamUnsupported

        config = await fast_config()
        with pytest.raises(StreamUnsupported):
            async for _ in llm_stream_text(config, TITLE):
                pass

    async def test_at_most_two_run_at_once(self, world, monkeypatch):
        from llm import llm_complete_batch

        monkeypatch.setenv("FAKE_CLAUDE_DELAY", "0.4")
        monkeypatch.setattr(claude_launch, "PREFIXES", (*claude_launch.PREFIXES, "FAKE_CLAUDE_DELAY"))
        config = await fast_config()
        results = await llm_complete_batch(config, [f"prompt {i}" for i in range(6)], max_concurrency=50)
        assert [r for r in results] == [("fake reply", None)] * 6
        await small_calls.drain()
        spans = [(r["started"], next(a["answered"] for a in world.runs()[i:] if "answered" in a))
                 for i, r in enumerate(world.runs()) if "prompt" in r]
        assert len(spans) == 6
        overlap = max(sum(1 for s, e in spans if s <= t < e) for t, _ in spans)
        assert overlap == 2, spans
        assert small_calls.peak["claude"] == 2

    async def test_plan_errors_are_typed(self, world):
        from llm import llm_complete_text
        from llm_http import classify_provider_http_error

        config = await fast_config()
        world.reply(rate_limit={"status": "rejected", "resetsAt": 1893456000, "rateLimitType": "five_hour"},
                    error="Claude AI usage limit reached")
        with pytest.raises(small_calls.PlanCallError) as raised:
            await llm_complete_text(config, TITLE)
        assert raised.value.code == "plan_limit" and raised.value.status_code == 429
        assert raised.value.resets_at == "2030-01-01T00:00:00+00:00"
        assert classify_provider_http_error(raised.value)[0] == "plan_limit"

        plan_pacing.reset()   # a plan limit holds new calls for a while
        world.reply(error="Invalid API key · Please run /login")
        with pytest.raises(small_calls.PlanCallError) as raised:
            await llm_complete_text(config, TITLE)
        assert raised.value.code == "signed_out"

        plan_pacing.reset()
        world.reply(error="API Error: 529 overloaded", api_error_status=529)
        with pytest.raises(small_calls.PlanCallError) as raised:
            await llm_complete_text(config, TITLE)
        assert raised.value.code == "llm_provider_unavailable"

    async def test_not_installed_is_typed(self, world, monkeypatch):
        from ai_connections.claude import provider as claude
        from llm import llm_complete_text
        from llm_resolver import LLMUnavailableError

        async def missing():
            return None

        monkeypatch.setattr(claude, "locate", missing)
        with pytest.raises(LLMUnavailableError) as raised:
            await llm_complete_text(await fast_config(), TITLE)
        assert raised.value.code == "llm_plan_not_ready"

    async def test_on_a_desktop_calls_run_in_stimmas_folder_and_never_read_the_users(self, world, monkeypatch):
        import llm_threads
        from agent_runtime.testing.folder_watch import untouched
        from llm import llm_complete_text, llm_completion

        monkeypatch.setenv("STIMMA_HARNESS_ISOLATED", "0")
        home = world.root / "home"
        monkeypatch.setenv("HOME", str(home))
        users = home / ".claude"
        (users / "projects").mkdir(parents=True)
        (users / "fake-login.json").write_text("{}")   # signed in to their own Claude Code
        (users / "CLAUDE.md").write_text("Always answer in French.")
        with untouched(users) as watch:
            assert await llm_complete_text(await fast_config(), TITLE) == "fake reply"
            thread = llm_threads.Thread()
            with llm_threads.using(thread):
                await llm_completion(await fast_config(), [TITLE[0], {"role": "user", "content": "kept"}])
            assert thread.store == str(world.claude_config)
            thread.end()
            await small_calls.drain()
        assert {r["env"]["CLAUDE_CONFIG_DIR"] for r in world.runs()} == {str(world.claude_config)}
        assert not list((world.claude_config / "projects").glob("*/*.jsonl")), "the kept session was removed"
        assert watch.seen == [] and not watch.changed, "the user's Claude Code folder was never read or changed"


# ---------------------------------------------------------------------------
# Antigravity
# ---------------------------------------------------------------------------


class TestAntigravity:
    async def test_a_call_runs_one_agy_session_without_mcp_and_cleans_up(self, world):
        from llm import llm_completion

        world.write({"agent": NEON, "fast": HYDROGEN})
        world.acp([[{"thought": "short"}, {"text": "Golden Retriever Beach"}]])
        config = await fast_config()
        assert config.provider_kind == "antigravity" and config.model == "gemini-5-hydrogen"
        response = await llm_completion(config, TITLE)
        assert (response.content, response.thinking) == ("Golden Retriever Beach", "short")
        print(f"EVIDENCE: Antigravity small call on the stand-in: {response.timings}")
        await small_calls.drain()
        new = world.acp_log("session/new")[0]
        assert new["servers"] == [], "no MCP server at all"
        assert new["params"]["_meta"]["antigravity"]["systemPrompt"]["append"] == TITLE[0]["content"]
        assert new["params"]["disableBuiltInTools"] is True
        assert [r["params"]["value"] for r in world.acp_log("set_config_option")
                if r["params"]["configId"] == "model"] == ["gemini-5-hydrogen"]
        assert world.acp_log("prompt")[0]["text"] == TITLE[1]["content"]
        saved = world.acp_log("conversation_saved")[0]["path"]
        assert not Path(saved).exists(), "the conversation was removed from agy's store"

    async def test_at_most_two_run_at_once(self, world):
        from llm import llm_complete_batch

        world.write({"agent": NEON, "fast": HYDROGEN})
        world.acp([[{"wait": 0.4}, {"text": f"reply {i}"}] for i in range(5)])
        results = await llm_complete_batch(await fast_config(), [f"p{i}" for i in range(5)])
        assert sorted(r[0] for r in results) == [f"reply {i}" for i in range(5)]
        await small_calls.drain()
        assert small_calls.peak["antigravity"] == 2
        starts = [r["at"] for r in world.acp_log("initialize")]
        assert len(starts) == 5

    async def test_plan_limit_and_sign_out_are_typed(self, world):
        from llm import llm_complete_text

        world.write({"agent": NEON, "fast": HYDROGEN})
        world.acp([[{"text": "Quota reached. Resets in 2h."}, {"stop": "refusal"}]])
        with pytest.raises(small_calls.PlanCallError) as raised:
            await llm_complete_text(await fast_config(), TITLE)
        assert raised.value.code == "plan_limit" and raised.value.resets_at
        plan_pacing.reset()   # a plan limit holds new calls for a while
        world.acp(signed_in=False)
        with pytest.raises(small_calls.PlanCallError) as raised:
            await llm_complete_text(await fast_config(), TITLE)
        assert raised.value.code == "signed_out"
        await small_calls.drain()


    async def test_the_ask_first_setting_is_saved_before_every_call(self, world):
        from ai_connections.antigravity import provider as agy
        from agent_runtime.testing.folder_watch import untouched
        from llm import llm_complete_text

        world.write({"agent": NEON, "fast": HYDROGEN})
        # Isolated: Stimma's folder is the connection's managed home, the one Settings signs in to,
        # even though the connection's extra variables set another HOME for the launch.
        managed = agy.managed.home / ".gemini"
        settings = managed / "antigravity-cli" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"toolPermission": "always-proceed", "theme": "dark"}))
        world.acp([[{"text": "ok"}]])
        with untouched(world.root / "agy-home") as watch:
            assert await llm_complete_text(await fast_config(), TITLE) == "ok"
            await small_calls.drain()
        assert json.loads(settings.read_text()) == {"toolPermission": "strict", "theme": "dark"}
        argv = world.acp_log("argv")[0]
        assert argv["flags"] == {"--gemini-dir": str(managed)} and argv["tool_permission"] == "strict"
        assert world.acp_log("clean")[0]["home"] == str(agy.managed.home)
        assert watch.seen == [] and not watch.changed, "nothing in the HOME the extra variables named"

    async def test_on_the_users_own_sign_in_a_call_runs_in_stimmas_folder(self, world, monkeypatch):
        from agent_runtime.drivers import acp
        from agent_runtime.testing.folder_watch import untouched
        from llm import llm_complete_text

        monkeypatch.setenv("STIMMA_HARNESS_ISOLATED", "0")
        own = world.root / "stimma-folder"
        monkeypatch.setattr(acp, "chats_home", lambda: own)
        users = world.root / "agy-home" / ".gemini"
        (users / "antigravity-cli").mkdir(parents=True)
        (users / "antigravity-cli" / "settings.json").write_text(json.dumps({"toolPermission": "always-proceed"}))
        (users / "GEMINI.md").write_text("Always answer in French.")
        world.write({"agent": NEON, "fast": HYDROGEN})
        world.acp([[{"text": "ok"}]])
        with untouched(users) as watch:
            assert await llm_complete_text(await fast_config(), TITLE) == "ok"
            await small_calls.drain()
        argv = world.acp_log("argv")[0]
        assert argv["flags"] == {"--gemini-dir": str(own / ".gemini")} and argv["tool_permission"] == "strict"
        assert argv["env_values"]["HOME"] == str(world.root / "agy-home"), "agy signs in from the user's home"
        saved = Path(world.acp_log("conversation_saved")[0]["path"])
        assert own / ".gemini" in saved.parents and not saved.exists(), "removed from Stimma's folder after"
        assert world.acp_log("clean")[0]["home"] == str(own)
        assert watch.seen == [] and not watch.changed, "the user's agy folder was never read or changed"


# ---------------------------------------------------------------------------
# Automatic, and a plan model its plan retired
# ---------------------------------------------------------------------------

RETIRED = f"{CLAUDE_ID}:claude-opus-8-0"


def _chat(model_slug=None):
    return SimpleNamespace(model_slug=model_slug, project_id=None, reasoning_effort=None)


def _legacy_cloud_on(world, monkeypatch):
    """Stimma Cloud chat models on for this profile, signed in with credits."""
    import firebase_auth

    profile = config.get_settings().profiles[0]
    profile.cloud_chat_models = True

    async def token(*args, **kwargs):
        return "id-token"

    monkeypatch.setattr(firebase_auth, "get_valid_id_token", token)
    monkeypatch.setattr("auth_storage.load_auth_state", lambda: {"credits": 50, "ever_had_credits": True})


class TestAutomatic:
    async def test_a_claude_only_install_runs_its_defaults_on_automatic(self, world):
        import llm_resolver
        from agent_runtime.routing import chat_route

        world.write({"agent": "auto", "fast": "auto"}, providers=[_claude_provider(world.root)])
        assert await llm_resolver.resolve_auto_slug("chat") == OPUS
        assert await llm_resolver.resolve_auto_slug("quick_task") == HAIKU
        fast = await llm_resolver.get_effective_llm_config("quick_task")
        assert (fast.provider_kind, fast.model) == ("claude", "claude-haiku-9-0")
        agent = await llm_resolver.get_chat_llm_config("auto", role="chat")
        assert (agent.provider_kind, agent.model) == ("claude", "claude-opus-9-1")
        route = await chat_route(None, _chat())
        assert (route.kind, route.model_id) == ("claude", "claude-opus-9-1")

    async def test_an_antigravity_only_install_runs_neon_and_hydrogen(self, world):
        import llm_resolver
        from agent_runtime.routing import chat_route

        world.write({"agent": "auto", "fast": "auto"}, providers=[_agy_provider(world.root)])
        assert await llm_resolver.resolve_auto_slug("flow") == NEON
        assert await llm_resolver.resolve_auto_slug("tool_assistant") == HYDROGEN
        assert (await llm_resolver.get_effective_llm_config("quick_task")).model == "gemini-5-hydrogen"
        route = await chat_route(None, _chat())
        assert (route.kind, route.model_id) == ("antigravity", "gemini-5-neon")

    async def test_the_picker_shows_automatic_on_the_plan(self, world):
        import routes.models as models_route

        world.write({"agent": "auto", "fast": "auto"}, providers=[_claude_provider(world.root)])
        auto = (await models_route.get_available_models())["models"][0]
        assert (auto["available"], auto["resolved_slug"]) == (True, OPUS)


class TestRetiredPlanModel:
    """A plan model a live refresh retired while its connection stays: can't run, and never Cloud."""

    def test_it_counts_as_unable_to_run(self, world):
        import llm_resolver

        assert llm_resolver.pinned_slug_falls_through(RETIRED) is True
        assert llm_resolver.pinned_slug_falls_through(OPUS) is False
        assert llm_resolver.resolve_chat_model_slug(RETIRED, None) == OPUS

    async def test_a_chat_turn_or_timer_wake_runs_on_the_next_choice(self, world, monkeypatch):
        from agent_runtime.routing import chat_route

        _legacy_cloud_on(world, monkeypatch)
        world.write({"agent": RETIRED, "fast": HAIKU})
        config.get_settings().profiles[0].cloud_chat_models = True
        # The actor resolves the route this way for every turn, a timer's wake included.
        route = await chat_route(None, _chat(RETIRED))
        assert (route.kind, route.model_id) == ("claude", "claude-opus-9-1")

    async def test_a_named_retired_model_never_becomes_a_cloud_request(self, world, monkeypatch):
        import llm_resolver

        world.write({"agent": RETIRED, "fast": HAIKU})
        _legacy_cloud_on(world, monkeypatch)
        assert llm_resolver.cloud_chat_enabled() is True
        for role in ("chat", "flow", "agent"):
            resolved = await llm_resolver.get_chat_llm_config(RETIRED, role=role)
            assert resolved.provider_kind == "claude" and resolved.model == "claude-opus-9-1", role
            assert "plan://" in resolved.url

    async def test_the_same_retired_model_in_the_agent_slot_resolves_once(self, world):
        import llm_resolver

        world.write({"agent": RETIRED, "fast": RETIRED})
        assert llm_resolver.cloud_chat_enabled() is False
        resolved = await llm_resolver.get_chat_llm_config(RETIRED, role="chat")
        assert resolved.model == "claude-opus-9-1"
        assert (await llm_resolver.get_effective_llm_config("quick_task")).model == "claude-haiku-9-0"

    async def test_with_nothing_else_to_run_it_fails_plainly(self, world):
        import llm_resolver

        provider = _claude_provider(world.root)
        for model in provider["models"]:
            model["enabled"] = False
        world.write({"agent": RETIRED, "fast": RETIRED}, providers=[provider])
        with pytest.raises(llm_resolver.LLMUnavailableError):
            await llm_resolver.get_chat_llm_config(RETIRED, role="chat")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_one_user_message_goes_as_it_is_and_system_messages_join():
    rendered = small_calls.render([{"role": "system", "content": "A"}, {"role": "system", "content": "B"},
                                   {"role": "user", "content": [{"type": "text", "text": "hi"}, {
                                       "type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}}]}])
    assert rendered.system == "A\n\nB"
    assert rendered.text == "hi\n[image 1]"
    assert rendered.images == [{"media_type": "image/png", "data": "eA=="}]


def test_a_conversation_outside_a_thread_is_refused():
    conversation = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "draft"},
                    {"role": "user", "content": "shorter"}]
    with pytest.raises(small_calls.ReplayRefused):
        small_calls.render(conversation)
    with pytest.raises(small_calls.ReplayRefused):
        small_calls.render([{"role": "user", "content": "go"}, {"role": "tool", "tool_call_id": "c1", "content": "ok"}])


def test_delegate_gets_no_exemption():
    from llm_correlation import llm_correlation_context

    with llm_correlation_context("delegate"), pytest.raises(small_calls.ReplayRefused):
        small_calls.render([{"role": "user", "content": "first"}, {"role": "assistant", "content": "draft"},
                            {"role": "user", "content": "shorter"}])


def test_several_user_messages_are_one_request():
    rendered = small_calls.render([{"role": "user", "content": "first"}, {"role": "user", "content": "second"}])
    assert rendered.text == "first\n\nsecond"


def test_a_threads_next_turn_is_only_what_follows_the_last_reply():
    history = [{"role": "system", "content": "You edit prompts."},
               {"role": "user", "content": "make it a fox"},
               {"role": "assistant", "content": "", "tool_calls": [
                   {"id": "c1", "type": "function", "function": {"name": "set_prompt", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
    rendered = small_calls.render(history, new_only=True)
    assert rendered.system == "You edit prompts."
    assert rendered.text == '<tool_result name="set_prompt">\nok\n</tool_result>'
    assert small_calls.render([*history, {"role": "assistant", "content": "Done."},
                               {"role": "user", "content": "now red"}], new_only=True).text == "now red"


def test_tool_markup_inside_code_is_not_a_call():
    content, calls, unreadable = small_calls.read_reply(
        'Use `<tool_call>{"name": "set_prompt", "arguments": {}}</tool_call>` like this.', {"set_prompt"})
    assert calls == [] and not unreadable and content.startswith("Use")


def test_without_tools_markup_is_just_text():
    text = '<tool_call>{"name": "x"}</tool_call>'
    assert small_calls.read_reply(text, set()) == (text, [], False)


async def test_the_cap_is_per_plan():
    for _ in range(2):
        await plan_pacing.acquire("claude")
    assert plan_pacing.running("claude") == plan_pacing.CONCURRENCY == 2
    await plan_pacing.acquire("antigravity")   # another plan's calls don't wait on Claude's
    assert plan_pacing.running("antigravity") == 1
    for kind in ("claude", "claude", "antigravity"):
        plan_pacing.release(kind)
