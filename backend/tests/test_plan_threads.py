"""Threads on plans: the plan's own program keeps the conversation, Stimma never replays it.

The first call of a thread opens a session with one self-contained message;
every later call resumes it and sends only what is new. Runs the stand-ins for
Claude Code and the Antigravity CLI (tests/test_plan_small_calls.py's world).
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

import llm_threads
from agent_runtime import small_calls
from tests.test_plan_small_calls import HAIKU, HYDROGEN, NEON, OPUS, fast_config, world  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake programs are POSIX scripts")

SYSTEM = {"role": "system", "content": "Write variants."}


def _prompts(world) -> list[dict]:
    return [r for r in world.runs() if "prompt" in r]


def _claude_sessions(world) -> list[Path]:
    """The session files Claude Code (the stand-in) keeps, where it keeps them."""
    return sorted((world.claude_config / "projects").glob("*/*.jsonl"))


async def _ask(config, thread, messages) -> str:
    from llm import llm_completion

    with llm_threads.using(thread):
        return (await llm_completion(config, messages)).content


class TestClaudeThreads:
    async def test_later_turns_resume_and_send_only_the_new_message(self, world):
        world.reply(text=["one", "two", "three"])
        config = await fast_config()
        thread = llm_threads.Thread()
        log = [SYSTEM, {"role": "user", "content": "Write 3, numbered 1 to 3."}]
        assert await _ask(config, thread, log) == "one"
        for reply, ask in (("one", "Write 3 more, 4 to 6."), ("two", "Write 3 more, 7 to 9.")):
            log += [{"role": "assistant", "content": reply}, {"role": "user", "content": ask}]
            await _ask(config, thread, log)
        await small_calls.drain()
        prompts = _prompts(world)
        assert [p["prompt"] for p in prompts] == ["Write 3, numbered 1 to 3.", "Write 3 more, 4 to 6.",
                                                  "Write 3 more, 7 to 9."]
        assert [p["resumed"] for p in prompts] == [False, True, True]
        assert {p["session"] for p in prompts} == {thread.session_id} and thread.turns == 3
        runs = [r for r in world.runs() if r.get("initialize")]
        assert len(runs) == 3, "one Claude Code process per turn, none kept between turns"
        assert all("--no-session-persistence" not in r["argv"] for r in runs), "a thread's session is kept"
        assert all(r["argv"][r["argv"].index("--system-prompt") + 1] == SYSTEM["content"] for r in runs)

    async def test_one_off_calls_still_keep_nothing(self, world):
        from llm import llm_complete_text

        config = await fast_config()
        await llm_complete_text(config, [SYSTEM, {"role": "user", "content": "hi"}])
        await small_calls.drain()
        run = next(r for r in world.runs() if r.get("initialize"))
        assert "--no-session-persistence" in run["argv"] and not any(a.startswith("--resume") for a in run["argv"])

    async def test_a_lost_session_empties_the_thread_and_the_next_call_opens_a_new_one(self, world):
        config = await fast_config()
        thread = llm_threads.Thread(kind="claude", connection=llm_threads.connection_of(config), model=config.model,
                                    session_id=str(uuid.uuid4()), turns=4)
        log = [SYSTEM, {"role": "user", "content": "first"}, {"role": "assistant", "content": "x"},
               {"role": "user", "content": "more"}]
        with pytest.raises(small_calls.ThreadLostError) as raised:
            await _ask(config, thread, log)
        assert isinstance(raised.value, llm_threads.ThreadLost) and not thread.held
        assert thread.continues(config) is False
        assert await _ask(config, thread, [SYSTEM, {"role": "user", "content": "self-contained"}]) == "fake reply"
        await small_calls.drain()
        assert [p["prompt"] for p in _prompts(world)] == ["self-contained"] and thread.held

    async def test_a_new_model_opens_a_new_thread(self, world):
        config = await fast_config()
        thread = llm_threads.Thread()
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"}])
        first = thread.session_id
        world.write({"agent": OPUS, "fast": OPUS})
        other = await fast_config()
        assert thread.continues(config) and not thread.continues(other)
        with pytest.raises(small_calls.ReplayRefused):
            # The caller must send a self-contained message when the thread doesn't go on.
            await _ask(other, thread, [SYSTEM, {"role": "user", "content": "first"},
                                       {"role": "assistant", "content": "x"}, {"role": "user", "content": "more"}])
        await _ask(other, thread, [SYSTEM, {"role": "user", "content": "fresh"}])
        assert thread.session_id != first and thread.model == other.model

    async def test_restart_is_a_reset_moment_on_plans_only(self, world):
        config = await fast_config()
        thread = llm_threads.Thread()
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"}])
        assert thread.continues(config) and not thread.continues(config, restart=True)
        api = type("Config", (), {"provider_kind": "openai", "model": "m"})()
        assert llm_threads.Thread().continues(api) and llm_threads.Thread().continues(api, restart=True)

    async def test_an_unreadable_tool_call_is_asked_again_in_the_same_session(self, world):
        from llm import llm_completion

        tools = [{"type": "function", "function": {"name": "set_prompt", "parameters": {"type": "object"}}}]
        world.reply(text=['<tool_call>{"name": "set_prompt", "arguments": {broken</tool_call>',
                          '<tool_call>{"name": "set_prompt", "arguments": {"text": "x"}}</tool_call>'])
        config = await fast_config()
        thread = llm_threads.Thread()
        with llm_threads.using(thread):
            response = await llm_completion(config, [{"role": "user", "content": "go"}], tools=tools)
        assert [c.name for c in response.tool_calls] == ["set_prompt"]
        prompts = _prompts(world)
        assert [p["prompt"] for p in prompts] == ["go", small_calls.RETRY_NOTE]
        assert prompts[1]["resumed"] and prompts[1]["session"] == prompts[0]["session"]

    async def test_each_turn_takes_its_own_pacing_turn(self, world, monkeypatch):
        from agent_runtime import plan_pacing

        taken = []
        real = plan_pacing.acquire

        async def acquire(kind, **kw):
            taken.append(kind)
            return await real(kind, **kw)

        monkeypatch.setattr(plan_pacing, "acquire", acquire)
        config = await fast_config()
        thread = llm_threads.Thread()
        log = [SYSTEM, {"role": "user", "content": "a"}]
        await _ask(config, thread, log)
        await _ask(config, thread, [*log, {"role": "assistant", "content": "x"}, {"role": "user", "content": "b"}])
        await small_calls.drain()
        assert taken == ["claude", "claude"] and plan_pacing.running("claude") == 0


class TestAntigravityThreads:
    async def test_the_conversation_is_kept_between_turns_and_removed_when_the_thread_ends(self, world):
        world.write({"agent": NEON, "fast": HYDROGEN})
        world.acp([[{"text": "one"}], [{"text": "two"}]])
        config = await fast_config()
        thread = llm_threads.Thread()
        log = [SYSTEM, {"role": "user", "content": "first"}]
        assert await _ask(config, thread, log) == "one"
        await small_calls.drain()
        saved = Path(world.acp_log("conversation_saved")[0]["path"])
        assert saved.exists(), "kept for the next turn"
        assert await _ask(config, thread, [*log, {"role": "assistant", "content": "one"},
                                           {"role": "user", "content": "more"}]) == "two"
        await small_calls.drain()
        assert [r["text"] for r in world.acp_log("prompt")] == ["first", "more"]
        assert world.acp_log("session/resume")[0]["params"]["sessionId"] == thread.session_id
        assert len({r["session"] for r in world.acp_log("prompt")}) == 1
        assert world.acp_log("clean") == [] and saved.exists()
        assert thread.session_id in small_calls._kept_threads()
        thread.end()
        await small_calls.drain()
        assert [r["ids"] for r in world.acp_log("clean")] == [[saved.stem]] and not saved.exists()
        assert saved.stem not in small_calls._kept_threads()

    async def test_a_conversation_that_cant_be_resumed_is_lost_and_the_new_one_removed(self, world):
        world.write({"agent": NEON, "fast": HYDROGEN})
        world.acp([[{"text": "one"}], [{"text": "two"}]])
        config = await fast_config()
        thread = llm_threads.Thread()
        log = [SYSTEM, {"role": "user", "content": "first"}]
        await _ask(config, thread, log)
        await small_calls.drain()
        Path(world.acp_log("conversation_saved")[0]["path"]).unlink()   # gone from agy's store
        with pytest.raises(small_calls.ThreadLostError):
            await _ask(config, thread, [*log, {"role": "assistant", "content": "one"},
                                        {"role": "user", "content": "more"}])
        await small_calls.drain()
        assert not thread.held and [r["text"] for r in world.acp_log("prompt")] == ["first"]
        made = [Path(r["path"]) for r in world.acp_log("conversation_saved")]
        assert len(made) == 2 and not made[1].exists(), "the session agy opened instead is removed"

    async def test_threads_left_by_an_earlier_run_are_swept(self, world, monkeypatch):
        world.write({"agent": NEON, "fast": HYDROGEN})
        world.acp([[{"text": "one"}]])
        config = await fast_config()
        thread = llm_threads.Thread()
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"}])
        await small_calls.drain()
        saved = Path(world.acp_log("conversation_saved")[0]["path"])
        assert await small_calls.sweep_threads() == 0 and saved.exists(), "this run's own threads stay"
        monkeypatch.setattr(small_calls, "_BOOT", "a later run")
        assert await small_calls.sweep_threads() == 1 and not saved.exists()
        assert small_calls._kept_threads() == {}


# ---------------------------------------------------------------------------
# Fluent's reader and suggestions: a retry is the thread's second turn
# ---------------------------------------------------------------------------


class TestRetries:
    async def test_the_readers_retry_is_a_fresh_self_contained_call(self, world):
        from prompt_programs import program, reader
        from prompt_programs.slots import parse
        from tests.test_slots_reader import PORCH_PROMPT, PORCH_READING, _reply

        world.reply(text=["not json at all", _reply(PORCH_READING)])
        got = await reader.read_part(parse(PORCH_PROMPT), "slot", 2, ask=program.ask_model, project_id=None, model="m")
        await small_calls.drain()
        assert got and not got.get("degraded")
        prompts = _prompts(world)
        assert len(prompts) == 2 and not any(p["resumed"] for p in prompts)
        assert prompts[1]["prompt"].startswith(prompts[0]["prompt"]) and "couldn't be used" in prompts[1]["prompt"]
        assert "not json at all" not in prompts[1]["prompt"], "never the bad reply"
        runs = [r for r in world.runs() if r.get("initialize")]
        assert all("--no-session-persistence" in r["argv"] for r in runs) and _claude_sessions(world) == []

    async def test_suggests_retry_is_a_fresh_self_contained_call(self, world):
        from prompt_programs import suggest

        world.reply(text=["no json", '{"phrases": [], "adds": []}'])
        assert await suggest.suggest("a <red> fox in snow") == suggest.EMPTY
        await small_calls.drain()
        prompts = _prompts(world)
        assert [p["resumed"] for p in prompts] == [False, False] and prompts[0]["session"] != prompts[1]["session"]
        assert prompts[1]["prompt"].startswith(prompts[0]["prompt"]) and "wasn't a JSON object" in prompts[1]["prompt"]
        assert "no json" not in prompts[1]["prompt"] and _claude_sessions(world) == []


class TestClaudeSessionRemoval:
    async def test_a_kept_session_is_removed_when_its_thread_ends(self, world):
        config = await fast_config()
        thread = llm_threads.Thread()
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"}])
        await small_calls.drain()
        kept = _claude_sessions(world)
        assert [k.stem for k in kept] == [thread.session_id]
        assert thread.store == str(world.claude_config), "kept in Stimma's own Claude Code folder"
        assert small_calls._kept_threads()[thread.session_id]["kind"] == "claude"
        thread.end()
        await small_calls.drain()
        assert _claude_sessions(world) == [] and small_calls._kept_threads() == {}

    async def test_a_packaged_build_removes_it_too_without_a_child_process(self, world, monkeypatch):
        import asyncio

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        started = []
        real = asyncio.create_subprocess_exec

        async def spy(*args, **kw):
            if args and args[0] == sys.executable:
                started.append(args)
            return await real(*args, **kw)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
        config = await fast_config()
        thread = llm_threads.Thread()
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"}])
        await small_calls.drain()
        folder = _claude_sessions(world)[0].with_suffix("")
        folder.mkdir()   # its tool-result copies
        thread.end()
        await small_calls.drain()
        assert started == [] and _claude_sessions(world) == [] and small_calls._kept_threads() == {}
        assert not folder.exists(), "its folder went too"

    async def test_an_earlier_builds_record_in_another_folder_is_swept_file_by_file(self, world, monkeypatch):
        """A session an earlier build kept in another Claude Code folder: only its own files go."""
        import json

        from ai_connections.claude import provider as claude
        from agent_runtime import sessions

        old = world.root / "older-folder"
        gone = str(uuid.uuid4())
        paths = sessions.transcript_files(str(old), str(claude.workdir()), gone)
        Path(paths[0]).parent.mkdir(parents=True)
        Path(paths[0]).write_text("{}\n")
        Path(paths[1]).mkdir()
        neighbor = Path(paths[0]).parent / f"{uuid.uuid4()}.jsonl"
        neighbor.write_text("{}\n")
        (old / "settings.json").write_text("{}")
        small_calls._threads_file().parent.mkdir(parents=True, exist_ok=True)
        small_calls._threads_file().write_text(json.dumps({
            gone: {"kind": "claude", "store": str(old), "boot": "an earlier run", "deferred": True},
            "not-a-session-id": {"kind": "claude", "store": str(old), "boot": "an earlier run"},
        }))
        assert await small_calls.sweep_threads() == 2
        assert small_calls._kept_threads() == {}
        assert not any(Path(p).exists() for p in paths)
        assert neighbor.exists() and (old / "settings.json").exists(), "nothing else in that folder is touched"

    async def test_a_kept_session_is_named_and_listed_before_its_first_turn_is_sent(self, world, monkeypatch):
        listed = []
        real = small_calls.remember_thread

        def spy(session_id, store, kind):
            listed.append((session_id, [p["session"] for p in _prompts(world)]))
            real(session_id, store, kind)

        monkeypatch.setattr(small_calls, "remember_thread", spy)
        config = await fast_config()
        thread = llm_threads.Thread()
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"}])
        await small_calls.drain()
        assert listed[0] == (thread.session_id, []), "listed before Claude Code was asked anything"
        assert [p["session"] for p in _prompts(world)] == [thread.session_id]
        uuid.UUID(thread.session_id)

    @pytest.mark.parametrize("failure", ["plan limit", "timeout", "cancelled"])
    async def test_a_first_turn_that_fails_leaves_no_session_behind(self, world, monkeypatch, failure):
        import asyncio

        from ai_connections import claude_launch

        config = await fast_config()
        thread = llm_threads.Thread()
        first = [SYSTEM, {"role": "user", "content": "first"}]
        if failure == "plan limit":
            world.reply(rate_limit={"status": "rejected", "resetsAt": 1893456000, "rateLimitType": "five_hour"},
                        error="Claude AI usage limit reached")
            with pytest.raises(small_calls.PlanCallError):
                await _ask(config, thread, first)
        else:
            monkeypatch.setenv("FAKE_CLAUDE_DELAY", "5")
            monkeypatch.setattr(claude_launch, "PREFIXES", (*claude_launch.PREFIXES, "FAKE_CLAUDE_DELAY"))
            if failure == "timeout":
                monkeypatch.setattr(small_calls, "CALL_SECONDS", 1.5)
            ask = asyncio.ensure_future(_ask(config, thread, first))
            async with asyncio.timeout(10):
                while not _prompts(world):
                    await asyncio.sleep(0.05)
            assert len(_claude_sessions(world)) == 1, "the turn is under way and its session exists"
            if failure == "cancelled":
                ask.cancel()
            with pytest.raises((asyncio.CancelledError, small_calls.PlanCallError)):
                await ask
        await small_calls.drain()
        assert not thread.held
        assert _claude_sessions(world) == [] and small_calls._kept_threads() == {}

    async def test_claude_sessions_left_by_an_earlier_run_are_swept(self, world, monkeypatch):
        config = await fast_config()
        thread = llm_threads.Thread()
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"}])
        await small_calls.drain()
        assert await small_calls.sweep_threads() == 0 and len(_claude_sessions(world)) == 1
        monkeypatch.setattr(small_calls, "_BOOT", "a later run")
        assert await small_calls.sweep_threads() == 1 and _claude_sessions(world) == []

    async def test_a_prompt_assistant_thread_let_go_removes_its_session(self, world, editor_threads, monkeypatch):
        from routes import prompt_enhancement

        monkeypatch.setattr(prompt_enhancement, "PROMPT_AGENT_THREADS_MAX", 1)
        world.reply(text=["Hi.", "Hello."])
        await _step([{"role": "user", "content": "a"}], session_id="editor-1")
        await _step([{"role": "user", "content": "b"}], session_id="editor-2")
        await small_calls.drain()
        assert len(_claude_sessions(world)) == 1, "the first conversation's session went with it"
        await _step([{"role": "user", "content": "c"}], session_id=None)
        await small_calls.drain()
        assert len(_claude_sessions(world)) == 1, "a step without a conversation id keeps nothing"


# ---------------------------------------------------------------------------
# The tool screen's prompt assistant: one thread per editor conversation
# ---------------------------------------------------------------------------

FOX = '<tool_call>{"name": "set_prompt", "arguments": {"text": "a fox"}}</tool_call>'


def _assistant(result) -> dict:
    calls = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
             for c in result.tool_calls]
    return {"role": "assistant", "content": result.message or None, **({"tool_calls": calls} if calls else {})}


async def _step(history, session_id="editor-1"):
    from routes.prompt_enhancement import AgentStepRequest, agent_step

    return await agent_step(AgentStepRequest(conversation_history=history, session_id=session_id,
                                             state_context={"prompt": "a dog"}))


@pytest.fixture
def editor_threads():
    from routes import prompt_enhancement

    prompt_enhancement._PROMPT_AGENT_THREADS.clear()
    yield prompt_enhancement._PROMPT_AGENT_THREADS
    prompt_enhancement._PROMPT_AGENT_THREADS.clear()


class TestPromptAssistant:
    async def test_each_step_sends_only_whats_new(self, world, editor_threads):
        world.reply(text=[FOX, "Done.", "Made it red."])
        history = [{"role": "user", "content": "make it a fox"}]
        first = await _step(history)
        assert [c.name for c in first.tool_calls] == ["set_prompt"]
        history += [_assistant(first), {"role": "tool", "tool_call_id": first.tool_calls[0].id, "content": "ok"}]
        second = await _step(history)
        assert second.message == "Done." and not second.tool_calls
        history += [_assistant(second), {"role": "user", "content": "now red"}]
        third = await _step(history)
        assert third.message == "Made it red."
        await small_calls.drain()
        prompts = _prompts(world)
        assert [p["resumed"] for p in prompts] == [False, True, True]
        assert len({p["session"] for p in prompts}) == 1
        assert "make it a fox" in prompts[0]["prompt"] and '"prompt": "a dog"' in prompts[0]["prompt"]
        assert prompts[1]["prompt"] == '<tool_result name="set_prompt">\nok\n</tool_result>'
        assert prompts[2]["prompt"].endswith("now red") and "make it a fox" not in prompts[2]["prompt"]
        assert "<tool_call>" not in prompts[2]["prompt"] and "Done." not in prompts[2]["prompt"]

    async def test_a_lost_session_goes_on_with_one_self_contained_message(self, world, editor_threads):
        world.reply(text=["Hi.", "Made it red."])
        history = [{"role": "user", "content": "make it a fox"}]
        first = await _step(history)
        for kept in _claude_sessions(world):   # gone from Claude Code's store
            kept.unlink()
        history += [_assistant(first), {"role": "user", "content": "now red"}]
        again = await _step(history)
        assert again.message == "Made it red."
        await small_calls.drain()
        prompts = _prompts(world)
        assert [p["resumed"] for p in prompts] == [False, False] and prompts[0]["session"] != prompts[1]["session"]
        summary = prompts[1]["prompt"]
        assert summary.endswith("now red") and "We've been working on this prompt together" in summary
        assert "make it a fox" not in summary and "Hi." not in summary and "<assistant>" not in summary
        assert '"prompt": "a dog"' in summary, "the editor's current state goes along"

    async def test_a_conversation_the_session_doesnt_match_starts_a_new_thread(self, world, editor_threads):
        world.reply(text=[FOX, "Done.", "Sure."])
        history = [{"role": "user", "content": "make it a fox"}]
        first = await _step(history)
        history += [_assistant(first), {"role": "tool", "tool_call_id": first.tool_calls[0].id, "content": "ok"}]
        await _step(history)
        # The editor dropped that turn (its next step failed) and asks something else.
        retry = [{"role": "user", "content": "make it a fox"}, _assistant(first),
                 {"role": "tool", "tool_call_id": first.tool_calls[0].id, "content": "ok"}]
        await _step(retry)
        await small_calls.drain()
        prompts = _prompts(world)
        assert [p["resumed"] for p in prompts] == [False, True, False]
        assert "What you already did for this request:\n- set_prompt: ok" in prompts[2]["prompt"]

    async def test_a_step_without_a_conversation_id_ends_its_thread(self, world, editor_threads, monkeypatch):
        ended = []
        monkeypatch.setattr(small_calls, "end_thread", lambda state: ended.append(state["session_id"]))
        await _step([{"role": "user", "content": "make it a fox"}], session_id=None)
        assert len(ended) == 1 and not editor_threads

    async def test_on_an_api_model_the_history_goes_as_before(self, world, editor_threads, monkeypatch):
        import llm as llm_module
        from llm import FinishReason, LLMResponse

        api = type("Config", (), {"provider_kind": "openai", "model": "gpt", "max_context_tokens": 128000,
                                  "get_model": lambda self: "gpt", "get_api_base": lambda self: "http://x"})()
        seen = []

        async def completion(config, messages, **kw):
            seen.append(([m["role"] for m in messages], llm_threads.current().held))
            return LLMResponse(content="ok", finish_reason=FinishReason.STOP)

        async def resolve(role, project_id=None):
            return api

        monkeypatch.setattr(llm_module, "llm_completion", completion)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", resolve)
        await _step([{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
                     {"role": "user", "content": "c"}])
        assert seen == [(["system", "user", "assistant", "user"], False)]


class TestPromptAssistantSwitches:
    async def test_a_step_on_another_model_ends_the_kept_session(self, world, editor_threads, monkeypatch):
        """Claude, then a local model, then Claude again: the old Claude session is never resumed."""
        import llm as llm_module
        import llm_resolver
        from llm import FinishReason, LLMResponse

        world.reply(text=["Made it a fox.", "Made it red."])
        history = [{"role": "user", "content": "make it a fox"}]
        first = await _step(history)
        await small_calls.drain()
        [opened] = _claude_sessions(world)

        local = type("Config", (), {"provider_kind": "local", "model": "qwen", "model_route_id": "local-1:qwen",
                                    "max_context_tokens": 32000, "get_model": lambda self: "qwen",
                                    "get_api_base": lambda self: "http://127.0.0.1:8000/v1"})()
        real_resolve, real_completion = llm_resolver.get_effective_llm_config, llm_module.llm_completion

        async def resolve(role, project_id=None):
            return local

        async def completion(config, messages, **kw):
            return LLMResponse(content="Made it blue.", finish_reason=FinishReason.STOP)

        monkeypatch.setattr(llm_resolver, "get_effective_llm_config", resolve)
        monkeypatch.setattr(llm_module, "llm_completion", completion)
        history += [_assistant(first), {"role": "user", "content": "now blue"}]
        second = await _step(history)
        await small_calls.drain()
        assert not opened.exists(), "the Claude session ended when another model took the step"

        monkeypatch.setattr(llm_resolver, "get_effective_llm_config", real_resolve)
        monkeypatch.setattr(llm_module, "llm_completion", real_completion)
        history += [_assistant(second), {"role": "user", "content": "now red"}]
        third = await _step(history)
        assert third.message == "Made it red."
        await small_calls.drain()
        prompts = _prompts(world)
        assert [p["resumed"] for p in prompts] == [False, False]
        assert "We've been working on this prompt together" in prompts[1]["prompt"]

    async def test_a_conversation_whose_latest_reply_isnt_the_sessions_starts_over(self, world, editor_threads):
        world.reply(text=["Hi.", "Sure."])
        history = [{"role": "user", "content": "make it a fox"}]
        first = await _step(history)
        # Same number of replies, but the latest isn't the one this session gave.
        history += [{"role": "assistant", "content": "Something else said this."}, {"role": "user", "content": "ok"}]
        await _step(history)
        await small_calls.drain()
        assert first.message == "Hi." and [p["resumed"] for p in _prompts(world)] == [False, False]

    async def test_the_editor_starting_over_ends_its_thread(self, world, editor_threads):
        from routes.prompt_enhancement import AgentEndRequest, end_prompt_agent_conversation

        world.reply(text=["Hi."])
        await _step([{"role": "user", "content": "make it a fox"}])
        await small_calls.drain()
        assert len(_claude_sessions(world)) == 1
        assert await end_prompt_agent_conversation(AgentEndRequest(session_id="editor-1")) == {"ended": True}
        await small_calls.drain()
        assert _claude_sessions(world) == [] and not editor_threads
        assert await end_prompt_agent_conversation(AgentEndRequest(session_id="editor-1")) == {"ended": False}


# ---------------------------------------------------------------------------
# The prompt-only assistant (/enhance): the same thread per editor conversation
# ---------------------------------------------------------------------------

async def _enhance(history, prompt, feedback, session_id="enhance-1"):
    from routes.prompt_enhancement import EnhancePromptRequest, Message, enhance_prompt

    result = await enhance_prompt(EnhancePromptRequest(
        prompt=prompt, feedback=feedback, session_id=session_id,
        conversation_history=[Message(**m) for m in history]))
    request = f"<prompt>\n{prompt}\n</prompt>\n\n<feedback>{feedback}</feedback>"
    return result.enhanced_prompt, history + [{"role": "user", "content": request},
                                              {"role": "assistant", "content": result.enhanced_prompt}]


class TestPromptOnlyAssistant:
    async def test_a_second_request_resumes_and_sends_only_the_new_message(self, world, editor_threads):
        world.reply(text=["A fox in the snow.", "A red fox in the snow.", "A red fox at dusk."])
        fox, history = await _enhance([], "a dog in the snow", "make it a fox")
        assert fox == "A fox in the snow."
        red, history = await _enhance(history, fox, "now red")
        dusk, history = await _enhance(history, red, "at dusk")
        assert dusk == "A red fox at dusk."
        await small_calls.drain()
        prompts = _prompts(world)
        assert [p["resumed"] for p in prompts] == [False, True, True]
        assert len({p["session"] for p in prompts}) == 1
        assert prompts[1]["prompt"].endswith("<feedback>now red</feedback>")
        assert "make it a fox" not in prompts[1]["prompt"] and "a dog in the snow" not in prompts[1]["prompt"]
        assert "at dusk" in prompts[2]["prompt"] and "now red" not in prompts[2]["prompt"]

    async def test_a_lost_session_goes_on_with_one_self_contained_message(self, world, editor_threads):
        world.reply(text=["A fox in the snow.", "A red fox in the snow."])
        fox, history = await _enhance([], "a dog in the snow", "make it a fox")
        await small_calls.drain()
        for kept in _claude_sessions(world):   # gone from Claude Code's store
            kept.unlink()
        red, _ = await _enhance(history, fox, "now red")
        assert red == "A red fox in the snow."
        await small_calls.drain()
        prompts = _prompts(world)
        assert [p["resumed"] for p in prompts] == [False, False] and prompts[0]["session"] != prompts[1]["session"]
        summary = prompts[1]["prompt"]
        assert summary.startswith("We've been refining this prompt together.")
        assert "- make it a fox" in summary and "<prompt>\nA fox in the snow.\n</prompt>" in summary
        assert summary.endswith("<feedback>now red</feedback>") and "a dog in the snow" not in summary

    async def test_a_conversation_the_session_doesnt_match_starts_a_new_thread(self, world, editor_threads):
        world.reply(text=["A fox in the snow.", "A fox at night."])
        fox, history = await _enhance([], "a dog in the snow", "make it a fox")
        history[-1]["content"] = "Another reply."   # not what this session said
        await _enhance(history, "Another reply.", "at night")
        await small_calls.drain()
        assert [p["resumed"] for p in _prompts(world)] == [False, False]

    async def test_a_request_without_a_conversation_id_keeps_nothing(self, world, editor_threads, monkeypatch):
        ended = []
        monkeypatch.setattr(small_calls, "end_thread", lambda state: ended.append(state["session_id"]))
        world.reply(text=["A fox in the snow."])
        await _enhance([], "a dog in the snow", "make it a fox", session_id=None)
        assert len(ended) == 1 and not editor_threads

    async def test_the_editor_starting_over_ends_its_thread(self, world, editor_threads):
        from routes.prompt_enhancement import AgentEndRequest, end_prompt_agent_conversation

        world.reply(text=["A fox in the snow."])
        await _enhance([], "a dog in the snow", "make it a fox")
        await small_calls.drain()
        assert len(_claude_sessions(world)) == 1
        assert await end_prompt_agent_conversation(AgentEndRequest(session_id="enhance-1")) == {"ended": True}
        await small_calls.drain()
        assert _claude_sessions(world) == []

    async def test_on_an_api_model_the_history_goes_as_before(self, world, editor_threads, monkeypatch):
        import llm as llm_module
        from llm import FinishReason, LLMResponse

        api = type("Config", (), {"provider_kind": "openai", "model": "gpt", "max_context_tokens": 128000,
                                  "get_model": lambda self: "gpt", "get_api_base": lambda self: "http://x"})()
        seen = []

        async def completion(config, messages, **kw):
            seen.append(([m["role"] for m in messages], llm_threads.current().held))
            return LLMResponse(content="A red fox.", finish_reason=FinishReason.STOP)

        async def resolve(role, project_id=None):
            return api

        monkeypatch.setattr(llm_module, "llm_completion", completion)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", resolve)
        _, history = await _enhance([], "a dog", "make it a fox")
        await _enhance(history, "A red fox.", "now red")
        assert seen == [(["system", "user"], False), (["system", "user", "assistant", "user"], False)]

    async def test_a_reply_with_no_prompt_keeps_the_current_one(self, world, editor_threads, monkeypatch):
        import llm as llm_module
        from llm import FinishReason, LLMResponse

        async def completion(config, messages, **kw):
            return LLMResponse(content="", finish_reason=FinishReason.STOP)

        monkeypatch.setattr(llm_module, "llm_completion", completion)
        kept, _ = await _enhance([], "a dog in the snow", "make it a fox")
        assert kept == "a dog in the snow"


def test_a_thread_goes_on_only_on_the_connection_it_was_opened_on():
    def config(route):
        return type("Config", (), {"provider_kind": "claude", "model": "claude-opus-9-1", "model_route_id": route})()

    thread = llm_threads.Thread()
    thread.opened("claude", "claude-opus-9-1", "s1", "store", llm_threads.connection_of(config("work:claude-opus-9-1")))
    assert thread.continues(config("work:claude-opus-9-1"))
    assert not thread.continues(config("personal:claude-opus-9-1")), "same model, another account"
    assert llm_threads.Thread.of(thread.to_dict()).connection == "work"


class TestSessionShutdown:
    """A small call returns while its program is still shutting down: the session's next use waits for it."""

    @pytest.fixture
    def timeline(self, world, monkeypatch):
        import asyncio

        events: list[str] = []

        async def call(config, rendered, *, resume=None, keep=False):
            session_id = resume or "kept-1"
            events.append(f"turn {'resumed' if resume else 'opened'}")

            async def close():
                await asyncio.sleep(0.3)   # the program flushing its conversation and exiting
                events.append("exited")

            return small_calls.Reply(text="ok", session_id=session_id, store="store", cleanup=close)

        async def forget(session_id, store):
            events.append("removed")
            return True

        monkeypatch.setattr(small_calls, "_claude_call", call)
        monkeypatch.setattr(small_calls, "_forget_claude", forget)
        return events

    async def test_resuming_waits_for_the_previous_process_to_exit(self, timeline):
        config = await fast_config()
        thread = llm_threads.Thread()
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"}])
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"},
                                    {"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"}])
        await small_calls.drain()
        assert timeline == ["turn opened", "exited", "turn resumed", "exited"]

    async def test_removing_waits_for_the_last_process_to_exit(self, timeline):
        config = await fast_config()
        thread = llm_threads.Thread()
        await _ask(config, thread, [SYSTEM, {"role": "user", "content": "first"}])
        thread.end()   # right after the turn, as Fluent does when a reply isn't kept
        await small_calls.drain()
        assert timeline == ["turn opened", "exited", "removed"]
        assert small_calls._kept_threads() == {}

    async def test_an_antigravity_session_still_in_use_is_removed_once_it_isnt(self, world, monkeypatch):
        import asyncio

        from agent_runtime.drivers import acp

        removed = []

        async def forget_session(program, store, session_id, declared, cwd):
            removed.append(session_id)
            return True

        monkeypatch.setattr(acp, "forget_session", forget_session)
        monkeypatch.setattr(acp, "_LIVE_SESSIONS", {"agy-1"})
        small_calls.remember_thread("agy-1", acp.chat_store().to_json(), "antigravity")
        small_calls.end_thread({"kind": "antigravity", "session_id": "agy-1", "store": acp.chat_store().to_json()})
        await asyncio.sleep(0.3)
        assert removed == [], "never while agy still has it open"
        acp._LIVE_SESSIONS.discard("agy-1")
        await small_calls.drain()
        assert removed == ["agy-1"] and small_calls._kept_threads() == {}
