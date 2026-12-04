"""The Agent and Fast model slots, and the upgrade that keeps Stimma Cloud chat where it is used."""
from __future__ import annotations

import pytest
import yaml

import app_dirs
import config
import config_writer
from config import LLMProviderConfig, LLMProviderModelConfig, ProfileAgentModels, slot_for_role
from core.profile_context import ProfileScope

LOCAL = "local-box:qwen"
CLOUD = "stimma:minimax-m3"


def _local_provider() -> dict:
    return LLMProviderConfig(
        id="local-box", kind="local", name="box", base_url="http://192.0.2.10:8080/v1",
        models=[LLMProviderModelConfig(id=LOCAL, model_id="qwen", name="Qwen",
                                       max_context_tokens=32_000, last_test_passed=True)],
    ).model_dump(mode="json")


CLAUDE = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")


def _claude_key_provider() -> dict:
    return LLMProviderConfig(
        id="claude-key", kind="anthropic", name="Anthropic", base_url="https://api.anthropic.com",
        api_key="test-key",
        models=[LLMProviderModelConfig(id=f"claude-key:{m}", model_id=m, name=m, model_vendor="anthropic",
                                       last_test_passed=True) for m in CLAUDE],
    ).model_dump(mode="json")


def _older(profile_id: str, models: dict | None = None) -> dict:
    """A profile saved before the Cloud chat setting existed."""
    return {"id": profile_id, "name": profile_id.title(), "agent": {"models": models or {}}}


def _profile(profile_id: str, models: dict | None = None, **extra) -> dict:
    """A profile already decided (off unless given)."""
    return {**_older(profile_id, models), "cloud_chat_models": False, **extra}


CLOUD_CATALOG = [
    {"slug": f"stimma:{m}", "name": m, "model_vendor": "anthropic", "canonical_model_id": f"anthropic:{m}"}
    for m in CLAUDE
] + [{"slug": CLOUD, "name": "MiniMax M3", "model_vendor": "minimax"}]


@pytest.fixture
async def profile_db(tmp_path):
    """A profile database with the real tables, for projects, chats and frozen flows."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from database import Base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'profile.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _add(session_maker, *rows):
    async with session_maker() as session:
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A config.yaml on disk, read and written through the real settings code."""
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(app_dirs, "get_config_path", lambda: path)
    monkeypatch.setattr(app_dirs, "get_profile_dir",
                        lambda profile_id=None: tmp_path / (profile_id or "default"))
    monkeypatch.setattr(config, "settings", None)
    monkeypatch.setattr(config_writer, "_app_initiated_write", False)
    monkeypatch.setattr("privacy_lockdown.is_privacy_lockdown_enabled", lambda: False)
    signed_in = {"value": None}
    monkeypatch.setattr("auth_storage.load_auth_state", lambda: signed_in["value"])

    class Install:
        def write(self, profiles, *, providers=(), **top):
            path.write_text(yaml.safe_dump({
                "profiles": profiles,
                "llm_providers": list(providers),
                "llms": {},
                "clip": {"model": "ViT-g-14", "pretrained": "laion2b_s12b_b42k"},
                "face_detection": {"enabled": False},
                "server": {"port": 0},
                **top,
            }))
            return config.reload_settings()

        def sign_in(self, credits=10, ever_had_credits=True):
            signed_in["value"] = {"credits": credits, "ever_had_credits": ever_had_credits}

        def saved(self):
            return yaml.safe_load(path.read_text())

    return Install()


def llm_resolver_cloud_chat(profile_id: str) -> bool:
    import llm_resolver

    return llm_resolver.cloud_chat_enabled(profile_id)


class TestSlots:
    def test_older_role_choices_fold_into_two_slots(self):
        models = ProfileAgentModels.model_validate({
            "chat": {"model": "a:chat", "effort": "high"},
            "flow": "a:flow",
            "quick_task": "auto",
            "tool_assistant": {"model": "a:tool", "effort": "low"},
        })
        assert models.agent.model == "a:chat" and models.agent.effort == "high"
        # The tool screen's own choice is used only when quick tasks had none.
        assert models.fast.model == "a:tool" and models.fast.effort == "low"

        models = ProfileAgentModels.model_validate({"flow": "a:flow", "quick_task": "a:quick",
                                                    "tool_assistant": "a:tool"})
        assert (models.agent.model, models.fast.model) == ("a:flow", "a:quick")
        assert ProfileAgentModels.model_validate({}).model_dump() == {
            "agent": {"model": "auto", "effort": None}, "fast": {"model": "auto", "effort": None}}

    def test_slots_win_over_leftover_role_keys(self):
        models = ProfileAgentModels.model_validate({"agent": "a:new", "chat": "a:old"})
        assert models.agent.model == "a:new" and models.fast.model == "auto"

    def test_every_role_reads_its_slot(self, install):
        settings = install.write([_profile("default", {"agent": "a:agent", "fast": "a:fast"})])
        with ProfileScope("default"):
            assert settings.get_role_model_slug("chat") == "a:agent"
            assert settings.get_role_model_slug("flow") == "a:agent"
            assert settings.get_role_model_slug("quick_task") == "a:fast"
            assert settings.get_role_model_slug("tool_assistant") == "a:fast"
        assert [slot_for_role(r) for r in ("agent", "fast", "chat", "tool_assistant")] == [
            "agent", "fast", "agent", "fast"]

    def test_older_config_on_disk_reads_as_slots(self, install):
        settings = install.write([_profile("default", {
            "chat": {"model": "a:chat"}, "flow": {"model": "a:flow"},
            "quick_task": {"model": "auto"}, "tool_assistant": {"model": "a:tool"},
        })])
        models = settings.get_agent_for_profile("default").models
        assert (models.agent.model, models.fast.model) == ("a:chat", "a:tool")

    async def test_patching_a_role_or_a_slot_sets_the_slot(self, install):
        from routes import settings as settings_route

        install.write([_profile("default")])
        with ProfileScope("default"):
            update = settings_route.AgentSettingsUpdate(models={
                "agent": settings_route.RoleSelectionResponse(model="a:agent", effort="high"),
                "tool_assistant": settings_route.RoleSelectionResponse(model="a:fast"),
            })
            response = await settings_route.update_agent_settings(update)
        assert response.models.agent.model == "a:agent" and response.models.agent.effort == "high"
        assert response.models.fast.model == "a:fast"
        saved = install.saved()["profiles"][0]["agent"]["models"]
        assert set(saved) == {"agent", "fast"}

    async def test_settings_show_what_every_role_runs(self, install, monkeypatch):
        """With Opus, Sonnet and Haiku connected, each role runs its slot's model."""
        import llm_resolver
        from routes import models as models_route

        async def no_token(*args, **kwargs):
            return None

        monkeypatch.setattr("firebase_auth.get_valid_id_token", no_token)
        install.write([_profile("default")], providers=[_claude_key_provider()])
        with ProfileScope("default"):
            shown = (await models_route.get_available_models())["role_defaults"]
            agent, fast = shown["agent"]["resolved"]["model"], shown["fast"]["resolved"]["model"]
            assert (agent, fast) == ("claude-key:claude-opus-5-5", "claude-key:claude-haiku-5-5")
            for role in ("chat", "flow", "quick_task", "tool_assistant"):
                expected = agent if slot_for_role(role) == "agent" else fast
                assert shown[role]["resolved"]["model"] == expected, role
                assert await llm_resolver.resolve_role_model_slug(role) == expected, role
                config = await llm_resolver.get_effective_llm_config(role)
                assert config.model == expected.split(":", 1)[1], role
            chat = await llm_resolver.get_chat_llm_config(
                llm_resolver.resolve_chat_model_slug(None, None), role="chat")
            assert chat.model == agent.split(":", 1)[1]

    async def test_every_reader_takes_a_project_slot_from_either_column(self, profile_db):
        from database import Project
        from llm_resolver import read_project_slot

        older, both = await _add(profile_db,
                                 Project(name="older", flow_model_slug="a:flow", flow_effort="low"),
                                 Project(name="both", chat_model_slug="a:chat", flow_model_slug="a:flow",
                                         tool_assistant_model_slug="a:tool"))
        async with profile_db() as session:
            # A project that only set the older flow column shows and runs it as Agent.
            for role in ("chat", "flow"):
                assert await read_project_slot(session, older, role) == ("a:flow", "low")
                assert (await read_project_slot(session, both, role))[0] == "a:chat"
            for role in ("quick_task", "tool_assistant"):
                assert await read_project_slot(session, older, role) == (None, None)
                assert (await read_project_slot(session, both, role))[0] == "a:tool"
            assert await read_project_slot(session, None, "chat") == (None, None)

    def test_projects_override_a_slot(self):
        from llm_resolver import PROJECT_ROLE_COLUMNS, project_slot_columns

        assert project_slot_columns("flow", PROJECT_ROLE_COLUMNS) == ("chat_model_slug", "flow_model_slug")
        assert project_slot_columns("tool_assistant", PROJECT_ROLE_COLUMNS) == (
            "quick_task_model_slug", "tool_assistant_model_slug")


class TestCloudChatUpgrade:
    @pytest.fixture(autouse=True)
    def library(self, profile_db, monkeypatch):
        """Every profile reads the same test library; the Cloud model list starts unknown."""
        import llm_resolver
        from ai_connections import cloud_chat

        monkeypatch.setattr(cloud_chat, "_open_profile_session", lambda profile_id: profile_db())
        catalog = {"entries": None, "fetched": 0}

        async def load():
            catalog["fetched"] += 1
            llm_resolver.set_catalog_cache(catalog["entries"] or [])
            return bool(catalog["entries"])

        monkeypatch.setattr(cloud_chat, "_load_cloud_catalog", load)
        yield catalog
        llm_resolver.set_catalog_cache([])

    async def _run(self):
        from ai_connections.cloud_chat import migrate_cloud_chat_models

        return await migrate_cloud_chat_models()

    def _decided(self, install):
        return {p["id"]: p.get("cloud_chat_models") for p in install.saved()["profiles"]}

    async def test_turns_on_where_a_slot_names_a_cloud_model(self, install):
        install.write([
            _older("cloud-agent", {"agent": CLOUD}),
            _older("cloud-fast", {"agent": LOCAL, "fast": CLOUD}),
            _older("local", {"agent": LOCAL, "fast": LOCAL}),
        ], providers=[_local_provider()])
        assert await self._run() == ["cloud-agent", "cloud-fast"]
        assert self._decided(install) == {"cloud-agent": True, "cloud-fast": True, "local": False}

    async def test_older_role_choices_count(self, install):
        install.write([_older("old", {"chat": LOCAL, "flow": LOCAL, "quick_task": LOCAL,
                                      "tool_assistant": CLOUD})],
                      providers=[_local_provider()])
        assert await self._run() == ["old"]

    async def test_cloud_pins_in_projects_chats_and_flows_count(self, install, profile_db, tmp_path):
        from database import Chat, Project, UserTool

        local = {"agent": LOCAL, "fast": LOCAL}
        install.write([_older("default", local)], providers=[_local_provider()])
        assert await self._run() == []

        for row in (Project(name="p", tool_assistant_model_slug=CLOUD),
                    Chat(name="Untitled", model_slug=CLOUD),
                    UserTool(name="t", program_text="x = 1", model_slug=CLOUD),
                    UserTool(name="t", program_text=f'r = llm("hi", model="{CLOUD}")')):
            (row_id,) = await _add(profile_db, row)
            install.write([_older("default", local)], providers=[_local_provider()])
            assert await self._run() == ["default"], type(row).__name__
            async with profile_db() as session:
                await session.delete(await session.get(type(row), row_id))
                await session.commit()

        program = tmp_path / "default" / "flows" / "7" / "program.py"
        program.parent.mkdir(parents=True)
        program.write_text(f"out = llm('caption', model='{CLOUD}')\n")
        install.write([_older("default", local)], providers=[_local_provider()])
        assert await self._run() == ["default"]

    async def test_automatic_with_a_funded_account_and_no_model_list_stays_on(self, install, library):
        """Without the Cloud model list there is no telling what automatic chose."""
        install.sign_in(credits=0)
        install.write([_older("auto"), _older("local", {"agent": LOCAL, "fast": LOCAL})],
                      providers=[_local_provider()])
        assert await self._run() == ["auto"]
        assert library["fetched"] == 1

    async def test_funded_profile_with_local_qwen_where_automatic_chose_cloud(self, install, library):
        """The local model is connected, yet automatic ran Claude on Stimma Cloud."""
        library["entries"] = CLOUD_CATALOG
        install.sign_in()
        install.write([_older("qwen", {"quick_task": LOCAL})], providers=[_local_provider()])
        assert await self._run() == ["qwen"]

    async def test_automatic_that_ran_on_a_connected_model_is_not_cloud(self, install, library):
        library["entries"] = CLOUD_CATALOG
        install.sign_in()
        install.write([_older("claude-key")], providers=[_claude_key_provider()])
        assert await self._run() == []
        assert self._decided(install) == {"claude-key": False}

    async def test_a_saved_model_that_no_longer_runs_counts_as_automatic(self, install):
        install.sign_in()
        install.write([_older("gone", {"agent": "gone-box:old", "fast": "gone-box:old"})])
        assert await self._run() == ["gone"]

    async def test_stays_off_when_automatic_cannot_reach_cloud(self, install, library):
        install.write([_older("auto"), _older("gone", {"agent": "gone-box:old"})])
        assert await self._run() == []
        assert self._decided(install) == {"auto": False, "gone": False}
        assert library["fetched"] == 0

    async def test_an_account_that_never_had_credits_is_not_using_cloud(self, install):
        install.sign_in(credits=0, ever_had_credits=False)
        install.write([_older("auto")])
        assert await self._run() == []

    async def test_decides_each_profile_once_and_keeps_the_persons_choice(self, install):
        from ai_connections.cloud_chat import set_cloud_chat_models

        install.write([_older("cloud", {"agent": CLOUD}), _older("later")])
        assert await self._run() == ["cloud"]
        # The person turns it off; a later start must not turn it back on.
        set_cloud_chat_models("cloud", False)
        assert await self._run() == []
        assert self._decided(install) == {"cloud": False, "later": False}

    async def test_a_profile_from_an_older_install_is_decided_when_it_arrives(self, install):
        saved = [_profile("kept-off", {"agent": CLOUD}), _profile("on", cloud_chat_models=True)]
        install.write(saved)
        assert await self._run() == []
        # A profile restored or added later, without the setting.
        install.write(saved + [_older("restored", {"agent": CLOUD})])
        assert config.get_settings().get_profile("restored").cloud_chat_models is None
        assert await self._run() == ["restored"]
        assert self._decided(install) == {"kept-off": False, "on": True, "restored": True}

    async def test_a_choice_made_while_deciding_is_kept(self, install, library, monkeypatch):
        """The person turns the setting on or off while the upgrade waits on the model list."""
        from ai_connections import cloud_chat

        library["entries"] = CLOUD_CATALOG
        install.sign_in()
        install.write([_older("qwen", {"quick_task": LOCAL}), _older("other", {"agent": LOCAL})],
                      providers=[_local_provider()])
        load = cloud_chat._load_cloud_catalog

        async def load_while_the_person_chooses():
            cloud_chat.set_cloud_chat_models("qwen", False)
            cloud_chat.set_cloud_chat_models("other", True)
            return await load()

        monkeypatch.setattr(cloud_chat, "_load_cloud_catalog", load_while_the_person_chooses)
        # Left alone, "qwen" would be decided on and "other" off.
        assert await self._run() == []
        assert self._decided(install) == {"qwen": False, "other": True}

    async def test_open_windows_reload_once_decided(self, install, monkeypatch):
        from utils.websocket import ws_manager

        sent = []

        async def broadcast(event, data, include_profile=True, **kwargs):
            sent.append((event, data, include_profile))

        monkeypatch.setattr(ws_manager, "broadcast", broadcast)
        install.write([_older("auto")])
        assert await self._run() == []
        assert sent == [("llm_providers_updated", {}, False)]
        # Nothing left to decide: nothing to announce.
        assert await self._run() == []
        assert len(sent) == 1

    async def test_an_older_config_without_profiles_keeps_its_decision(self, install):
        """Its one profile exists only in memory until the decision saves it."""
        install.write([])
        saved = install.saved()
        saved.pop("profiles")
        app_dirs.get_config_path().write_text(yaml.safe_dump(saved))
        profile_id = config.reload_settings().profiles[0].id
        assert llm_resolver_cloud_chat(profile_id) is True

        assert await self._run() == []
        (profile,) = install.saved()["profiles"]
        assert (profile["id"], profile["name"], profile["cloud_chat_models"]) == (profile_id, "Default", False)
        # Decided for good: the same profile on the next start, nothing left to decide.
        assert config.reload_settings().profiles[0].id == profile_id
        assert llm_resolver_cloud_chat(profile_id) is False
        assert await self._run() == []

    def test_undecided_keeps_cloud_chat_and_new_profiles_start_without(self, install):
        import llm_resolver

        install.write([_older("old")])
        assert llm_resolver.cloud_chat_enabled("old") is True
        config_writer.create_profile("new", "New")
        config.reload_settings()
        assert llm_resolver.cloud_chat_enabled("new") is False
        assert self._decided(install)["new"] is False


class TestCloudChatSetting:
    def test_off_skips_a_cloud_choice_for_the_next_one_down(self, install):
        import llm_resolver

        install.write([_profile("default", {"agent": LOCAL})], providers=[_local_provider()])
        with ProfileScope("default"):
            assert llm_resolver.cloud_chat_enabled() is False
            assert llm_resolver.resolve_chat_model_slug(CLOUD, None) == LOCAL
            assert llm_resolver.resolve_chat_model_slug(None, CLOUD) == LOCAL

    def test_on_keeps_a_cloud_choice(self, install):
        import llm_resolver

        install.sign_in()
        install.write([_profile("default", {"agent": LOCAL}, cloud_chat_models=True)],
                      providers=[_local_provider()])
        with ProfileScope("default"):
            assert llm_resolver.cloud_chat_enabled() is True
            assert llm_resolver.resolve_chat_model_slug(CLOUD, None) == CLOUD
            # Out of credits still runs as chosen: topping up fixes that.
            install.sign_in(credits=0)
            assert llm_resolver.resolve_chat_model_slug(CLOUD, None) == CLOUD

    @pytest.mark.parametrize("why", ["signed out", "lockdown", "not offered"])
    async def test_on_but_unable_to_run_the_chat_runs_what_the_ui_shows(
            self, install, profile_db, monkeypatch, why):
        """The chat's pinned model can't run: sending and the chat screen agree on the stand-in."""
        import llm_resolver
        from database import Chat, Project
        from routes.chats import get_chat_model_in_use

        async def no_token(*args, **kwargs):
            return None

        monkeypatch.setattr("firebase_auth.get_valid_id_token", no_token)
        if why != "signed out":
            install.sign_in()
        if why == "lockdown":
            monkeypatch.setattr("privacy_lockdown.is_privacy_lockdown_enabled", lambda: True)
        if why == "not offered":
            llm_resolver.set_catalog_cache([e for e in CLOUD_CATALOG if e["slug"] != CLOUD])
        install.write([_profile("default", cloud_chat_models=True)], providers=[_local_provider()])
        (project_id,) = await _add(profile_db, Project(name="p", chat_model_slug=LOCAL))
        (chat_id,) = await _add(profile_db, Chat(name="Untitled", model_slug=CLOUD, project_id=project_id))
        try:
            with ProfileScope("default"):
                async with profile_db() as session:
                    shown = await get_chat_model_in_use(chat_id, session)
                    # What sending resolves, the way the message path reads it.
                    chat = await session.get(Chat, chat_id)
                    project_slug, _ = await llm_resolver.read_project_slot(session, chat.project_id, "chat")
                    sent = llm_resolver.resolve_chat_model_slug(chat.model_slug, project_slug)
                assert (shown.stands_in, shown.run_model_slug, shown.model_slug) == (True, LOCAL, CLOUD)
                assert sent == shown.run_model_slug
                assert (await llm_resolver.get_chat_llm_config(sent, role="chat")).model == "qwen"
        finally:
            llm_resolver.set_catalog_cache([])
        async with profile_db() as session:
            assert (await session.get(Chat, chat_id)).model_slug == CLOUD

    async def test_a_chat_whose_model_runs_has_no_stand_in(self, install, profile_db):
        import llm_resolver
        from database import Chat
        from routes.chats import get_chat_model_in_use

        install.sign_in()
        install.write([_profile("default", cloud_chat_models=True)], providers=[_local_provider()])
        llm_resolver.set_catalog_cache(CLOUD_CATALOG)
        (cloud_chat, local_chat) = await _add(profile_db, Chat(name="a", model_slug=CLOUD),
                                              Chat(name="b", model_slug=LOCAL))
        try:
            with ProfileScope("default"):
                async with profile_db() as session:
                    for chat_id, slug in ((cloud_chat, CLOUD), (local_chat, LOCAL)):
                        shown = await get_chat_model_in_use(chat_id, session)
                        assert (shown.stands_in, shown.run_model_slug) == (False, slug)
        finally:
            llm_resolver.set_catalog_cache([])

    async def test_off_with_an_older_cloud_alias_in_the_slot_does_not_loop(self, install, monkeypatch):
        """A frozen flow's Cloud model falls back to the slot once, never to Cloud again."""
        import llm_resolver

        async def no_token(*args, **kwargs):
            return None

        monkeypatch.setattr("firebase_auth.get_valid_id_token", no_token)
        install.write([_profile("default", {"agent": "sonnet", "fast": "sonnet"})],
                      providers=[_local_provider()])
        with ProfileScope("default"):
            for role in ("flow", "agent", "agent-fast"):
                assert (await llm_resolver.get_chat_llm_config(CLOUD, role=role)).model == "qwen", role
        install.sign_in(credits=0)
        install.write([_profile("default", {"agent": "sonnet", "fast": "sonnet"})])
        with ProfileScope("default"), pytest.raises(llm_resolver.LLMNotConfiguredError) as raised:
            await llm_resolver.get_chat_llm_config(CLOUD, role="flow")
        assert str(raised.value) == "Connect your AI in Settings > AI connections."

    async def test_off_and_nothing_connected_never_asks_for_credits(self, install, monkeypatch):
        import llm_resolver

        async def no_token(*args, **kwargs):
            return None

        monkeypatch.setattr("firebase_auth.get_valid_id_token", no_token)
        install.sign_in(credits=0)
        install.write([_profile("default")])
        with ProfileScope("default"), pytest.raises(llm_resolver.LLMNotConfiguredError) as raised:
            await llm_resolver.get_chat_llm_config("auto", role="chat")
        assert str(raised.value) == "Connect your AI in Settings > AI connections."

    async def test_off_means_automatic_never_reaches_cloud(self, install, monkeypatch):
        import firebase_auth
        import llm_resolver

        async def token():
            return "token"

        monkeypatch.setattr(firebase_auth, "get_valid_id_token", token)
        install.sign_in()
        install.write([_profile("off"), _profile("on", cloud_chat_models=True)])
        with ProfileScope("off"):
            assert await llm_resolver._cloud_is_available() is False
        with ProfileScope("on"):
            assert await llm_resolver._cloud_is_available() is True

    async def test_off_runs_a_captured_cloud_model_on_the_slot(self, install):
        """A frozen flow or an llm() call that names a Cloud model keeps working."""
        import llm_resolver
        from flow_runtime.production_evaluators import make_frozen_flow_llm_resolve_config

        install.write([_profile("default", {"agent": LOCAL, "fast": LOCAL})],
                      providers=[_local_provider()])
        with ProfileScope("default"):
            for role in ("chat", "flow", "agent", "agent-fast"):
                config = await llm_resolver.get_chat_llm_config(CLOUD, role=role)
                assert config.model == "qwen", role
            assert await llm_resolver.resolve_role_model_slug("flow", project_slug=CLOUD) == LOCAL
            resolve = make_frozen_flow_llm_resolve_config(CLOUD)
            for model in ("agent", "flow", "", CLOUD):
                assert (await resolve(model)).model == "qwen", model

    def test_a_pin_that_cannot_run_yields_for_now_and_stays_saved(self, install):
        import llm_resolver

        gone = dict(_local_provider(), id="gone-box", enabled=False)
        gone["models"] = [dict(gone["models"][0], id="gone-box:qwen")]
        install.write([_profile("default", {"agent": LOCAL})], providers=[_local_provider(), gone])
        with ProfileScope("default"):
            assert llm_resolver.pinned_slug_falls_through(CLOUD) is True
            assert llm_resolver.pinned_slug_falls_through("gone-box:qwen") is True
            assert llm_resolver.pinned_slug_falls_through("removed-box:qwen") is True
            assert llm_resolver.pinned_slug_falls_through(LOCAL) is False
            assert llm_resolver.resolve_chat_model_slug("gone-box:qwen", None) == LOCAL
            assert llm_resolver.resolve_chat_model_slug("removed-box:qwen", CLOUD) == LOCAL

    async def test_opening_a_chat_never_rewrites_its_cloud_model(self, install, profile_db, monkeypatch):
        """Reading a chat and resolving what it runs leaves its saved choice alone."""
        import llm_resolver
        from database import Chat

        install.write([_profile("default", {"agent": LOCAL})], providers=[_local_provider()])
        (chat_id,) = await _add(profile_db, Chat(name="Untitled", model_slug=CLOUD))
        with ProfileScope("default"):
            async with profile_db() as session:
                chat = await session.get(Chat, chat_id)
                assert llm_resolver.resolve_chat_model_slug(chat.model_slug, None) == LOCAL
                assert (await llm_resolver.get_chat_llm_config(chat.model_slug, role="chat")).model == "qwen"
        async with profile_db() as session:
            assert (await session.get(Chat, chat_id)).model_slug == CLOUD

    async def test_the_setting_is_per_profile_and_saved(self, install):
        from routes import settings as settings_route

        install.write([_profile("one"), _profile("two")])
        with ProfileScope("one"):
            assert (await settings_route.get_cloud_chat_models()).enabled is False
            await settings_route.put_cloud_chat_models(settings_route.CloudChatModelsSetting(enabled=True))
            assert (await settings_route.get_cloud_chat_models()).enabled is True
        with ProfileScope("two"):
            assert (await settings_route.get_cloud_chat_models()).enabled is False
        assert [p.get("cloud_chat_models") for p in install.saved()["profiles"]] == [True, False]

    async def test_with_nothing_connected_it_points_to_connecting_an_ai(self, install, monkeypatch):
        from routes import models as models_route

        async def no_token(*args, **kwargs):
            return None

        monkeypatch.setattr("firebase_auth.get_valid_id_token", no_token)
        install.write([_profile("off"), _profile("on", cloud_chat_models=True)])
        for profile_id, description in (
            ("off", "Connect your AI in Settings > AI connections."),
            ("on", "Add a model provider or sign in to your Stimma account."),
        ):
            with ProfileScope(profile_id):
                auto = (await models_route.get_available_models())["models"][0]
            assert (auto["slug"], auto["description"]) == ("auto", description)

    def test_readiness_counts_cloud_balance_only_where_cloud_chat_is_kept(self, install, monkeypatch):
        from routes import settings as settings_route

        monkeypatch.setattr(settings_route, "_has_cloud_balance", lambda: True)
        settings = install.write([_profile("off"), _profile("on", cloud_chat_models=True)])
        with ProfileScope("off"):
            assert settings_route._compute_readiness(settings).has_agent_llm is False
        with ProfileScope("on"):
            assert settings_route._compute_readiness(settings).has_agent_llm is True


class TestFreshInstall:
    @pytest.mark.parametrize("template", [True, False])
    def test_the_first_profile_starts_without_cloud_chat(self, tmp_path, monkeypatch, template):
        import llm_resolver

        data_dir = tmp_path / "data"
        monkeypatch.setattr(app_dirs, "get_data_dir", lambda: data_dir)
        monkeypatch.setattr(app_dirs, "get_cache_dir", lambda: tmp_path / "cache")
        monkeypatch.setattr(app_dirs, "get_config_path", lambda: data_dir / "config.yaml")
        monkeypatch.setattr(app_dirs, "get_profile_dir",
                            lambda profile_id=None: data_dir / (profile_id or "default"))
        monkeypatch.setattr(config, "settings", None)
        if not template:
            real_exists = config.Path.exists
            monkeypatch.setattr(config.Path, "exists", lambda self: (
                False if self.name == "config.default.yaml" else real_exists(self)))

        config.ensure_config_exists()
        (profile,) = yaml.safe_load((data_dir / "config.yaml").read_text())["profiles"]
        assert profile["cloud_chat_models"] is False
        assert llm_resolver.cloud_chat_enabled(config.reload_settings().profiles[0].id) is False
