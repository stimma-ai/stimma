"""Regression tests for the unified Fluent prompt-session architecture.

Covers:
1. Shared prefix-cached coding-agent system prompt (Spec 1-4 + vocab catalog) in first/second person.
2. 1 parent turn on fresh prompt (slots + lists + ages + suggest) + single-flight coalescing
   between /prepare and /suggest.
3. Stable IDs (s1, s2, l1, ...) and Turn 2 map-shaped delta preserving untouched slots/lists/ages.
4. Zero-call suggest-kind for phrases in ParsedPrompt.suggest + 1 parent follow-up for custom phrases.
5. Persistent 1-fork-per-slot streaming writers across Claude, Antigravity/ACP, and Pydantic AI:
   - early_job disabled in scoped mode
   - full initial batch in 1 turn (no TURN=10 splitting)
   - Turn 1 fork_first_turn -> Turn 2 "More" fork_more_turn reusing the same persistent fork + fixed summary
   - cleanup on session end
6. Standalone per-image finalize routes (/improve, /translate, /to-ideogram-json) decoupled from Fluent
   with fenced text unwrapping and first/second-person coding-agent framing.
"""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agent_runtime import forks, scoped
from agent_runtime.drivers import base as ev
from prompt_programs import (
    fluent as pp_fluent,
    session as fluent_session,
    slots as pp_slots,
    suggest as pp_suggest,
    unified_parse,
    variants,
)
from prompt_programs.store import ProgramStore
from prompt_programs.variant_pools import Job, PoolWriter, VariantStore
from routes import prompt_enhancement as pe


@pytest.fixture(autouse=True)
def _clean_state():
    fluent_session.reset()
    pp_slots._waiters.clear()
    pp_slots._role_tasks.clear()
    yield
    fluent_session.reset()
    pp_slots._waiters.clear()
    pp_slots._role_tasks.clear()


# ---------------------------------------------------------------------------
# 1. Shared coding-agent system prompt & first/second-person voice invariant
# ---------------------------------------------------------------------------


def test_unified_system_prompt_and_all_turn_prompts_use_first_second_person():
    sys_prompt = unified_parse.unified_system_prompt()
    assert fluent_session.system_prompt() == sys_prompt
    assert "Specification 1:" in sys_prompt
    assert "Specification 2:" in sys_prompt
    assert "Specification 3:" in sys_prompt
    assert "Specification 4:" in sys_prompt
    assert "Specification 5:" in sys_prompt
    assert not re.search(r"\bthe user\b", sys_prompt, re.I), "Unified system prompt must not say 'the user'"

    # Turn 1 initial parse prompt
    state = unified_parse.ParseState()
    prompt = "a <young woman> walking her <dog> through {rainy|foggy} streets at dusk"
    parsed1 = pp_slots.parse(prompt)
    slot_ids1, list_ids1, new1, ed1, mc1 = unified_parse._assign_stable_ids(state, parsed1, {})
    tagged1 = unified_parse.render_tagged(parsed1, slot_ids1, list_ids1)
    assert slot_ids1 == {1: "s1", 2: "s2"}
    assert list_ids1 == {1: "l1"}
    assert "⟨s1: young woman⟩" in tagged1
    assert "⟨s2: dog⟩" in tagged1
    assert "{l1: rainy|foggy}" in tagged1

    t1 = unified_parse.build_initial_parse_prompt(prompt, tagged1, slot_ids1, list_ids1, {}, parsed1)
    assert not re.search(r"\bthe user\b", t1, re.I)
    assert "my Fluent" in t1 or "my template" in t1

    # Turn 2 delta parse prompt
    state.last_parsed = parsed1
    state.last_tagged = tagged1
    state.slot_ids = dict(slot_ids1)
    state.list_ids = dict(list_ids1)
    prompt2 = "a <young woman> in a <jacket> walking her <dog> through {rainy|foggy} streets at dusk"
    parsed2 = pp_slots.parse(prompt2)
    slot_ids2, list_ids2, new2, ed2, mc2 = unified_parse._assign_stable_ids(state, parsed2, {})
    tagged2 = unified_parse.render_tagged(parsed2, slot_ids2, list_ids2)
    assert slot_ids2 == {1: "s1", 2: "s3", 3: "s2"}
    assert list_ids2 == {1: "l1"}
    t2 = unified_parse.build_delta_parse_prompt(
        tagged1, tagged2, new2, ed2, mc2, slot_ids2, {}, parsed2
    )
    assert not re.search(r"\bthe user\b", t2, re.I)
    assert "s3" in t2

    # Custom kind follow-up prompt
    tk = unified_parse.build_custom_kind_prompt(prompt2, "streets")
    assert not re.search(r"\bthe user\b", tk, re.I)
    assert "I highlighted" in tk

    # Per-slot fork Turn 1 & Turn 2 prompts
    first_seg = next(s for s in parsed1.segments if s.kind == "slot")
    slot = variants.Slot(
        words="young woman",
        prompt=prompt,
        span=first_seg.span,
        kind="person",
        elements="Character reference: wearing a silver locket",
    )
    drawn = variants.Drawn(specs=[variants.Spec(age="early 20s", gender="woman") for _ in range(3)], short=[])
    seeds = variants.Seeds()
    f1 = variants.fork_first_turn(slot, drawn, seeds)
    assert not re.search(r"\bthe user\b", f1, re.I)
    assert "```jsonl" in f1 or "`jsonl`" in f1
    assert "I attached these elements" in f1

    f2 = variants.fork_more_turn(slot, drawn, a=4, seeds=seeds, fixed="dusk, candid street photo")
    assert not re.search(r"\bthe user\b", f2, re.I)
    assert "numbered **4** through **6**" in f2
    assert "dusk, candid street photo" in f2


# ---------------------------------------------------------------------------
# 2. Single parent turn + coalescing + Turn 2 delta stability + suggest-kind
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_parent_turn_coalesces_prepare_and_suggest_and_preserves_stable_delta(tmp_path, monkeypatch):
    parent_calls: List[str] = []

    async def fake_live_session_id(scope_key, *, profile_id=None, project_id=None, create=True):
        return "chat:101"

    async def fake_is_session_live(scope_key, session_id, *, profile_id=None):
        return session_id == "chat:101"

    async def fake_ask_parent(scope_key, messages, *, profile_id=None, project_id=None, expected_session_id=None, **kw):
        text = messages[-1]["content"] if isinstance(messages, list) else str(messages)
        parent_calls.append(text)
        # Small delay so concurrent /prepare and /suggest overlap and coalesce
        await asyncio.sleep(0.02)
        if len(parent_calls) == 1:
            return "```json\n" + json.dumps({
                "slots": {
                    "s1": {
                        "kind": "person",
                        "label": "woman",
                        "names": "kind",
                        "person": {
                            "noun": "woman",
                            "presentation": "feminine",
                            "stated": {"age": "young"},
                            "vary": ["descent", "build", "hair"],
                        },
                        "lead": "a",
                    },
                    "s2": {
                        "kind": "free",
                        "label": "dog",
                        "names": "kind",
                        "free": {"category": "dog", "lists": []},
                        "lead": "her",
                    },
                },
                "lists": {"l1": "weather"},
                "ages": {"anyone": "adult", "slots": {"s1": "adult"}, "years": {"s1": [18, 29]}},
                "suggest": {
                    "phrases": [
                        {"phrase": "streets", "way": "detail", "kind": "street", "names": "kind", "label": "streets"}
                    ],
                    "medium": "photo",
                    "camera_stated": False,
                    "people": ["young woman"],
                    "face_described": False,
                    "light_stated": False,
                    "setting_stated": True,
                    "setting_after": "",
                    "time_stated": True,
                },
            }) + "\n```"
        if "s3" in text and "jacket" in text:
            # Delta turn: ONLY emit new slot s3, omit untouched s1, s2, l1, suggest! (s1's years are given on every edit)
            return "```json\n" + json.dumps({
                "slots": {
                    "s3": {
                        "kind": "free",
                        "label": "jacket",
                        "names": "kind",
                        "free": {"category": "jacket", "lists": []},
                        "lead": "a",
                    }
                },
                "ages": {"years": {"s1": [18, 29]}},
            }) + "\n```"
        # Custom phrase follow-up turn
        return '```json\n{"kind": "time of day"}\n```'

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda s, sid, profile_id=None: sid == "chat:101")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda p, s, sid: sid == "chat:101")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    from prompt_programs import program as pp_program

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: store)
    prompt1 = "a <young woman> walking her <dog> through {rainy|foggy} streets at dusk"

    # Fire /prepare and /suggest concurrently — they MUST share ONE single parent turn!
    prep_task = asyncio.create_task(
        pp_slots.prepare(prompt1, scope_key="tab-1", profile_id="default", session_id="chat:101")
    )
    sugg_task = asyncio.create_task(
        pp_suggest.suggest(prompt1, scope_key="tab-1", profile_id="default", session_id="chat:101")
    )
    prep_res, sugg_res = await asyncio.gather(prep_task, sugg_task)
    # Wait for background prepare job to finish
    entry1 = prep_res
    for _ in range(80):
        entry1 = await pp_slots.prepare(
            prompt1, scope_key="tab-1", profile_id="default", session_id="chat:101", start=False
        )
        if entry1 and not entry1.get("reading"):
            break
        await asyncio.sleep(0.01)

    assert len(parent_calls) == 1, f"Expected exactly 1 parent turn, got {len(parent_calls)}"
    assert entry1 is not None
    assert not entry1.get("reading")
    assert len(entry1["slots"]) == 2
    assert entry1["slots"][0]["kind"] == "person"
    assert entry1["slots"][1]["label"] == "dog"
    assert entry1["lists"][0]["label"] == "weather"
    assert entry1["ages"]["anyone"] == "adult"
    assert sugg_res is not None
    assert any(p["text"] == "streets" for p in sugg_res["phrases"])

    # Suggested phrase lookup ("streets") -> 0 extra LLM calls!
    st_start = prompt1.index("streets")
    kind_hit = await pp_suggest.kind_of(
        prompt1, st_start, st_start + len("streets"), scope_key="tab-1", profile_id="default", session_id="chat:101"
    )
    assert kind_hit == "street"
    assert len(parent_calls) == 1

    # Turn 2 incremental edit: add <jacket> — delta returns ONLY s3; s1, s2, l1 stay locked!
    prompt2 = "a <young woman> in a <jacket> walking her <dog> through {rainy|foggy} streets at dusk"
    await pp_slots.prepare(prompt2, scope_key="tab-1", profile_id="default", session_id="chat:101")
    entry2 = None
    for _ in range(80):
        entry2 = await pp_slots.prepare(
            prompt2, scope_key="tab-1", profile_id="default", session_id="chat:101", start=False
        )
        if entry2 and not entry2.get("reading"):
            break
        await asyncio.sleep(0.01)

    assert len(parent_calls) == 2
    assert entry2 is not None and not entry2.get("reading")
    assert [s["label"] for s in entry2["slots"]] == ["woman", "jacket", "dog"]
    assert entry2["lists"][0]["label"] == "weather"
    assert entry2["ages"]["anyone"] == "adult"

    # Custom phrase not in suggest.phrases ("dusk") -> 1 quick follow-up turn on parent, then cached!
    dusk_start = prompt2.index("dusk")
    custom_kind = await pp_suggest.kind_of(
        prompt2, dusk_start, dusk_start + len("dusk"), scope_key="tab-1", profile_id="default", session_id="chat:101"
    )
    assert custom_kind == "time of day"
    assert len(parent_calls) == 3

    custom_kind_again = await pp_suggest.kind_of(
        prompt2, dusk_start, dusk_start + len("dusk"), scope_key="tab-1", profile_id="default", session_id="chat:101"
    )
    assert custom_kind_again == "time of day"
    assert len(parent_calls) == 3


# ---------------------------------------------------------------------------
# 3. Persistent 1-fork-per-slot writer + early_job disabled + 1-turn initial batch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scoped_writer_uses_single_turn_persistent_slot_fork_and_resumes_on_more(tmp_path, monkeypatch):
    pool_key = "a" * 32
    # early_job MUST return None in scoped mode
    entry = {
        "prompt": "a <dog> in a park",
        "scope_key": "tab-fork",
        "ages": {"anyone": "none", "young": False},
        "seeds_pending": ["s1"],
        "seeds": {"s1": {"kind": "free", "banks": []}},
    }
    slot_rec = {"id": "s1", "words": "dog", "span": [2, 7], "kind": "free", "pool": pool_key}
    assert pp_fluent.early_job(entry, slot_rec, scope_key="tab-fork") is None
    assert pp_fluent.early_job(entry, slot_rec) is None  # entry["scope_key"] alone also suppresses it

    stream_calls: List[Dict[str, Any]] = []
    fork_records: Dict[str, Dict[str, Any]] = {}

    async def fake_is_session_live(scope_key, session_id, *, profile_id=None):
        return True

    def fake_slot_fork_state(scope_key, pk, *, profile_id=None, session_id=None):
        return fork_records.get(pk)

    async def fake_stream_slot_fork(
        scope_key, pk, text, *, profile_id=None, project_id=None,
        expected_session_id=None, max_tokens=None, temperature=None, op="variant_write", label=None,
        allow_whole_fallback=True,
    ):
        rec = fork_records.setdefault(pk, {"fork_id": "fork-dog-1", "turn_count": 0, "fixed": ""})
        turn_no = rec["turn_count"] + 1
        stream_calls.append({"pool_key": pk, "turn_no": turn_no, "text": text, "max_tokens": max_tokens})
        if turn_no == 1:
            # First write asks for all 20 variants in ONE turn (no TURN=10 split!)
            yield "```jsonl\n"
            yield json.dumps({"fixed": "sunny park afternoon"}) + "\n"
            for idx in range(1, 21):
                yield json.dumps({"n": idx, "text": f"energetic dog breed option {idx} with shiny coat", "idea": ""}) + "\n"
            yield "```\n"
        else:
            # Turn 2 ("More") resumes the SAME fork, numbered 21..40!
            yield "```jsonl\n"
            for idx in range(21, 41):
                yield json.dumps({"n": idx, "text": f"fresh dog breed option {idx} with floppy ears", "idea": ""}) + "\n"
            yield "```\n"
        rec["turn_count"] = turn_no

    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "slot_fork_state", fake_slot_fork_state)
    monkeypatch.setattr(fluent_session, "stream_slot_fork", fake_stream_slot_fork)

    vstore = VariantStore(tmp_path / "pools", profile_id="default")
    writer = PoolWriter(vstore)
    job = Job(
        key=pool_key,
        slot=variants.Slot(words="dog", prompt="a <dog> in a park", span=(2, 7), kind="free", category="dog"),
        seeds=variants.Seeds(),
        role="first",
        scope_key="tab-fork",
        profile_id="default",
        session_id="chat:202",
    )

    first_written = await writer.run(job)
    assert len(first_written) == 20
    assert len(stream_calls) == 1, "Fresh regular slot must write all 20 variants in ONE persistent fork turn"
    assert "Please write **20** distinct" in stream_calls[0]["text"]
    assert fork_records[pool_key]["fixed"] == "sunny park afternoon"

    # Now click "More" -> resumes the exact same persistent slot fork (Turn 2) with fixed summary!
    more_job = Job(
        key=pool_key,
        slot=job.slot,
        seeds=variants.Seeds(),
        role="more",
        scope_key="tab-fork",
        profile_id="default",
        session_id="chat:202",
    )
    more_written = await writer.more(more_job)
    assert len(more_written) == 20
    assert len(stream_calls) == 2
    assert stream_calls[1]["turn_no"] == 2
    assert "numbered **21** through **40**" in stream_calls[1]["text"]
    assert "sunny park afternoon" in stream_calls[1]["text"]


# ---------------------------------------------------------------------------
# 4. Persistent fork drivers across Claude, Antigravity/ACP, and Pydantic AI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_persistent_fork_claude_acp_and_pydantic_ai(monkeypatch, tmp_path):
    from agent_runtime import prompts as rt_prompts, seeding as rt_seeding, sessions as rt_sessions

    prior_items = [
        SimpleNamespace(
            id=10,
            item_type="user_message",
            message_text="Parse template",
            tool_result=None,
            item_metadata=None,
            data=json.dumps({"content": "Parse template"}),
        ),
        SimpleNamespace(
            id=11,
            item_type="assistant_message",
            message_text='{"slots":{}}',
            tool_result=None,
            item_metadata=None,
            data=json.dumps({"content": '{"slots":{}}'}),
        ),
    ]
    parent_rev = rt_seeding.revision(prior_items)

    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeExec:
        def __init__(self, rows):
            self._rows = rows

        def scalars(self):
            return _FakeScalars(self._rows)

    class _StubDbSess:
        def __init__(self, chat_obj):
            self._chat = chat_obj

        async def get(self, _model, cid):
            return self._chat if cid == self._chat.id else None

        async def scalar(self, _stmt):
            return 11

        async def execute(self, _stmt):
            return _FakeExec([])

    class _StubDb:
        def __init__(self, chat_obj):
            self._chat = chat_obj

        @asynccontextmanager
        async def async_session_maker(self):
            yield _StubDbSess(self._chat)

    monkeypatch.setattr(rt_seeding, "history", lambda _db, _cid: asyncio.sleep(0, result=prior_items))
    monkeypatch.setattr(rt_prompts, "system_prompt", lambda _db, c: asyncio.sleep(0, result=c.system_prompt))
    monkeypatch.setattr("agent_runtime.tool_calls.execution_workspace_dir", lambda _c: "/tmp")

    # --- A) Claude: Turn 1 native fork -> Turn 2 fork_resume ---
    from ai_connections.antigravity import provider as agy_provider
    from ai_connections.claude import provider as claude_provider
    from agent_runtime.drivers import acp as acp_driver

    claude_specs: List[Any] = []

    class _FakeClaudeSess:
        def __init__(self, spec):
            self.spec = spec
            self.session_id = "claude-fork-sid-1" if spec.fork else (spec.resume or "claude-fork-sid-1")
            claude_specs.append(spec)

        async def start(self):
            return self.session_id

        async def send(self, text, images=()):
            self._sent = text

        async def events(self):
            yield ev.TextDelta(text='{"n": 1, "text": "alpha"}\n')
            yield ev.TurnEnded(
                session_id=self.session_id,
                subtype="success",
                is_error=False,
                result='{"n": 1, "text": "alpha"}\n',
                taken_in=None,
                usage=None,
                model_usage=None,
                api_error_status=None,
                terminal_reason=None,
            )

        async def close(self):
            pass

    claude_chat = SimpleNamespace(id=11, project_id=None, scope_kind="fluent", scope_state=None, deleted_at=None, system_prompt="SYS")
    claude_route = SimpleNamespace(
        kind="claude",
        role="tool_assistant",
        provider_id="claude-p",
        project_id=None,
        model_id="claude-haiku-4-5",
        model_slug="claude-haiku-4-5",
        effort="low",
    )
    claude_parent_row = SimpleNamespace(
        vendor_session_id="parent-claude-sid",
        driver="claude",
        state="ready",
        cwd="/tmp",
        context_revision=parent_rev,
        config_dir="/tmp/claude-cfg",
    )

    parent_transcript = tmp_path / "parent-claude-sid.jsonl"
    parent_transcript.write_text("{}\n")

    monkeypatch.setattr("agent_runtime.drivers.claude.ClaudeSession", _FakeClaudeSess)
    monkeypatch.setattr(claude_provider, "locate", lambda: asyncio.sleep(0, result=SimpleNamespace(path="/usr/bin/claude")))
    monkeypatch.setattr(claude_provider, "chat_env", lambda _loc, _env: {})
    monkeypatch.setattr(rt_sessions, "needs_fresh", lambda *a, **kw: None)
    monkeypatch.setattr(rt_sessions, "transcript_files", lambda *a, **kw: [parent_transcript])
    monkeypatch.setattr(forks, "_db", lambda _pid: _StubDb(claude_chat))
    monkeypatch.setattr(forks, "chat_route", lambda _db, _c: asyncio.sleep(0, result=claude_route))
    monkeypatch.setattr(rt_sessions, "current", lambda _db, _cid, driver=None: asyncio.sleep(0, result=claude_parent_row))

    fork_state: Dict[str, Any] = {}
    meta1: Dict[str, Any] = {}
    out1 = "".join([d async for d in forks.stream_persistent_fork(
        "default", 11, "Turn 1", fork_state=fork_state, meta_out=meta1,
    )])
    assert '"alpha"' in out1
    assert meta1["fork_mode"] == "native_fork"
    assert claude_specs[0].resume == "parent-claude-sid"
    assert claude_specs[0].fork is True
    assert claude_specs[0].persist is True
    assert fork_state["vendor_session_id"] == "claude-fork-sid-1"

    # Turn 2 resumes the persistent fork (fork=False)
    meta2: Dict[str, Any] = {}
    out2 = "".join([d async for d in forks.stream_persistent_fork(
        "default", 11, "Turn 2", resume_fork_id=fork_state["vendor_session_id"], fork_state=fork_state, meta_out=meta2,
    )])
    assert '"alpha"' in out2
    assert meta2["fork_mode"] == "fork_resume"
    assert claude_specs[1].resume == "claude-fork-sid-1"
    assert claude_specs[1].fork is False
    assert claude_specs[1].persist is True

    # --- B) Antigravity / ACP: Turn 1 native fork -> Turn 2 fork_resume ---
    acp_specs: List[Any] = []

    class _FakeAcpSess:
        def __init__(self, spec, *, sign_in_guard=True, store=None, profile_id=None):
            self.spec = spec
            self.account = None
            self.forked = bool(spec.fork)
            self.session_id = "acp-fork-sid-1" if spec.fork else (spec.resume or "acp-fork-sid-1")
            acp_specs.append(spec)

        async def start(self):
            return self.session_id

        async def send(self, text, images=()):
            pass

        async def events(self):
            yield ev.TextDelta(text='{"n": 1, "text": "beta"}\n')
            yield ev.TurnEnded(
                session_id=self.session_id,
                subtype="success",
                is_error=False,
                result='{"n": 1, "text": "beta"}\n',
                taken_in=None,
                usage=None,
                model_usage=None,
                api_error_status=None,
                terminal_reason=None,
            )

        async def close(self):
            pass

    fake_store = SimpleNamespace(key=lambda: "store-1")
    acp_chat = SimpleNamespace(id=22, project_id=None, scope_kind="fluent", scope_state=None, deleted_at=None, system_prompt="SYS")
    acp_route = SimpleNamespace(
        kind="antigravity",
        role="tool_assistant",
        provider_id="agy-p",
        project_id=None,
        model_id="gemini-3-flash",
        model_slug="gemini-3-flash",
        effort="low",
    )
    acp_parent_row = SimpleNamespace(
        vendor_session_id="parent-acp-sid",
        driver="antigravity",
        state="ready",
        context_revision=parent_rev,
        transcript_files="store-json",
    )

    monkeypatch.setattr(acp_driver, "AcpSession", _FakeAcpSess)
    monkeypatch.setattr(acp_driver, "chat_store", lambda: fake_store)
    monkeypatch.setattr(acp_driver, "known_account", lambda *_a, **_kw: "acct-1")
    monkeypatch.setattr(acp_driver.Store, "from_json", classmethod(lambda cls, _raw: fake_store))
    monkeypatch.setattr(agy_provider, "locate", lambda: asyncio.sleep(0, result=SimpleNamespace(path="/usr/bin/agy")))
    monkeypatch.setattr(agy_provider, "chat_env", lambda _loc, _env: {})
    monkeypatch.setattr(forks, "_db", lambda _pid: _StubDb(acp_chat))
    monkeypatch.setattr(forks, "chat_route", lambda _db, _c: asyncio.sleep(0, result=acp_route))
    monkeypatch.setattr(rt_sessions, "current", lambda _db, _cid, driver=None: asyncio.sleep(0, result=acp_parent_row))

    acp_state: Dict[str, Any] = {}
    acp_m1: Dict[str, Any] = {}
    acp_out1 = "".join([d async for d in forks.stream_persistent_fork(
        "default", 22, "Turn 1", fork_state=acp_state, meta_out=acp_m1,
    )])
    assert '"beta"' in acp_out1
    assert acp_m1["fork_mode"] == "native_fork"
    assert acp_specs[0].resume == "parent-acp-sid"
    assert acp_specs[0].fork is True
    assert acp_state["vendor_session_id"] == "acp-fork-sid-1"

    acp_m2: Dict[str, Any] = {}
    acp_out2 = "".join([d async for d in forks.stream_persistent_fork(
        "default", 22, "Turn 2", resume_fork_id=acp_state["vendor_session_id"], fork_state=acp_state, meta_out=acp_m2,
    )])
    assert '"beta"' in acp_out2
    assert acp_m2["fork_mode"] == "fork_resume"
    assert acp_specs[1].resume == "acp-fork-sid-1"
    assert acp_specs[1].fork is False

    # The connection now declares a Gemini key: the fork made on the sign-in is never resumed under it.
    monkeypatch.setattr(agy_provider, "chat_env", lambda _loc, _env: {"GEMINI_API_KEY": "key-b"})
    acp_m3: Dict[str, Any] = {}
    "".join([d async for d in forks.stream_persistent_fork(
        "default", 22, "Turn 3", resume_fork_id=acp_state["vendor_session_id"], fork_state=acp_state, meta_out=acp_m3,
    )])
    assert acp_specs[2].resume != "acp-fork-sid-1"
    assert acp_m3["fork_mode"] != "fork_resume"

    # --- C) Pydantic AI / local / OpenAI: Turn 1 prefix_snapshot -> Turn 2 fork_resume ---
    seen_msgs: List[List[Dict[str, str]]] = []

    async def fake_stream_text(config, messages, *, max_tokens=None, temperature=None, **kw):
        seen_msgs.append(list(messages))
        yield '{"n": 1, "text": "gamma"}\n'

    pyd_chat = SimpleNamespace(id=33, project_id=None, scope_kind="fluent", scope_state=None, deleted_at=None, system_prompt="UNIFIED SYS")
    pyd_route = SimpleNamespace(kind="pydantic_ai", role="tool_assistant", project_id=None, model_slug="local:qwen3", effort="none")

    monkeypatch.setattr(forks, "_db", lambda _pid: _StubDb(pyd_chat))
    monkeypatch.setattr(forks, "chat_route", lambda _db, _c: asyncio.sleep(0, result=pyd_route))
    monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda _r, _p=None: asyncio.sleep(0, result=SimpleNamespace(provider_kind="local", get_model=lambda: "qwen3")))
    monkeypatch.setattr("llm.llm_stream_text", fake_stream_text)

    pyd_state: Dict[str, Any] = {}
    pyd_m1: Dict[str, Any] = {}
    pyd_out1 = "".join([d async for d in forks.stream_persistent_fork(
        "default", 33, "Expand slot 1", fork_state=pyd_state, meta_out=pyd_m1,
    )])
    assert '"gamma"' in pyd_out1
    assert pyd_m1["fork_mode"] == "prefix_snapshot"
    assert seen_msgs[0][0] == {"role": "system", "content": "UNIFIED SYS"}
    assert seen_msgs[0][1]["content"] == "Parse template"
    assert seen_msgs[0][3]["content"] == "Expand slot 1"
    assert len(pyd_state["pydantic_messages"]) == 5  # sys + parent u/a + fork u/a

    pyd_m2: Dict[str, Any] = {}
    pyd_out2 = "".join([d async for d in forks.stream_persistent_fork(
        "default", 33, "Write 20 more", fork_state=pyd_state, meta_out=pyd_m2,
    )])
    assert '"gamma"' in pyd_out2
    assert pyd_m2["fork_mode"] == "fork_resume"
    assert seen_msgs[1][0] == {"role": "system", "content": "UNIFIED SYS"}
    assert seen_msgs[1][-1]["content"] == "Write 20 more"
    assert len(pyd_state["pydantic_messages"]) == 7  # appended Turn 2 u/a


# ---------------------------------------------------------------------------
# 5. Standalone finalize routes decoupled from Fluent + fenced unwrapping
# ---------------------------------------------------------------------------


_DOG_CAPTION = {
    "high_level_description": "A dog in a sunny park",
    "style_description": {"aesthetics": "bright", "medium": "photograph"},
    "compositional_deconstruction": {"background": "A sunny park.", "elements": [{"type": "obj", "desc": "A dog."}]},
}


@pytest.mark.asyncio
async def test_finalize_routes_run_standalone_even_with_scope_key_and_unwrap_fences(monkeypatch):
    standalone_calls: List[List[Dict[str, Any]]] = []

    async def fail_fluent(*a, **kw):
        raise AssertionError("Finalize routes must be standalone and never call fluent_session")

    async def fake_llm_complete_text(*, config, messages, max_tokens=None, temperature=None, **kw):
        standalone_calls.append(messages)
        user_txt = str(messages[-1]["content"])
        if "translate" in user_txt.lower():
            return "```text\nun chien dans un parc ensoleillé\n```"
        if "ideogram" in user_txt.lower():
            return '```json\n' + json.dumps(_DOG_CAPTION) + '\n```'
        return "```text\nA scruffy terrier trotting through a sunlit city park at dusk.\n```"

    monkeypatch.setattr(fluent_session, "ask_forked", fail_fluent)
    monkeypatch.setattr(fluent_session, "ask_parent", fail_fluent)
    monkeypatch.setattr(fluent_session, "live_session_id", fail_fluent)
    monkeypatch.setattr(pe, "llm_complete_text", fake_llm_complete_text)
    monkeypatch.setattr(
        "llm_resolver.get_effective_llm_config",
        lambda _role, _pid=None: asyncio.sleep(0, result=SimpleNamespace(get_model=lambda: "mock")),
    )

    app = FastAPI()
    app.include_router(pe.router)

    async def _fake_db_dep():
        yield None

    app.dependency_overrides[pe.get_db_session] = _fake_db_dep

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. /improve with scope_key + session_id passed -> still standalone & unwraps ```text fence
        r1 = await client.post("/api/prompt/improve", json={
            "prompt": "a dog in a park",
            "model": "flux",
            "scope_key": "tab-xyz",
            "session_id": "chat:999",
        })
        assert r1.status_code == 200
        assert r1.json()["improved_prompt"] == "A scruffy terrier trotting through a sunlit city park at dusk."

        # 2. /translate with scope_key -> standalone & unwraps ```text fence
        r2 = await client.post("/api/prompt/translate", json={
            "prompt": "a dog in a sunny park",
            "target_language": "French",
            "scope_key": "tab-xyz",
            "session_id": "chat:999",
        })
        assert r2.status_code == 200
        assert r2.json()["translated_prompt"] == "un chien dans un parc ensoleillé"

        # 3. /to-ideogram-json with scope_key -> standalone & parses ```json fence
        r3 = await client.post("/api/prompt/to-ideogram-json", json={
            "prompt": "a dog in a sunny park",
            "scope_key": "tab-xyz",
            "session_id": "chat:999",
        })
        assert r3.status_code == 200
        assert json.loads(r3.json()["json_prompt"]) == _DOG_CAPTION

    assert len(standalone_calls) == 3
    for msgs in standalone_calls:
        user_msg = str(msgs[-1]["content"])
        assert "Please help me" in user_msg
        assert not re.search(r"\bthe user\b", user_msg, re.I)


# ---------------------------------------------------------------------------
# 6. Regression suite for Sol Round 1 findings (S1–S9)
# ---------------------------------------------------------------------------


def _make_fork_stub_db(chat_obj):
    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeExec:
        def __init__(self, rows):
            self._rows = rows

        def scalars(self):
            return _FakeScalars(self._rows)

    class _StubDbSess:
        def __init__(self, c):
            self._chat = c

        async def get(self, _model, cid):
            return self._chat if cid == self._chat.id else None

        async def scalar(self, _stmt):
            return 11

        async def execute(self, _stmt):
            return _FakeExec([])

    class _StubDb:
        def __init__(self, c):
            self._chat = c

        @asynccontextmanager
        async def async_session_maker(self):
            yield _StubDbSess(self._chat)

    return _StubDb(chat_obj)


@pytest.mark.asyncio
async def test_s1_persistent_fork_whole_reply_paths_use_cacheable_llm_completion(monkeypatch):
    """S1: OpenAI/Anthropic non-streaming forks and local StreamUnsupported fallback must call
    the real llm_completion signature (accepting cacheable + session_id), never llm_complete_text."""
    from agent_runtime import prompts as rt_prompts, seeding as rt_seeding
    from llm_http import StreamUnsupported

    prior_items = [
        SimpleNamespace(
            id=10, item_type="user_message", message_text="Parse",
            tool_result=None, item_metadata=None, data=json.dumps({"content": "Parse"}),
        ),
        SimpleNamespace(
            id=11, item_type="assistant_message", message_text='{"slots":{}}',
            tool_result=None, item_metadata=None, data=json.dumps({"content": '{"slots":{}}'}),
        ),
    ]
    pyd_chat = SimpleNamespace(
        id=33, project_id=None, scope_kind="fluent", scope_state=None, deleted_at=None, system_prompt="SYS",
    )
    pyd_route = SimpleNamespace(kind="pydantic_ai", role="tool_assistant", project_id=None, model_slug="test", effort="none")

    monkeypatch.setattr(rt_seeding, "history", lambda _db, _cid: asyncio.sleep(0, result=prior_items))
    monkeypatch.setattr(rt_prompts, "system_prompt", lambda _db, c: asyncio.sleep(0, result=c.system_prompt))
    monkeypatch.setattr(forks, "_db", lambda _pid: _make_fork_stub_db(pyd_chat))
    monkeypatch.setattr(forks, "chat_route", lambda _db, _c: asyncio.sleep(0, result=pyd_route))

    completion_calls: List[Dict[str, Any]] = []

    # Strictly mirrors the real llm.llm_completion signature (no **kwargs) so any invalid kwarg raises TypeError.
    async def strict_llm_completion(
        config,
        messages,
        *,
        tools=None,
        max_tokens=None,
        temperature=None,
        thinking=None,
        extra_body=None,
        cacheable=False,
        session_id=None,
        apply_endpoint_extras=True,
        small_call=True,
    ):
        completion_calls.append({
            "provider_kind": config.provider_kind,
            "cacheable": cacheable,
            "session_id": session_id,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": list(messages),
        })
        return SimpleNamespace(content='{"n": 1, "text": "whole-ok"}\n')

    async def fail_stream_unsupported(*args, **kwargs):
        raise StreamUnsupported("streaming disabled")
        yield ""  # pragma: no cover

    monkeypatch.setattr("llm.llm_completion", strict_llm_completion)
    monkeypatch.setattr("llm.llm_stream_text", fail_stream_unsupported)

    for prov in ("openai", "anthropic", "local"):
        monkeypatch.setattr(
            "llm_resolver.get_effective_llm_config",
            lambda _r, _p=None, pk=prov: asyncio.sleep(0, result=SimpleNamespace(provider_kind=pk, get_model=lambda: f"m-{pk}")),
        )
        fstate: Dict[str, Any] = {}
        out = "".join([
            d async for d in forks.stream_persistent_fork("default", 33, f"Turn for {prov}", fork_state=fstate)
        ])
        assert '"whole-ok"' in out
        assert len(fstate["pydantic_messages"]) == 5

    assert [c["provider_kind"] for c in completion_calls] == ["openai", "anthropic", "local"]
    assert all(c["cacheable"] is True for c in completion_calls)
    assert all(c["session_id"] == "chat-33" for c in completion_calls)

    # With allow_whole_fallback=False (used by variants.py streaming path), non-streaming providers
    # must propagate StreamUnsupported instead of blocking under the 30s first-token deadline.
    for prov in ("chatgpt", "openai", "anthropic", "local"):
        monkeypatch.setattr(
            "llm_resolver.get_effective_llm_config",
            lambda _r, _p=None, pk=prov: asyncio.sleep(0, result=SimpleNamespace(provider_kind=pk, get_model=lambda: f"m-{pk}")),
        )
        with pytest.raises(StreamUnsupported):
            _ = [
                d async for d in forks.stream_persistent_fork(
                    "default", 33, f"No-fallback for {prov}", fork_state={}, allow_whole_fallback=False,
                )
            ]


@pytest.mark.asyncio
async def test_s2_edited_slot_and_list_preserve_stable_ids_and_enter_edited_ids(tmp_path, monkeypatch):
    """S2: Editing <woman> -> <young woman> keeps s1 (not s3) and enters edited_ids;
    editing {red|blue} -> {red|blue|green} keeps l1 (not l2) and enters edited_ids."""
    state = unified_parse.ParseState()
    p1 = pp_slots.parse("a <woman> holding a <bag> in {red|blue} light")
    sids1, lids1, new1, ed1, mc1 = unified_parse._assign_stable_ids(state, p1, {})
    assert sids1 == {1: "s1", 2: "s2"}
    assert lids1 == {1: "l1"}
    state.last_parsed = p1
    state.slot_ids = dict(sids1)
    state.list_ids = dict(lids1)
    state.last_tagged = unified_parse.render_tagged(p1, sids1, lids1)

    p2 = pp_slots.parse("a <young woman> holding a <bag> in {red|blue|green} light")
    sids2, lids2, new2, ed2, mc2 = unified_parse._assign_stable_ids(state, p2, {})
    assert sids2 == {1: "s1", 2: "s2"}, f"Edited slot must keep s1, got {sids2}"
    assert lids2 == {1: "l1"}, f"Edited list must keep l1, got {lids2}"
    assert new2 == []
    assert ed2 == ["s1", "l1"]
    assert mc2 == []

    # Verify end-to-end delta turn calls out s1 as edited and never allocates s3.
    parent_prompts: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:202"

    async def fake_ask_parent(_scope, messages, **kw):
        txt = messages[-1]["content"]
        parent_prompts.append(txt)
        if len(parent_prompts) == 1:
            return json.dumps({
                "slots": {
                    "s1": {"kind": "person", "label": "woman", "names": "kind",
                           "person": {"noun": "woman", "presentation": "feminine", "stated": {}, "vary": ["age", "hair"]},
                           "lead": "a"},
                    "s2": {"kind": "free", "label": "bag", "names": "kind",
                           "free": {"category": "bag", "lists": []}, "lead": "a"},
                },
                "lists": {"l1": "color"},
                "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": ["woman"],
                            "face_described": False, "light_stated": True, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
            })
        return json.dumps({
            "slots": {
                "s1": {"kind": "person", "label": "young woman", "names": "kind",
                       "person": {"noun": "woman", "presentation": "feminine", "stated": {"age": "young"}, "vary": ["hair"]},
                       "lead": "a"},
            },
            "lists": {"l1": "light color"},
            "ages": {"anyone": "adult", "slots": {"s1": "adult"}, "years": {"s1": [18, 29]}},
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:202")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    await unified_parse.ensure_parsed(
        "tab-s2", "a <woman> holding a <bag> in {red|blue} light", profile_id="default", session_id="chat:202"
    )
    await unified_parse.ensure_parsed(
        "tab-s2", "a <young woman> holding a <bag> in {red|blue|green} light", profile_id="default", session_id="chat:202"
    )
    assert len(parent_prompts) == 2
    assert "Edited parts: `s1`, `l1`." in parent_prompts[1]
    assert "s3" not in parent_prompts[1]


@pytest.mark.asyncio
async def test_s3_linked_slot_survives_shift_and_forces_reread_when_target_disappears(tmp_path, monkeypatch):
    """S3: Part links stay keyed by stable IDs so inserting a slot before linked slots keeps
    reader.cached valid when omitted, while deleting the target forces re-reading the owner."""
    parent_prompts: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:303"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:303"

    async def fake_ask_parent(_scope, messages, **kw):
        txt = messages[-1]["content"]
        parent_prompts.append(txt)
        if len(parent_prompts) == 1:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "person",
                        "label": "woman",
                        "names": "kind",
                        "person": {
                            "noun": "woman",
                            "presentation": "feminine",
                            "stated": {},
                            "vary": ["age", "hair"],
                            "clothes_part": "s2",
                        },
                        "lead": "a",
                    },
                    "s2": {
                        "kind": "free",
                        "label": "jacket",
                        "names": "kind",
                        "free": {"category": "jacket", "lists": []},
                        "lead": "a",
                    },
                },
                "lists": {},
                "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": ["woman"],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
            })
        if len(parent_prompts) == 2:
            # Insert <light> (s3) before <woman> (s1) and <jacket> (s2): omit s1 and s2 completely!
            return json.dumps({
                "slots": {
                    "s3": {
                        "kind": "free",
                        "label": "light",
                        "names": "kind",
                        "free": {"category": "lighting", "lists": []},
                        "lead": "",
                    }
                }
            })
        # Turn 3: <jacket> removed -> broken link forces re-reading s1 without clothes_part
        return json.dumps({
            "slots": {
                "s1": {
                    "kind": "person",
                    "label": "woman",
                    "names": "kind",
                    "person": {
                        "noun": "woman",
                        "presentation": "feminine",
                        "stated": {},
                        "vary": ["age", "hair", "clothes"],
                    },
                    "lead": "a",
                }
            }
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:303")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:303")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    from prompt_programs import program as pp_program

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: store)

    # Turn 1: <woman> linked to <jacket> (slot 2)
    await pp_slots.prepare("a <woman> wearing a <jacket>", scope_key="tab-s3", profile_id="default", session_id="chat:303")
    await pp_slots.idle()
    e1 = await pp_slots.prepare("a <woman> wearing a <jacket>", scope_key="tab-s3", profile_id="default", session_id="chat:303", start=False)
    assert not e1["reading"]

    # Turn 2: insert <light> before them -> <jacket> shifts from n=2 to n=3; s1 omitted in delta!
    p2 = "in <light>, a <woman> wearing a <jacket>"
    await pp_slots.prepare(p2, scope_key="tab-s3", profile_id="default", session_id="chat:303")
    await pp_slots.idle()
    e2 = await pp_slots.prepare(p2, scope_key="tab-s3", profile_id="default", session_id="chat:303", start=False)
    assert not e2["reading"], "Omitted linked person slot must resolve clothes_part to shifted n=3"
    assert [s["label"] for s in e2["slots"]] == ["light", "woman", "jacket"]

    # Turn 3: delete <jacket> -> s1's linked target disappeared, so delta MUST request fresh reading for s1
    p3 = "in <light>, a <woman> smiling"
    await pp_slots.prepare(p3, scope_key="tab-s3", profile_id="default", session_id="chat:303")
    await pp_slots.idle()
    e3 = await pp_slots.prepare(p3, scope_key="tab-s3", profile_id="default", session_id="chat:303", start=False)
    assert not e3["reading"]
    assert "Parts whose linked slot changed or was removed (please re-read): `s1`." in parent_prompts[2]


@pytest.mark.asyncio
async def test_s4_undo_scene_edit_does_not_return_stale_cache_hit(tmp_path, monkeypatch):
    """S4: Parsing studio -> forest -> studio must refresh reader_cache for studio instead of
    returning a stale completed-set hit while reader_cache still holds forest."""
    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:404"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:404"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        return json.dumps({
            "slots": {
                "s1": {
                    "kind": "free",
                    "label": "dog",
                    "names": "kind",
                    "free": {"category": "dog", "lists": []},
                    "lead": "a",
                }
            },
            "lists": {},
            "ages": {"anyone": "none", "slots": {}},
            "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                        "face_described": False, "light_stated": False, "setting_stated": True,
                        "setting_after": "", "time_stated": False},
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:404")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:404")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    from prompt_programs import program as pp_program

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: store)

    # 1. Studio (separate line so part_key for <dog> is identical across studio and forest!)
    studio_prompt = "a <dog>\nin a studio"
    forest_prompt = "a <dog>\nin a forest"
    await pp_slots.prepare(studio_prompt, scope_key="tab-s4", profile_id="default", session_id="chat:404")
    await pp_slots.idle()
    # 2. Forest (overwrites the same reader_cache part_key with seen.rest="in a forest")
    await pp_slots.prepare(forest_prompt, scope_key="tab-s4", profile_id="default", session_id="chat:404")
    await pp_slots.idle()
    # 3. Undo back to studio — must NOT return a stale cache hit while reader_cache holds forest!
    await pp_slots.prepare(studio_prompt, scope_key="tab-s4", profile_id="default", session_id="chat:404")
    await pp_slots.idle()
    e3 = await pp_slots.prepare(studio_prompt, scope_key="tab-s4", profile_id="default", session_id="chat:404", start=False)
    assert not e3["reading"], "Undoing a scene edit must refresh reader_cache and settle ready"
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_s5_thinking_deltas_emit_heartbeat_for_persistent_forks(monkeypatch):
    """S5: llm_http.astream_chat emits '' heartbeats for reasoning deltas only when opted in,
    and stream_persistent_fork opts in and forwards heartbeats without polluting pydantic_messages."""
    import llm_http
    from agent_runtime import prompts as rt_prompts, seeding as rt_seeding

    sse_lines = [
        'data: {"choices": [{"delta": {"reasoning_content": "step 1"}}]}',
        'data: {"choices": [{"delta": {"reasoning": "step 2"}}]}',
        'data: {"choices": [{"delta": {"thinking": "step 3"}}]}',
        'data: {"choices": [{"delta": {"content": "visible"}}]}',
        'data: [DONE]',
    ]

    class _FakeResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_lines(self):
            for ln in sse_lines:
                yield ln

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, *a, **kw):
            return _FakeResp()

    monkeypatch.setattr(llm_http.httpx, "AsyncClient", _FakeClient)

    # Default (emit_thinking_heartbeat=False): reasoning deltas dropped
    got_default = [
        c async for c in llm_http.astream_chat(
            model="qwen3", messages=[{"role": "user", "content": "hi"}],
            api_base="http://local/v1", api_key="k",
        )
    ]
    assert got_default == ["visible"]

    # Opt-in (emit_thinking_heartbeat=True): yields '' heartbeats on reasoning frames
    got_hb = [
        c async for c in llm_http.astream_chat(
            model="qwen3", messages=[{"role": "user", "content": "hi"}],
            api_base="http://local/v1", api_key="k",
            emit_thinking_heartbeat=True,
        )
    ]
    assert got_hb == ["", "", "", "visible"]

    # Verify stream_persistent_fork sets emit_thinking_heartbeat=True and keeps pydantic_messages clean
    prior_items = [
        SimpleNamespace(
            id=10, item_type="user_message", message_text="Parse",
            tool_result=None, item_metadata=None, data=json.dumps({"content": "Parse"}),
        ),
        SimpleNamespace(
            id=11, item_type="assistant_message", message_text='{"slots":{}}',
            tool_result=None, item_metadata=None, data=json.dumps({"content": '{"slots":{}}'}),
        ),
    ]
    pyd_chat = SimpleNamespace(
        id=55, project_id=None, scope_kind="fluent", scope_state=None, deleted_at=None, system_prompt="SYS",
    )
    pyd_route = SimpleNamespace(kind="pydantic_ai", role="tool_assistant", project_id=None, model_slug="local:qwen3", effort="none")

    seen_hb_flag: List[bool] = []

    async def fake_stream_text(config, messages, *, emit_thinking_heartbeat=False, **kw):
        seen_hb_flag.append(emit_thinking_heartbeat)
        yield ""
        yield ""
        yield '{"n": 1, "text": "hello"}\n'

    monkeypatch.setattr(rt_seeding, "history", lambda _db, _cid: asyncio.sleep(0, result=prior_items))
    monkeypatch.setattr(rt_prompts, "system_prompt", lambda _db, c: asyncio.sleep(0, result=c.system_prompt))
    monkeypatch.setattr(forks, "_db", lambda _pid: _make_fork_stub_db(pyd_chat))
    monkeypatch.setattr(forks, "chat_route", lambda _db, _c: asyncio.sleep(0, result=pyd_route))
    monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda _r, _p=None: asyncio.sleep(0, result=SimpleNamespace(provider_kind="local", get_model=lambda: "qwen3")))
    monkeypatch.setattr("llm.llm_stream_text", fake_stream_text)

    fstate: Dict[str, Any] = {}
    emitted = [d async for d in forks.stream_persistent_fork("default", 55, "Write", fork_state=fstate)]
    assert seen_hb_flag == [True]
    assert emitted == ["", "", '{"n": 1, "text": "hello"}\n']
    assert fstate["pydantic_messages"][-1] == {"role": "assistant", "content": '{"n": 1, "text": "hello"}\n'}


@pytest.mark.asyncio
async def test_s6_suggest_first_coalesces_with_prepare_for_named_lists_elements_and_modes(tmp_path, monkeypatch):
    """S6: /suggest starting BEFORE /prepare with named-list expansion, elements, and matching modes
    must coalesce onto ONE parent turn with zero duplicate calls."""
    parent_calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:606"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:606"

    async def fake_ask_parent(_scope, messages, **kw):
        parent_calls.append(messages[-1]["content"])
        await asyncio.sleep(0.03)
        return json.dumps({
            "slots": {
                "s1": {
                    "kind": "free",
                    "label": "dog",
                    "names": "kind",
                    "free": {"category": "dog", "lists": []},
                    "lead": "a",
                }
            },
            "lists": {"l1": "mood"},
            "ages": {"anyone": "none", "slots": {}},
            "suggest": {
                "phrases": [{"phrase": "day", "way": "detail", "kind": "weather", "names": "kind", "label": "day"}],
                "medium": "photo",
                "camera_stated": False,
                "people": [],
                "face_described": False,
                "light_stated": False,
                "setting_stated": False,
                "setting_after": "",
                "time_stated": False,
            },
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:606")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:606")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
    monkeypatch.setattr(
        "prompt_pipeline._profile_wildcards_and_segments",
        lambda _pid=None: ([{"name": "mood", "values": ["sunny", "rainy"]}], []),
    )

    from prompt_programs import program as pp_program

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: store)

    raw_prompt = "a <dog> on a __mood__ day"
    # Start /suggest FIRST, then /prepare right behind it with elements + matching mode ("kind")
    sugg_task = asyncio.create_task(
        pp_suggest.suggest(raw_prompt, scope_key="tab-s6", profile_id="default", session_id="chat:606")
    )
    await asyncio.sleep(0.005)
    # Compute the slot id for <dog> so we can pass modes={"<slot_id>": "kind"}
    masked_parsed = pp_slots.parse("a <dog> on a {sunny|rainy} day")
    dog_slot_id = pp_slots.slot_ids(masked_parsed)[0]
    prep_task = asyncio.create_task(
        pp_slots.prepare(
            raw_prompt,
            scope_key="tab-s6",
            profile_id="default",
            session_id="chat:606",
            elements="Character: fluffy corgi",
            modes={dog_slot_id: "kind"},
        )
    )
    sugg_res, _prep_res = await asyncio.gather(sugg_task, prep_task)
    await pp_slots.idle()

    entry = await pp_slots.prepare(
        raw_prompt,
        scope_key="tab-s6",
        profile_id="default",
        session_id="chat:606",
        elements="Character: fluffy corgi",
        modes={dog_slot_id: "kind"},
        start=False,
    )
    assert len(parent_calls) == 1, f"Expected 1 coalesced parent turn, got {len(parent_calls)}"
    assert not entry["reading"]
    assert sugg_res and any(p["text"] == "day" for p in sugg_res["phrases"])


@pytest.mark.asyncio
async def test_s7_unified_parse_folds_input_roles_into_single_parent_turn(tmp_path, monkeypatch):
    """S7: When a Fluent prompt with slots has attached input images, unified parse classifies
    slots, lists, ages, suggest, AND input_roles in ONE parent turn (zero separate input_roles call)."""
    from input_roles import CHANGE, REFERENCE, InputRole

    parent_calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:707"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:707"

    async def fake_ask_parent(_scope, messages, **kw):
        txt = messages[-1]["content"]
        parent_calls.append(txt)
        if len(parent_calls) == 1:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "person",
                        "label": "woman",
                        "names": "kind",
                        "person": {"noun": "woman", "presentation": "feminine", "stated": {}, "vary": ["hair"]},
                        "lead": "",
                    },
                    "s2": {
                        "kind": "free",
                        "label": "jacket",
                        "names": "kind",
                        "free": {"category": "jacket", "lists": []},
                        "lead": "this",
                    },
                },
                "lists": {},
                "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": ["woman"],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
                "input_roles": [
                    {"image": 1, "role": "change", "gives": "the photo being edited"},
                    {"image": 2, "role": "reference", "gives": "the jacket to wear"},
                ],
            })
        return json.dumps({
            "input_roles": [
                {"image": 1, "role": "change", "gives": "the photo being edited"},
                {"image": 2, "role": "reference", "gives": "the jacket to wear"},
                {"image": 3, "role": "reference", "gives": "the lighting style"},
            ]
        })

    async def fail_separate_input_roles(*a, **kw):
        raise AssertionError("Separate input_roles.read_in_session must not run when unified parse handles it")

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:707")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:707")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
    monkeypatch.setattr("input_roles.read_in_session", fail_separate_input_roles)

    from prompt_programs import program as pp_program

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: store)

    prompt = "put <woman> in this <jacket>"
    await pp_slots.prepare(
        prompt, scope_key="tab-s7", profile_id="default", session_id="chat:707", input_image_count=2
    )
    await pp_slots.idle()

    assert len(parent_calls) == 1
    roles2 = fluent_session.get_input_roles("tab-s7", prompt, 2, profile_id="default", session_id="chat:707")
    assert roles2 == [
        InputRole(1, CHANGE, "the photo being edited"),
        InputRole(2, REFERENCE, "the jacket to wear"),
    ]
    entry = await pp_slots.prepare(
        prompt, scope_key="tab-s7", profile_id="default", session_id="chat:707", input_image_count=2, start=False
    )
    assert not entry["reading"]

    # Attaching a 3rd input image triggers one delta turn for input_roles (still 0 separate read_in_session calls)
    await pp_slots.prepare(
        prompt, scope_key="tab-s7", profile_id="default", session_id="chat:707", input_image_count=3
    )
    await pp_slots.idle()
    assert len(parent_calls) == 2
    roles3 = fluent_session.get_input_roles("tab-s7", prompt, 3, profile_id="default", session_id="chat:707")
    assert roles3 is not None and len(roles3) == 3
    assert roles3[2] == InputRole(3, REFERENCE, "the lighting style")


@pytest.mark.asyncio
async def test_s8_validation_retry_merges_correction_into_attempt0_valid_entries(tmp_path, monkeypatch):
    """S8: When Attempt 0 has valid s1/ages/suggest and invalid s2, and Attempt 1 returns ONLY
    the corrected s2, the merged result preserves s1, ages, and suggest alongside fixed s2."""
    parent_calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:808"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:808"

    async def fake_ask_parent(_scope, messages, **kw):
        parent_calls.append(messages[-1]["content"])
        if len(parent_calls) == 1:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "person",
                        "label": "woman",
                        "names": "kind",
                        "person": {"noun": "woman", "presentation": "feminine", "stated": {}, "vary": ["hair"]},
                        "lead": "a",
                    },
                    "s2": {
                        "kind": "totally_invalid_kind",
                        "label": "dog",
                    },
                },
                "lists": {},
                "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
                "suggest": {
                    "phrases": [{"phrase": "park", "way": "detail", "kind": "place", "names": "kind", "label": "park"}],
                    "medium": "photo",
                    "camera_stated": False,
                    "people": ["woman"],
                    "face_described": False,
                    "light_stated": False,
                    "setting_stated": True,
                    "setting_after": "",
                    "time_stated": False,
                },
            })
        # Attempt 1 returns ONLY the fixed s2 (partial correction)
        return json.dumps({
            "slots": {
                "s2": {
                    "kind": "free",
                    "label": "dog",
                    "names": "kind",
                    "free": {"category": "dog", "lists": []},
                    "lead": "her",
                }
            }
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:808")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:808")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    from prompt_programs import program as pp_program

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: store)

    prompt = "a <woman> walking her <dog> in a park"
    await pp_slots.prepare(prompt, scope_key="tab-s8", profile_id="default", session_id="chat:808")
    await pp_slots.idle()

    assert len(parent_calls) == 2
    entry = await pp_slots.prepare(prompt, scope_key="tab-s8", profile_id="default", session_id="chat:808", start=False)
    assert not entry["reading"]
    assert [s["label"] for s in entry["slots"]] == ["woman", "dog"]
    assert entry["slots"][0]["kind"] == "person"
    assert not entry["slots"][0].get("degraded")
    assert not entry["slots"][1].get("degraded")
    assert entry["ages"]["anyone"] == "adult"
    sugg = await pp_suggest.suggest(prompt, scope_key="tab-s8", profile_id="default", session_id="chat:808")
    assert sugg and any(p["text"] == "park" for p in sugg["phrases"])


@pytest.mark.asyncio
async def test_s9_interrupted_persistent_fork_cleans_up_new_child_session(monkeypatch, tmp_path):
    """S9: Canceling/closing a newly created persistent Claude or ACP fork mid-stream (before TurnEnded)
    explicitly cleans up the newly created child session without touching the parent session."""
    from agent_runtime import prompts as rt_prompts, seeding as rt_seeding, sessions as rt_sessions
    from agent_runtime.drivers import acp as acp_driver
    from ai_connections.antigravity import provider as agy_provider
    from ai_connections.claude import provider as claude_provider

    prior_items = [
        SimpleNamespace(
            id=10, item_type="user_message", message_text="Parse",
            tool_result=None, item_metadata=None, data=json.dumps({"content": "Parse"}),
        ),
        SimpleNamespace(
            id=11, item_type="assistant_message", message_text='{"slots":{}}',
            tool_result=None, item_metadata=None, data=json.dumps({"content": '{"slots":{}}'}),
        ),
    ]
    parent_rev = rt_seeding.revision(prior_items)
    monkeypatch.setattr(rt_seeding, "history", lambda _db, _cid: asyncio.sleep(0, result=prior_items))
    monkeypatch.setattr(rt_prompts, "system_prompt", lambda _db, c: asyncio.sleep(0, result=c.system_prompt))
    monkeypatch.setattr("agent_runtime.tool_calls.execution_workspace_dir", lambda _c: "/tmp")

    cleaned: List[tuple[str, str]] = []

    async def fake_cleanup(meta):
        if isinstance(meta, dict):
            cleaned.append((str(meta.get("driver") or ""), str(meta.get("vendor_session_id") or "")))

    monkeypatch.setattr(forks, "cleanup_persistent_fork", fake_cleanup)

    # --- A) Claude interrupted before TurnEnded ---
    class _PartialClaudeSess:
        def __init__(self, spec):
            self.spec = spec
            self.session_id = "claude-partial-child"

        async def start(self):
            return self.session_id

        async def send(self, text, images=()):
            pass

        async def events(self):
            yield ev.TextDelta(text="partial")
            await asyncio.sleep(10)

        async def close(self):
            pass

    claude_chat = SimpleNamespace(id=11, project_id=None, scope_kind="fluent", scope_state=None, deleted_at=None, system_prompt="SYS")
    claude_route = SimpleNamespace(
        kind="claude", role="tool_assistant", provider_id="claude-p", project_id=None,
        model_id="claude-haiku-4-5", model_slug="claude-haiku-4-5", effort="low",
    )
    claude_parent_row = SimpleNamespace(
        vendor_session_id="parent-claude-sid", driver="claude", state="ready",
        cwd="/tmp", context_revision=parent_rev, config_dir="/tmp/claude-cfg",
    )
    parent_transcript = tmp_path / "parent-claude-sid.jsonl"
    parent_transcript.write_text("{}\n")

    monkeypatch.setattr("agent_runtime.drivers.claude.ClaudeSession", _PartialClaudeSess)
    monkeypatch.setattr(claude_provider, "locate", lambda: asyncio.sleep(0, result=SimpleNamespace(path="/usr/bin/claude")))
    monkeypatch.setattr(claude_provider, "chat_env", lambda _loc, _env: {})
    monkeypatch.setattr(rt_sessions, "needs_fresh", lambda *a, **kw: None)
    monkeypatch.setattr(rt_sessions, "transcript_files", lambda *a, **kw: [parent_transcript])
    monkeypatch.setattr(forks, "_db", lambda _pid: _make_fork_stub_db(claude_chat))
    monkeypatch.setattr(forks, "chat_route", lambda _db, _c: asyncio.sleep(0, result=claude_route))
    monkeypatch.setattr(rt_sessions, "current", lambda _db, _cid, driver=None: asyncio.sleep(0, result=claude_parent_row))

    claude_state: Dict[str, Any] = {}
    gen_c = forks.stream_persistent_fork("default", 11, "Turn 1", fork_state=claude_state)
    first_c = await gen_c.__anext__()
    assert first_c == "partial"
    await gen_c.aclose()
    assert ("claude", "claude-partial-child") in cleaned
    assert all(sid != "parent-claude-sid" for _, sid in cleaned)
    assert "vendor_session_id" not in claude_state

    # --- B) ACP interrupted before TurnEnded ---
    class _PartialAcpSess:
        def __init__(self, spec, *, sign_in_guard=True, store=None, profile_id=None):
            self.spec = spec
            self.account = None
            self.forked = bool(spec.fork)
            self.session_id = "acp-partial-child"

        async def start(self):
            return self.session_id

        async def send(self, text, images=()):
            pass

        async def events(self):
            yield ev.TextDelta(text="partial-acp")
            await asyncio.sleep(10)

        async def close(self):
            pass

    fake_store = SimpleNamespace(key=lambda: "store-1")
    acp_chat = SimpleNamespace(id=22, project_id=None, scope_kind="fluent", scope_state=None, deleted_at=None, system_prompt="SYS")
    acp_route = SimpleNamespace(
        kind="antigravity", role="tool_assistant", provider_id="agy-p", project_id=None,
        model_id="gemini-3-flash", model_slug="gemini-3-flash", effort="low",
    )
    acp_parent_row = SimpleNamespace(
        vendor_session_id="parent-acp-sid", driver="antigravity", state="ready",
        context_revision=parent_rev, transcript_files="store-json",
    )

    monkeypatch.setattr(acp_driver, "AcpSession", _PartialAcpSess)
    monkeypatch.setattr(acp_driver, "chat_store", lambda: fake_store)
    monkeypatch.setattr(acp_driver, "known_account", lambda *_a, **_kw: "acct-1")
    monkeypatch.setattr(acp_driver.Store, "from_json", classmethod(lambda cls, _raw: fake_store))
    monkeypatch.setattr(agy_provider, "locate", lambda: asyncio.sleep(0, result=SimpleNamespace(path="/usr/bin/agy")))
    monkeypatch.setattr(agy_provider, "chat_env", lambda _loc, _env: {})
    monkeypatch.setattr(forks, "_db", lambda _pid: _make_fork_stub_db(acp_chat))
    monkeypatch.setattr(forks, "chat_route", lambda _db, _c: asyncio.sleep(0, result=acp_route))
    monkeypatch.setattr(rt_sessions, "current", lambda _db, _cid, driver=None: asyncio.sleep(0, result=acp_parent_row))

    acp_state: Dict[str, Any] = {}
    gen_a = forks.stream_persistent_fork("default", 22, "Turn 1", fork_state=acp_state)
    first_a = await gen_a.__anext__()
    assert first_a == "partial-acp"
    await gen_a.aclose()
    assert ("antigravity", "acp-partial-child") in cleaned
    assert all(sid != "parent-acp-sid" for _, sid in cleaned)
    assert "vendor_session_id" not in acp_state


# ---------------------------------------------------------------------------
# 7. Regression suite for Sol Round 2 follow-up items (S2, S6, S7, S8, S9, S11)
# ---------------------------------------------------------------------------


def test_r2_s2_adjacent_edited_slots_and_lists_keep_stable_ids():
    """S2 follow-up: Editing adjacent slots or adjacent lists in one change keeps s1/s2 and l1/l2."""
    state = unified_parse.ParseState()
    p1 = pp_slots.parse("a <woman><jacket> in {red|blue}{warm|cool} light")
    sids1, lids1, _, _, _ = unified_parse._assign_stable_ids(state, p1, {})
    assert sids1 == {1: "s1", 2: "s2"}
    assert lids1 == {1: "l1", 2: "l2"}
    state.last_parsed = p1
    state.slot_ids = dict(sids1)
    state.list_ids = dict(lids1)
    state.slot_words = {"s1": "woman", "s2": "jacket"}
    state.list_texts = {"l1": "{red|blue}", "l2": "{warm|cool}"}

    p2 = pp_slots.parse("a <young woman><leather jacket> in {red|green}{warm|dim} light")
    sids2, lids2, new2, ed2, _ = unified_parse._assign_stable_ids(state, p2, {})
    assert sids2 == {1: "s1", 2: "s2"}
    assert lids2 == {1: "l1", 2: "l2"}
    assert new2 == []
    assert ed2 == ["s1", "s2", "l1", "l2"]


@pytest.mark.asyncio
async def test_r2_s7_plain_prompt_with_images_coalesces_prepare_and_suggest(monkeypatch):
    """S7 follow-up: A plain prompt (no slots/lists) with attached input images runs ONE parent
    turn shared by /prepare and /suggest, populating both suggest and input_roles."""
    from input_roles import CHANGE, InputRole

    parent_calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:717"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:717"

    async def fake_ask_parent(_scope, messages, **kw):
        parent_calls.append(messages[-1]["content"])
        await asyncio.sleep(0.03)
        return json.dumps({
            "slots": {},
            "lists": {},
            "ages": {"anyone": "none", "slots": {}},
            "suggest": {
                "phrases": [{"phrase": "sky", "way": "detail", "kind": "sky", "names": "kind", "label": "sky"}],
                "medium": "photo",
                "camera_stated": False,
                "people": [],
                "face_described": False,
                "light_stated": False,
                "setting_stated": False,
                "setting_after": "",
                "time_stated": True,
            },
            "input_roles": [{"image": 1, "role": "change", "gives": "the photo being edited"}],
        })

    async def fail_separate(*a, **kw):
        raise AssertionError("Plain prompt with images must use unified_parse, not separate read_in_session")

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:717")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:717")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
    monkeypatch.setattr("input_roles.read_in_session", fail_separate)

    prompt = "make the sky sunset"
    await pp_slots.prepare(prompt, scope_key="tab-plain", profile_id="default", session_id="chat:717", input_image_count=1)
    sugg = await pp_suggest.suggest(prompt, scope_key="tab-plain", profile_id="default", session_id="chat:717")
    await pp_slots.idle()

    assert len(parent_calls) == 1, f"Expected 1 coalesced parent turn for plain prompt, got {len(parent_calls)}"
    assert sugg and any(p["text"] == "sky" for p in sugg["phrases"])
    roles = fluent_session.get_input_roles("tab-plain", prompt, 1, profile_id="default", session_id="chat:717")
    assert roles == [InputRole(1, CHANGE, "the photo being edited")]


@pytest.mark.asyncio
async def test_r2_s8_retry_merges_partial_ages_without_dropping_attempt0_ages(monkeypatch):
    """S8 follow-up: Attempt 1 returning only {'ages': {'slots': {'s2': 'adult'}}} preserves
    Attempt 0's ages.anyone and ages.slots.s1."""
    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:818"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        if len(calls) == 1:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "person",
                        "label": "woman",
                        "names": "kind",
                        "person": {"noun": "woman", "presentation": "feminine", "stated": {}, "vary": ["hair"]},
                        "lead": "a",
                    },
                    "s2": {"kind": "invalid_kind_triggering_retry", "label": "man"},
                },
                "lists": {},
                "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": ["woman", "man"],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
            })
        return json.dumps({
            "slots": {
                "s2": {
                    "kind": "person",
                    "label": "man",
                    "names": "kind",
                    "person": {"noun": "man", "presentation": "masculine", "stated": {}, "vary": ["hair"]},
                    "lead": "a",
                }
            },
            "ages": {"slots": {"s2": "teenager"}},
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:818")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    await unified_parse.ensure_parsed("tab-r2-s8", "a <woman> and a <man>", profile_id="default", session_id="chat:818")
    state = fluent_session.parse_state("tab-r2-s8", profile_id="default", session_id="chat:818")
    assert len(calls) == 2
    assert state.ages_anyone == "adult"
    assert state.ages_slots == {"s1": "adult", "s2": "teenager"}


@pytest.mark.asyncio
async def test_r2_s9_claude_stream_eof_without_turn_ended_fails_and_cleans_up(monkeypatch, tmp_path):
    """S9 follow-up: If Claude's event stream terminates after partial text without emitting TurnEnded,
    the fork fails with TurnFailed, is NOT saved into fork_state, and cleans up the partial child."""
    from agent_runtime import prompts as rt_prompts, seeding as rt_seeding, sessions as rt_sessions
    from ai_connections.claude import provider as claude_provider

    prior_items = [
        SimpleNamespace(
            id=10, item_type="user_message", message_text="Parse",
            tool_result=None, item_metadata=None, data=json.dumps({"content": "Parse"}),
        ),
        SimpleNamespace(
            id=11, item_type="assistant_message", message_text='{"slots":{}}',
            tool_result=None, item_metadata=None, data=json.dumps({"content": '{"slots":{}}'}),
        ),
    ]
    parent_rev = rt_seeding.revision(prior_items)
    monkeypatch.setattr(rt_seeding, "history", lambda _db, _cid: asyncio.sleep(0, result=prior_items))
    monkeypatch.setattr(rt_prompts, "system_prompt", lambda _db, c: asyncio.sleep(0, result=c.system_prompt))
    monkeypatch.setattr("agent_runtime.tool_calls.execution_workspace_dir", lambda _c: "/tmp")

    cleaned: List[tuple[str, str]] = []

    async def fake_cleanup(meta):
        if isinstance(meta, dict):
            cleaned.append((str(meta.get("driver") or ""), str(meta.get("vendor_session_id") or "")))

    monkeypatch.setattr(forks, "cleanup_persistent_fork", fake_cleanup)

    class _TruncatedClaudeSess:
        def __init__(self, spec):
            self.spec = spec
            self.session_id = "claude-eof-child"

        async def start(self):
            return self.session_id

        async def send(self, text, images=()):
            pass

        async def events(self):
            yield ev.TextDelta(text="partial before EOF")
            # Ends cleanly without emitting ev.TurnEnded!

        async def close(self):
            pass

    claude_chat = SimpleNamespace(id=11, project_id=None, scope_kind="fluent", scope_state=None, deleted_at=None, system_prompt="SYS")
    claude_route = SimpleNamespace(
        kind="claude", role="tool_assistant", provider_id="claude-p", project_id=None,
        model_id="claude-haiku-4-5", model_slug="claude-haiku-4-5", effort="low",
    )
    claude_parent_row = SimpleNamespace(
        vendor_session_id="parent-claude-sid", driver="claude", state="ready",
        cwd="/tmp", context_revision=parent_rev, config_dir="/tmp/claude-cfg",
    )
    parent_transcript = tmp_path / "parent-claude-sid.jsonl"
    parent_transcript.write_text("{}\n")

    monkeypatch.setattr("agent_runtime.drivers.claude.ClaudeSession", _TruncatedClaudeSess)
    monkeypatch.setattr(claude_provider, "locate", lambda: asyncio.sleep(0, result=SimpleNamespace(path="/usr/bin/claude")))
    monkeypatch.setattr(claude_provider, "chat_env", lambda _loc, _env: {})
    monkeypatch.setattr(rt_sessions, "needs_fresh", lambda *a, **kw: None)
    monkeypatch.setattr(rt_sessions, "transcript_files", lambda *a, **kw: [parent_transcript])
    monkeypatch.setattr(forks, "_db", lambda _pid: _make_fork_stub_db(claude_chat))
    monkeypatch.setattr(forks, "chat_route", lambda _db, _c: asyncio.sleep(0, result=claude_route))
    monkeypatch.setattr(rt_sessions, "current", lambda _db, _cid, driver=None: asyncio.sleep(0, result=claude_parent_row))

    claude_state: Dict[str, Any] = {}
    received: List[str] = []
    with pytest.raises(scoped.TurnFailed) as exc_info:
        async for d in forks.stream_persistent_fork("default", 11, "Turn 1", fork_state=claude_state):
            received.append(d)
    assert received == ["partial before EOF"]
    assert exc_info.value.result.error_code == "stream_truncated"
    assert "vendor_session_id" not in claude_state
    assert ("claude", "claude-eof-child") in cleaned


@pytest.mark.asyncio
async def test_r2_s11_omitted_edited_slot_marks_degraded_and_retries_cleanly(tmp_path, monkeypatch):
    """S11: If both attempts omit an edited slot (<dog> -> <cat>), do NOT carry the stale 'dog'
    reading into <cat>; mark it degraded with label 'cat' and allow subsequent retry to succeed."""
    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:111"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:111"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        if len(calls) == 1:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "free",
                        "label": "dog",
                        "names": "kind",
                        "free": {"category": "dog", "lists": []},
                        "lead": "a",
                    }
                },
                "lists": {},
                "ages": {"anyone": "none", "slots": {}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
            })
        if len(calls) in (2, 3):
            # Both Attempt 0 and Attempt 1 of Turn 2 mistakenly omit edited s1 (<dog> -> <cat>)!
            return "{}"
        # Retry turn returns the real reading for <cat>
        return json.dumps({
            "slots": {
                "s1": {
                    "kind": "free",
                    "label": "cat",
                    "names": "kind",
                    "free": {"category": "cat", "lists": []},
                    "lead": "a",
                }
            }
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:111")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:111")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    from prompt_programs import program as pp_program

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: store)

    # Turn 1: <dog>
    await pp_slots.prepare("a <dog> on a couch", scope_key="tab-s11", profile_id="default", session_id="chat:111")
    await pp_slots.idle()
    # Turn 2: <dog> -> <cat>, both attempts omit s1
    await pp_slots.prepare("a <cat> on a couch", scope_key="tab-s11", profile_id="default", session_id="chat:111")
    await pp_slots.idle()
    e2 = await pp_slots.prepare("a <cat> on a couch", scope_key="tab-s11", profile_id="default", session_id="chat:111", start=False)
    assert e2["slots"][0]["label"] == "cat", f"Edited slot must not retain stale 'dog' label: {e2['slots'][0]}"
    assert e2["slots"][0].get("degraded") is True

    # Next prepare(start=True) sees the degraded slot in _failed and retries it automatically
    await pp_slots.prepare("a <cat> on a couch", scope_key="tab-s11", profile_id="default", session_id="chat:111")
    await pp_slots.idle()
    e3 = await pp_slots.prepare("a <cat> on a couch", scope_key="tab-s11", profile_id="default", session_id="chat:111", start=False)
    assert e3["slots"][0]["label"] == "cat"
    assert not e3["slots"][0].get("degraded")
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_r2_s6_suggest_first_absorbs_pending_prepare_modes_and_images(monkeypatch):
    """S6: When /suggest arrives first and /prepare overlaps with a slot mode override and
    attached images, the queued /suggest turn absorbs pending_modes and pending_img_count
    so both complete in ONE parent turn."""
    from input_roles import CHANGE, REFERENCE, InputRole

    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:606"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        return json.dumps({
            "slots": {
                "s1": {
                    "kind": "free",
                    "label": "dog",
                    "names": "one",
                    "free": {"category": "dog", "lists": []},
                    "lead": "a",
                }
            },
            "lists": {},
            "ages": {"anyone": "none", "slots": {}},
            "input_roles": [
                {"image": 1, "role": CHANGE, "gives": "the base photo"},
                {"image": 2, "role": REFERENCE, "gives": "the lighting style"},
            ],
            "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                        "face_described": False, "light_stated": False, "setting_stated": False,
                        "setting_after": "", "time_stated": False},
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:606")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:606")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    r_suggest, r_prepare = await asyncio.gather(
        unified_parse.ensure_parsed(
            "tab-s6", "a <dog> in a park", profile_id="default", session_id="chat:606",
            for_suggest=True,
        ),
        unified_parse.ensure_parsed(
            "tab-s6", "a <dog> in a park", profile_id="default", session_id="chat:606",
            modes={1: "one"}, input_image_count=2,
        ),
    )

    assert r_suggest["ok"] and r_prepare["ok"]
    assert len(calls) == 1, f"Expected 1 coalesced parent turn, got {len(calls)}"
    assert "mode = one" in calls[0] or "keep the same specific thing" in calls[0] or "names=\"one\"" in calls[0] or "one" in calls[0]
    assert "2 input images" in calls[0]
    st = fluent_session.parse_state("tab-s6", profile_id="default", session_id="chat:606")
    assert st.slot_modes.get("s1") == "one"
    roles = fluent_session.get_input_roles("tab-s6", "a <dog> in a park", 2, profile_id="default", session_id="chat:606")
    assert roles == [
        InputRole(image=1, role=CHANGE, gives="the base photo"),
        InputRole(image=2, role=REFERENCE, gives="the lighting style"),
    ]


@pytest.mark.asyncio
async def test_r3_s6_suggest_absorbs_cleared_modes_and_decreased_image_count(monkeypatch):
    """S6 (R3): With two prior images and a 'one' override, a suggest-first concurrent prepare
    that clears the override (modes={}) and decreases images to 1 (or 0) takes ONE parent turn
    using the prepare's authoritative empty modes and decreased image count."""
    from input_roles import CHANGE, REFERENCE, InputRole

    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:607"

    async def fake_ask_parent(_scope, messages, **kw):
        text = messages[-1]["content"]
        calls.append(text)
        if len(calls) == 1:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "free",
                        "label": "dog",
                        "names": "one",
                        "free": {"category": "dog", "lists": []},
                        "lead": "a",
                    }
                },
                "lists": {},
                "ages": {"anyone": "none", "slots": {}},
                "input_roles": [
                    {"image": 1, "role": CHANGE, "gives": "base"},
                    {"image": 2, "role": REFERENCE, "gives": "style"},
                ],
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
            })
        if len(calls) == 2:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "free",
                        "label": "dog",
                        "names": "kind",
                        "free": {"category": "dog", "lists": []},
                        "lead": "a",
                    }
                },
                "input_roles": [
                    {"image": 1, "role": CHANGE, "gives": "base only"},
                ],
            })
        return "{}"

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:607")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:607")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    # Turn 1: 2 images + explicit mode override "one"
    await unified_parse.ensure_parsed(
        "tab-s6-r3", "a <dog> in a park", profile_id="default", session_id="chat:607",
        modes={1: "one"}, input_image_count=2,
    )
    assert len(calls) == 1

    # Turn 2: suggest arrives first, prepare overlaps with cleared modes={} and decreased count=1
    r_s, r_p = await asyncio.gather(
        unified_parse.ensure_parsed(
            "tab-s6-r3", "a <dog> on a couch", profile_id="default", session_id="chat:607",
            for_suggest=True,
        ),
        unified_parse.ensure_parsed(
            "tab-s6-r3", "a <dog> on a couch", profile_id="default", session_id="chat:607",
            modes={}, input_image_count=1,
        ),
    )
    assert r_s["ok"] and r_p["ok"]
    assert len(calls) == 2, f"Expected 1 delta turn (total 2), got {len(calls)}"
    assert "1 input image" in calls[1]
    assert "2 input images" not in calls[1]
    assert 'names": "one"' not in calls[1]
    st = fluent_session.parse_state("tab-s6-r3", profile_id="default", session_id="chat:607")
    assert st.slot_modes.get("s1") is None
    assert fluent_session.get_input_roles("tab-s6-r3", "a <dog> on a couch", 1, profile_id="default", session_id="chat:607") == [
        InputRole(image=1, role=CHANGE, gives="base only"),
    ]

    # Turn 3: drop images to 0 concurrently with suggest-first -> still 1 delta turn with 0 images
    r_s3, r_p3 = await asyncio.gather(
        unified_parse.ensure_parsed(
            "tab-s6-r3", "a <dog> by a window", profile_id="default", session_id="chat:607",
            for_suggest=True,
        ),
        unified_parse.ensure_parsed(
            "tab-s6-r3", "a <dog> by a window", profile_id="default", session_id="chat:607",
            modes={}, input_image_count=0,
        ),
    )
    assert r_s3["ok"] and r_p3["ok"]
    assert len(calls) == 3, f"Expected 1 delta turn (total 3), got {len(calls)}"
    assert "input_roles" not in calls[2]


@pytest.mark.asyncio
async def test_r3_s7_plain_prompt_with_images_shares_model_fingerprint_with_suggest(monkeypatch):
    """S7 (R3): Plain /prepare resolves the configured model fingerprint identically to /suggest,
    so a plain prompt with an attached image coalesces onto ONE parent turn."""
    from input_roles import CHANGE, InputRole
    from prompt_programs import program as pp_program

    parent_calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:718"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:718"

    async def fake_model_fp(_project_id=None):
        return "claude-sonnet-4"

    async def fake_ask_parent(_scope, messages, **kw):
        parent_calls.append(messages[-1]["content"])
        await asyncio.sleep(0.02)
        return json.dumps({
            "slots": {},
            "lists": {},
            "ages": {"anyone": "none", "slots": {}},
            "suggest": {
                "phrases": [{"phrase": "sky", "way": "detail", "kind": "sky", "names": "kind", "label": "sky"}],
                "medium": "photo",
                "camera_stated": False,
                "people": [],
                "face_described": False,
                "light_stated": False,
                "setting_stated": False,
                "setting_after": "",
                "time_stated": True,
            },
            "input_roles": [{"image": 1, "role": CHANGE, "gives": "the base photo"}],
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:718")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:718")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
    monkeypatch.setattr(pp_program, "model_fingerprint", fake_model_fp)

    prompt = "make the sky dramatic"
    await pp_slots.prepare(prompt, scope_key="tab-plain-m", profile_id="default", session_id="chat:718", input_image_count=1)
    sugg = await pp_suggest.suggest(prompt, scope_key="tab-plain-m", profile_id="default", session_id="chat:718", model="claude-sonnet-4")
    await pp_slots.idle()

    assert len(parent_calls) == 1, f"Expected 1 coalesced parent turn with shared model fingerprint, got {len(parent_calls)}"
    assert sugg and any(p["text"] == "sky" for p in sugg["phrases"])
    assert fluent_session.get_input_roles("tab-plain-m", prompt, 1, profile_id="default", session_id="chat:718") == [
        InputRole(image=1, role=CHANGE, gives="the base photo"),
    ]


@pytest.mark.asyncio
async def test_r3_s11_suggest_degraded_edited_slot_retries_on_next_prepare(tmp_path, monkeypatch):
    """S11 (R3): When /suggest first parses <dog> -> <cat> and both replies omit the edited slot,
    the next /prepare(start=True) sees the degraded slot in entry and launches a retry."""
    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:112"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:112"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        if len(calls) == 1:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "free",
                        "label": "dog",
                        "names": "kind",
                        "free": {"category": "dog", "lists": []},
                        "lead": "a",
                    }
                },
                "lists": {},
                "ages": {"anyone": "none", "slots": {}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
            })
        if len(calls) in (2, 3):
            # Suggest's Turn 2 (Attempt 0 + Attempt 1) both omit edited s1 (<dog> -> <cat>).
            return "{}"
        # Next prepare(start=True) retries and recovers s1 cleanly.
        return json.dumps({
            "slots": {
                "s1": {
                    "kind": "free",
                    "label": "cat",
                    "names": "kind",
                    "free": {"category": "cat", "lists": []},
                    "lead": "a",
                }
            }
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:112")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:112")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    from prompt_programs import program as pp_program

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: store)

    # Turn 1: prepare parses <dog>
    await pp_slots.prepare("a <dog> on a couch", scope_key="tab-s11-r3", profile_id="default", session_id="chat:112")
    await pp_slots.idle()

    # Turn 2: /suggest parses <cat> first; both attempts omit s1 -> degraded entry written WITHOUT _failed!
    await pp_suggest.suggest("a <cat> on a couch", scope_key="tab-s11-r3", profile_id="default", session_id="chat:112")
    e2 = await pp_slots.prepare("a <cat> on a couch", scope_key="tab-s11-r3", profile_id="default", session_id="chat:112", start=False)
    assert e2["slots"][0]["label"] == "cat"
    assert e2["slots"][0].get("degraded") is True

    # Turn 3: prepare(start=True) must trigger a retry even though _failed was never set!
    e3_start = await pp_slots.prepare("a <cat> on a couch", scope_key="tab-s11-r3", profile_id="default", session_id="chat:112", start=True)
    assert e3_start["working"] is True
    await pp_slots.idle()
    e3 = await pp_slots.prepare("a <cat> on a couch", scope_key="tab-s11-r3", profile_id="default", session_id="chat:112", start=False)
    assert e3["slots"][0]["label"] == "cat"
    assert not e3["slots"][0].get("degraded")
    assert len(calls) == 4


def test_r3_s12_inherited_modes_preserves_modes_across_adjacent_slot_edits():
    """S12 (R3): _inherited_modes uses the same adjacent-edit matcher as _assign_stable_ids,
    preserving explicit slot modes across `<dog><jacket>` -> `<young dog><leather jacket>`."""
    st = unified_parse.ParseState()
    p1 = pp_slots.parse("a <dog><jacket> in rain")
    sids1, lids1, _, _, _ = unified_parse._assign_stable_ids(st, p1, {1: "one", 2: "kind"})
    st.has_parsed = True
    st.last_parsed = p1
    st.slot_ids = dict(sids1)
    st.list_ids = dict(lids1)
    st.slot_words = {sids1[1]: "dog", sids1[2]: "jacket"}
    st.slot_modes = {sids1[1]: "one", sids1[2]: "kind"}

    p2 = pp_slots.parse("a <young dog><leather jacket> in rain")
    inherited = unified_parse._inherited_modes(st, p2)
    assert inherited == {1: "one", 2: "kind"}


@pytest.mark.asyncio
async def test_r3_s13_retry_invalid_ages_never_erase_valid_first_pass_ages(monkeypatch):
    """S13 (R3): If Attempt 1 echoes invalid ages ('unknown') while fixing s2, validated
    Attempt 0 ages (`anyone: child`, `s1: child`) remain intact."""
    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:1313"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        if len(calls) == 1:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "person",
                        "label": "child",
                        "names": "kind",
                        "person": {"noun": "child", "presentation": "", "stated": {}},
                        "lead": "a",
                    },
                    "s2": {
                        "kind": "free",
                        "label": "adult",
                        "names": "bogus_names_value",
                    },
                },
                "lists": {},
                "ages": {"anyone": "child", "slots": {"s1": "child"}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
            })
        # Attempt 1 fixes s2 and supplies valid s2 age, but echoes invalid 'unknown' for anyone & s1!
        return json.dumps({
            "slots": {
                "s2": {
                    "kind": "person",
                    "label": "parent",
                    "names": "kind",
                    "person": {"noun": "parent", "presentation": "", "stated": {}},
                    "lead": "with a",
                }
            },
            "ages": {"anyone": "unknown", "slots": {"s1": "unknown", "s2": "adult"}},
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:1313")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:1313")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    res = await unified_parse.ensure_parsed(
        "tab-s13", "a <child> with a <parent>", profile_id="default", session_id="chat:1313",
    )
    assert res["ok"] is True
    assert len(calls) == 2
    st = fluent_session.parse_state("tab-s13", profile_id="default", session_id="chat:1313")
    assert st.ages_anyone == "child"
    assert st.ages_slots.get("s1") == "child"
    assert st.ages_slots.get("s2") == "adult"


@pytest.mark.asyncio
async def test_r4_s6_plain_prompt_removing_last_image_clears_remembered_count(monkeypatch):
    """S6 (R4): Removing the last image on a plain prompt via prepare(..., input_image_count=0)
    clears the session's remembered image count so a subsequent /suggest does NOT ask for the removed image."""
    from input_roles import CHANGE
    from prompt_programs import program as pp_program

    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:640"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:640"

    async def fake_model_fp(_project_id=None):
        return "claude-sonnet-4"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        if len(calls) == 1:
            return json.dumps({
                "slots": {},
                "lists": {},
                "ages": {"anyone": "none", "slots": {}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
                "input_roles": [{"image": 1, "role": CHANGE, "gives": "base photo"}],
            })
        return "{}"

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:640")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:640")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
    monkeypatch.setattr(pp_program, "model_fingerprint", fake_model_fp)

    # 1. Plain prompt with 1 attached image
    await pp_slots.prepare("make the sky golden", scope_key="tab-s6-r4", profile_id="default", session_id="chat:640", input_image_count=1)
    await pp_slots.idle()
    assert len(calls) == 1
    assert "1 input image" in calls[0]

    # 2. User removes the last image on a plain prompt
    await pp_slots.prepare("make the sky golden", scope_key="tab-s6-r4", profile_id="default", session_id="chat:640", input_image_count=0)
    await pp_slots.idle()

    # 3. Subsequent suggest on an edited plain prompt must NOT ask for input_roles!
    await pp_suggest.suggest("make the sky crimson", scope_key="tab-s6-r4", profile_id="default", session_id="chat:640", model="claude-sonnet-4")
    assert len(calls) == 2
    assert "input_roles" not in calls[1]
    assert "input image" not in calls[1]


@pytest.mark.asyncio
async def test_r4_s14_cached_prepare_does_not_leak_pending_metadata_to_later_suggest(monkeypatch):
    """S14 (R4): Preparing A twice with 0 images, preparing B with 1 image, then suggesting A
    must see the current count (1 image), NOT a stale pending 0 left behind by the cached prepare of A."""
    from input_roles import CHANGE

    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:1414"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        if len(calls) == 1:
            return json.dumps({
                "slots": {"s1": {"kind": "free", "label": "dog", "names": "kind", "free": {"category": "dog", "lists": []}, "lead": "a"}},
                "lists": {},
                "ages": {"anyone": "none", "slots": {}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
            })
        return json.dumps({
            "input_roles": [{"image": 1, "role": CHANGE, "gives": "base photo"}],
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:1414")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:1414")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    # Prepare A twice with 0 images (second call is a cache hit!)
    await unified_parse.ensure_parsed("tab-s14", "a <dog> in snow", profile_id="default", session_id="chat:1414", input_image_count=0)
    await unified_parse.ensure_parsed("tab-s14", "a <dog> in snow", profile_id="default", session_id="chat:1414", input_image_count=0)
    assert len(calls) == 1

    # Prepare B with 1 image
    await unified_parse.ensure_parsed("tab-s14", "a <dog> in rain", profile_id="default", session_id="chat:1414", input_image_count=1)
    assert len(calls) == 2
    assert "1 input image" in calls[1]

    # Suggest A again -> must inherit current count (1 image), NOT stale pending 0!
    await unified_parse.ensure_parsed("tab-s14", "a <dog> in snow", profile_id="default", session_id="chat:1414", for_suggest=True)
    assert len(calls) == 3
    assert "1 input image" in calls[2]


@pytest.mark.asyncio
async def test_r4_s15_older_plain_prepare_does_not_overwrite_newer_image_count_after_model_lookup(monkeypatch):
    """S15 (R4): If an older 2-image plain prepare pauses at model_fingerprint while a newer
    1-image plain prepare completes, resuming the older prepare must NOT run or remember 2 images."""
    from input_roles import CHANGE
    from prompt_programs import program as pp_program

    calls: List[str] = []
    first_lookup_started = asyncio.Event()
    release_first_lookup = asyncio.Event()
    lookup_count = 0

    async def fake_live_session_id(*a, **kw):
        return "chat:1515"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        return sid == "chat:1515"

    async def fake_model_fp(_project_id=None):
        nonlocal lookup_count
        lookup_count += 1
        if lookup_count == 1:
            first_lookup_started.set()
            await release_first_lookup.wait()
        return "claude-sonnet-4"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        return json.dumps({
            "slots": {},
            "lists": {},
            "ages": {"anyone": "none", "slots": {}},
            "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                        "face_described": False, "light_stated": False, "setting_stated": False,
                        "setting_after": "", "time_stated": False},
            "input_roles": [{"image": 1, "role": CHANGE, "gives": "only photo"}],
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:1515")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:1515")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
    monkeypatch.setattr(pp_program, "model_fingerprint", fake_model_fp)

    # Start older 2-image plain prepare; it pauses inside model_fingerprint
    t_old = asyncio.create_task(
        pp_slots.prepare("make it bright", scope_key="tab-s15", profile_id="default", session_id="chat:1515", input_image_count=2)
    )
    await first_lookup_started.wait()

    # Newer 1-image plain prepare completes while older is paused
    await pp_slots.prepare("make it bright", scope_key="tab-s15", profile_id="default", session_id="chat:1515", input_image_count=1)
    await pp_slots.idle()
    assert len(calls) == 1
    assert "1 input image" in calls[0]

    # Resume older 2-image prepare -> must abort cleanly without calling parent or remembering 2
    release_first_lookup.set()
    await t_old
    await pp_slots.idle()

    assert len(calls) == 1, f"Stale 2-image prepare must not send a parent turn, got {len(calls)}"
    st = fluent_session.parse_state("tab-s15", profile_id="default", session_id="chat:1515")
    assert st.last_input_image_count == 1


@pytest.mark.asyncio
async def test_r4_s16_retry_keeps_strict_validation_for_already_validated_slots(monkeypatch):
    """S16 (R4): Attempt 1 keeps strict validation for slots that passed Attempt 0, so echoing
    an invalid category for s1 while fixing s2 does NOT overwrite s1's valid 'dog' category."""
    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:1616"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        if len(calls) == 1:
            return json.dumps({
                "slots": {
                    "s1": {
                        "kind": "free",
                        "label": "dog",
                        "names": "kind",
                        "category": "dog",
                        "free": {"about": "a dog", "lists": []},
                        "lead": "a",
                    },
                    "s2": {
                        "kind": "free",
                        "label": "coat",
                        "names": "invalid_names_value",
                    },
                },
                "lists": {},
                "ages": {"anyone": "none", "slots": {}},
                "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                            "face_described": False, "light_stated": False, "setting_stated": False,
                            "setting_after": "", "time_stated": False},
            })
        # Attempt 1 fixes s2, but echoes s1 with an invalid category ("canine" is not a span in "golden dog")!
        return json.dumps({
            "slots": {
                "s1": {
                    "kind": "free",
                    "label": "dog",
                    "names": "kind",
                    "category": "canine",
                    "free": {"about": "a dog", "lists": []},
                    "lead": "a",
                },
                "s2": {
                    "kind": "free",
                    "label": "coat",
                    "names": "kind",
                    "category": "coat",
                    "free": {"about": "a coat", "lists": []},
                    "lead": "in a",
                },
            }
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:1616")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:1616")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    res = await unified_parse.ensure_parsed(
        "tab-s16", "a <golden dog> in a <red coat>", profile_id="default", session_id="chat:1616",
    )
    assert res["ok"] is True
    assert len(calls) == 2
    st = fluent_session.parse_state("tab-s16", profile_id="default", session_id="chat:1616")
    assert st.readings["s1"]["category"] == "dog", f"Expected s1 category 'dog' preserved, got {st.readings['s1']}"
    assert st.readings["s2"]["category"] == "coat"


@pytest.mark.asyncio
async def test_r5_s17_identical_plain_prepares_adopt_active_role_task(monkeypatch):
    """S17 (R5): If two identical plain prepares overlap while the first is awaiting is_session_live,
    the second adopts the active role task so it completes instead of both exiting with zero parses."""
    from input_roles import CHANGE, InputRole
    from prompt_programs import program as pp_program

    calls: List[str] = []
    liveness_entered = asyncio.Event()
    release_liveness = asyncio.Event()
    liveness_calls = 0

    async def fake_live_session_id(*a, **kw):
        return "chat:1717"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        nonlocal liveness_calls
        liveness_calls += 1
        # Pause the first background _go()'s liveness check (call #2 after prepare's own check)
        if liveness_calls == 2:
            liveness_entered.set()
            await release_liveness.wait()
        return sid == "chat:1717"

    async def fake_model_fp(_project_id=None):
        return "claude-sonnet-4"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        return json.dumps({
            "slots": {},
            "lists": {},
            "ages": {"anyone": "none", "slots": {}},
            "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                        "face_described": False, "light_stated": False, "setting_stated": False,
                        "setting_after": "", "time_stated": False},
            "input_roles": [{"image": 1, "role": CHANGE, "gives": "base photo"}],
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:1717")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:1717")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
    monkeypatch.setattr(pp_program, "model_fingerprint", fake_model_fp)

    # First plain prepare spawns _go(), which pauses in is_session_live
    await pp_slots.prepare("enhance lighting", scope_key="tab-s17", profile_id="default", session_id="chat:1717", input_image_count=1)
    await liveness_entered.wait()

    # Identical second plain prepare dedupes onto _role_tasks[key] and adopts it
    await pp_slots.prepare("enhance lighting", scope_key="tab-s17", profile_id="default", session_id="chat:1717", input_image_count=1)
    release_liveness.set()
    await pp_slots.idle()

    assert len(calls) == 1, f"Expected 1 role parse after adoption, got {len(calls)}"
    assert fluent_session.get_input_roles("tab-s17", "enhance lighting", 1, profile_id="default", session_id="chat:1717") == [
        InputRole(image=1, role=CHANGE, gives="base photo"),
    ]


@pytest.mark.asyncio
async def test_r5_s18_retained_slot_flight_does_not_restore_removed_image_count(tmp_path, monkeypatch):
    """S18 (R5): When an older 1-image slotted prepare pauses at its background liveness check
    while a newer 0-image prepare retains the flight, resuming the flight uses count=0 and
    never restores last_input_image_count back to 1."""
    from prompt_programs import program as pp_program

    calls: List[str] = []
    bg_liveness_entered = asyncio.Event()
    release_bg_liveness = asyncio.Event()
    live_checks = 0

    async def fake_live_session_id(*a, **kw):
        return "chat:1818"

    async def fake_is_session_live(_s, sid, *, profile_id=None):
        nonlocal live_checks
        live_checks += 1
        # Call 1 is prepare #1's upfront check; call 2 is _unified_parse_job's liveness check.
        if live_checks == 2:
            bg_liveness_entered.set()
            await release_bg_liveness.wait()
        return sid == "chat:1818"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        return json.dumps({
            "slots": {
                "s1": {
                    "kind": "free",
                    "label": "dog",
                    "names": "kind",
                    "free": {"about": "dog", "lists": []},
                    "lead": "a",
                }
            },
            "lists": {},
            "ages": {"anyone": "none", "slots": {}},
            "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                        "face_described": False, "light_stated": False, "setting_stated": False,
                        "setting_after": "", "time_stated": False},
        })

    store = ProgramStore(tmp_path / "programs")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: store)
    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live", fake_is_session_live)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:1818")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:1818")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    # 1. Start 1-image slotted prepare; its background job pauses at _is_prompt_session_live
    await pp_slots.prepare("a <dog> on a rug", scope_key="tab-s18", profile_id="default", session_id="chat:1818", input_image_count=1)
    await bg_liveness_entered.wait()

    # 2. Newer prepare removes the last image (count=0) and retains the flight
    await pp_slots.prepare("a <dog> on a rug", scope_key="tab-s18", profile_id="default", session_id="chat:1818", input_image_count=0)

    # 3. Release background flight -> must run with count=0 and leave last_input_image_count == 0
    release_bg_liveness.set()
    await pp_slots.idle()

    assert len(calls) == 1
    assert "input_roles" not in calls[0]
    st = fluent_session.parse_state("tab-s18", profile_id="default", session_id="chat:1818")
    assert st.last_input_image_count == 0


@pytest.mark.asyncio
async def test_r5_s19_canceling_suggest_owner_preserves_pending_prepare_metadata_for_shielded_parse(monkeypatch):
    """S19 (R5): When a queued suggestion owns the shielded parse task and a prepare joins it,
    canceling the suggestion must NOT clear the waiting prepare's pending_modes/pending_img_count
    before the shared task acquires parse_lock."""
    from input_roles import CHANGE, InputRole

    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:1919"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        return json.dumps({
            "slots": {
                "s1": {
                    "kind": "free",
                    "label": "dog",
                    "names": "one",
                    "free": {"about": "dog", "lists": []},
                    "lead": "a",
                }
            },
            "lists": {},
            "ages": {"anyone": "none", "slots": {}},
            "input_roles": [{"image": 1, "role": CHANGE, "gives": "base photo"}],
            "suggest": {"phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                        "face_described": False, "light_stated": False, "setting_stated": False,
                        "setting_after": "", "time_stated": False},
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:1919")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:1919")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    st = fluent_session.parse_state("tab-s19", profile_id="default", session_id="chat:1919")

    # Hold parse_lock so suggest queues behind it, prepare joins, and suggest gets canceled before lock release!
    async with st.parse_lock:
        t_suggest = asyncio.create_task(
            unified_parse.ensure_parsed(
                "tab-s19", "a <dog> in snow", profile_id="default", session_id="chat:1919",
                for_suggest=True,
            )
        )
        await asyncio.sleep(0)  # suggest creates shielded task and waits on parse_lock

        t_prepare = asyncio.create_task(
            unified_parse.ensure_parsed(
                "tab-s19", "a <dog> in snow", profile_id="default", session_id="chat:1919",
                modes={1: "one"}, input_image_count=1,
            )
        )
        await asyncio.sleep(0)  # prepare records pending_modes/pending_img_count and joins shielded task

        # Cancel the suggestion owner while parse_lock is STILL held!
        t_suggest.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_suggest

    # Now parse_lock is released -> shielded task runs and must absorb prepare's modes & image count in ONE turn!
    res = await t_prepare
    assert res["ok"] is True
    assert len(calls) == 1, f"Expected 1 coalesced parent turn after suggest cancel, got {len(calls)}"
    assert "1 input image" in calls[0]
    assert st.slot_modes.get("s1") == "one"
    assert fluent_session.get_input_roles("tab-s19", "a <dog> in snow", 1, profile_id="default", session_id="chat:1919") == [
        InputRole(image=1, role=CHANGE, gives="base photo"),
    ]
    assert not st.pending_modes
    assert not st.pending_img_count


def test_delta_parse_prompt_includes_slot_shape_reminder():
    """Turn 2+ delta prompts include a concise reminder of top-level + sibling nested slot shape."""
    p = pp_slots.parse("a <cat> in <indoor setting> doing <activity>")
    slot_ids = {1: "s1", 2: "s2", 3: "s3"}
    prompt = unified_parse.build_delta_parse_prompt(
        "a ⟨s1: tiger⟩ in ⟨s2: setting⟩ doing ⟨s3: activity⟩",
        "a ⟨s1: cat⟩ in ⟨s2: indoor setting⟩ doing ⟨s3: activity⟩",
        new_ids=[],
        edited_ids=["s1", "s2"],
        mode_changed_ids=[],
        slot_ids=slot_ids,
        modes={},
        parsed=p,
    )
    assert 'sibling nested object named after `"kind"`' in prompt
    assert '"animal": {...}' in prompt
    assert '"free": {"about": "...", "lists": []}' in prompt
    assert '"life_stage"' in prompt


def test_system_prompt_and_turn1_have_no_contradictory_schema_examples():
    """System prompt worked examples must use exact ParsedPrompt map/stable-ID shape (not legacy arrays),
    Turn 1 must not include the literal '<kind_id>' key trap, and fluent parent kind must declare temperature=0.2."""
    from agent_runtime import scoped

    unified_parse._cached_system_prompt = ("", "")
    sp = unified_parse.unified_system_prompt()
    assert '"slots": [' not in sp
    assert '"clothes_part": 2' not in sp
    assert '"clothes_part": "s2"' in sp
    assert '"l1": "Season"' in sp
    assert '⟨s1: elderly African man⟩' in sp
    assert '{l1: summer|autumn}' in sp
    assert '"free": {"about": "...", "lists": []}' in sp

    examples_section = sp.split("### Worked Kind Examples")[1].split("\n\n---\n\n")[0]
    example_blocks = [json.loads(m.group(1)) for m in unified_parse._FENCED_JSON.finditer(examples_section)]
    assert len(example_blocks) >= 4
    for ex in example_blocks:
        assert isinstance(ex["slots"], dict)
        assert isinstance(ex["lists"], dict)
        for sid, slot_obj in ex["slots"].items():
            assert sid.startswith("s")
            assert "n" not in slot_obj

    p = pp_slots.parse("a <cat> in <indoor setting>")
    t1 = unified_parse.build_initial_parse_prompt(
        "a <cat> in <indoor setting>",
        "a ⟨s1: cat⟩ in ⟨s2: indoor setting⟩",
        {1: "s1", 2: "s2"},
        {},
        {},
        p,
    )
    assert "<kind_id>" not in t1
    assert '"animal": {' in t1
    assert '"free": {' in t1

    fluent_kind = scoped.kind("fluent")
    assert fluent_kind is not None
    assert fluent_kind.temperature == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_live_session_id_rotates_orphaned_pre_restart_chat(monkeypatch):
    """If live_session_id(create=True) encounters an unobserved DB chat with prior turns
    (e.g. after a backend restart), it ends that orphaned chat and opens a clean replacement."""
    from agent_runtime import scoped

    opened = [63, 64]
    ended: List[int] = []
    current_chat = {"id": 63}

    async def fake_open_chat(pid, kind_name, scope_key, project_id=None):
        cid = opened.pop(0) if opened else current_chat["id"]
        current_chat["id"] = cid
        return cid

    async def fake_chat_for(pid, kind_name, scope_key):
        return current_chat["id"]

    async def fake_end(pid, chat_id):
        ended.append(chat_id)
        current_chat["id"] = None

    async def fake_has_prior(pid, chat_id):
        return chat_id == 63

    monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
    monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(scoped, "end", fake_end)
    monkeypatch.setattr(fluent_session, "_chat_has_prior_turns", fake_has_prior)

    sid = await fluent_session.live_session_id("tab-orphan-restart", profile_id="default", create=True)
    assert sid == "chat:64"
    assert ended == [63]


@pytest.mark.asyncio
async def test_inverted_slot_nesting_and_flat_free_retry_recover_without_degrading(monkeypatch):
    """Local models that invert slot nesting or emit flat free slots recover instead of degrading."""
    calls: List[str] = []

    async def fake_live_session_id(*a, **kw):
        return "chat:2020"

    async def fake_ask_parent(_scope, messages, **kw):
        calls.append(messages[-1]["content"])
        if len(calls) == 1:
            # Attempt 0: s1 is inverted animal with valid noun/vary; s2 is flat free missing free object
            return json.dumps({
                "slots": {
                    "s1": {
                        "animal": {
                            "kind": "animal",
                            "label": "cat",
                            "names": "animal",
                            "category": "",
                            "lead": "a ",
                            "wider_kind": "feline",
                            "noun": "cat",
                            "vary": ["life_stage"],
                            "type": "",
                            "breed": "",
                            "stated": {},
                        }
                    },
                    "s2": {
                        "kind": "free",
                        "label": "indoor setting",
                        "names": "free",
                        "category": "setting",
                        "lead": "",
                        "wider_kind": "environment",
                    },
                },
                "lists": {},
                "ages": {"anyone": "none", "slots": {}},
                "suggest": {
                    "phrases": [], "medium": "photo", "camera_stated": False, "people": [],
                    "face_described": False, "light_stated": False, "setting_stated": False,
                    "setting_after": "", "time_stated": False,
                },
            })
        # Attempt 1: model STILL omits nested "free" object -> non-strict fallback rescues it instead of degrading!
        return json.dumps({
            "slots": {
                "s2": {
                    "free": {
                        "kind": "free",
                        "label": "indoor setting",
                        "names": "free",
                        "category": "setting",
                        "lead": "",
                        "wider_kind": "environment",
                    }
                }
            }
        })

    monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)
    monkeypatch.setattr(fluent_session, "is_session_live_sync", lambda _s, sid, profile_id=None: sid == "chat:2020")
    monkeypatch.setattr(fluent_session, "_is_session_current_sync", lambda _p, _s, sid: sid == "chat:2020")
    monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

    res = await unified_parse.ensure_parsed(
        "tab-shape-fix", "a <cat> in <indoor setting>", profile_id="default", session_id="chat:2020",
    )
    assert res["ok"] is True
    assert len(calls) == 2
    # Retry prompt must show the concrete sibling nested JSON shape example.
    assert "sibling nested object named after" in calls[1]
    assert '"animal": {"noun": "cat"' in calls[1]
    st = fluent_session.parse_state("tab-shape-fix", profile_id="default", session_id="chat:2020")
    assert st.readings["s1"]["kind"] == "animal"
    assert not st.readings["s1"].get("degraded")
    assert st.slot_wider_kinds.get("s1") == "feline"
    assert st.readings["s2"]["kind"] == "free"
    assert not st.readings["s2"].get("degraded")
    assert st.readings["s2"]["free"]["about"] == "indoor setting"


@pytest.mark.asyncio
async def test_model_switch_rotates_fluent_session_instead_of_porting_history(monkeypatch):
    """Switching the Fast model (e.g. local -> claude) must end the old Fluent chat, clear
    in-memory ParseState, and open a clean replacement chat rather than reusing the old session."""
    current_model = {"id": "local|local-1|http://spark:8000|qwen4"}
    live_chat = {"id": None}
    next_id = {"n": 500}
    ended_chats: List[int] = []

    async def fake_open(pid, kind, scope_key, project_id=None):
        if live_chat["id"] is None:
            next_id["n"] += 1
            live_chat["id"] = next_id["n"]
        return live_chat["id"]

    async def fake_chat_for(pid, kind, scope_key):
        return live_chat["id"]

    async def fake_end(pid, chat_id):
        ended_chats.append(chat_id)
        if live_chat["id"] == chat_id:
            live_chat["id"] = None
        return True

    async def fake_model_id(pid, project_id):
        return current_model["id"]

    async def fake_has_prior_turns(pid, chat_id):
        return False

    monkeypatch.setattr(scoped, "open_chat", fake_open)
    monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(scoped, "end", fake_end)
    monkeypatch.setattr(fluent_session, "_current_model_identity", fake_model_id)
    monkeypatch.setattr(fluent_session, "_chat_has_prior_turns", fake_has_prior_turns)

    sid1 = await fluent_session.live_session_id("tab-switch", profile_id="default", create=True)
    assert sid1 == "chat:501"
    st1 = fluent_session.parse_state("tab-switch", profile_id="default", session_id=sid1)
    st1.has_parsed = True
    st1.readings["s1"] = {"kind": "animal"}

    # Switch Fast model from local -> claude: live_session_id(create=True) must rotate cleanly.
    current_model["id"] = "claude|claude-plan|plan://claude|claude-haiku-5-5"
    sid2 = await fluent_session.live_session_id("tab-switch", profile_id="default", create=True)
    assert sid2 == "chat:502"
    assert ended_chats == [501]
    assert not fluent_session.is_session_live_sync("tab-switch", sid1, profile_id="default")
    st2 = fluent_session.parse_state("tab-switch", profile_id="default", session_id=sid2)
    assert st2.has_parsed is False
    assert st2.readings == {}


@pytest.mark.asyncio
async def test_ask_parent_rejects_turn_after_model_switch(monkeypatch):
    """An in-flight ask_parent bound to a previous model's session must raise StaleSessionError
    rather than sending a delta turn on the newly selected model."""
    current_model = {"id": "local|local-1|http://spark:8000|qwen4"}
    live_chat = {"id": 701}

    async def fake_open(pid, kind, scope_key, project_id=None):
        return live_chat["id"]

    async def fake_chat_for(pid, kind, scope_key):
        return live_chat["id"]

    async def fake_model_id(pid, project_id):
        return current_model["id"]

    async def fake_has_prior_turns(pid, chat_id):
        return False

    monkeypatch.setattr(scoped, "open_chat", fake_open)
    monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(fluent_session, "_current_model_identity", fake_model_id)
    monkeypatch.setattr(fluent_session, "_chat_has_prior_turns", fake_has_prior_turns)

    sid = await fluent_session.live_session_id("tab-stale-model", profile_id="default", create=True)
    assert sid == "chat:701"

    # Model changes underneath the live session before ask_parent runs.
    current_model["id"] = "claude|claude-plan|plan://claude|claude-haiku-5-5"
    with pytest.raises(fluent_session.StaleSessionError, match="model switched"):
        await fluent_session.ask_parent(
            "tab-stale-model",
            [{"role": "user", "content": "delta prompt"}],
            profile_id="default",
            expected_session_id=sid,
        )


@pytest.mark.asyncio
async def test_end_all_sessions_ends_active_scopes_and_broadcasts(monkeypatch):
    """end_all_sessions tears down active Fluent scopes and emits fluent_model_changed."""
    ended: List[str] = []
    broadcasts: List[tuple] = []

    async def fake_end_session(scope_key, *, profile_id=None):
        ended.append(scope_key)
        return True

    async def fake_broadcast(event, payload, **kw):
        broadcasts.append((event, payload, kw))

    from utils import websocket as ws_mod

    pid = "profile-end-all-isolated"
    monkeypatch.setitem(fluent_session._last_chat_id, (pid, "tab-a"), 801)
    monkeypatch.setitem(fluent_session._last_chat_id, (pid, "tab-b"), 802)
    monkeypatch.setattr(fluent_session, "end_session", fake_end_session)
    monkeypatch.setattr(ws_mod.ws_manager, "broadcast", fake_broadcast)

    result = await fluent_session.end_all_sessions(profile_id=pid, reason="agent_settings_updated")
    assert result == ["tab-a", "tab-b"]
    assert ended == ["tab-a", "tab-b"]
    assert broadcasts == [
        ("fluent_model_changed", {"profile_id": pid, "project_id": None, "reason": "agent_settings_updated"}, {"profile_id": pid}),
    ]


@pytest.mark.asyncio
async def test_model_rotation_after_prior_reset_does_not_deadlock(monkeypatch):
    """Sol S1: Model rotation after an earlier reset (when _fenced_chat_ids is non-empty)
    must open the replacement chat outside recovery_lock instead of self-deadlocking."""
    current_model = {"id": "local|local-1|http://spark:8000|qwen4"}
    next_id = {"val": 900}
    live: Dict[str, Optional[int]] = {}
    ended_chats: List[int] = []

    async def fake_open(pid, kind, scope_key, project_id=None):
        cid = live.get(scope_key)
        if cid is None:
            next_id["val"] += 1
            cid = next_id["val"]
            live[scope_key] = cid
        return cid

    async def fake_chat_for(pid, kind, scope_key):
        return live.get(scope_key)

    async def fake_end(pid, chat_id, *, timeout=5.0):
        ended_chats.append(chat_id)
        for k, v in list(live.items()):
            if v == chat_id:
                live[k] = None
        return True

    async def fake_model_id(pid, project_id):
        return current_model["id"]

    async def fake_has_prior_turns(pid, chat_id):
        return False

    monkeypatch.setattr(scoped, "open_chat", fake_open)
    monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(scoped, "end", fake_end)
    monkeypatch.setattr(fluent_session, "_current_model_identity", fake_model_id)
    monkeypatch.setattr(fluent_session, "_chat_has_prior_turns", fake_has_prior_turns)

    # 1. Open chat:901, then explicitly reset it -> 901 is now fenced on this scope.
    sid1 = await fluent_session.live_session_id("tab-rot-fence", profile_id="default", create=True)
    assert sid1 == "chat:901"
    await fluent_session.end_session("tab-rot-fence", profile_id="default")

    # 2. Open fresh chat:902 under model A.
    sid2 = await fluent_session.live_session_id("tab-rot-fence", profile_id="default", create=True)
    assert sid2 == "chat:902"

    # 3. Switch to model B while 901 is still in _fenced_chat_ids[key] -> must rotate cleanly without deadlock.
    current_model["id"] = "claude|claude-plan|plan://claude|claude-haiku-5-5"
    sid3 = await asyncio.wait_for(
        fluent_session.live_session_id("tab-rot-fence", profile_id="default", create=True),
        timeout=2.0,
    )
    assert sid3 == "chat:903"
    assert ended_chats == [901, 902]


@pytest.mark.asyncio
async def test_model_rotation_still_running_fences_old_chat_and_preserves_binding(monkeypatch):
    """Sol S2: If scoped.end raises StillRunning during model rotation, the old chat must
    be fenced, keep its original model binding, and NOT be returned or rebound to the new model."""
    current_model = {"id": "local|local-1|http://spark:8000|qwen4"}
    live: Dict[str, Optional[int]] = {}
    still_busy = {"value": True}
    next_id = {"val": 950}

    async def fake_open(pid, kind, scope_key, project_id=None):
        cid = live.get(scope_key)
        if cid is None:
            next_id["val"] += 1
            cid = next_id["val"]
            live[scope_key] = cid
        return cid

    async def fake_chat_for(pid, kind, scope_key):
        return live.get(scope_key)

    async def fake_end(pid, chat_id, *, timeout=5.0):
        if still_busy["value"]:
            raise scoped.StillRunning()
        for k, v in list(live.items()):
            if v == chat_id:
                live[k] = None
        return True

    async def fake_model_id(pid, project_id):
        return current_model["id"]

    async def fake_has_prior_turns(pid, chat_id):
        return False

    monkeypatch.setattr(scoped, "open_chat", fake_open)
    monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(scoped, "end", fake_end)
    monkeypatch.setattr(fluent_session, "_current_model_identity", fake_model_id)
    monkeypatch.setattr(fluent_session, "_chat_has_prior_turns", fake_has_prior_turns)

    sid1 = await fluent_session.live_session_id("tab-still-running", profile_id="default", create=True)
    assert sid1 == "chat:951"

    # Switch model while old chat refuses teardown with StillRunning.
    current_model["id"] = "claude|claude-plan|plan://claude|claude-haiku-5-5"
    sid_busy = await fluent_session.live_session_id("tab-still-running", profile_id="default", create=True)
    assert sid_busy.startswith("none:")
    # Original binding must still be model A (never overwritten with model B).
    assert fluent_session._session_model_id[("default", "tab-still-running", 951)] == (
        "local|local-1|http://spark:8000|qwen4"
    )
    # A second attempt while still busy must also refuse to return chat:951.
    sid_busy2 = await fluent_session.live_session_id("tab-still-running", profile_id="default", create=True)
    assert sid_busy2.startswith("none:")

    # Once teardown can succeed, the fenced chat is ended and a fresh replacement opens on model B.
    still_busy["value"] = False
    sid_recovered = await fluent_session.live_session_id("tab-still-running", profile_id="default", create=True)
    assert sid_recovered == "chat:952"
    assert fluent_session._session_model_id[("default", "tab-still-running", 952)] == (
        "claude|claude-plan|plan://claude|claude-haiku-5-5"
    )


@pytest.mark.asyncio
async def test_cache_only_lookup_after_restart_does_not_skip_prior_turn_rotation(monkeypatch):
    """Sol S4: A read-only live_session_id(create=False) call after restart must not mark
    a persisted chat as model-verified, so the next create=True still rotates prior-turn history."""
    live: Dict[str, Optional[int]] = {"tab-restart": 980}
    next_id = {"val": 980}
    ended_chats: List[int] = []
    prior_turns_chats = {980}

    async def fake_open(pid, kind, scope_key, project_id=None):
        cid = live.get(scope_key)
        if cid is None:
            next_id["val"] += 1
            cid = next_id["val"]
            live[scope_key] = cid
        return cid

    async def fake_chat_for(pid, kind, scope_key):
        return live.get(scope_key)

    async def fake_end(pid, chat_id, *, timeout=5.0):
        ended_chats.append(chat_id)
        for k, v in list(live.items()):
            if v == chat_id:
                live[k] = None
        return True

    async def fake_model_id(pid, project_id):
        return "claude|claude-plan|plan://claude|claude-haiku-5-5"

    async def fake_has_prior_turns(pid, chat_id):
        return chat_id in prior_turns_chats

    monkeypatch.setattr(scoped, "open_chat", fake_open)
    monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(scoped, "end", fake_end)
    monkeypatch.setattr(fluent_session, "_current_model_identity", fake_model_id)
    monkeypatch.setattr(fluent_session, "_chat_has_prior_turns", fake_has_prior_turns)

    # Read-only lookup immediately after backend restart observes chat:980.
    read_sid = await fluent_session.live_session_id("tab-restart", profile_id="default", create=False)
    assert read_sid == "chat:980"

    # Next prepare (create=True) must still see that chat:980 has unverified prior turns and rotate it!
    prep_sid = await fluent_session.live_session_id("tab-restart", profile_id="default", create=True)
    assert prep_sid == "chat:981"
    assert ended_chats == [980]


@pytest.mark.asyncio
async def test_model_rotation_aborts_before_opening_replacement_if_explicit_reset_occurred(monkeypatch):
    """Sol S9: If an explicit end_session finishes while model rotation is tearing down the old chat,
    rotation must detect the bumped teardown epoch BEFORE calling _open_unfenced_chat so no leaked
    replacement live chat is created."""
    current_model = {"id": "local|local-1|http://spark:8000|qwen4"}
    live: Dict[str, Optional[int]] = {}
    next_id = {"val": 990}
    open_calls: List[int] = []
    end_started = asyncio.Event()
    allow_end_finish = asyncio.Event()

    async def fake_open(pid, kind, scope_key, project_id=None):
        cid = live.get(scope_key)
        if cid is None:
            next_id["val"] += 1
            cid = next_id["val"]
            live[scope_key] = cid
            open_calls.append(cid)
        return cid

    async def fake_chat_for(pid, kind, scope_key):
        return live.get(scope_key)

    async def fake_end(pid, chat_id, *, timeout=5.0):
        if chat_id == 991:
            end_started.set()
            await allow_end_finish.wait()
        for k, v in list(live.items()):
            if v == chat_id:
                live[k] = None
        return True

    async def fake_end_key(pid, kind, scope_key, *, timeout=5.0):
        live[scope_key] = None
        return True

    async def fake_model_id(pid, project_id):
        return current_model["id"]

    async def fake_has_prior_turns(pid, chat_id):
        return False

    monkeypatch.setattr(scoped, "open_chat", fake_open)
    monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(scoped, "end", fake_end)
    monkeypatch.setattr(scoped, "end_key", fake_end_key)
    monkeypatch.setattr(fluent_session, "_current_model_identity", fake_model_id)
    monkeypatch.setattr(fluent_session, "_chat_has_prior_turns", fake_has_prior_turns)

    sid1 = await fluent_session.live_session_id("tab-rot-reset", profile_id="default", create=True)
    assert sid1 == "chat:991"
    assert open_calls == [991]

    # Switch model and kick off rotation; pause inside scoped.end(991).
    current_model["id"] = "claude|claude-plan|plan://claude|claude-haiku-5-5"
    rot_task = asyncio.create_task(
        fluent_session.live_session_id("tab-rot-reset", profile_id="default", create=True)
    )
    await end_started.wait()

    # An explicit user reset runs and finishes while rotation is mid-teardown.
    await fluent_session.end_session("tab-rot-reset", profile_id="default")
    allow_end_finish.set()

    sid_after = await asyncio.wait_for(rot_task, timeout=2.0)
    assert sid_after.startswith("none:")
    # Crucial: no replacement chat (992) was opened!
    assert open_calls == [991]
    assert (
        await fluent_session.live_session_id("tab-rot-reset", profile_id="default", create=False)
    ).startswith("none:")






@pytest.mark.asyncio
async def test_persistent_fork_streams_on_the_responses_api(monkeypatch):
    """An OpenAI key and the ChatGPT plan stream a persistent fork's turn (no whole-reply wait):
    the deltas arrive as the model writes, the reply joins the fork's thread, its usage is kept."""
    from agent_runtime import prompts as rt_prompts, seeding as rt_seeding

    pyd_chat = SimpleNamespace(
        id=34, project_id=None, scope_kind="fluent", scope_state=None, deleted_at=None, system_prompt="SYS",
    )
    pyd_route = SimpleNamespace(kind="pydantic_ai", role="tool_assistant", project_id=None, model_slug="m", effort="none")
    monkeypatch.setattr(rt_seeding, "history", lambda _db, _cid: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(rt_prompts, "system_prompt", lambda _db, c: asyncio.sleep(0, result=c.system_prompt))
    monkeypatch.setattr(forks, "_db", lambda _pid: _make_fork_stub_db(pyd_chat))
    monkeypatch.setattr(forks, "chat_route", lambda _db, _c: asyncio.sleep(0, result=pyd_route))

    streamed: List[str] = []

    async def fake_stream_text(config, messages, *, usage_out=None, emit_thinking_heartbeat=False, **kw):
        streamed.append(config.provider_kind)
        assert emit_thinking_heartbeat is True
        usage_out.update({"prompt_tokens": 100, "completion_tokens": 9})
        yield '{"n": 1, '
        yield '"text": "streamed"}'

    async def no_whole(*a, **kw):
        raise AssertionError("asked for the whole reply")

    monkeypatch.setattr("llm.llm_stream_text", fake_stream_text)
    monkeypatch.setattr("llm.llm_completion", no_whole)
    for prov in ("chatgpt", "openai"):
        monkeypatch.setattr(
            "llm_resolver.get_effective_llm_config",
            lambda _r, _p=None, pk=prov: asyncio.sleep(0, result=SimpleNamespace(provider_kind=pk, get_model=lambda: "m")),
        )
        fstate: Dict[str, Any] = {}
        meta: Dict[str, Any] = {}
        got = [d async for d in forks.stream_persistent_fork(
            "default", 34, "Write", fork_state=fstate, meta_out=meta, allow_whole_fallback=False,
        )]
        assert got == ['{"n": 1, ', '"text": "streamed"}']
        assert fstate["pydantic_messages"][-1] == {"role": "assistant", "content": '{"n": 1, "text": "streamed"}'}
        assert meta["usage"] == {"prompt_tokens": 100, "completion_tokens": 9}
    assert streamed == ["chatgpt", "openai"]
