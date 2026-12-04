"""Fluent's variant writer on a plan that keeps conversations: one thread per pool.

The writer's ask here stands for a Claude or Antigravity plan: it goes through
llm_threads and small_calls.render exactly as a plan call does (a thread that
goes on sends only what follows the last reply; one that doesn't must be one
self-contained message, else ReplayRefused), and records what each call would
send. The model-layer tests (test_plan_threads.py) run the real fake programs.
"""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

import llm_threads
from agent_runtime import errors, small_calls
from prompt_programs import variant_pools as P
from prompt_programs import variants as V
from tests.test_prompt_program_variants import PROMPT, FakeWriter, slot_of

PLAN = SimpleNamespace(provider_kind="claude", model="claude-haiku-9-0")
OTHER = SimpleNamespace(provider_kind="claude", model="claude-opus-9-1")
API = SimpleNamespace(provider_kind="openai", model="gpt")


class PlanWriter(FakeWriter):
    """FakeWriter behind a plan: `sent` is what each call sends, `lose` the calls whose session is gone."""

    def __init__(self, *a: Any, lose: tuple = (), config: Any = PLAN, **kw: Any):
        super().__init__(*a, **kw)
        self.sent: List[Dict[str, Any]] = []
        self.lose = set(lose)
        self.config = config
        self.lost: List[str] = []

    async def __call__(self, messages, project_id, max_tokens, temperature=0.8) -> str:
        thread = llm_threads.current()
        assert thread is not None, "every writer turn runs in its pool's thread"
        call = len(self.sent) + len(self.lost)
        if thread.continues(self.config):
            if call in self.lose:
                self.lost.append(thread.session_id)
                thread.end()
                raise small_calls.ThreadLostError(errors.TurnError("harness_error", "lost"))
            text = small_calls.render(messages, new_only=True).text
            thread.turns += 1
            self.sent.append({"session": thread.session_id, "resumed": True, "text": text})
        else:
            text = small_calls.render(messages).text   # ReplayRefused for a conversation
            thread.opened(self.config.provider_kind, self.config.model, uuid.uuid4().hex,
                          connection=llm_threads.connection_of(self.config))
            self.sent.append({"session": thread.session_id, "resumed": False, "text": text})
        return self.reply(messages, max_tokens, temperature)



def writer(tmp_path, fake: PlanWriter, **kw) -> P.PoolWriter:
    async def config(project_id):
        return fake.config

    w = P.PoolWriter(P.VariantStore(tmp_path, **kw), ask=fake, config=config)
    w.attach()
    return w


def job(key: str = "b" * 32, **kw) -> P.Job:
    return P.Job(key=key, slot=slot_of(PROMPT, "person"), seeds=V.person_seeds(), model="fake", **kw)


@pytest.fixture
def ended(monkeypatch):
    """Threads ended (an Antigravity thread's conversation would be removed)."""
    seen: List[str] = []
    monkeypatch.setattr(small_calls, "end_thread", lambda state: seen.append(state["session_id"]))
    return seen


def test_a_pools_later_turns_resume_its_thread_with_only_the_new_request(tmp_path, ended):
    async def go():
        fake = PlanWriter()
        w = writer(tmp_path, fake)
        j = job()
        w.submit(j)
        await w.drain()
        first = fake.sent[0]
        assert not first["resumed"] and "Marked part:" in first["text"]
        assert len(fake.sent) == V.N_PERSON // V.TURN
        for later in fake.sent[1:]:
            assert later["resumed"] and later["session"] == first["session"]
            assert later["text"].startswith(f"Write {V.TURN} more variants"), "only the new request travels"
            assert "Marked part:" not in later["text"] and '"n": 1' not in later["text"]
        stored = V.Session.of(w.store.session(j.key))
        assert stored.thread["session_id"] == first["session"] and stored.thread["turns"] == len(fake.sent)
        # More like these resumes the same thread with only its request
        await w.more(job())
        assert fake.sent[-1]["resumed"] and fake.sent[-1]["session"] == first["session"]
        assert fake.sent[-1]["text"].startswith("Write ") and "Marked part:" not in fake.sent[-1]["text"]
        assert V.Session.of(w.store.session(j.key)).thread["session_id"] == first["session"]
        assert ended == []
    asyncio.run(go())


def test_past_compact_at_a_fresh_self_contained_thread_opens_over_the_pool(tmp_path, ended, monkeypatch):
    monkeypatch.setattr(V, "COMPACT_AT", 25)

    async def go():
        fake = PlanWriter()
        w = writer(tmp_path, fake)
        w.submit(job())
        await w.drain()
        sessions = [s["session"] for s in fake.sent]
        opened = [i for i, s in enumerate(fake.sent) if not s["resumed"]]
        assert opened == [0, 3], "30 variants written: the fourth turn starts a new thread"
        fresh = fake.sent[3]
        assert sessions[3] != sessions[0] and ended == [sessions[0]]
        assert "Marked part:" in fresh["text"] and "<assistant>" not in fresh["text"]
        pool = [v["text"] for v in w.store.variants("b" * 32)]
        assert all(t in fresh["text"] for t in pool[:30]), "told what the pool has (HAVE_SHOWN)"
        assert V.Session.of(w.store.session("b" * 32)).thread["session_id"] == sessions[3]
    asyncio.run(go())


def test_a_session_the_plan_lost_opens_a_new_thread_and_the_write_goes_on(tmp_path, ended):
    async def go():
        fake = PlanWriter(lose=(2,))
        w = writer(tmp_path, fake)
        j = job()
        w.submit(j)
        await w.drain()
        assert len(fake.lost) == 1 and [s["resumed"] for s in fake.sent] == [False, True, False, True]
        assert fake.sent[2]["session"] != fake.sent[0]["session"] and "Marked part:" in fake.sent[2]["text"]
        assert len(w.store.variants(j.key)) == V.N_PERSON and not w.failed(j.key), "degraded, never failed"
        assert not any(t.get("restarted") for t in w.store.batches(j.key) if "asked" in t)
        assert V.Session.of(w.store.session(j.key)).thread["session_id"] == fake.sent[2]["session"]
    asyncio.run(go())


def test_a_new_model_opens_a_new_thread(tmp_path, ended):
    async def go():
        fake = PlanWriter()
        w = writer(tmp_path, fake)
        w.submit(job())
        await w.drain()
        before, at = fake.sent[-1]["session"], len(fake.sent)
        fake.config = OTHER
        await w.more(job())
        opened = fake.sent[at]
        assert not opened["resumed"] and opened["session"] != before
        assert "Marked part:" in opened["text"] and ended == [before]
        assert all(s["resumed"] and s["session"] == opened["session"] for s in fake.sent[at + 1:])
    asyncio.run(go())


def test_a_turn_that_isnt_logged_ends_its_thread_and_the_restart_opens_a_new_one(tmp_path, ended):
    async def go():
        fake = PlanWriter(["", "prose"])
        w = writer(tmp_path, fake)
        j = job()
        w.submit(j)
        await w.drain()
        first, bad, again = fake.sent[:3]
        assert bad["resumed"] and bad["session"] == first["session"]
        assert not again["resumed"] and again["session"] != first["session"] and "Marked part:" in again["text"]
        assert first["session"] in ended
        assert V.Session.of(w.store.session(j.key)).thread["session_id"] == again["session"]
        assert len(w.store.variants(j.key)) == V.N_PERSON
    asyncio.run(go())


def test_a_pool_let_go_ends_its_thread(tmp_path, ended):
    async def go():
        fake = PlanWriter()
        w = writer(tmp_path, fake, max_pools=1)
        w.submit(job("a" * 32))
        await w.drain()
        kept = V.Session.of(w.store.session("a" * 32)).thread["session_id"]
        w.submit(job("c" * 32))
        await w.drain()
        assert kept in ended and w.store.session("a" * 32) == {}
    asyncio.run(go())


def test_on_an_api_model_the_log_goes_as_before(tmp_path, ended):
    async def go():
        fake = FakeWriter()
        seen: List[Any] = []

        async def ask(messages, project_id, max_tokens, temperature=0.8):
            seen.append((len(messages), llm_threads.current().held))
            return await fake(messages, project_id, max_tokens, temperature)

        async def config(project_id):
            return API

        w = P.PoolWriter(P.VariantStore(tmp_path), ask=ask, config=config)
        w.attach()
        w.submit(job())
        await w.drain()
        assert [n for n, _ in seen] == [2, 4, 6, 8] and not any(h for _, h in seen)
        assert V.Session.of(w.store.session("b" * 32)).thread == {}
    asyncio.run(go())
