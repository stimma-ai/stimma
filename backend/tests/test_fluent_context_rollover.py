"""Focused unit tests for instantaneous, zero-LLM context-window rollover in Fluent sessions.

Covers:
1. Soft context budget rule ``min(int(model_context_window * 0.60), 128_000)`` across cloud (1M -> 128k),
   mid-size (200k -> 120k), default fallback (unknown -> 128k -> 76.8k), and smaller local models (32k -> 19.2k).
2. Parent session rollover on driver-reported usage tokens and on char/4 estimates, with zero LLM
   summarization calls and full Inspector visibility (ended session with ``rollover_reason`` + fresh live session).
3. Unified parse rollover (``unified_parse.ensure_parsed`` + ``slots.prepare``) switching cleanly from
   delta to fresh initial parse while preserving matching slot ``VariantStore`` pools intact.
4. Persistent slot writer fork rollover (``PoolWriter`` + ``stream_slot_fork``) on repeated "More" batches
   dropping the old fork handle, scheduling cleanup, and re-forking via ``fork_first_turn(..., have=...)``
   so already-written variants are preserved without repeating them.
5. Parent budget rollover forwarding vs explicit user ``end_session`` teardown for slot writer jobs.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional

import pytest

from agent_runtime import scoped
from prompt_programs import (
    context_budget,
    program as pp_program,
    session as fluent_session,
    slots as pp_slots,
    unified_parse,
    variants,
)
from prompt_programs.store import ProgramStore
from prompt_programs.variant_pools import Job, PoolWriter, VariantStore


@pytest.fixture(autouse=True)
def _clean_state():
    fluent_session.reset()
    pp_slots._waiters.clear()
    pp_slots._role_tasks.clear()
    pp_slots._reads.clear()
    pp_slots._failed.clear()
    pp_slots._changed.clear()
    pp_slots._scenes.clear()
    pp_slots._scope_reads.clear()
    pp_slots._scope_read_session.clear()
    pp_slots._scope_latest_key.clear()
    pp_slots._scope_latest_session.clear()
    yield
    fluent_session.reset()
    pp_slots._waiters.clear()
    pp_slots._role_tasks.clear()
    pp_slots._reads.clear()
    pp_slots._failed.clear()
    pp_slots._changed.clear()
    pp_slots._scenes.clear()
    pp_slots._scope_reads.clear()
    pp_slots._scope_read_session.clear()
    pp_slots._scope_latest_key.clear()
    pp_slots._scope_latest_session.clear()


# ---------------------------------------------------------------------------
# 1. Soft budget math & usage token extraction
# ---------------------------------------------------------------------------


def test_soft_context_budget_formula_and_defaults():
    # Cloud 1M model is strictly capped at 128_000 (never drifts toward 600k / 1M).
    assert context_budget.soft_context_budget(1_000_000) == 128_000
    assert context_budget.soft_context_budget(256_000) == 128_000
    # 60% of 200k = 120k (< 128k).
    assert context_budget.soft_context_budget(200_000) == 120_000
    # 60% of 128k = 76.8k.
    assert context_budget.soft_context_budget(128_000) == 76_800
    # Smaller local models: 32k -> 19.2k, 16k -> 9.6k, 8k -> 4.8k.
    assert context_budget.soft_context_budget(32_000) == 19_200
    assert context_budget.soft_context_budget(16_000) == 9_600
    assert context_budget.soft_context_budget(8_000) == 4_800
    # Unknown / invalid windows fall back to DEFAULT_CONTEXT_WINDOW (128k -> 76.8k).
    for bad in (None, 0, -5, True, "unknown"):
        assert context_budget.soft_context_budget(bad) == 76_800  # type: ignore[arg-type]


def test_extract_usage_tokens_handles_normalized_raw_and_missing():
    # TurnUsage.metadata() shape
    total, win = context_budget.extract_usage_tokens({
        "context_tokens": 12_000,
        "completion_tokens": 500,
        "context_window": 32_000,
    })
    assert total == 12_500
    assert win == 32_000

    # Raw provider usage shape with prompt cache tokens
    total2, win2 = context_budget.extract_usage_tokens({
        "input_tokens": 1_000,
        "cache_read_input_tokens": 9_000,
        "cache_creation_input_tokens": 500,
        "output_tokens": 250,
    })
    assert total2 == 10_750
    assert win2 is None

    # Missing prompt tokens returns (None, window) so callers fall back to char/4
    total3, win3 = context_budget.extract_usage_tokens({"context_window": 32_000})
    assert total3 is None
    assert win3 == 32_000


# ---------------------------------------------------------------------------
# 2. Parent rollover: 200k usage, 1M cloud 128k cap, 32k local char/4 estimate
# ---------------------------------------------------------------------------


def _install_fake_scoped_lifecycle(monkeypatch, *, start_chat_id: int = 100):
    """Patch ``scoped.open_chat``, ``chat_for``, ``end`` with a lightweight in-memory lifecycle."""
    state: Dict[str, Any] = {
        "next_id": start_chat_id,
        "live": {},  # (pid, scope_key) -> chat_id
        "ended": [],  # list of ended chat_ids
    }

    async def fake_open_chat(pid, kind, scope_key, *, project_id=None, caller_tools=None):
        key = (pid, scope_key)
        cid = state["live"].get(key)
        if cid is None:
            cid = state["next_id"]
            state["next_id"] += 1
            state["live"][key] = cid
        return cid

    async def fake_chat_for(pid, kind, scope_key):
        return state["live"].get((pid, scope_key))

    async def fake_end(pid, chat_id):
        state["ended"].append(chat_id)
        for k, v in list(state["live"].items()):
            if k[0] == pid and v == chat_id:
                del state["live"][k]
        return True

    async def fake_end_key(pid, kind, scope_key):
        cid = state["live"].pop((pid, scope_key), None)
        if cid is not None:
            state["ended"].append(cid)
            return True
        return False

    monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
    monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
    monkeypatch.setattr(scoped, "end", fake_end)
    monkeypatch.setattr(scoped, "end_key", fake_end_key)
    monkeypatch.setattr(
        "database_registry.get_database_registry",
        lambda: (_ for _ in ()).throw(RuntimeError("no db")),
    )
    return state


@pytest.mark.asyncio
async def test_parent_rollover_on_usage_and_inspector_visibility(monkeypatch):
    life = _install_fake_scoped_lifecycle(monkeypatch, start_chat_id=100)

    async def fake_window(**_kw):
        return 200_000, "provider"

    monkeypatch.setattr(context_budget, "resolve_context_window", fake_window)
    monkeypatch.setattr(context_budget, "resolve_context_window_sync", lambda **_kw: (200_000, "provider"))

    turn_calls: List[tuple[int, str]] = []

    async def fake_run_turn(pid, chat_id, text, *, timeout=120.0, **_kw):
        turn_calls.append((chat_id, text))
        if len(turn_calls) == 1:
            return scoped.TurnResult(
                chat_id=chat_id,
                text='{"ok": 1}',
                outcome="completed",
                driver="claude",
                model="claude-sonnet",
                usage={
                    "context_tokens": 119_500,
                    "completion_tokens": 400,
                    "context_window": 200_000,
                },
            )
        return scoped.TurnResult(
            chat_id=chat_id,
            text='{"ok": 2}',
            outcome="completed",
            driver="claude",
            model="claude-sonnet",
            usage={
                "context_tokens": 2_400,
                "completion_tokens": 150,
                "context_window": 200_000,
            },
        )

    monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

    r1 = await fluent_session.ask_parent(
        "tab-usage", [{"role": "user", "content": "turn one"}], profile_id="default",
    )
    assert r1 == '{"ok": 1}'
    assert turn_calls[0][0] == 100
    assert life["ended"] == []

    # Turn 2 adds >100 tokens -> 119_900 + incoming > 120_000 (60% of 200k) -> instant rollover!
    r2 = await fluent_session.ask_parent(
        "tab-usage",
        [{"role": "user", "content": "turn two " + ("x" * 600)}],
        profile_id="default",
    )
    assert r2 == '{"ok": 2}'
    # Zero LLM summarization calls: exactly 2 turns total.
    assert len(turn_calls) == 2
    assert turn_calls[1][0] == 101
    assert life["ended"] == [100]

    # Inspector shows retired parent as ended with rollover_reason + fresh live parent.
    insp = await fluent_session.inspect_scope("tab-usage", profile_id="default")
    assert insp["live_chat_id"] == 101
    by_cid = {s["chat_id"]: s for s in insp["sessions"]}
    assert 100 in by_cid and 101 in by_cid

    old_s = by_cid[100]
    assert old_s["status"] == "ended"
    assert old_s["context_tokens"] == 119_900
    assert old_s["context_budget"] == 120_000
    assert old_s["context_window"] == 200_000
    assert old_s["context_tokens_source"] == "usage"
    assert old_s["rolled_over_to_chat_id"] == 101
    assert old_s["rollover_reason"] and "parent_context_budget_exceeded" in old_s["rollover_reason"]

    new_s = by_cid[101]
    assert new_s["status"] == "live"
    assert new_s["rolled_over_from_chat_id"] == 100
    assert new_s["rollover_reason"] is None
    assert new_s["context_tokens"] == 2_550
    assert new_s["context_budget"] == 120_000


@pytest.mark.asyncio
async def test_parent_rollover_cloud_1m_capped_at_128k(monkeypatch):
    life = _install_fake_scoped_lifecycle(monkeypatch, start_chat_id=200)

    async def fake_window(**_kw):
        return 1_000_000, "catalog"

    monkeypatch.setattr(context_budget, "resolve_context_window", fake_window)
    monkeypatch.setattr(context_budget, "resolve_context_window_sync", lambda **_kw: (1_000_000, "catalog"))

    seen_chats: List[int] = []

    async def fake_run_turn(pid, chat_id, text, *, timeout=120.0, **_kw):
        seen_chats.append(chat_id)
        if len(seen_chats) == 1:
            return scoped.TurnResult(
                chat_id=chat_id,
                text="ok1",
                outcome="completed",
                usage={
                    "context_tokens": 127_500,
                    "completion_tokens": 450,
                    "context_window": 1_000_000,
                },
            )
        return scoped.TurnResult(
            chat_id=chat_id,
            text="ok2",
            outcome="completed",
            usage={
                "context_tokens": 3_000,
                "completion_tokens": 100,
                "context_window": 1_000_000,
            },
        )

    monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

    await fluent_session.ask_parent("tab-1m", [{"role": "user", "content": "t1"}], profile_id="default")
    await fluent_session.ask_parent("tab-1m", [{"role": "user", "content": "t2 " + ("a" * 400)}], profile_id="default")

    assert seen_chats == [200, 201]
    assert life["ended"] == [200]
    insp = await fluent_session.inspect_scope("tab-1m", profile_id="default")
    by_cid = {s["chat_id"]: s for s in insp["sessions"]}
    assert by_cid[200]["context_window"] == 1_000_000
    assert by_cid[200]["context_budget"] == 128_000
    assert "128,000" in (by_cid[200]["rollover_reason"] or "")


@pytest.mark.asyncio
async def test_parent_rollover_small_local_model_32k_char_estimate(monkeypatch):
    life = _install_fake_scoped_lifecycle(monkeypatch, start_chat_id=300)

    async def fake_window(**_kw):
        return 32_000, "local_config"

    monkeypatch.setattr(context_budget, "resolve_context_window", fake_window)
    monkeypatch.setattr(context_budget, "resolve_context_window_sync", lambda **_kw: (32_000, "local_config"))
    monkeypatch.setattr(fluent_session, "system_prompt", lambda profile_id=None: "S" * 4_000)  # 1,000 tokens

    seen_chats: List[int] = []

    async def fake_run_turn(pid, chat_id, text, *, timeout=120.0, **_kw):
        seen_chats.append(chat_id)
        # No driver usage reported -> exercises char/4 fallback!
        if len(seen_chats) == 1:
            return scoped.TurnResult(chat_id=chat_id, text="R" * 70_000, outcome="completed", usage=None)  # 17,500 tokens
        return scoped.TurnResult(chat_id=chat_id, text="R" * 400, outcome="completed", usage=None)

    monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

    # Turn 1: ~1,000 (sys) + 500 (user) + 17,500 (resp) + 8 = 19,008 tokens (under 19,200 cap).
    await fluent_session.ask_parent("tab-local", [{"role": "user", "content": "U" * 2_000}], profile_id="default")
    assert seen_chats == [300]

    # Turn 2: ~19,008 + 508 > 19,200 (60% of 32k) -> instant rollover to chat 301!
    await fluent_session.ask_parent("tab-local", [{"role": "user", "content": "U" * 2_000}], profile_id="default")
    assert seen_chats == [300, 301]
    assert life["ended"] == [300]

    insp = await fluent_session.inspect_scope("tab-local", profile_id="default")
    by_cid = {s["chat_id"]: s for s in insp["sessions"]}
    assert by_cid[300]["context_window"] == 32_000
    assert by_cid[300]["context_budget"] == 19_200
    assert by_cid[300]["context_tokens_source"] == "estimate"
    assert by_cid[300]["rollover_reason"] and "19,200" in by_cid[300]["rollover_reason"]
    assert by_cid[301]["status"] == "live"
    assert by_cid[301]["rolled_over_from_chat_id"] == 300


# ---------------------------------------------------------------------------
# 3. Unified parse rollover: switches delta -> full initial parse, keeps slot pools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unified_parse_parent_rollover_preserves_matching_slot_pools(tmp_path, monkeypatch):
    life = _install_fake_scoped_lifecycle(monkeypatch, start_chat_id=400)

    async def fake_window(**_kw):
        return 32_000, "local_config"

    monkeypatch.setattr(context_budget, "resolve_context_window", fake_window)
    monkeypatch.setattr(context_budget, "resolve_context_window_sync", lambda **_kw: (32_000, "local_config"))

    sent_turns: List[tuple[int, str]] = []
    dog_reply = "```json\n" + json.dumps({
        "slots": {
            "s1": {
                "kind": "free",
                "label": "dog",
                "names": "kind",
                "category": "dog",
                "lead": "a ",
                "free": {"about": "dog breed", "lists": []},
            },
            "s2": {
                "kind": "free",
                "label": "park",
                "names": "kind",
                "category": "park",
                "lead": "a ",
                "free": {"about": "park setting", "lists": []},
            },
        },
        "lists": {},
        "ages": {"anyone": "none", "slots": {}},
        "suggest": {
            "phrases": [],
            "medium": "photo",
            "camera_stated": False,
            "people": [],
            "face_described": False,
            "light_stated": False,
            "setting_stated": True,
            "setting_after": "",
            "time_stated": False,
        },
    }) + "\n```"

    async def fake_run_turn(pid, chat_id, text, *, timeout=120.0, **_kw):
        sent_turns.append((chat_id, text))
        return scoped.TurnResult(
            chat_id=chat_id,
            text=dog_reply,
            outcome="completed",
            driver="local",
            model="qwen-32k",
            usage={
                "context_tokens": 18_800 if len(sent_turns) == 1 else 3_200,
                "completion_tokens": 350,
                "context_window": 32_000,
            },
        )

    monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

    prog_store = ProgramStore(tmp_path / "programs")
    vstore = VariantStore(tmp_path / "variants", profile_id="default")
    monkeypatch.setattr(pp_program, "store_for", lambda _pid=None: prog_store)
    from prompt_programs import variant_pools
    monkeypatch.setattr(variant_pools, "store_for", lambda _pid=None: vstore)

    prompt1 = "a <dog> in a <park>"
    await pp_slots.prepare(prompt1, scope_key="tab-parse", profile_id="default")
    entry1 = None
    for _ in range(80):
        entry1 = await pp_slots.prepare(prompt1, scope_key="tab-parse", profile_id="default", start=False)
        if entry1 and not entry1.get("reading"):
            break
        await asyncio.sleep(0.01)

    assert entry1 is not None and not entry1.get("reading")
    assert len(sent_turns) == 1
    assert sent_turns[0][0] == 400
    dog_pool_before = entry1["slots"][0]["pool"]
    assert dog_pool_before

    # Seed existing written variants in VariantStore for <dog> before parent rollover.
    vstore.append(dog_pool_before, {
        "batch": 0,
        "role": "first",
        "variants": [{"text": "golden retriever"}, {"text": "border collie"}],
    })
    assert len(vstore.variants(dog_pool_before)) == 2

    # Turn 1 ended at 19_150 tokens (soft budget = 19_200). Editing the prompt triggers
    # an instantaneous rollover to chat:401 BEFORE sending a delta prompt!
    prompt2 = "a <dog> in a <park> at golden hour"
    await pp_slots.prepare(prompt2, scope_key="tab-parse", profile_id="default")
    entry2 = None
    for _ in range(80):
        entry2 = await pp_slots.prepare(prompt2, scope_key="tab-parse", profile_id="default", start=False)
        if entry2 and not entry2.get("reading"):
            break
        await asyncio.sleep(0.01)

    assert entry2 is not None and not entry2.get("reading")
    assert len(sent_turns) == 2
    assert sent_turns[1][0] == 401
    assert life["ended"] == [400]
    # Fresh parent received full initial parse prompt, NOT a delta prompt!
    assert "Please analyze my Fluent prompt template" in sent_turns[1][1]
    assert "I updated my Fluent template." not in sent_turns[1][1]

    # Existing slot pool for <dog> stayed 100% intact across parent rollover!
    dog_pool_after = entry2["slots"][0]["pool"]
    assert dog_pool_after == dog_pool_before
    assert [v["text"] for v in vstore.variants(dog_pool_after)] == ["golden retriever", "border collie"]


# ---------------------------------------------------------------------------
# 4. Persistent slot fork rollover with have= preservation (32k local model)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slot_fork_rollover_preserves_variants_with_have_on_small_local_window(tmp_path, monkeypatch):
    _install_fake_scoped_lifecycle(monkeypatch, start_chat_id=500)
    await fluent_session.live_session_id("tab-fork", profile_id="default", create=True)

    async def fake_window(**_kw):
        return 32_000, "local_config"

    monkeypatch.setattr(context_budget, "resolve_context_window", fake_window)
    monkeypatch.setattr(context_budget, "resolve_context_window_sync", lambda **_kw: (32_000, "local_config"))

    # Seed parent tracker with ~2,500 tokens on a 32k local model (19,200 soft budget).
    ptracker = fluent_session.parent_context_tracker("tab-fork", 500, profile_id="default", create=True)
    assert ptracker is not None
    ptracker.set_window(32_000, "local_config")
    ptracker.estimated_tokens = 2_500
    ptracker.turn_count = 1

    cleaned_up: List[dict] = []

    async def fake_cleanup(meta):
        cleaned_up.append(dict(meta))

    monkeypatch.setattr(scoped, "cleanup_persistent_fork", fake_cleanup)

    fork_calls: List[Dict[str, Any]] = []
    batches = [
        [
            "golden retriever",
            "border collie",
            "shiba inu",
            "beagle",
            "corgi",
            "dachshund",
            "husky",
            "poodle",
            "boxer",
            "dalmatian",
            "samoyed",
            "whippet",
            "greyhound",
            "akita",
            "pug",
            "spaniel",
            "terrier",
            "mastiff",
            "basenji",
            "vizsla",
        ],
        [
            "borzoi",
            "papillon",
            "malamute",
            "saluki",
            "pointer",
            "setter",
            "weimaraner",
            "newfoundland",
            "bernese",
            "chow chow",
            "shih tzu",
            "maltese",
        ],
        [
            "papillon pup",
            "kelpie",
            "komondor",
            "puli",
            "klee kai",
            "keeshond",
            "leonberger",
            "schipperke",
            "briard",
            "harrier",
            "kuvasz",
            "plott hound",
        ],
    ]
    usages = [
        {"context_tokens": 15_000, "completion_tokens": 1_000, "context_window": 32_000},  # 16_000 < 19_200
        {"context_tokens": 18_300, "completion_tokens": 850, "context_window": 32_000},   # 19_150 -> next More crosses!
        {"context_tokens": 4_200, "completion_tokens": 800, "context_window": 32_000},    # fresh re-fork!
    ]

    async def fake_stream_persistent_fork(
        pid,
        chat_id,
        text,
        *,
        resume_fork_id=None,
        fork_state=None,
        meta_out=None,
        **_kw,
    ):
        idx = len(fork_calls)
        fork_calls.append({
            "chat_id": chat_id,
            "resume_fork_id": resume_fork_id,
            "fork_id": (fork_state or {}).get("fork_id"),
            "text": text,
        })
        vsid = resume_fork_id or f"vfork-{idx + 1}"
        if fork_state is not None:
            fork_state["vendor_session_id"] = vsid
            fork_state["cleanup_meta"] = {"driver": "claude", "vendor_session_id": vsid}
        if meta_out is not None:
            meta_out["driver"] = "claude"
            meta_out["model"] = "local-32k"
            meta_out["forked"] = True
            meta_out["fork_mode"] = "native_resume" if resume_fork_id else "native_fork"
            meta_out["vendor_session_id"] = vsid
            meta_out["usage"] = usages[idx]
            meta_out["context_window"] = 32_000
        lines = []
        if idx in (0, 2):
            lines.append(json.dumps({"fixed": "a sunny park photo"}))
        start_num = 1 if idx in (0, 2) else (len(batches[0]) + 1)
        for offset, name in enumerate(batches[idx]):
            lines.append(json.dumps({"n": start_num + offset, "text": name, "idea": ""}))
        yield "```jsonl\n" + "\n".join(lines) + "\n```\n"

    monkeypatch.setattr(scoped, "stream_persistent_fork", fake_stream_persistent_fork)

    vstore = VariantStore(tmp_path / "variants", profile_id="default")
    writer = PoolWriter(vstore)
    prompt = "a <dog> running in a sunny park"
    parsed = pp_slots.parse(prompt)
    seg = next(s for s in parsed.segments if s.kind == "slot")
    slot = variants.Slot(
        words="dog",
        prompt=prompt,
        span=seg.span,
        kind="free",
        category="dog",
    )
    pool_key = "00000000000000000000000000000001"
    job = Job(
        key=pool_key,
        slot=slot,
        seeds=variants.Seeds(),
        model="local-32k",
        scope_key="tab-fork",
        session_id="chat:500",
        profile_id="default",
        role="first",
    )

    # Batch 1 (first): creates initial persistent fork vfork-1.
    out1 = await writer.run(job)
    assert len(out1) == 20
    assert len(fork_calls) == 1
    assert fork_calls[0]["resume_fork_id"] is None
    first_fork_id = fork_calls[0]["fork_id"]

    # Batch 2 (More): still under 19,200 soft ceiling -> resumes vfork-1 via fork_more_turn.
    job_more1 = Job(
        key=pool_key,
        slot=slot,
        seeds=variants.Seeds(),
        model="local-32k",
        scope_key="tab-fork",
        session_id="chat:500",
        profile_id="default",
        role="more",
    )
    out2 = await writer.run(job_more1)
    assert len(out2) == 12
    assert len(fork_calls) == 2
    assert fork_calls[1]["resume_fork_id"] == "vfork-1"
    assert fork_calls[1]["fork_id"] == first_fork_id

    # Batch 3 (More): 19,150 + incoming > 19,200 -> drops vfork-1 and re-forks cleanly with have=!
    job_more2 = Job(
        key=pool_key,
        slot=slot,
        seeds=variants.Seeds(),
        model="local-32k",
        scope_key="tab-fork",
        session_id="chat:500",
        profile_id="default",
        role="more",
    )
    out3 = await writer.run(job_more2)
    await asyncio.sleep(0)  # let scheduled cleanup task run

    assert len(out3) == 12
    assert len(fork_calls) == 3
    # Re-forked off parent (resume_fork_id=None) with a brand new fork_id!
    assert fork_calls[2]["resume_fork_id"] is None
    assert fork_calls[2]["fork_id"] != first_fork_id
    # Re-fork prompt uses fork_first_turn with already-written variants in have= so none repeat!
    assert "borzoi" in fork_calls[2]["text"]
    assert "weimaraner" in fork_calls[2]["text"]
    assert "already in the pool" in fork_calls[2]["text"].lower() or "already have" in fork_calls[2]["text"].lower() or "do not repeat" in fork_calls[2]["text"].lower()

    # Old vendor fork handle was cleaned up.
    assert any(m.get("vendor_session_id") == "vfork-1" for m in cleaned_up)

    # All 20 + 12 + 12 = 44 variants preserved in VariantStore without duplicates!
    all_texts = [v["text"] for v in vstore.variants(pool_key)]
    assert len(all_texts) == 44
    assert len(set(all_texts)) == 44

    # Inspector exposes fork_rollover_count and per-call rollover_reason / rolled_over_from_fork_id.
    insp = await fluent_session.inspect_scope("tab-fork", profile_id="default")
    sess = insp["sessions"][0]
    assert sess["fork_rollover_count"] == 1
    fork_entries = [c for c in sess["calls"] if c["kind"] == "fork"]
    assert len(fork_entries) == 3
    assert fork_entries[2]["rolled_over_from_fork_id"] == first_fork_id
    assert fork_entries[2]["rollover_reason"] and "fork_context_budget_exceeded" in fork_entries[2]["rollover_reason"]
    assert fork_entries[2]["context_budget"] == 19_200


# ---------------------------------------------------------------------------
# 5. Parent budget rollover forwarding vs explicit user end_session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slot_fork_follows_parent_budget_rollover_but_stops_on_user_end_session(tmp_path, monkeypatch):
    _install_fake_scoped_lifecycle(monkeypatch, start_chat_id=600)
    sid1 = await fluent_session.live_session_id("tab-fwd", profile_id="default", create=True)
    assert sid1 == "chat:600"

    async def fake_window(**_kw):
        return 32_000, "local_config"

    monkeypatch.setattr(context_budget, "resolve_context_window", fake_window)
    monkeypatch.setattr(context_budget, "resolve_context_window_sync", lambda **_kw: (32_000, "local_config"))

    # Push chat:600 past budget and trigger rollover -> chat:601.
    t600 = fluent_session.parent_context_tracker("tab-fwd", 600, profile_id="default", create=True)
    assert t600 is not None
    t600.set_window(32_000, "local_config")
    t600.estimated_tokens = 19_190
    t600.turn_count = 1

    sid2, rolled = await fluent_session.rollover_parent_if_needed(
        "tab-fwd", "incoming text " * 20, profile_id="default", session_id="chat:600",
    )
    assert rolled is True
    assert sid2 == "chat:601"
    assert fluent_session.rollover_target("tab-fwd", "chat:600", profile_id="default") == "chat:601"

    # A PoolWriter job holding old session_id="chat:600" follows budget rollover to chat:601!
    used_chats: List[int] = []

    async def fake_stream_persistent_fork(pid, chat_id, text, *, meta_out=None, **_kw):
        used_chats.append(chat_id)
        if meta_out is not None:
            meta_out["driver"] = "claude"
            meta_out["forked"] = True
        lines = [json.dumps({"fixed": "park"})] + [
            json.dumps({"n": i, "text": f"energetic dog breed {i}", "idea": ""}) for i in range(1, 21)
        ]
        yield "```jsonl\n" + "\n".join(lines) + "\n```\n"

    monkeypatch.setattr(scoped, "stream_persistent_fork", fake_stream_persistent_fork)

    vstore = VariantStore(tmp_path / "variants", profile_id="default")
    writer = PoolWriter(vstore)
    prompt = "a <dog> in a park"
    parsed = pp_slots.parse(prompt)
    seg = next(s for s in parsed.segments if s.kind == "slot")
    slot = variants.Slot(words="dog", prompt=prompt, span=seg.span, kind="free", category="dog")
    fwd_key = "00000000000000000000000000000002"
    job = Job(
        key=fwd_key,
        slot=slot,
        seeds=variants.Seeds(),
        model="local-32k",
        scope_key="tab-fwd",
        session_id="chat:600",  # old pre-rollover parent
        profile_id="default",
        role="first",
    )
    out = await writer.run(job)
    assert len(out) == 20
    assert used_chats == [601]

    # Now explicit user Reset (end_session) clears rollover forwarding -> stale job MUST stop!
    await fluent_session.end_session("tab-fwd", profile_id="default")
    assert fluent_session.rollover_target("tab-fwd", "chat:600", profile_id="default") is None
    assert fluent_session.rollover_target("tab-fwd", "chat:601", profile_id="default") is None

    job_after_end = Job(
        key=fwd_key,
        slot=slot,
        seeds=variants.Seeds(),
        model="local-32k",
        scope_key="tab-fwd",
        session_id="chat:601",
        profile_id="default",
        role="more",
    )
    out_after_end = await writer.run(job_after_end)
    assert out_after_end == []
    assert used_chats == [601]


@pytest.mark.asyncio
async def test_ensure_parsed_retry_rollover_sends_full_initial_parse_and_commits_new_session(monkeypatch):
    """Sol S3: If a malformed attempt-0 reply pushes the parent over budget, the retry must
    roll over in ensure_parsed(), send a full initial parse prompt (not a correction-only retry)
    to the replacement chat, and return the replacement session_id."""
    _install_fake_scoped_lifecycle(monkeypatch, start_chat_id=700)

    async def fake_window(**_kw):
        return 32_000, "local_config"

    monkeypatch.setattr(context_budget, "resolve_context_window", fake_window)
    monkeypatch.setattr(context_budget, "resolve_context_window_sync", lambda **_kw: (32_000, "local_config"))

    calls: List[Dict[str, Any]] = []

    async def fake_run_turn(pid, chat_id, text, *, timeout=None, **_kw):
        calls.append({"chat_id": chat_id, "text": text})
        if len(calls) == 1:
            # Attempt 0: malformed reply with high usage pushing chat:700 over the 19,200 soft budget.
            return scoped.TurnResult(
                chat_id=chat_id,
                outcome="completed",
                text="not valid json at all",
                driver="local",
                model="local-32k",
                usage={"context_tokens": 20_000, "completion_tokens": 100, "context_window": 32_000},
            )
        # Attempt 1 on the rolled-over replacement chat: valid initial parse JSON.
        payload = {
            "slots": {
                "s1": {
                    "kind": "free",
                    "category": "dog",
                    "gender": None,
                    "age": None,
                    "short": None,
                    "linked_to": None,
                }
            },
            "lists": {},
            "ages": {},
            "suggest": [],
        }
        return scoped.TurnResult(
            chat_id=chat_id,
            outcome="completed",
            text=json.dumps(payload),
            driver="local",
            model="local-32k",
            usage={"context_tokens": 2_000, "completion_tokens": 100, "context_window": 32_000},
        )

    monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

    sid0 = await fluent_session.live_session_id("tab-retry-roll", profile_id="default", create=True)
    assert sid0 == "chat:700"

    prompt = "a <dog> in a park"
    res = await unified_parse.ensure_parsed(
        "tab-retry-roll",
        prompt,
        profile_id="default",
        session_id=sid0,
    )
    assert res["ok"] is True
    assert res["session_id"] == "chat:701"
    assert len(calls) == 2
    assert calls[0]["chat_id"] == 700
    assert calls[1]["chat_id"] == 701
    # Replacement chat received a full initial parse prompt, not a correction-only follow-up!
    assert "my Fluent" in calls[1]["text"] or "my template" in calls[1]["text"]
    assert "not valid json" not in calls[1]["text"].lower()
    # Committed parse state is bound to the replacement chat:701.
    st_new = fluent_session.parse_state("tab-retry-roll", profile_id="default", session_id="chat:701")
    assert st_new.has_parsed is True
    assert "s1" in st_new.readings
    assert st_new.readings["s1"]["n"] == 1

