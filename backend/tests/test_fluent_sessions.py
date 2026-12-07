"""Session-oriented Fluent & ToolView generation pipeline tests.

Verifies:
1. ``KIND = "fluent"`` scoped chat isolation from ``tool_screen`` and ``POST /api/prompt-programs/end``.
2. Sequential parent turns (slot reader, batched ``ages.reading_batch``, parent input-image
   role classification + edit-mode prepare, non-deterministic element resolution, suggest)
   and cross-session global cache bypass.
3. Folded seed narrowing into the writer (1 batched age call, zero narrow/scene-giver LLM calls,
   minors policy, rejected unpinned gender / folded ``each`` seed waiving).
4. Parallel throwaway forked writers (``PoolWriter`` -> ``session.ask_forked``) with
   ``VariantStore`` caching preserved across sessions.
5. Combined improve+translate and translate+Ideogram-JSON throwaway forks off the parent session,
   with fallback to standalone translate.
6. Deleted legacy surfaces (``llm_judge.py``, ``/api/prompt/enhance``, ``/api/prompt/agent/end``).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import random
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import input_roles
import prompt_pipeline as pp
from agent_runtime import scoped
from elements.resolver import resolve as resolve_elements
from llm_resolver import LLMUnavailableError
from prompt_programs import seeding, session as fluent_session, slots, suggest, variants
from prompt_programs.narrow import NarrowCache
from prompt_programs.store import ProgramStore
from prompt_programs.variant_pools import Job, PoolWriter, VariantStore
from routes import prompt_programs as prompt_programs_routes
from tests.test_elements_resolver import MIRA_LORA, MIRA_MEDIA, _element, _info


def _prompt_programs_app() -> FastAPI:
    app = FastAPI()
    app.include_router(prompt_programs_routes.router)
    return app


@pytest.fixture(autouse=True)
def _clean_fluent_session_state():
    fluent_session.reset()
    slots._role_tasks.clear()
    slots._waiters.clear()
    input_roles._memory.clear()
    input_roles._asking.clear()
    yield
    fluent_session.reset()
    slots._role_tasks.clear()
    slots._waiters.clear()
    input_roles._memory.clear()
    input_roles._asking.clear()


# ---------------------------------------------------------------------------
# 1. Kind registration, isolation from tool_screen, and /end lifecycle
# ---------------------------------------------------------------------------


class TestFluentKindIsolation:
    def test_fluent_kind_is_registered_and_headless(self):
        kind = scoped.kind("fluent")
        assert kind.name == "fluent"
        assert kind.client_tools == ()
        assert kind.thinking is False
        assert kind.max_steps == 1

    async def test_fluent_and_tool_screen_chats_are_separate_per_scope(self, monkeypatch):
        """Same scope_key opens two independent scoped chats: tool_screen and fluent."""
        opened: Dict[tuple[str, str, str], str] = {}
        ended: List[tuple[str, str, str]] = []

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            k = (profile_id, kind_name, key)
            opened.setdefault(k, f"chat-{kind_name}-{key}")
            return opened[k]

        async def fake_end_key(profile_id, kind_name, key):
            ended.append((profile_id, kind_name, key))
            return opened.pop((profile_id, kind_name, key), None) is not None

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)

        c_screen = await scoped.open_chat("p1", "tool_screen", "tab-42")
        c_fluent = await scoped.open_chat("p1", fluent_session.KIND, "tab-42")
        assert c_screen != c_fluent

        fluent_session.record_input_roles("tab-42", "make her smile", 1, ["change"], profile_id="p1")
        assert fluent_session.get_input_roles("tab-42", "make her smile", 1, profile_id="p1") == ["change"]

        ok = await fluent_session.end_session("tab-42", profile_id="p1")
        assert ok is True
        assert ended == [("p1", "fluent", "tab-42")]
        # tool_screen chat untouched
        assert ("p1", "tool_screen", "tab-42") in opened
        # fluent in-memory session cache cleared
        assert fluent_session.get_input_roles("tab-42", "make her smile", 1, profile_id="p1") is None

    async def test_end_session_route(self, monkeypatch):
        ended: List[tuple[str, str]] = []

        async def fake_end_session(scope_key, *, profile_id=None):
            ended.append((scope_key, str(profile_id or "")))
            return True

        monkeypatch.setattr(fluent_session, "end_session", fake_end_session)

        app = _prompt_programs_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/api/prompt-programs/end", json={"scope_key": "tab-xyz"})
        assert resp.status_code == 200
        assert resp.json() == {"ended": True}
        assert len(ended) == 1
        assert ended[0][0] == "tab-xyz"


# ---------------------------------------------------------------------------
# 2. Sequential parent turns & cross-session global cache bypass
# ---------------------------------------------------------------------------


class TestParentTurnsAndCaching:
    async def test_ask_parent_serializes_same_scope_turns(self, monkeypatch):
        active = 0
        max_active = 0
        order: List[str] = []

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return f"chat-{key}"

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            order.append(f"start:{text}")
            await asyncio.sleep(0.02)
            order.append(f"end:{text}")
            active -= 1
            return SimpleNamespace(text=f"ok:{text}")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        r1, r2 = await asyncio.gather(
            fluent_session.ask_parent("tab-1", [{"role": "user", "content": "A"}], profile_id="p1"),
            fluent_session.ask_parent("tab-1", [{"role": "user", "content": "B"}], profile_id="p1"),
        )
        assert (r1, r2) == ("ok:A", "ok:B")
        assert max_active == 1
        assert order in (
            ["start:A", "end:A", "start:B", "end:B"],
            ["start:B", "end:B", "start:A", "end:A"],
        )

    async def test_parent_input_roles_reused_at_submit_without_extra_llm_call(self, monkeypatch):
        parent_calls: List[str] = []

        async def fake_ask_parent(scope_key, messages, *, profile_id=None, project_id=None, timeout=120.0, expected_session_id=None):
            parent_calls.append(scope_key)
            return json.dumps({
                "images": [
                    {"image": 1, "role": "change", "gives": "the person being edited"},
                    {"image": 2, "role": "reference", "gives": "the jacket to wear"},
                ]
            })

        async def fail_unscoped(*args, **kwargs):
            raise AssertionError("scoped input role classification must not use unscoped LLM helper")

        monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
        monkeypatch.setattr("llm.llm_complete_text", fail_unscoped)
        async def _fake_cfg(*a, **kw):
            return SimpleNamespace(get_model=lambda: "mock-model")
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", _fake_cfg)

        roles = await input_roles.read_in_session(
            prompt="put the person from image 1 in the jacket from image 2",
            count=2,
            scope_key="tab-A",
            profile_id="p1",
        )
        assert [r.role for r in roles] == ["change", "reference"]
        assert parent_calls == ["tab-A"]

        # Submit reuses the parent classification with zero extra calls
        submit_roles = await input_roles.roles_for_submit(
            prompt="put the person from image 1 in the jacket from image 2",
            count=2,
            instructions=None,
            project_id=None,
            scope_key="tab-A",
            profile_id="p1",
        )
        assert [r.role for r in submit_roles] == ["change", "reference"]
        assert parent_calls == ["tab-A"]

        # A different session does NOT hit a cross-session global cache
        other_roles = await input_roles.roles_for_submit(
            prompt="put the person from image 1 in the jacket from image 2",
            count=2,
            instructions=None,
            project_id=None,
            scope_key="tab-B",
            profile_id="p1",
        )
        assert [r.role for r in other_roles] == ["change", "reference"]
        assert parent_calls == ["tab-A", "tab-B"]

    async def test_edit_mode_prepare_schedules_parent_input_roles(self, monkeypatch):
        parent_calls: List[str] = []

        async def fake_ask_parent(scope_key, messages, *, profile_id=None, project_id=None, timeout=120.0, expected_session_id=None):
            parent_calls.append(scope_key)
            return json.dumps({"images": [{"image": 1, "role": "change", "gives": "the photo to edit"}]})

        monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
        # Exercise the real prompt_enhance_context mode resolver with a Qwen-Image-2.1 descriptor
        # and empty parameters + input_image_count=1 (just as ToolView sends).
        from providers.registry import ProviderRegistry
        descriptor = SimpleNamespace(
            model="qwen-image-2.1",
            model_vendor="qwen",
            task_type="image-to-image",
            name="Qwen Image 2.1",
            metadata={},
            parameter_schema={"properties": {}},
        )
        monkeypatch.setattr(
            ProviderRegistry.get_instance(),
            "get_tool",
            lambda tool_id: ("runware", descriptor) if tool_id == "runware:qwen-image-2.1" else None,
        )

        app = _prompt_programs_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # cache_only lookup resolves qwen-image-2.1-edit from input_image_count and does NOT call the model
            r_lookup = await client.post(
                "/api/prompt-programs/prepare",
                json={
                    "tool_id": "runware:qwen-image-2.1",
                    "task_type": "image-to-image",
                    "prompt": "make the sky purple",
                    "parameters": {},
                    "cache_only": True,
                    "scope_key": "tab-edit-1",
                    "input_image_count": 1,
                },
            )
            assert r_lookup.status_code == 200
            assert r_lookup.json() == {"key": None, "unsupported": "qwen-image-2.1-edit"}
            await slots.idle()
            assert parent_calls == []

            # non-cache-only prepare on edit tool schedules parent input-role classification
            r_prep = await client.post(
                "/api/prompt-programs/prepare",
                json={
                    "tool_id": "runware:qwen-image-2.1",
                    "task_type": "image-to-image",
                    "prompt": "make the sky purple",
                    "parameters": {},
                    "cache_only": False,
                    "scope_key": "tab-edit-1",
                    "input_image_count": 1,
                },
            )
            assert r_prep.status_code == 200
            assert r_prep.json() == {"key": None, "unsupported": "qwen-image-2.1-edit"}
            await slots.idle()
            assert parent_calls == ["tab-edit-1"]

            # Submit now hits the parent session's cached role classification with zero extra calls
            got = await input_roles.roles_for_submit(
                prompt="make the sky purple",
                count=1,
                instructions=None,
                project_id=None,
                scope_key="tab-edit-1",
            )
            assert [r.role for r in got] == ["change"]
            assert parent_calls == ["tab-edit-1"]

    async def test_batch_prompt_preflight_forwards_fluent_scope_key(self, monkeypatch):
        from routes import generation as gen_routes

        seen: List[Dict[str, Any]] = []

        async def fake_read_slots(prompt, **kwargs):
            seen.append({"prompt": prompt, **kwargs})
            return {"key": "k1"}

        monkeypatch.setattr(gen_routes, "_read_slots", fake_read_slots)
        monkeypatch.setattr(
            gen_routes,
            "prompt_enhance_context",
            lambda *a, **kw: {"program_supported": True, "mode": "prose", "enhance": {}},
        )
        req = SimpleNamespace(
            tool_id="builtin:flux",
            task_type="text-to-image",
            project_id=7,
            prompt_options={
                "program": {"enabled": True, "choices": {}},
                "fluentScopeKey": "tab-batch-9",
            },
        )
        await gen_routes._batch_prompt_preflight({"prompt": "a <cat> on a mat"}, req)
        assert len(seen) == 1
        assert seen[0]["scope_key"] == "tab-batch-9"

    async def test_elements_resolver_scoped_routes_to_parent_and_bypasses_global_cache(
        self, db_session, tmp_path, monkeypatch
    ):
        async with db_session() as session:
            el_id = await _element(session, tmp_path, "mira", MIRA_MEDIA, MIRA_LORA)
            plain_id = await _element(session, tmp_path, "plain", [MIRA_MEDIA[0]], MIRA_LORA)
            store = ProgramStore(tmp_path / "resolve-cache")
            parent_calls: List[str] = []

            async def fake_ask_parent(scope_key, messages, *, profile_id=None, project_id=None, timeout=120.0, expected_session_id=None):
                parent_calls.append(scope_key)
                return json.dumps({
                    "references": [
                        {"element": 1, "key": "face-front", "why": "Identity anchor"},
                        {"element": 1, "key": "expr-angry", "why": "Glaring expression"},
                    ],
                    "loras": [{"element": 1, "key": "mira-klein-v2", "weight": 0.8}],
                    "guidance": "Keep Mira's glare from [image 2].",
                })

            monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

            # Conditional media -> non-deterministic -> uses parent session, bypasses global store
            plan_a = await resolve_elements(
                session,
                elements=[{"asset_id": el_id}],
                tool_id="test:klein",
                prompt="Mira glaring across the room",
                info=_info(slots=3),
                store=store,
                scope_key="tab-el-1",
            )
            assert "expr-angry" in [r["member_key"] for r in plan_a["selected_refs"]]
            assert parent_calls == ["tab-el-1"]

            # Second session with identical prompt does NOT reuse cross-session cache
            plan_b = await resolve_elements(
                session,
                elements=[{"asset_id": el_id}],
                tool_id="test:klein",
                prompt="Mira glaring across the room",
                info=_info(slots=3),
                store=store,
                scope_key="tab-el-2",
            )
            assert "expr-angry" in [r["member_key"] for r in plan_b["selected_refs"]]
            assert parent_calls == ["tab-el-1", "tab-el-2"]

            # Deterministic element (no conditional media, fits in slot budget) skips LLM even with scope_key
            plan_det = await resolve_elements(
                session,
                elements=[{"asset_id": plain_id}],
                tool_id="test:klein",
                prompt="Plain standing still",
                info=_info(slots=3),
                store=store,
                scope_key="tab-el-1",
            )
            assert [r["member_key"] for r in plan_det["selected_refs"]] == ["face-front"]
            assert parent_calls == ["tab-el-1", "tab-el-2"]

    async def test_suggest_scoped_routes_to_parent_and_bypasses_disk_cache(self, tmp_path, monkeypatch):
        disk_cache = NarrowCache(tmp_path / "suggest-disk")
        parent_calls: List[Tuple[str, str]] = []

        async def fake_ask_parent(
            scope_key,
            messages,
            *,
            profile_id=None,
            project_id=None,
            timeout=120.0,
            expected_session_id=None,
            max_tokens=None,
        ):
            user_txt = messages[-1]["content"] if messages else ""
            parent_calls.append((scope_key, user_txt))
            if "I highlighted" in user_txt:
                return '```json\n{"kind": "plant"}\n```'
            return "```json\n" + json.dumps({
                "slots": {},
                "lists": {},
                "ages": {"anyone": "none", "slots": {}},
                "suggest": {
                    "phrases": [{"phrase": "golden retriever", "way": "any", "kind": "dog", "names": "kind", "label": "dog"}],
                    "medium": "photo",
                    "camera_stated": False,
                    "people": [],
                    "face_described": False,
                    "light_stated": False,
                    "setting_stated": False,
                    "setting_after": "golden retriever",
                    "time_stated": False,
                },
            }) + "\n```"

        async def fake_live_session_id(scope_key, *, profile_id=None, project_id=None, create=False):
            return f"mem:{scope_key}:0"

        monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)
        monkeypatch.setattr(fluent_session, "live_session_id", fake_live_session_id)

        s1 = await suggest.suggest("a golden retriever on grass", cache=disk_cache, scope_key="tab-s1", profile_id="p1")
        s2 = await suggest.suggest("a golden retriever on grass", cache=disk_cache, scope_key="tab-s2", profile_id="p1")
        assert s1["phrases"] and s2["phrases"]
        assert [c[0] for c in parent_calls] == ["tab-s1", "tab-s2"]

        # Suggested phrase ("golden retriever") resolves in 0 extra LLM calls from ParseState!
        k1 = await suggest.kind_of("a golden retriever on grass", 2, 18, cache=disk_cache, scope_key="tab-s1", profile_id="p1")
        k2 = await suggest.kind_of("a golden retriever on grass", 2, 18, cache=disk_cache, scope_key="tab-s2", profile_id="p1")
        assert (k1, k2) == ("dog", "dog")
        assert len(parent_calls) == 2

        # Unlisted custom phrase ("grass") runs 1 quick follow-up turn on each scope's parent (bypassing disk cache)
        c1 = await suggest.kind_of("a golden retriever on grass", 22, 27, cache=disk_cache, scope_key="tab-s1", profile_id="p1")
        c2 = await suggest.kind_of("a golden retriever on grass", 22, 27, cache=disk_cache, scope_key="tab-s2", profile_id="p1")
        assert (c1, c2) == ("plant", "plant")
        assert [c[0] for c in parent_calls] == ["tab-s1", "tab-s2", "tab-s1", "tab-s2"]


# ---------------------------------------------------------------------------
# 3. Folded seed narrowing & writer checking
# ---------------------------------------------------------------------------


class TestFoldedSeedNarrowing:
    async def test_folded_narrow_seeds_batches_ages_in_one_turn_with_no_subset_calls(self, monkeypatch):
        ask_calls: List[List[Dict[str, Any]]] = []

        async def fake_ask(messages, project_id=None, max_tokens=1500, **kwargs):
            ask_calls.append(list(messages))
            return json.dumps({
                "anyone": "none",
                "people": {
                    "s1": "adult",
                    "s2": "adult",
                },
            })

        async def fail_subset(*args, **kwargs):
            raise AssertionError("folded narrowing must not call narrow.subset")

        monkeypatch.setattr("prompt_programs.narrow.subset", fail_subset)

        prompt = "A <woman> talking to a <barista> in a cafe."
        r1 = {
            "n": 1, "kind": "person", "label": "Woman", "lead": "A", "category": "",
            "person": {
                "noun": "woman", "presentation": "feminine", "stated": {},
                "vary": ["age", "descent", "hair"], "outfit": "person.outfit.casual",
                "people": "one", "being": "human",
            },
        }
        r2 = {
            "n": 2, "kind": "person", "label": "Barista", "lead": "a", "category": "",
            "person": {
                "noun": "barista", "presentation": "any", "stated": {},
                "vary": ["age", "descent", "hair"], "outfit": "person.outfit.casual",
                "people": "one", "being": "human",
            },
        }
        entry = {
            "prompt": prompt,
            "segments": [],
            "slots": [
                {"id": "s1", "n": 1, "words": "woman", "state": "ready", "line": 1},
                {"id": "s2", "n": 2, "words": "barista", "state": "ready", "line": 1},
            ],
            "readings": {"slots": [r1, r2]},
            "lists": [],
        }
        cache = fluent_session.SessionCache({}, "test-folded")
        await seeding.narrow_seeds(entry, cache, fake_ask, fold_narrowing=True)

        # Exactly ONE batched LLM call for ages (anyone + both person slots); zero subset/scene-giver calls
        assert len(ask_calls) == 1
        assert entry["ages"]["young"] is False
        assert entry["ages"]["people"] == {"s1": "adult", "s2": "adult"}

        seeds_s1 = seeding.seeds_of(entry["seeds"]["s1"])
        seeds_s2 = seeding.seeds_of(entry["seeds"]["s2"])
        assert seeds_s1.folded is True
        assert seeds_s2.folded is True
        # s1 has presentation="feminine" (deterministic where filter) -> gender_pinned=True
        assert seeds_s1.gender_pinned is True
        # s2 has presentation="any" -> unpinned
        assert seeds_s2.gender_pinned is False
        # Minors policy preserved: opt-in under-18 ages excluded for adult slots
        assert seeds_s1.age is not None
        assert all("child" not in v.lower() and "teen" not in v.lower() for v, _ in seeds_s1.age.values)

    def test_folded_writer_messages_and_rejected_seed_waiving(self):
        prompt = "a <barista> making coffee"
        slot = variants.Slot(
            words="barista",
            prompt=prompt,
            span=(2, 11),
            kind="person",
        )
        seeds = variants.Seeds(
            gender=variants.Bank("person.who", "gender", (("man", 1.0),)),
            each=(("outfit", variants.Bank("person.outfit", "outfit", (("apron", 1.0),)), "", ""),),
            gender_pinned=False,
            folded=True,
        )
        drawn = variants.draw_seeds(random.Random(1), seeds, n=1, words="barista")
        sent = variants.first_turn(slot, drawn, seeds)
        # Folded narrowing note lives in the user turn so the system prompt stays cacheable
        assert variants.FOLDED_NARROWING_NOTE in sent[1]["content"]

        # Unpinned gender and folded each seed rejected by writer -> waived when exact seed values are rejected
        spec_unpinned = variants.Spec(
            gender="man",
            gender_needs=("man",),
            gender_required=False,
            folded=True,
            each=(("outfit", "tuxedo", True),),
        )
        assert variants.check("a smiling woman barista pouring espresso", "barista", [], spec_unpinned,
                              rejected=["man", "tuxedo"]) == ""

        # Pinned gender is NEVER waived even if listed in rejected
        spec_pinned = variants.Spec(
            gender="man",
            gender_needs=("man",),
            gender_required=True,
            folded=True,
        )
        assert variants.check("a smiling woman barista pouring espresso", "barista", [], spec_pinned,
                              rejected=["man"]) == "gender missing"


# ---------------------------------------------------------------------------
# 4. Parallel throwaway forked writers + VariantStore caching preserved
# ---------------------------------------------------------------------------


class TestForkedWritersAndVariantStore:
    async def test_pool_writer_uses_parallel_throwaway_forks_and_caches_in_variant_store(self, tmp_path, monkeypatch):
        fork_calls: List[Tuple[str, str]] = []
        active = 0
        max_active = 0
        both_running = asyncio.Event()
        batch_counter = 0

        async def fake_stream_slot_fork(
            scope_key,
            pool_key,
            text,
            *,
            profile_id=None,
            project_id=None,
            timeout=180.0,
            expected_session_id=None,
            max_tokens=None,
            temperature=None,
            op="variant_write",
            label=None,
            allow_whole_fallback=True,
        ):
            nonlocal active, max_active, batch_counter
            fork_calls.append((scope_key, pool_key))
            batch_counter += 1
            b = batch_counter
            active += 1
            max_active = max(max_active, active)
            if active >= 2:
                both_running.set()
            try:
                await asyncio.wait_for(both_running.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0.01)
            active -= 1
            word = "cat" if "⟦cat⟧" in text else "hat"
            yield json.dumps({"fixed": "none"}) + "\n"
            for i in range(1, variants.N_OTHER + 1):
                yield json.dumps({
                    "n": i,
                    "text": f"striped {word} take {b}-{i} in soft daylight",
                }) + "\n"

        monkeypatch.setattr(fluent_session, "stream_slot_fork", fake_stream_slot_fork)
        monkeypatch.setattr(fluent_session, "slot_fork_state", lambda *a, **kw: None)

        def fail_threads(*args, **kwargs):
            raise AssertionError("scoped forked writers must not use llm_threads")

        monkeypatch.setattr("llm_threads.using", fail_threads)

        store = VariantStore(tmp_path / "pools")
        writer = PoolWriter(store)
        writer.attach()

        key_cat = "a" * 32
        key_hat = "b" * 32
        job_cat = Job(
            key=key_cat,
            slot=variants.Slot(words="cat", prompt="a <cat> on a mat", span=(2, 7), kind="free"),
            seeds=variants.Seeds(folded=True),
            scope_key="tab-w1",
            profile_id="p1",
        )
        job_hat = Job(
            key=key_hat,
            slot=variants.Slot(words="hat", prompt="a <hat> on a hook", span=(2, 7), kind="free"),
            seeds=variants.Seeds(folded=True),
            scope_key="tab-w1",
            profile_id="p1",
        )

        # Start two writer slots in parallel (1 persistent fork turn each, no TURN=10 split)
        assert writer.submit(job_cat)
        assert writer.submit(job_hat)
        await writer.drain()

        assert max_active >= 2, "per-slot forked writers should run in parallel"
        assert len(store.variants(key_cat)) >= variants.N_OTHER
        assert len(store.variants(key_hat)) >= variants.N_OTHER
        assert len(fork_calls) == 2

        # A brand-new session (tab-w2) requesting the same pool key reuses VariantStore with ZERO new forks
        job_cat_2 = Job(
            key=key_cat,
            slot=job_cat.slot,
            seeds=job_cat.seeds,
            scope_key="tab-w2",
            profile_id="p1",
        )
        assert not writer.submit(job_cat_2)
        await writer.drain()
        assert len(fork_calls) == 2


# ---------------------------------------------------------------------------
# 5. Combined improve+translate & translate+Ideogram-JSON throwaway forks
# ---------------------------------------------------------------------------


class TestCombinedFinalizeForks:
    async def test_scoped_improve_and_translate_combine_into_single_throwaway_fork(
        self, generation_db_session, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        calls: List[Dict[str, Any]] = []

        async def fake_llm(config, messages, **kwargs):
            calls.append({"messages": list(messages)})
            return "```text\n画面中 <image1> 的红狐狸站在 __VERBATIM_A__ 旁边\n```"

        async def fail_translate(*args, **kwargs):
            raise AssertionError("standalone translate should not run when combined improve+translate succeeds")

        async def fail_fluent(*args, **kwargs):
            raise AssertionError("finalize routes must run standalone and never call fluent_session.ask_forked")

        monkeypatch.setattr(fluent_session, "ask_forked", fail_fluent)
        monkeypatch.setattr(fluent_session, "live_session_id", lambda *_a, **_kw: asyncio.sleep(0, result="chat:701"))
        monkeypatch.setattr(pe, "llm_complete_text", fake_llm)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda *_a, **_kw: asyncio.sleep(0, result=SimpleNamespace(get_model=lambda: "mock")))
        monkeypatch.setattr("routes.prompt_enhancement.translate_prompt", fail_translate)

        out = await pp.run_prompt_pipeline(
            SimpleNamespace(async_session_maker=generation_db_session),
            "a fox from <image1> beside [EXACT SIGN]",
            {
                "autoImprove": {"enabled": True, "mode": "image", "model": "flux"},
                "translate": {"enabled": True, "language": "zh-Hans"},
                "fluentScopeKey": "tab-fin-1",
            },
            model="flux",
        )
        assert len(calls) == 1
        assert "Simplified Chinese" in calls[0]["messages"][0]["content"]
        assert "<image1>" in out
        assert "EXACT SIGN" in out
        assert "⟦" not in out and "⟧" not in out

    async def test_scoped_improve_and_translate_falls_back_to_standalone_translate_on_error(
        self, generation_db_session, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_llm(config, messages, **kwargs):
            sys_text = messages[0]["content"]
            calls.append(sys_text)
            if len(calls) == 1:
                raise LLMUnavailableError("transient finalize failure")
            return "一只站在雪地里的狐狸"

        monkeypatch.setattr(fluent_session, "live_session_id", lambda *_a, **_kw: asyncio.sleep(0, result="chat:702"))
        monkeypatch.setattr(fluent_session, "is_session_live", lambda *_a, **_kw: asyncio.sleep(0, result=True))
        monkeypatch.setattr(pe, "llm_complete_text", fake_llm)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda *_a, **_kw: asyncio.sleep(0, result=SimpleNamespace(get_model=lambda: "mock")))

        out = await pp.run_prompt_pipeline(
            SimpleNamespace(async_session_maker=generation_db_session),
            "a fox in snow",
            {
                "autoImprove": {"enabled": True, "mode": "image", "model": "flux"},
                "translate": {"enabled": True, "language": "zh-Hans"},
                "fluentScopeKey": "tab-fin-2",
            },
            model="flux",
            level="fill",
        )
        assert len(calls) == 2
        assert out == "一只站在雪地里的狐狸"

    async def test_scoped_translate_and_ideogram_json_combine_into_single_throwaway_fork(
        self, generation_db_session, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        calls: List[List[Dict[str, Any]]] = []

        async def fake_llm(config, messages, **kwargs):
            calls.append(list(messages))
            assert "__VERBATIM_A__" in messages[-1]["content"]
            return json.dumps({
                "prompt": "Un renard rouge dans la neige avec un panneau __VERBATIM_A__",
                "text": "__VERBATIM_A__",
                "style": "cinematic",
            })

        async def fail_translate(*args, **kwargs):
            raise AssertionError("standalone translate should not run when combined translate+Ideogram succeeds")

        monkeypatch.setattr(fluent_session, "live_session_id", lambda *_a, **_kw: asyncio.sleep(0, result="chat:703"))
        monkeypatch.setattr(pe, "llm_complete_text", fake_llm)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda *_a, **_kw: asyncio.sleep(0, result=SimpleNamespace(get_model=lambda: "mock")))
        monkeypatch.setattr("routes.prompt_enhancement.translate_prompt", fail_translate)

        out = await pp.run_prompt_pipeline(
            SimpleNamespace(async_session_maker=generation_db_session),
            'a red fox in snow with [Say "EXACT"]',
            {
                "autoImprove": {"enabled": True},
                "translate": {"enabled": True, "language": "fr"},
                "fluentScopeKey": "tab-ideo-1",
            },
            model="ideogram:4@0",
            model_vendor="ideogram",
        )
        assert len(calls) == 1
        assert "French" in calls[0][0]["content"]
        parsed = json.loads(out)
        assert 'Say "EXACT"' in parsed["prompt"]
        assert parsed["text"] == 'Say "EXACT"'
        assert "__VERBATIM_A__" not in out

    async def test_scoped_translate_and_ideogram_json_fallback_preserves_verbatim(
        self, generation_db_session, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        seen_users: List[str] = []

        async def fake_llm(config, messages, **kwargs):
            seen_users.append(messages[-1]["content"])
            if len(seen_users) == 1:
                return "not valid json at all"
            assert "__VERBATIM_A__" in messages[-1]["content"]
            return "Un panneau disant __VERBATIM_A__ sous la pluie"

        monkeypatch.setattr(fluent_session, "live_session_id", lambda *_a, **_kw: asyncio.sleep(0, result="chat:704"))
        monkeypatch.setattr(fluent_session, "is_session_live", lambda *_a, **_kw: asyncio.sleep(0, result=True))
        monkeypatch.setattr(pe, "llm_complete_text", fake_llm)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda *_a, **_kw: asyncio.sleep(0, result=SimpleNamespace(get_model=lambda: "mock")))

        out = await pp.run_prompt_pipeline(
            SimpleNamespace(async_session_maker=generation_db_session),
            "a neon sign saying [OPEN LATE] in rain",
            {
                "autoImprove": {"enabled": True},
                "translate": {"enabled": True, "language": "fr"},
                "fluentScopeKey": "tab-ideo-fallback",
            },
            model="ideogram:4@0",
            model_vendor="ideogram",
        )
        assert len(seen_users) == 2
        assert out == "Un panneau disant OPEN LATE sous la pluie"
        assert "[" not in out and "]" not in out

    async def test_combined_improve_translate_verifies_drawn_values_and_embedded_refs(
        self, generation_db_session, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        prompt = "a red fox from <image1> wearing a cobalt scarf beside [EXACT SIGN]"
        s1 = (0, len("a red fox from <image1>"))
        s2_start = prompt.index("cobalt scarf")
        s2 = (s2_start, s2_start + len("cobalt scarf"))

        calls: List[List[Dict[str, Any]]] = []

        async def fake_llm_ok(config, messages, **kwargs):
            calls.append(list(messages))
            return json.dumps({
                "prompt": "一只来自<image1>的红狐狸戴着钴蓝围巾站在__VERBATIM_A__旁",
                "values": {
                    "1": "来自<image1>的红狐狸",
                    "2": "钴蓝围巾",
                },
            }, ensure_ascii=False)

        async def fail_translate(*args, **kwargs):
            raise AssertionError("standalone translate should not run when combined JSON verification succeeds")

        monkeypatch.setattr(fluent_session, "live_session_id", lambda *_a, **_kw: asyncio.sleep(0, result="chat:705"))
        monkeypatch.setattr(fluent_session, "is_session_live", lambda *_a, **_kw: asyncio.sleep(0, result=True))
        monkeypatch.setattr(pe, "llm_complete_text", fake_llm_ok)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda *_a, **_kw: asyncio.sleep(0, result=SimpleNamespace(get_model=lambda: "mock")))
        monkeypatch.setattr("routes.prompt_enhancement.translate_prompt", fail_translate)

        out = await pp.run_prompt_pipeline(
            SimpleNamespace(async_session_maker=generation_db_session),
            prompt,
            {
                "autoImprove": {"enabled": True, "mode": "image", "model": "flux"},
                "translate": {"enabled": True, "language": "zh-Hans"},
                "fluentScopeKey": "tab-s3-ok",
            },
            model="flux",
            level="fill",
            fixed_spans=[s1, s2],
            input_image_count=1,
        )
        assert len(calls) == 1
        assert "<image1>" in out
        assert "钴蓝围巾" in out
        assert "EXACT SIGN" in out

        # When the model drops a drawn value or embedded <image1>, combined improve falls back
        # and standalone translate runs on the original prompt with all values preserved.
        bad_calls: List[str] = []

        async def fake_llm_bad(config, messages, **kwargs):
            bad_calls.append(messages[0]["content"])
            if "Target language:" in messages[0]["content"]:
                # Drops <image1> from value 1 and drops value 2 from prompt
                return json.dumps({
                    "prompt": "一只红狐狸站在__VERBATIM_A__旁",
                    "values": {"1": "一只红狐狸", "2": "钴蓝围巾"},
                }, ensure_ascii=False)
            return "来自<image1>的红狐狸戴着钴蓝围巾站在__VERBATIM_A__旁"

        monkeypatch.undo()
        monkeypatch.setattr(fluent_session, "live_session_id", lambda *_a, **_kw: asyncio.sleep(0, result="chat:706"))
        monkeypatch.setattr(fluent_session, "is_session_live", lambda *_a, **_kw: asyncio.sleep(0, result=True))
        monkeypatch.setattr(pe, "llm_complete_text", fake_llm_bad)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda *_a, **_kw: asyncio.sleep(0, result=SimpleNamespace(get_model=lambda: "mock")))

        outcome: Dict[str, Any] = {}
        out_fb = await pp.run_prompt_pipeline(
            SimpleNamespace(async_session_maker=generation_db_session),
            prompt,
            {
                "autoImprove": {"enabled": True, "mode": "image", "model": "flux"},
                "translate": {"enabled": True, "language": "zh-Hans"},
                "fluentScopeKey": "tab-s3-fb",
            },
            model="flux",
            level="fill",
            fixed_spans=[s1, s2],
            input_image_count=1,
            outcome=outcome,
        )
        assert outcome["improved"] == "fallback"
        # 2 failed combined attempts + 1 standalone translate fallback
        assert len(bad_calls) == 3
        assert "<image1>" in out_fb
        assert "EXACT SIGN" in out_fb

    async def test_ask_forked_timeout_falls_back_in_translate_and_ideogram(
        self, generation_db_session, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 99

        async def fake_chat_for(profile_id, kind_name, key):
            return 99

        async def fake_run_forked_turn(*args, **kwargs):
            raise scoped.TurnFailed(
                scoped.TurnResult(
                    chat_id=99,
                    outcome="error",
                    error="The forked turn timed out.",
                    error_code="timeout",
                )
            )

        async def fake_llm_timeout(*args, **kwargs):
            raise asyncio.TimeoutError("standalone finalize timed out")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)
        monkeypatch.setattr(pe, "llm_complete_text", fake_llm_timeout)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda *_a, **_kw: asyncio.sleep(0, result=SimpleNamespace(get_model=lambda: "mock")))

        with pytest.raises(asyncio.TimeoutError):
            await fluent_session.ask_forked(
                "tab-timeout", [{"role": "user", "content": "hi"}], profile_id="p1"
            )

        # Optional translation falls back to untranslated prompt instead of aborting with HTTP 400
        out_tr = await pp.run_prompt_pipeline(
            SimpleNamespace(async_session_maker=generation_db_session),
            "a fox in snow",
            {
                "translate": {"enabled": True, "language": "fr"},
                "fluentScopeKey": "tab-timeout",
            },
            model="flux",
        )
        assert out_tr == "a fox in snow"

        # Optional Ideogram JSON falls back to plain prompt instead of aborting
        out_ideo = await pp.run_prompt_pipeline(
            SimpleNamespace(async_session_maker=generation_db_session),
            "a neon sign saying [OPEN]",
            {
                "autoImprove": {"enabled": True},
                "translate": {"enabled": True, "language": "fr"},
                "fluentScopeKey": "tab-timeout",
            },
            model="ideogram:4@0",
            model_vendor="ideogram",
        )
        assert out_ideo == "a neon sign saying OPEN"


# ---------------------------------------------------------------------------
# 6. Sol R1 regressions: ages batching, settle gating, and chat identity reuse
# ---------------------------------------------------------------------------


class TestSolRegressions:
    async def test_reading_batch_uses_single_batch_schema_and_preserves_child_on_partial_retry(self):
        from prompt_programs import ages

        assert '{"age":' not in ages.READING_BATCH_SYSTEM

        calls: List[List[Dict[str, str]]] = []

        async def partial_then_complete(messages, project_id=None, max_tokens=80):
            calls.append(list(messages))
            if len(calls) == 1:
                # Valid anyone="child" and s1="child", missing s2
                return json.dumps({"anyone": "child", "people": {"s1": "child"}})
            # Retry should ask ONLY for missing s2, not re-ask s1 or anyone
            assert '"s2"' in messages[1]["content"]
            assert '"s1"' not in messages[1]["content"]
            return json.dumps({"people": {"s2": "adult"}})

        cache1 = fluent_session.SessionCache({}, "ages-test-1")
        people, anyone, answered = await ages.reading_batch(
            {"s1": "little boy", "s2": "grandmother"},
            "a little boy feeding ducks with his grandmother",
            cache1,
            partial_then_complete,
        )
        assert answered is True
        assert anyone == "child"
        assert people == {"s1": "child", "s2": "adult"}
        assert len(calls) == 2

        # If retry is unreadable, valid anyone="child" and s1="child" MUST be preserved (never defaulted to adult)
        async def partial_then_garbage(messages, project_id=None, max_tokens=80):
            if "Answer this once more" not in messages[1]["content"]:
                return json.dumps({"anyone": "child", "people": {"s1": "child"}})
            return "unreadable reply"

        cache2 = fluent_session.SessionCache({}, "ages-test-2")
        people2, anyone2, answered2 = await ages.reading_batch(
            {"s1": "little boy", "s2": "grandmother"},
            "a little boy feeding ducks with his grandmother",
            cache2,
            partial_then_garbage,
        )
        assert answered2 is True
        assert anyone2 == "child"
        assert people2 == {"s1": "child", "s2": "adult"}

    async def test_scoped_prepare_waits_for_all_slot_reads_before_batched_ages(self, tmp_path, monkeypatch):
        from prompt_programs import ages, program as prep

        store = ProgramStore(tmp_path / "programs")
        monkeypatch.setattr(prep, "store_for", lambda profile_id=None: store)
        monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)
        async def _fake_fp(*a, **kw):
            return "mock-model"
        monkeypatch.setattr(prep, "model_fingerprint", _fake_fp)

        parent_turns: List[str] = []

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            parent_turns.append(text)
            return SimpleNamespace(text="```json\n" + json.dumps({
                "slots": {
                    "s1": {
                        "kind": "person",
                        "label": "Woman",
                        "lead": "a",
                        "category": "",
                        "person": {
                            "noun": "woman",
                            "presentation": "feminine",
                            "stated": {},
                            "vary": ["age", "descent", "hair"],
                            "outfit": "person.outfit.casual",
                            "people": "one",
                            "being": "human",
                        },
                    },
                    "s2": {
                        "kind": "person",
                        "label": "Barista",
                        "lead": "a",
                        "category": "",
                        "person": {
                            "noun": "barista",
                            "presentation": "any",
                            "stated": {},
                            "vary": ["age", "descent", "hair"],
                            "outfit": "person.outfit.casual",
                            "people": "one",
                            "being": "human",
                        },
                    },
                },
                "lists": {},
                "ages": {"anyone": "adult", "slots": {"s1": "adult", "s2": "adult"}},
                "suggest": {
                    "phrases": [],
                    "medium": "photo",
                    "camera_stated": False,
                    "people": ["woman", "barista"],
                    "face_described": False,
                    "light_stated": False,
                    "setting_stated": True,
                    "setting_after": "",
                    "time_stated": False,
                },
            }) + "\n```")

        orig_reading_batch = ages.reading_batch

        async def guard_reading_batch(people, prompt, cache, ask, project_id=None, **kw):
            if ask is not None:
                raise AssertionError("unified parse should populate ages in the single parent turn without extra reading_batch calls")
            return await orig_reading_batch(people, prompt, cache, ask, project_id, **kw)

        monkeypatch.setattr(scoped, "open_chat", lambda *_a, **_kw: asyncio.sleep(0, result=501))
        monkeypatch.setattr(scoped, "chat_for", lambda *_a, **_kw: asyncio.sleep(0, result=501))
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(ages, "reading_batch", guard_reading_batch)

        await slots.prepare(
            "a <woman> talking to a <barista> in a cafe",
            profile_id="p-s6",
            scope_key="tab-s6",
            start=True,
        )
        await slots.idle()

        done = await slots.prepare(
            "a <woman> talking to a <barista> in a cafe",
            profile_id="p-s6",
            scope_key="tab-s6",
            start=False,
        )
        assert len(parent_turns) == 1
        assert done["reading"] is False
        assert done["ages"]["anyone"] == "adult"
        assert set(done["ages"]["people"].keys()) == {"woman", "barista"}

    async def test_reopened_scope_does_not_carry_ended_session_readings_but_reuses_variant_store(
        self, tmp_path, monkeypatch
    ):
        from prompt_programs import program as prep

        program_store = ProgramStore(tmp_path / "programs")
        variant_store = VariantStore(tmp_path / "pools")
        monkeypatch.setattr(prep, "store_for", lambda profile_id=None: program_store)
        monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)
        monkeypatch.setattr("prompt_programs.variant_pools.store_for", lambda profile_id=None: variant_store)
        async def _fake_fp(*a, **kw):
            return "mock-model"
        monkeypatch.setattr(prep, "model_fingerprint", _fake_fp)

        live_chat: Dict[str, int] = {}
        next_chat_id = 100

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_chat_id
            if key not in live_chat:
                next_chat_id += 1
                live_chat[key] = next_chat_id
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        turn_chat_ids: List[int] = []

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            turn_chat_ids.append(chat_id)
            return SimpleNamespace(text="```json\n" + json.dumps({
                "slots": {
                    "s1": {
                        "kind": "free",
                        "label": "Cat",
                        "lead": "a",
                        "category": "",
                        "free": {"stated": {}, "vary": ["coat"]},
                    }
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
                    "setting_stated": False,
                    "setting_after": "",
                    "time_stated": False,
                },
            }) + "\n```")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        # Session 1 reads <cat> and populates VariantStore for its pool key
        first = await slots.prepare("a <cat> on a mat", profile_id="p-s8", scope_key="tab-reopen", start=True)
        await slots.idle()
        first_done = await slots.prepare("a <cat> on a mat", profile_id="p-s8", scope_key="tab-reopen", start=False)
        assert turn_chat_ids == [101]
        pool_key_1 = first_done["slots"][0]["pool"]
        assert pool_key_1
        variant_store.append(pool_key_1, {"batch": 1, "role": "pool", "variants": [{"text": "ginger tabby cat"}]})

        # End the Fluent chat for tab-reopen
        ended = await fluent_session.end_session("tab-reopen", profile_id="p-s8")
        assert ended is True

        # Reopen the same tab scope_key (even passing the old key as `shown`):
        # must NOT carry readings from the ended session's disk entry without a new parent read.
        reopened_before = await slots.prepare(
            "a <cat> on a mat",
            profile_id="p-s8",
            scope_key="tab-reopen",
            shown=first["key"],
            start=True,
        )
        assert reopened_before["slots"][0]["state"] == "reading"
        await slots.idle()
        assert turn_chat_ids == [101, 102]

        reopened_done = await slots.prepare(
            "a <cat> on a mat", profile_id="p-s8", scope_key="tab-reopen", start=False
        )
        assert reopened_done["key"] != first_done["key"]
        # VariantStore pool key is unchanged, so cached variants are still reused!
        assert reopened_done["slots"][0]["pool"] == pool_key_1
        assert variant_store.has(pool_key_1)

    async def test_drawn_values_translate_uses_single_json_contract_across_guides_and_user_messages(
        self, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        captured: List[List[Dict[str, Any]]] = []

        async def fake_llm(config, messages, **kwargs):
            captured.append(list(messages))
            return json.dumps({
                "prompt": "Une femme avec un parapluie rouge vif",
                "values": {"1": "parapluie rouge vif"},
            })

        monkeypatch.setattr(pe, "llm_complete_text", fake_llm)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", lambda *_a, **_kw: asyncio.sleep(0, result=SimpleNamespace(get_model=lambda: "mock")))

        for model_name in ("flux-dev", "sdxl-base-1.0", "qwen-image-2.1", "flux-3-klein"):
            captured.clear()
            req = pe.ImprovePromptRequest(
                prompt="a woman holding a ⟦bright red umbrella⟧",
                model=model_name,
                level="expand",
                marked=True,
                scope_key="tab-s3-contract",
                target_language="French",
                drawn_values=["bright red umbrella"],
            )
            await pe.improve_prompt(req, session=None)
            assert len(captured) == 1
            sys_msg = captured[0][0]["content"]
            usr_msg = captured[0][1]["content"]
            assert isinstance(usr_msg, str)
            assert "Return only the rewritten prompt" not in usr_msg
            assert "Return only the tag list" not in usr_msg
            assert "Return only the final model prompt" not in usr_msg
            assert '{"prompt": "...", "values":' in usr_msg
            assert "no JSON" not in sys_msg
            assert "Output only the prompt" not in sys_msg
            assert "Output ONLY the comma-separated tag list" not in sys_msg
            assert '{"prompt":' in sys_msg

    async def test_ideogram_json_rejects_translated_text_element_when_placeholder_only_in_desc(
        self, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_to_ideogram(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                # Bad: keeps placeholder only in high_level_description while translating rendered text!
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Une enseigne au néon disant __VERBATIM_A__",
                        "compositional_deconstruction": {
                            "background": "Ruelle pluvieuse",
                            "elements": [
                                {"type": "text", "text": "OUVERT TARD", "desc": "néon rouge"},
                            ],
                        },
                    })
                )
            # Good: keeps placeholder in rendered text element too
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Une enseigne au néon disant __VERBATIM_A__",
                    "compositional_deconstruction": {
                        "background": "Ruelle pluvieuse",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "néon rouge"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_to_ideogram)

        out = await pp._to_ideogram_json(
            "a neon sign saying [OPEN LATE] in a rain-soaked alley",
            width=1024,
            height=1024,
            scope_key="tab-s4-text",
            target_language="French",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        assert parsed["compositional_deconstruction"]["elements"][0]["text"] == "OPEN LATE"

    async def test_seeding_preserves_valid_child_when_reading_batch_retry_times_out(self):
        entry = {
            "prompt": "a <little boy> feeding ducks with his grandmother",
            "segments": [],
            "slots": [
                {"id": "s1", "n": 1, "words": "little boy", "state": "ready", "line": 1},
            ],
            "readings": {
                "slots": [
                    {
                        "n": 1,
                        "kind": "person",
                        "label": "Boy",
                        "lead": "a",
                        "category": "",
                        "person": {
                            "noun": "little boy",
                            "presentation": "masculine",
                            "stated": {},
                            "vary": ["age", "descent", "hair"],
                            "outfit": "person.outfit.casual",
                            "people": "one",
                            "being": "human",
                        },
                    }
                ]
            },
            "lists": [],
        }

        calls = 0

        async def first_partial_then_slow(messages, project_id=None, max_tokens=80):
            nonlocal calls
            calls += 1
            if calls == 1:
                # Valid anyone="child", missing s1 -> triggers retry
                return json.dumps({"anyone": "child", "people": {}})
            await asyncio.sleep(0.5)
            return json.dumps({"people": {"s1": "child"}})

        cache = fluent_session.SessionCache({}, "s5-timeout-test")
        await seeding.narrow_seeds(
            entry,
            cache,
            first_partial_then_slow,
            seconds=0.05,
            fold_narrowing=True,
        )
        assert calls == 2
        assert entry["ages"]["anyone"] == "child"
        assert entry["ages"]["young"] is True
        assert entry["ages"]["youngest"] == "child"

    async def test_newer_prepare_sharing_inflight_read_still_settles_and_runs_age_batch(
        self, tmp_path, monkeypatch
    ):
        from prompt_programs import program as prep

        store = ProgramStore(tmp_path / "programs")
        monkeypatch.setattr(prep, "store_for", lambda profile_id=None: store)
        monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)
        async def _fake_fp(*a, **kw):
            return "mock-model"
        monkeypatch.setattr(prep, "model_fingerprint", _fake_fp)

        turn1_started = asyncio.Event()
        woman_gate = asyncio.Event()
        turn_prompts: List[str] = []

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            turn_prompts.append(text)
            if len(turn_prompts) == 1:
                turn1_started.set()
                await woman_gate.wait()
                return SimpleNamespace(text="```json\n" + json.dumps({
                    "slots": {
                        "s1": {
                            "kind": "person",
                            "label": "Woman",
                            "lead": "a",
                            "category": "",
                            "person": {
                                "noun": "woman",
                                "presentation": "feminine",
                                "stated": {},
                                "vary": ["age", "descent", "hair"],
                                "outfit": "person.outfit.casual",
                                "people": "one",
                                "being": "human",
                            },
                        },
                    },
                    "lists": {},
                    "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
                    "suggest": {
                        "phrases": [], "medium": "photo", "camera_stated": False,
                        "people": ["woman"], "face_described": False,
                        "light_stated": False, "setting_stated": True,
                        "setting_after": "", "time_stated": False,
                    },
                }) + "\n```")
            return SimpleNamespace(text="```json\n" + json.dumps({
                "slots": {
                    "s2": {
                        "kind": "person",
                        "label": "Barista",
                        "lead": "a",
                        "category": "",
                        "person": {
                            "noun": "barista",
                            "presentation": "any",
                            "stated": {},
                            "vary": ["age", "descent", "hair"],
                            "outfit": "person.outfit.casual",
                            "people": "one",
                            "being": "human",
                        },
                    },
                },
                "ages": {"anyone": "adult", "slots": {"s1": "adult", "s2": "adult"}},
            }) + "\n```")

        monkeypatch.setattr(scoped, "open_chat", lambda *_a, **_kw: asyncio.sleep(0, result=601))
        monkeypatch.setattr(scoped, "chat_for", lambda *_a, **_kw: asyncio.sleep(0, result=601))
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        # Prepare 1 starts parsing <woman> (slow)
        await slots.prepare(
            "a <woman> in a cafe",
            profile_id="p-s6-share",
            scope_key="tab-s6-share",
            start=True,
        )
        await asyncio.wait_for(turn1_started.wait(), timeout=2.0)

        # Prepare 2 shares <woman> on line 1 and adds <barista> on line 2 while Prepare 1 is in-flight
        p2 = await slots.prepare(
            "a <woman> in a cafe\ntalking to a <barista>",
            profile_id="p-s6-share",
            scope_key="tab-s6-share",
            start=True,
        )
        woman_gate.set()
        await slots.idle()

        stored_p2 = store.get(p2["key"])
        assert stored_p2 is not None
        assert stored_p2.get("ages") is not None
        assert set(stored_p2["ages"]["people"].keys()) == {"woman", "barista"}

    async def test_stale_edit_check_after_chat_rollover_does_not_overwrite_new_chat_cache(
        self, tmp_path, monkeypatch
    ):
        from prompt_programs import program as prep

        store = ProgramStore(tmp_path / "programs")
        monkeypatch.setattr(prep, "store_for", lambda profile_id=None: store)
        monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)
        async def _fake_fp(*a, **kw):
            return "mock-model"
        monkeypatch.setattr(prep, "model_fingerprint", _fake_fp)

        live_chat: Dict[str, int] = {}
        next_chat_id = 700

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_chat_id
            if key not in live_chat:
                next_chat_id += 1
                live_chat[key] = next_chat_id
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        old_edit_started = asyncio.Event()
        release_old_edit = asyncio.Event()

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            if chat_id == 701 and "velvet" in text:
                old_edit_started.set()
                await release_old_edit.wait()
                return SimpleNamespace(text="```json\n" + json.dumps({
                    "slots": {
                        "s1": {
                            "kind": "free",
                            "label": "OldCat",
                            "lead": "a",
                            "category": "",
                            "free": {"stated": {}, "vary": ["coat"]},
                        }
                    },
                    "ages": {"anyone": "none", "slots": {}},
                }) + "\n```")
            label = "OldCat" if chat_id == 701 else "NewCat"
            return SimpleNamespace(text="```json\n" + json.dumps({
                "slots": {
                    "s1": {
                        "kind": "free",
                        "label": label,
                        "lead": "a",
                        "category": "",
                        "free": {"stated": {}, "vary": ["coat"]},
                    }
                },
                "lists": {},
                "ages": {"anyone": "none", "slots": {}},
                "suggest": {
                    "phrases": [], "medium": "photo", "camera_stated": False,
                    "people": [], "face_described": False, "light_stated": False,
                    "setting_stated": False, "setting_after": "", "time_stated": False,
                },
            }) + "\n```")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        # Chat 701 reads <cat> as OldCat
        first = await slots.prepare("a <cat> on a mat", profile_id="p-s8-roll", scope_key="tab-s8-roll", start=True)
        await slots.idle()

        # Chat 701 edits line 1 -> launches unified delta parse holding OldCat
        await slots.prepare(
            "a <cat> on a velvet mat",
            profile_id="p-s8-roll",
            scope_key="tab-s8-roll",
            shown=first["key"],
            start=True,
        )
        await asyncio.wait_for(old_edit_started.wait(), timeout=2.0)

        # Roll over to Chat 702 and read the edited prompt fresh as NewCat
        await fluent_session.end_session("tab-s8-roll", profile_id="p-s8-roll")
        second = await slots.prepare(
            "a <cat> on a velvet mat",
            profile_id="p-s8-roll",
            scope_key="tab-s8-roll",
            start=True,
        )
        # Release Chat 701's stale turn after Chat 702 starts
        release_old_edit.set()
        await slots.idle()

        after = await slots.prepare(
            "a <cat> on a velvet mat",
            profile_id="p-s8-roll",
            scope_key="tab-s8-roll",
            start=False,
        )
        assert after["key"] == second["key"]
        assert after["slots"][0]["label"] == "NewCat"

    async def test_input_roles_cache_and_inflight_key_invalidated_after_idle_sweep(
        self, monkeypatch
    ):
        from types import SimpleNamespace
        from llm_resolver import get_effective_llm_config
        from routes import prompt_programs as pp_routes

        live_chat: Dict[str, int] = {}
        next_chat_id = 800

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_chat_id
            if key not in live_chat:
                next_chat_id += 1
                live_chat[key] = next_chat_id
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        turn_chat_ids: List[int] = []

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            turn_chat_ids.append(chat_id)
            role = "reference" if chat_id == 801 else "change"
            return SimpleNamespace(
                text=json.dumps({"images": [{"image": 1, "role": role, "gives": "subject"}]})
            )

        async def fake_llm_config(role, project_id=None):
            return object()

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_llm_config)
        monkeypatch.setattr("core.profile_context.get_current_profile", lambda: "p-s10")
        assert get_effective_llm_config is not None

        # Chat 801 classifies input roles on submit
        roles1 = await input_roles.roles_for_submit(
            prompt="make the jacket green",
            instructions=None,
            count=1,
            project_id=None,
            scope_key="tab-s10",
            profile_id="p-s10",
        )
        assert roles1 is not None and roles1[0].role == "reference"
        assert turn_chat_ids == [801]

        # Simulate DB idle sweep removing Chat 801 WITHOUT calling end_session()
        live_chat.pop("tab-s10")

        # 1) Submit must NOT reuse Chat 801's cached roles; must open Chat 802 and re-classify
        roles2 = await input_roles.roles_for_submit(
            prompt="make the jacket green",
            instructions=None,
            count=1,
            project_id=None,
            scope_key="tab-s10",
            profile_id="p-s10",
        )
        assert roles2 is not None and roles2[0].role == "change"
        assert turn_chat_ids == [801, 802]

        # 2) Simulate another idle sweep -> edit-only prepare must ALSO observe the rollover and re-run
        live_chat.pop("tab-s10")
        from providers.registry import ProviderRegistry
        qwen_desc = SimpleNamespace(
            model="qwen-image-2.1",
            model_vendor="qwen",
            task_type="image-to-image",
            name="Qwen Image 2.1",
            metadata={},
            parameter_schema={"properties": {}},
        )
        monkeypatch.setattr(
            ProviderRegistry.get_instance(),
            "get_tool",
            lambda tid: ("runware", qwen_desc) if tid == "runware:qwen-image-2.1" else None,
        )

        req = pp_routes.PrepareRequest(
            prompt="make the jacket green",
            tool_id="runware:qwen-image-2.1",
            task_type="image-to-image",
            parameters={},
            scope_key="tab-s10",
            input_image_count=1,
        )
        res = await pp_routes._prepare(req)
        assert res == {"unsupported": "qwen-image-2.1-edit"}
        await slots.idle()
        assert turn_chat_ids == [801, 802, 803]

    async def test_partial_child_ages_survive_cache_only_poll_and_retry_only_missing(
        self, tmp_path, monkeypatch
    ):
        from prompt_programs import ages, narrow as narrow_mod, program as prep

        store = ProgramStore(tmp_path / "programs")
        monkeypatch.setattr(prep, "store_for", lambda profile_id=None: store)
        monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)
        monkeypatch.setattr(narrow_mod, "NARROW_SECONDS", 0.05)

        async def _fake_fp(*a, **kw):
            return "mock-model"

        monkeypatch.setattr(prep, "model_fingerprint", _fake_fp)

        live_chat: Dict[str, int] = {"tab-s5-poll": 510}

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        age_prompts: List[str] = []

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            if "ParsedPrompt" in text or "I couldn't apply" in text:
                # Unified parse parses <little boy> and anyone="child", leaving slot s1 age missing
                return SimpleNamespace(text="```json\n" + json.dumps({
                    "slots": {
                        "s1": {
                            "kind": "person",
                            "label": "Boy",
                            "lead": "a",
                            "category": "",
                            "person": {
                                "noun": "little boy",
                                "presentation": "masculine",
                                "stated": {},
                                "vary": ["age", "descent", "hair"],
                                "outfit": "person.outfit.casual",
                                "people": "one",
                                "being": "human",
                            },
                        }
                    },
                    "lists": {},
                    "ages": {"anyone": "child", "slots": {}},
                    "suggest": {
                        "phrases": [], "medium": "photo", "camera_stated": False,
                        "people": ["little boy"], "face_described": False,
                        "light_stated": False, "setting_stated": False,
                        "setting_after": "", "time_stated": False,
                    },
                }) + "\n```")
            age_prompts.append(text)
            if len(age_prompts) == 1:
                # Fallback reading_batch attempt 1: times out past NARROW_SECONDS (0.05s)
                await asyncio.sleep(0.5)
                return SimpleNamespace(text=json.dumps({"people": {"little_boy": "child"}}))
            # Retry on next live prepare: asks ONLY for little_boy (not anyone)
            assert '"anyone"' not in text
            return SimpleNamespace(text=json.dumps({"people": {"little_boy": "child"}}))

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        assert ages.AGES_VERSION

        await slots.prepare(
            "a <little boy> feeding ducks with his grandmother",
            profile_id="p-s5-poll",
            scope_key="tab-s5-poll",
            start=True,
        )
        await slots.idle()

        # Cache-only poll MUST preserve anyone="child" / youngest="child" (not wipe ages=None)
        polled = await slots.prepare(
            "a <little boy> feeding ducks with his grandmother",
            profile_id="p-s5-poll",
            scope_key="tab-s5-poll",
            start=False,
        )
        assert polled["ages"] is not None
        assert polled["ages"]["anyone"] == "child"
        assert polled["ages"]["young"] is True
        assert polled["ages"]["youngest"] == "child"
        assert polled["seeds_pending"] == ["little_boy"]
        assert polled["reading"] is True

        # Next live prepare retries ONLY the missing little_boy and finishes cleanly
        await slots.prepare(
            "a <little boy> feeding ducks with his grandmother",
            profile_id="p-s5-poll",
            scope_key="tab-s5-poll",
            start=True,
        )
        await slots.idle()
        done = await slots.prepare(
            "a <little boy> feeding ducks with his grandmother",
            profile_id="p-s5-poll",
            scope_key="tab-s5-poll",
            start=False,
        )
        assert done["ages"]["anyone"] == "child"
        assert done["ages"]["people"]["little_boy"] == "child"
        assert done["seeds_pending"] == []
        assert done["reading"] is False
        assert len(age_prompts) == 2

    async def test_rapid_edits_on_cached_slot_recheck_latest_scene_and_settle_latest_prompt(
        self, tmp_path, monkeypatch
    ):
        from prompt_programs import program as prep

        store = ProgramStore(tmp_path / "programs")
        monkeypatch.setattr(prep, "store_for", lambda profile_id=None: store)
        monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)

        async def _fake_fp(*a, **kw):
            return "mock-model"

        monkeypatch.setattr(prep, "model_fingerprint", _fake_fp)

        edit_1_started = asyncio.Event()
        release_edit_1 = asyncio.Event()
        seen_turns: List[str] = []

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            seen_turns.append(text)
            if "in a cafe" in text and "train station" not in text:
                edit_1_started.set()
                await release_edit_1.wait()
            if len(seen_turns) == 1:
                return SimpleNamespace(text="```json\n" + json.dumps({
                    "slots": {
                        "s1": {
                            "kind": "person",
                            "label": "Woman",
                            "lead": "a",
                            "category": "",
                            "person": {
                                "noun": "woman",
                                "presentation": "feminine",
                                "stated": {},
                                "vary": ["age", "descent", "hair"],
                                "outfit": "person.outfit.casual",
                                "people": "one",
                                "being": "human",
                            },
                        }
                    },
                    "lists": {},
                    "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
                    "suggest": {
                        "phrases": [], "medium": "photo", "camera_stated": False,
                        "people": ["woman"], "face_described": False,
                        "light_stated": False, "setting_stated": True,
                        "setting_after": "", "time_stated": False,
                    },
                }) + "\n```")
            return SimpleNamespace(text="```json\n" + json.dumps({
                "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
            }) + "\n```")

        monkeypatch.setattr(scoped, "open_chat", lambda *_a, **_kw: asyncio.sleep(0, result=610))
        monkeypatch.setattr(scoped, "chat_for", lambda *_a, **_kw: asyncio.sleep(0, result=610))
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        # Initial read caches <woman> with rest="in a quiet room"
        p0 = await slots.prepare(
            "a <woman>\nin a quiet room",
            profile_id="p-s6-rapid",
            scope_key="tab-s6-rapid",
            start=True,
        )
        await slots.idle()

        # Rapid edit 1: starts delta parse for "in a cafe"
        p1 = await slots.prepare(
            "a <woman>\nin a cafe",
            profile_id="p-s6-rapid",
            scope_key="tab-s6-rapid",
            shown=p0["key"],
            start=True,
        )
        await asyncio.wait_for(edit_1_started.wait(), timeout=2.0)

        # Rapid edit 2 while edit 1 is in-flight (<woman> is cached!)
        p2 = await slots.prepare(
            "a <woman>\nin a train station",
            profile_id="p-s6-rapid",
            scope_key="tab-s6-rapid",
            shown=p1["key"],
            start=True,
        )
        release_edit_1.set()
        await slots.idle()

        # Edit 2 MUST settle with ages for "in a train station"!
        assert any("train station" in t for t in seen_turns)
        latest = store.get(p2["key"])
        assert latest is not None
        assert latest.get("ages") is not None
        assert latest.get("seeds_pending") == []

    async def test_pool_writer_bound_to_session_id_stops_without_reopening_chat_after_end(
        self, tmp_path, monkeypatch
    ):
        from prompt_programs import fluent

        live_chat: Dict[str, int] = {"tab-s8-writer": 71}
        open_calls: List[str] = []
        fork_chat_ids: List[int] = []

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            open_calls.append(key)
            live_chat[key] = 72
            return 72

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_stream_persistent_fork(profile_id, chat_id, text, **kwargs):
            fork_chat_ids.append(chat_id)
            # End the tab's Fluent chat during Turn 1
            if len(fork_chat_ids) == 1:
                await fluent_session.end_session("tab-s8-writer", profile_id=profile_id)
            yield json.dumps({"fixed": "none"}) + "\n"
            for i in range(1, variants.N_OTHER + 1):
                yield json.dumps({"n": i, "text": f"striped tabby cat take {i} in daylight"}) + "\n"

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "stream_persistent_fork", fake_stream_persistent_fork)

        # Observe chat 71 in session state
        sid = await fluent_session.live_session_id("tab-s8-writer", profile_id="p-s8-w", create=False)
        assert sid == "chat:71"

        entry = {
            "prompt": "a <cat> on a mat",
            "scope_key": "tab-s8-writer",
            "session_id": sid,
            "slots": [{"id": "s1", "words": "cat", "span": [2, 7], "kind": "free", "pool": "c" * 32}],
            "seeds": {"s1": {"v": 1, "kind": "free", "banks": [], "folded": True}},
            "seeds_pending": [],
        }
        job = fluent.slot_job(entry, entry["slots"][0], profile_id="p-s8-w")
        assert job is not None and job.session_id == "chat:71"

        store = VariantStore(tmp_path / "pools")
        writer = PoolWriter(store)
        writer.attach()
        assert writer.submit(job)
        await writer.drain()

        # Subsequent "More" bound to ended chat:71 MUST stop cleanly and NEVER reopen chat 72!
        more_job = Job(
            key="c" * 32,
            slot=job.slot,
            seeds=job.seeds,
            role="more",
            scope_key="tab-s8-writer",
            profile_id="p-s8-w",
            session_id="chat:71",
        )
        await writer.more(more_job)

        assert fork_chat_ids == [71]
        assert open_calls == []
        assert "tab-s8-writer" not in live_chat
        assert len(store.variants("c" * 32)) >= variants.N_OTHER
        assert writer.failed("c" * 32) is None

    async def test_ideogram_json_rejects_partially_translated_shared_text_field_and_allows_non_lettering(
        self, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_to_ideogram(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                # Bad: __VERBATIM_A__ is in text, but __VERBATIM_B__ was translated in the same text field!
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Une enseigne disant __VERBATIM_A__ et __VERBATIM_B__",
                        "compositional_deconstruction": {
                            "background": "Ruelle",
                            "elements": [
                                {"type": "text", "text": "__VERBATIM_A__ et SORTEZ MAINTENANT", "desc": "néon"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Une enseigne disant __VERBATIM_A__ et __VERBATIM_B__",
                    "compositional_deconstruction": {
                        "background": "Ruelle",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__ et __VERBATIM_B__", "desc": "néon"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_to_ideogram)

        out = await pp._to_ideogram_json(
            "a neon sign saying [OPEN LATE] and [EXIT NOW] in an alley",
            width=1024,
            height=1024,
            scope_key="tab-s4-shared",
            target_language="French",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        assert parsed["compositional_deconstruction"]["elements"][0]["text"] == "OPEN LATE et EXIT NOW"

        # Non-lettering verbatim segment in description/style remains allowed alongside templated text field
        calls.clear()

        async def fake_to_ideogram_mixed(req):
            calls.append(req.prompt)
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Une enseigne disant __VERBATIM_A__, photographiée sur __VERBATIM_B__",
                    "compositional_deconstruction": {
                        "background": "Ruelle",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "néon"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_to_ideogram_mixed)
        out2 = await pp._to_ideogram_json(
            "a neon sign saying [OPEN LATE], shot on [Kodak Portra 400]",
            width=1024,
            height=1024,
            scope_key="tab-s4-mixed",
            target_language="French",
        )
        assert len(calls) == 1
        parsed2 = json.loads(out2)
        assert parsed2["compositional_deconstruction"]["elements"][0]["text"] == "OPEN LATE"
        assert "Kodak Portra 400" in parsed2["high_level_description"]

    async def test_scheduled_input_roles_does_not_reopen_ended_chat_between_check_and_turn(
        self, monkeypatch
    ):
        live_chat: Dict[str, int] = {}
        open_calls: List[int] = []
        turn_calls: List[int] = []
        next_id = 900

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
                open_calls.append(next_id)
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            turn_calls.append(chat_id)
            return SimpleNamespace(text=json.dumps({"images": [{"image": 1, "role": "change", "gives": "subject"}]}))

        # Interleave: end chat 901 right as read_in_session begins (after _go passed its initial live check)
        real_read_in_session = input_roles.read_in_session

        async def interleaved_read_in_session(**kwargs):
            await fluent_session.end_session("tab-s10-race", profile_id="p-s10-race")
            return await real_read_in_session(**kwargs)

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(input_roles, "read_in_session", interleaved_read_in_session)

        await slots._schedule_input_roles(
            "tab-s10-race",
            "make the hat blue",
            1,
            profile_id="p-s10-race",
            project_id=None,
        )
        await slots.idle()

        # Opened chat 901 once during scheduling; NEVER opened chat 902 and NEVER posted old prompt!
        assert open_calls == [901]
        assert turn_calls == []
        assert "tab-s10-race" not in live_chat

    async def test_combined_improve_translate_adapts_ltx_sdxl_guides_and_retries_empty_reply(
        self, generation_db_session, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        captured: List[List[Dict[str, Any]]] = []

        async def fake_cfg(*a, **kw):
            return SimpleNamespace(provider="openai", get_model=lambda: "mock-model")

        async def fake_complete_inspect(*, llm_config=None, messages=None, **kwargs):
            captured.append(list(messages or []))
            return json.dumps({"prompt": "Un lever de soleil doré", "values": {"1": "lever de soleil"}})

        monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_cfg)
        monkeypatch.setattr(pe, "llm_complete_text", fake_complete_inspect)

        # 1) LTX-2.5 French request must NOT say "in English"
        req_ltx = pe.ImprovePromptRequest(
            prompt="a slow pan across a ⟦sunrise⟧ valley",
            model="ltx-2.5",
            is_video=True,
            level="expand",
            marked=True,
            scope_key="tab-s3-ltx",
            target_language="French",
            drawn_values=["sunrise"],
        )
        await pe.improve_prompt(req_ltx, session=None)
        sys_ltx = captured[-1][0]["content"]
        assert "in English" not in sys_ltx
        assert 'JSON "prompt" field' in sys_ltx

        # 2) SDXL French request must NOT tell the model to copy marked lighting verbatim ("copied as it is" / "with its marks")
        req_sdxl = pe.ImprovePromptRequest(
            prompt="a woman at ⟦sunrise⟧",
            model="sdxl-base-1.0",
            level="expand",
            marked=True,
            scope_key="tab-s3-sdxl",
            target_language="French",
            drawn_values=["sunrise"],
        )
        await pe.improve_prompt(req_sdxl, session=None)
        sys_sdxl = captured[-1][0]["content"]
        assert "copied as it is" not in sys_sdxl
        assert "with its marks" not in sys_sdxl
        assert 'JSON "prompt" field' in sys_sdxl

        # 3) Empty reply on attempt 1 MUST reach pipeline retry loop with JSON reminder (not bypass to standalone translate!)
        retry_calls: List[List[Dict[str, Any]]] = []

        async def fake_complete_empty_then_ok(*, llm_config=None, messages=None, **kwargs):
            retry_calls.append(list(messages or []))
            if len(retry_calls) == 1:
                return "   "
            return json.dumps({
                "prompt": "Une femme tenant un parapluie rouge vif sous la pluie",
                "values": {"1": "parapluie rouge vif"},
            })

        async def fail_translate(*args, **kwargs):
            raise AssertionError("standalone translate must not run when empty combined reply succeeds on retry")

        monkeypatch.setattr(pe, "llm_complete_text", fake_complete_empty_then_ok)
        monkeypatch.setattr(pe, "translate_prompt", fail_translate)

        prompt = "a woman holding a bright red umbrella"
        span = (prompt.index("bright red umbrella"), len(prompt))
        out = await pp.run_prompt_pipeline(
            SimpleNamespace(async_session_maker=generation_db_session),
            prompt,
            {
                "autoImprove": {"enabled": True, "mode": "image", "model": "flux"},
                "translate": {"enabled": True, "language": "fr"},
                "fluentScopeKey": "tab-s3-empty-retry",
            },
            model="flux",
            level="expand",
            fixed_spans=[span],
        )
        assert len(retry_calls) == 2
        assert '{"prompt": "...", "values":' in retry_calls[1][-1]["content"]
        assert "parapluie rouge vif" in out

    async def test_r4_1_cached_read_keeps_original_scene_across_concurrent_prepare_gap(
        self, tmp_path, monkeypatch
    ):
        from prompt_programs import program as prep

        store = ProgramStore(tmp_path / "programs")
        monkeypatch.setattr(prep, "store_for", lambda profile_id=None: store)
        monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)

        async def _fake_fp(*a, **kw):
            return "mock-model"

        monkeypatch.setattr(prep, "model_fingerprint", _fake_fp)

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 901

        async def fake_chat_for(profile_id, kind_name, key):
            return 901

        seen_turns: List[str] = []

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            seen_turns.append(text)
            if len(seen_turns) == 1:
                return SimpleNamespace(text="```json\n" + json.dumps({
                    "slots": {
                        "s1": {
                            "kind": "person",
                            "label": "Young woman",
                            "lead": "a",
                            "category": "",
                            "person": {
                                "noun": "young woman",
                                "presentation": "feminine",
                                "stated": {},
                                "vary": ["hair", "outfit"],
                                "outfit": "person.outfit.casual",
                                "people": "one",
                                "being": "human",
                            },
                        },
                    },
                    "lists": {},
                    "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
                    "suggest": {
                        "phrases": [], "medium": "photo", "camera_stated": False,
                        "people": ["young woman"], "face_described": False,
                        "light_stated": False, "setting_stated": True,
                        "setting_after": "", "time_stated": False,
                    },
                }) + "\n```")
            return SimpleNamespace(text="```json\n" + json.dumps({
                "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
            }) + "\n```")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        # Pause inside _unified_parse_job right after ensure_parsed caches the café reading (before liveness check finishes)
        post_read_hit = asyncio.Event()
        release_post_read = asyncio.Event()
        orig_live = slots._is_prompt_session_live
        live_calls = 0

        async def gated_live(p):
            nonlocal live_calls
            live_calls += 1
            if live_calls == 2:
                post_read_hit.set()
                await release_post_read.wait()
            return await orig_live(p)

        monkeypatch.setattr(slots, "_is_prompt_session_live", gated_live)

        p_cafe = "a <young woman>\nin a sunlit cafe"
        p_station = "a <young woman>\nat a crowded train station"

        await slots.prepare(p_cafe, profile_id="p-r4-1", scope_key="tab-r4-1", start=True)
        await asyncio.wait_for(post_read_hit.wait(), timeout=2.0)

        # Newer prepare arrives in the gap after ensure_parsed cached café but before _unified_parse_job finishes!
        station_mid = await slots.prepare(p_station, profile_id="p-r4-1", scope_key="tab-r4-1", start=True)
        assert station_mid["reading"] is True

        release_post_read.set()
        await slots.idle()

        assert len(seen_turns) == 2
        assert "in a sunlit cafe" in seen_turns[1]
        assert "at a crowded train station" in seen_turns[1]

    async def test_r4_2_pending_age_never_draws_from_existing_adult_pool(self, tmp_path, monkeypatch):
        from prompt_programs import ages, narrow as narrow_mod, program as prep
        from prompt_programs.fill import fill
        from prompt_programs.fluent import Variants
        from prompt_programs.variant_pools import VariantStore

        store = ProgramStore(tmp_path / "programs")
        vstore = VariantStore(tmp_path / "pools")
        monkeypatch.setattr(prep, "store_for", lambda profile_id=None: store)
        monkeypatch.setattr(prep, "on_prepared", lambda *a, **kw: None)
        monkeypatch.setattr(narrow_mod, "NARROW_SECONDS", 0.05)

        async def _fake_fp(*a, **kw):
            return "mock-model"

        monkeypatch.setattr(prep, "model_fingerprint", _fake_fp)

        chat_ids = {"tab-r4-2-adult": 902, "tab-r4-2-pending": 9020}

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return chat_ids[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return chat_ids.get(key)

        person_slot = {
            "kind": "person",
            "label": "Person",
            "lead": "a",
            "category": "",
            "person": {
                "noun": "person",
                "presentation": "neutral",
                "stated": {},
                "vary": ["age", "hair"],
                "outfit": "person.outfit.casual",
                "people": "one",
                "being": "human",
            },
        }
        empty_suggest = {
            "phrases": [], "medium": "photo", "camera_stated": False,
            "people": ["person"], "face_described": False,
            "light_stated": False, "setting_stated": True,
            "setting_after": "", "time_stated": False,
        }

        # First settle an adult session with the same slot text to learn the exact adult pool key
        async def adult_turn(profile_id, chat_id, text, *, timeout=120.0):
            return SimpleNamespace(text="```json\n" + json.dumps({
                "slots": {"s1": person_slot},
                "lists": {},
                "ages": {"anyone": "adult", "slots": {"s1": "adult"}},
                "suggest": empty_suggest,
            }) + "\n```")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "run_turn", adult_turn)
        assert ages.AGES_VERSION

        await slots.prepare("a <person> in a park", profile_id="p-r4-2", scope_key="tab-r4-2-adult", start=True)
        await slots.idle()
        adult_entry = await slots.prepare("a <person> in a park", profile_id="p-r4-2", scope_key="tab-r4-2-adult", start=False)
        adult_pool = adult_entry["slots"][0]["pool"]
        assert adult_pool
        vstore.append(adult_pool, {"variants": [{"text": "bearded 42-year-old executive", "seeds": {"age": "42"}}]})

        # New session whose unified parse omits ages and fallback age classification times out (ages=None)
        async def timeout_turn(profile_id, chat_id, text, *, timeout=120.0):
            if "ParsedPrompt" in text or "I couldn't apply" in text:
                return SimpleNamespace(text="```json\n" + json.dumps({
                    "slots": {"s1": person_slot},
                    "lists": {},
                    "ages": {"anyone": "", "slots": {}},
                    "suggest": empty_suggest,
                }) + "\n```")
            await asyncio.sleep(0.5)
            return SimpleNamespace(text="{}")

        monkeypatch.setattr(scoped, "run_turn", timeout_turn)
        await slots.prepare("a <person> in a park", profile_id="p-r4-2", scope_key="tab-r4-2-pending", start=True)
        await slots.idle()
        pending_entry = await slots.prepare("a <person> in a park", profile_id="p-r4-2", scope_key="tab-r4-2-pending", start=False)
        assert pending_entry["seeds_pending"] == ["person"]

        drawn = fill(pending_entry, seed=1, options=Variants(vstore))
        assert drawn.prompt == "A person in a park"
        assert "executive" not in drawn.prompt
        assert drawn.draws[0].pool == ""

        # Picker view also hides the adult pool variants and reports state="writing"
        from prompt_programs import fluent as fluent_mod
        monkeypatch.setattr(fluent_mod, "_store", lambda profile_id=None: vstore)
        monkeypatch.setattr(fluent_mod, "_writer", lambda profile_id=None: None)
        pv = fluent_mod.pool_view(pending_entry, profile_id="p-r4-2")
        assert pv["choices"]["person"]["variants"] == []
        assert pv["choices"]["person"]["state"] == "writing"

    async def test_r4_3_queued_suggest_and_kind_of_never_reopen_ended_chat(self, monkeypatch):
        from prompt_programs import suggest as suggest_mod

        live_chat: Dict[str, int] = {"tab-r4-3": 903}
        opened: List[int] = []
        parent_calls = 0

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            if key not in live_chat:
                live_chat[key] = 9030 + len(opened)
                opened.append(live_chat[key])
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_run_turn(profile_id, chat_id, text, **kwargs):
            nonlocal parent_calls
            parent_calls += 1
            raise AssertionError("stale suggest/kind_of must not run a parent turn after /end")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        # Observe live session chat:903, then end it before suggest/kind_of run with that session_id
        sid = await fluent_session.live_session_id("tab-r4-3", profile_id="p-r4-3", create=False)
        assert sid == "chat:903"
        await fluent_session.end_session("tab-r4-3", profile_id="p-r4-3")

        s_res = await suggest_mod.suggest(
            "a woman in a red coat", scope_key="tab-r4-3", profile_id="p-r4-3", session_id=sid,
        )
        k_res = await suggest_mod.kind_of(
            "a woman in a red coat", 13, 21, scope_key="tab-r4-3", profile_id="p-r4-3", session_id=sid,
        )
        assert s_res == {"phrases": [], "adds": []}
        assert k_res == ""
        assert parent_calls == 0
        assert opened == []
        assert "tab-r4-3" not in live_chat

        # Also test /end between suggest attempt 1 (unreadable reply) and attempt 2 (retry)
        live_chat["tab-r4-3-retry"] = 904
        retry_turns = 0

        async def retry_run_turn(profile_id, chat_id, text, **kwargs):
            nonlocal retry_turns
            retry_turns += 1
            if retry_turns == 1:
                await fluent_session.end_session("tab-r4-3-retry", profile_id="p-r4-3")
                return SimpleNamespace(text="not json at all")
            raise AssertionError("retry must not run after /end")

        monkeypatch.setattr(scoped, "run_turn", retry_run_turn)
        s_retry = await suggest_mod.suggest("a woman in a red coat", scope_key="tab-r4-3-retry", profile_id="p-r4-3")
        assert s_retry == {"phrases": [], "adds": []}
        assert retry_turns == 1
        assert opened == []

    async def test_r4_4_ideogram_validator_requires_text_element_for_lettering_and_allows_separate_unprotected_text(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        # 1) [STOP] tucked only into an object description with ZERO text elements MUST be rejected
        calls: List[str] = []

        async def fake_no_text_then_ok(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "A red octagonal street sign",
                        "compositional_deconstruction": {
                            "background": "Street corner",
                            "elements": [
                                {"type": "obj", "desc": "red sign reading __VERBATIM_A__"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "A red octagonal street sign",
                    "compositional_deconstruction": {
                        "background": "Street corner",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "white block lettering"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_no_text_then_ok)
        out = await pp._to_ideogram_json(
            "a red [STOP] sign on a street corner",
            width=1024,
            height=1024,
            scope_key="tab-r4-4-notext",
            target_language="French",
        )
        assert len(calls) == 2
        assert json.loads(out)["compositional_deconstruction"]["elements"][0]["text"] == "STOP"

        # 2) Valid mixed content: STOP and gate 4 in separate text elements + [Kodak Portra 400] in description -> ACCEPTED
        calls.clear()

        async def fake_mixed_valid(req):
            calls.append(req.prompt)
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Photographie sur __VERBATIM_B__ d'un panneau __VERBATIM_A__ près de la porte 4",
                    "compositional_deconstruction": {
                        "background": "Tarmac",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "red sign"},
                            {"type": "text", "text": "gate 4", "desc": "painted number"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_mixed_valid)
        out2 = await pp._to_ideogram_json(
            "a sign saying [STOP] beside gate 4, shot on [Kodak Portra 400]",
            width=1024,
            height=1024,
            scope_key="tab-r4-4-mixed",
            target_language="French",
        )
        assert len(calls) == 1
        parsed2 = json.loads(out2)
        assert [e["text"] for e in parsed2["compositional_deconstruction"]["elements"]] == ["STOP", "gate 4"]
        assert "Kodak Portra 400" in parsed2["high_level_description"]

    async def test_r4_5_assembled_guides_have_no_conflicting_english_or_exact_marked_copy_rules(
        self, monkeypatch
    ):
        from routes import prompt_enhancement as pe

        captured: List[List[Dict[str, Any]]] = []

        async def fake_cfg(*a, **kw):
            return SimpleNamespace(provider="openai", get_model=lambda: "mock-model")

        async def fake_complete(*, llm_config=None, messages=None, **kwargs):
            captured.append(list(messages))
            return json.dumps({"prompt": "Une femme en manteau rouge", "values": {"1": "manteau rouge"}})

        monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_cfg)
        monkeypatch.setattr(pe, "llm_complete_text", fake_complete)

        models_to_audit = [
            ("flux", False),
            ("krea-2", False),
            ("sdxl-base-1.0", False),
            ("qwen-image-2.1", False),
            ("ltx-2.5", True),
            ("minimax-h3-image", False),
            ("flux-3-klein", False),
        ]
        for model_name, is_video in models_to_audit:
            for drawn in ([], ["red coat"]):
                req = pe.ImprovePromptRequest(
                    prompt="a woman in a ⟦red coat⟧",
                    model=model_name,
                    is_video=is_video,
                    level="expand",
                    marked=True,
                    scope_key=f"tab-r4-5-{model_name}",
                    target_language="French",
                    drawn_values=drawn,
                )
                await pe.improve_prompt(req, session=None)
                sys_prompt = captured[-1][0]["content"]
                cleaned = sys_prompt.replace("English double quotation marks", "")
                assert "one long English paragraph" not in cleaned, model_name
                assert "in English" not in cleaned, model_name
                assert "All prose is English" not in cleaned, model_name
                assert "marked⟧ value exactly" not in sys_prompt, model_name
                assert "copied as it is" not in sys_prompt, model_name
                assert "with its marks" not in sys_prompt, model_name
                assert "Copy every ⟦marked⟧" not in sys_prompt, model_name
                if drawn:
                    assert "no JSON" not in sys_prompt, model_name
                    assert 'JSON "prompt" field' in sys_prompt, model_name

    async def test_r4_6_fork_lookup_error_maps_to_stale_session_without_recording_writer_failure(
        self, tmp_path, monkeypatch
    ):
        from prompt_programs.variant_pools import Job, PoolWriter, VariantStore
        from prompt_programs.variants import Seeds, Slot

        vstore = VariantStore(tmp_path / "pools")
        live_chat: Dict[str, int] = {"tab-r4-6": 906}

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_run_forked_deleted(profile_id, chat_id, text, **kwargs):
            # Parent chat was deleted right between chat_for and fork execution
            live_chat.pop("tab-r4-6", None)
            raise LookupError("no such chat")

        async def fake_stream_forked_deleted(profile_id, chat_id, text, **kwargs):
            live_chat.pop("tab-r4-6", None)
            raise LookupError("no such chat")
            yield  # pragma: no cover

        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_deleted)
        monkeypatch.setattr(scoped, "stream_forked_turn", fake_stream_forked_deleted)
        monkeypatch.setattr(scoped, "stream_persistent_fork", fake_stream_forked_deleted)

        # Direct ask_forked maps LookupError -> StaleSessionError
        with pytest.raises(fluent_session.StaleSessionError):
            await fluent_session.ask_forked(
                "tab-r4-6",
                [{"role": "user", "content": "hi"}],
                profile_id="p-r4-6",
                expected_session_id="chat:906",
            )

        # PoolWriter.run stops cleanly without tallying a failure or setting _failed
        live_chat["tab-r4-6"] = 906
        pool_key = "f" * 32
        writer = PoolWriter(vstore)
        job = Job(
            key=pool_key,
            slot=Slot(words="coat", prompt="a woman in a <coat>", span=(13, 19), kind="free"),
            seeds=Seeds(),
            scope_key="tab-r4-6",
            profile_id="p-r4-6",
            session_id="chat:906",
        )
        await writer.run(job)
        assert pool_key not in writer._failed
        assert (vstore.session(pool_key) or {}).get("failures", 0) == 0

    async def test_r5_1_suggest_routes_bind_session_before_model_name_lookup(
        self, monkeypatch
    ):
        from prompt_programs import suggest as suggest_mod
        from routes import prompt_programs as rp

        live_chat: Dict[str, int] = {}
        opened: List[int] = []
        turns: List[int] = []
        next_id = 1000

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
                opened.append(next_id)
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            turns.append(chat_id)
            return SimpleNamespace(text="hairstyle")

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(rp, "get_current_profile", lambda: "p-r5-1")

        # Establish chat 1 for tab-r5-1
        sid1 = await fluent_session.live_session_id("tab-r5-1", profile_id="p-r5-1", create=True)
        assert sid1 == "chat:1001"

        paused_kind = asyncio.Event()
        paused_suggest = asyncio.Event()
        release = asyncio.Event()
        call_n = 0

        async def pausing_model_name(project_id=None):
            nonlocal call_n
            call_n += 1
            if call_n == 1:
                paused_kind.set()
            else:
                paused_suggest.set()
            await release.wait()
            return "test-model"

        monkeypatch.setattr(suggest_mod, "model_name", pausing_model_name)

        kind_task = asyncio.create_task(
            rp.suggest_kind(
                rp.SuggestKindRequest(
                    prompt="a woman with short bob hair",
                    start=13,
                    end=22,
                    scope_key="tab-r5-1",
                )
            )
        )
        suggest_task = asyncio.create_task(
            rp.suggest_slots(
                rp.SuggestRequest(
                    prompt="a woman with short bob hair",
                    scope_key="tab-r5-1",
                )
            )
        )
        await asyncio.wait_for(paused_kind.wait(), timeout=2.0)
        await asyncio.wait_for(paused_suggest.wait(), timeout=2.0)

        # End the tab session while both requests are paused at model_name()
        assert await fluent_session.end_session("tab-r5-1", profile_id="p-r5-1") is True
        release.set()

        kind_out = await kind_task
        suggest_out = await suggest_task
        assert kind_out == {"kind": ""}
        assert suggest_out == {"phrases": [], "adds": [], "canceled": True}
        # Neither request reopened a second chat or ran a turn after /end
        assert opened == [1001]
        assert turns == []

    async def test_r5_2_element_resolver_does_not_share_inflight_across_session_rollover(
        self, monkeypatch
    ):
        from elements import resolver as er

        live_chat: Dict[str, int] = {}
        turns_by_chat: List[int] = []
        next_id = 1100
        chat1_entered = asyncio.Event()
        release_chat1 = asyncio.Event()

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            turns_by_chat.append(chat_id)
            if chat_id == 1101:
                chat1_entered.set()
                await release_chat1.wait()
                return SimpleNamespace(text=json.dumps({"references": [{"element": 1, "key": "main"}]}))
            return SimpleNamespace(text=json.dumps({"references": [{"element": 1, "key": "rain"}]}))

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        refs = [
            {"key": "main", "media_id": 10, "caption": "main look"},
            {"key": "rain", "media_id": 20, "caption": "rain coat"},
        ]
        elem = er.Element(
            asset_id=7,
            revision_id=1,
            name="Hero",
            kind="character",
            media=refs,
            members=refs,
        )
        info = er.ToolInfo(
            tool_id="flux",
            task_type="t2i",
            model_family="flux",
            max_ref_images=1,
        )

        async def fake_load_elements(_session, _elements, _info, _ov):
            return [elem], []

        async def fake_model_fp(_project_id):
            return "test-model"

        async def fake_with_paths(_session, result):
            return result

        monkeypatch.setattr(er, "load_elements", fake_load_elements)
        monkeypatch.setattr(er, "model_fingerprint", fake_model_fp)
        monkeypatch.setattr(er, "_with_paths", fake_with_paths)

        req1 = asyncio.create_task(
            er.resolve(
                None,
                elements=[{"asset_id": 7}],
                tool_id="flux",
                prompt="hero in rain",
                profile_id="p-r5-2",
                info=info,
                scope_key="tab-r5-2",
            )
        )
        await asyncio.wait_for(chat1_entered.wait(), timeout=2.0)

        # End chat 1 and immediately submit the identical resolve request in chat 2
        assert await fluent_session.end_session("tab-r5-2", profile_id="p-r5-2") is True
        res2 = await asyncio.wait_for(
            er.resolve(
                None,
                elements=[{"asset_id": 7}],
                tool_id="flux",
                prompt="hero in rain",
                profile_id="p-r5-2",
                info=info,
                scope_key="tab-r5-2",
            ),
            timeout=2.0,
        )
        assert res2["mode"] == "resolved"
        assert [r["media_id"] for r in res2["selected_refs"]] == [20]
        assert turns_by_chat == [1101, 1102]

        release_chat1.set()
        res1 = await req1
        assert [r["media_id"] for r in res1["selected_refs"]] == [10]

    async def test_r5_3_shown_and_pools_reject_stored_program_from_ended_session(
        self, tmp_path, monkeypatch
    ):
        from unittest.mock import AsyncMock
        from prompt_programs import fluent, program as prep
        from prompt_programs.store import ProgramStore
        from prompt_programs.variant_pools import VariantStore
        from routes import prompt_programs as rp

        pstore = ProgramStore(tmp_path / "programs")
        vstore = VariantStore(tmp_path / "pools")
        monkeypatch.setattr(prep, "store_for", lambda _pid=None: pstore)
        monkeypatch.setattr(fluent, "_store", lambda _pid=None: vstore)
        monkeypatch.setattr(rp, "get_current_profile", lambda: "p-r5-3")

        live_chat: Dict[str, int] = {"tab-r5-3": 1201}

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(prep, "model_fingerprint", AsyncMock(return_value="test-model"))

        old_key = "1" * 32
        old_pool = "2" * 32
        vstore.append(old_pool, {"text": "stale option from ended session", "seeds": {}})
        pstore.put(
            old_key,
            {
                "key": old_key,
                "prompt": "a <coat> in rain",
                "scope_key": "tab-r5-3",
                "session_id": "chat:1201",
                "slots": [
                    {
                        "id": "coat",
                        "words": "coat",
                        "state": "ready",
                        "span": [2, 8],
                        "pool": old_pool,
                    }
                ],
                "choices": [],
            },
        )

        # End chat:1201 and roll over to chat:1202
        assert await fluent_session.end_session("tab-r5-3", profile_id="p-r5-3") is True
        live_chat["tab-r5-3"] = 1202

        req = rp.PreviewRequest(
            prompt="a <coat> in rain",
            tool_id="flux",
            key=old_key,
            scope_key="tab-r5-3",
        )
        shown = await rp._shown(req)
        assert shown is not None
        assert shown.get("key") != old_key
        assert shown.get("session_id") == "chat:1202"

        view = await rp.pools(req)
        coat_view = (view.get("choices") or {}).get("coat") or {}
        assert "stale option from ended session" not in (coat_view.get("options") or [])

    async def test_r5_4_remove_and_unremove_variant_never_touch_provisional_adult_pool_while_age_pending(
        self, tmp_path, monkeypatch
    ):
        from unittest.mock import AsyncMock
        from fastapi import HTTPException
        from prompt_programs import variant_pools
        from prompt_programs.variant_pools import VariantStore
        from routes import prompt_programs as rp

        vstore = VariantStore(tmp_path / "pools")
        adult_pool = "a" * 32
        child_pool = "c" * 32
        vstore.append(adult_pool, {"text": "a red hoodie", "seeds": {}})
        vstore.append(child_pool, {"text": "a red hoodie", "seeds": {}})

        entry = {
            "key": "k-r5-4",
            "prompt": "a <person> in rain",
            "slots": [
                {
                    "id": "person",
                    "words": "person",
                    "kind": "person",
                    "state": "ready",
                    "span": [2, 10],
                    "pool": adult_pool,
                }
            ],
            "seeds": {"person": {"kind": "person", "banks": []}},
            "seeds_pending": ["person"],
            "ages": None,
        }

        monkeypatch.setattr(rp, "_shown", AsyncMock(return_value=entry))
        monkeypatch.setattr(rp, "get_current_profile", lambda: "p-r5-4")
        monkeypatch.setattr(variant_pools, "store_for", lambda _pid=None: vstore)

        # Dropping from an image's recorded child pool must modify ONLY child_pool, never adult_pool
        res = await rp.remove_variant(
            rp.RemoveVariantRequest(
                prompt="a <person> in rain",
                tool_id="flux",
                choice_id="person",
                text="a red hoodie",
                pool_key=child_pool,
            )
        )
        assert res == {"removed": True}
        assert "a red hoodie" in vstore.removed(child_pool)
        assert "a red hoodie" not in vstore.removed(adult_pool)

        # Unremoving also leaves adult_pool untouched
        res2 = await rp.unremove_variant(
            rp.RemoveVariantRequest(
                prompt="a <person> in rain",
                tool_id="flux",
                choice_id="person",
                text="a red hoodie",
                pool_key=child_pool,
            )
        )
        assert res2 == {"restored": True}
        assert "a red hoodie" not in vstore.removed(child_pool)
        assert "a red hoodie" not in vstore.removed(adult_pool)

        # Without a recorded pool_key while age is pending, dropping fails cleanly instead of touching adult_pool
        with pytest.raises(HTTPException) as exc_info:
            await rp.remove_variant(
                rp.RemoveVariantRequest(
                    prompt="a <person> in rain",
                    tool_id="flux",
                    choice_id="person",
                    text="a red hoodie",
                )
            )
        assert exc_info.value.status_code == 404
        assert "a red hoodie" not in vstore.removed(adult_pool)

    async def test_r5_5_ideogram_validator_ignores_non_element_text_and_allows_nearby_objects(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        # 1) Bogus {"type": "text"} tucked under style_description with empty elements -> REJECTED & RETRIED
        calls: List[str] = []

        async def fake_style_text_then_ok(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "A red octagonal street sign",
                        "style_description": {
                            "aesthetics": "gritty",
                            "bogus": {"type": "text", "text": "__VERBATIM_A__"},
                        },
                        "compositional_deconstruction": {
                            "background": "Street corner",
                            "elements": [
                                {"type": "obj", "desc": "red sign"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "A red octagonal street sign",
                    "style_description": {"aesthetics": "gritty"},
                    "compositional_deconstruction": {
                        "background": "Street corner",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "white block lettering"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_style_text_then_ok)
        out = await pp._to_ideogram_json(
            "A sign saying [STOP]",
            width=1024,
            height=1024,
            scope_key="tab-r5-5-style",
            target_language="French",
        )
        assert len(calls) == 2
        assert json.loads(out)["compositional_deconstruction"]["elements"][0]["text"] == "STOP"

        # 2) "A sign saying [STOP] beside a [cedar tree]" with STOP as text and cedar tree as obj -> ACCEPTED
        calls.clear()

        async def fake_sign_and_tree(req):
            calls.append(req.prompt)
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un panneau à côté d'un __VERBATIM_B__",
                    "compositional_deconstruction": {
                        "background": "Route forestière",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "panneau rouge"},
                            {"type": "obj", "desc": "un grand __VERBATIM_B__"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_sign_and_tree)
        out2 = await pp._to_ideogram_json(
            "A sign saying [STOP] beside a [cedar tree]",
            width=1024,
            height=1024,
            scope_key="tab-r5-5-tree",
            target_language="French",
        )
        assert len(calls) == 1
        parsed2 = json.loads(out2)
        assert parsed2["compositional_deconstruction"]["elements"][0]["text"] == "STOP"
        assert "cedar tree" in parsed2["compositional_deconstruction"]["elements"][1]["desc"]

    async def test_r6_1_remove_variant_paused_at_model_fingerprint_never_mutates_ended_session_pool(
        self, tmp_path, monkeypatch
    ):
        from fastapi import HTTPException
        from prompt_programs import fluent, program as prep, slots, variant_pools
        from prompt_programs.store import ProgramStore
        from prompt_programs.variant_pools import VariantStore
        from routes import prompt_programs as rp

        pstore = ProgramStore(tmp_path / "programs")
        vstore = VariantStore(tmp_path / "pools")
        monkeypatch.setattr(prep, "store_for", lambda _pid=None: pstore)
        monkeypatch.setattr(fluent, "_store", lambda _pid=None: vstore)
        monkeypatch.setattr(variant_pools, "store_for", lambda _pid=None: vstore)
        monkeypatch.setattr(rp, "get_current_profile", lambda: "p-r6-1")

        live_chat: Dict[str, int] = {"tab-r6-1": 1301}

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)

        old_pool = "d" * 32
        vstore.append(old_pool, {"text": "old coat", "seeds": {}})

        # Compute exact program key for chat:1301 and store its entry
        async def fast_fp(_pid=None):
            return "test-model"

        monkeypatch.setattr(prep, "model_fingerprint", fast_fp)
        p1 = await slots._read_prompt(
            "a <coat> in rain", "p-r6-1", None, scope_key="tab-r6-1", create_session=False
        )
        assert p1 is not None and p1.session_id == "chat:1301"
        pstore.put(
            p1.key,
            {
                "key": p1.key,
                "prompt": "a <coat> in rain",
                "scope_key": "tab-r6-1",
                "session_id": "chat:1301",
                "slots": [
                    {
                        "id": "coat",
                        "words": "coat",
                        "state": "ready",
                        "span": [2, 8],
                        "pool": old_pool,
                    }
                ],
                "choices": [],
            },
        )

        # Now pause model_fingerprint during /remove-variant, end chat:1301, open chat:1302, then resume
        paused = asyncio.Event()
        release = asyncio.Event()

        async def pausing_fp(_pid=None):
            paused.set()
            await release.wait()
            return "test-model"

        monkeypatch.setattr(prep, "model_fingerprint", pausing_fp)

        task = asyncio.create_task(
            rp.remove_variant(
                rp.RemoveVariantRequest(
                    prompt="a <coat> in rain",
                    tool_id="flux",
                    key=p1.key,
                    scope_key="tab-r6-1",
                    choice_id="coat",
                    text="old coat",
                )
            )
        )
        await asyncio.wait_for(paused.wait(), timeout=2.0)

        assert await fluent_session.end_session("tab-r6-1", profile_id="p-r6-1") is True
        live_chat["tab-r6-1"] = 1302
        release.set()

        with pytest.raises(HTTPException) as exc_info:
            await task
        assert exc_info.value.status_code == 404
        assert "old coat" not in vstore.removed(old_pool)

    async def test_r6_2_pre_chat_element_resolve_paused_across_end_and_replacement_chat_does_not_run_in_new_chat(
        self, monkeypatch
    ):
        from elements import resolver as er

        live_chat: Dict[str, int] = {}
        turns: List[int] = []
        next_id = 1400

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            turns.append(chat_id)
            return SimpleNamespace(text=json.dumps({"references": [{"element": 1, "key": "rain"}]}))

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        refs = [
            {"key": "main", "media_id": 10, "caption": "main look"},
            {"key": "rain", "media_id": 20, "caption": "rain coat"},
        ]
        elem = er.Element(asset_id=8, revision_id=1, name="Hero", kind="character", media=refs, members=refs)
        info = er.ToolInfo(tool_id="flux", task_type="t2i", model_family="flux", max_ref_images=1)

        paused = asyncio.Event()
        release = asyncio.Event()

        async def pausing_load(_session, _elements, _info, _ov):
            paused.set()
            await release.wait()
            return [elem], []

        async def fake_fp(_pid):
            return "test-model"

        async def fake_paths(_session, result):
            return result

        monkeypatch.setattr(er, "load_elements", pausing_load)
        monkeypatch.setattr(er, "model_fingerprint", fake_fp)
        monkeypatch.setattr(er, "_with_paths", fake_paths)

        # Start resolve BEFORE tab-r6-2 has any Fluent chat (initial_sid = none:0)
        task = asyncio.create_task(
            er.resolve(
                None,
                elements=[{"asset_id": 8}],
                tool_id="flux",
                prompt="old prompt before reset",
                profile_id="p-r6-2",
                info=info,
                scope_key="tab-r6-2",
            )
        )
        await asyncio.wait_for(paused.wait(), timeout=2.0)

        # Run /end and open a replacement chat while metadata is still paused
        await fluent_session.end_session("tab-r6-2", profile_id="p-r6-2")
        sid_new = await fluent_session.live_session_id("tab-r6-2", profile_id="p-r6-2", create=True)
        assert sid_new == "chat:1401"
        release.set()

        out = await task
        assert out["mode"] == "fallback"
        assert turns == []

    async def test_r6_3_translate_retry_after_end_does_not_reopen_session(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        live_chat: Dict[str, int] = {}
        opened: List[int] = []
        calls: List[int] = []
        next_id = 1500

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
                opened.append(next_id)
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_cfg(*a, **kw):
            return SimpleNamespace(provider="openai", get_model=lambda: "mock-model")

        async def fake_complete(*, llm_config=None, messages=None, **kwargs):
            calls.append(1)
            # End the session during attempt 1 and return a reply that drops the placeholder
            await fluent_session.end_session("tab-r6-3", profile_id="default")
            return "un panneau rouge sans placeholder"

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_cfg)
        monkeypatch.setattr(pe, "llm_complete_text", fake_complete)

        out = await pp._translate_with_verbatim_protection(
            "a red sign saying [OPEN LATE]",
            "fr",
            scope_key="tab-r6-3",
        )
        # Aborted cleanly with original prompt; never reopened a second chat or ran a retry
        assert out == "a red sign saying [OPEN LATE]"
        assert opened == [1501]
        assert len(calls) == 1

    async def test_r6_4_ideogram_validator_handles_above_object_and_that_displays_lettering(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        # 1) "A sign saying [OPEN] above [a blue doorway]" -> valid JSON with OPEN in text + doorway in obj -> ACCEPTED
        calls: List[str] = []

        async def fake_open_above_doorway(req):
            calls.append(req.prompt)
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un panneau au-dessus de __VERBATIM_B__",
                    "compositional_deconstruction": {
                        "background": "Façade de rue",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "néon"},
                            {"type": "obj", "desc": "__VERBATIM_B__"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_open_above_doorway)
        out = await pp._to_ideogram_json(
            "A sign saying [OPEN] above [a blue doorway]",
            width=1024,
            height=1024,
            scope_key="tab-r6-4-above",
            target_language="French",
        )
        assert len(calls) == 1
        parsed = json.loads(out)
        assert parsed["compositional_deconstruction"]["elements"][0]["text"] == "OPEN"
        assert "a blue doorway" in parsed["compositional_deconstruction"]["elements"][1]["desc"]

        # 2) "A sign that displays [KEEP OUT]" rendering "NO PASAR" while keeping KEEP OUT in obj -> REJECTED & RETRIED
        calls.clear()

        async def fake_displays_bad_then_good(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Un cartel con __VERBATIM_A__",
                        "compositional_deconstruction": {
                            "background": "Valla metálica",
                            "elements": [
                                {"type": "text", "text": "NO PASAR", "desc": "letras rojas"},
                                {"type": "obj", "desc": "cartel que muestra __VERBATIM_A__"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un cartel metálico",
                    "compositional_deconstruction": {
                        "background": "Valla metálica",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "letras rojas"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_displays_bad_then_good)
        out2 = await pp._to_ideogram_json(
            "A sign that displays [KEEP OUT]",
            width=1024,
            height=1024,
            scope_key="tab-r6-4-displays",
            target_language="Spanish",
        )
        assert len(calls) == 2
        assert json.loads(out2)["compositional_deconstruction"]["elements"][0]["text"] == "KEEP OUT"

    async def test_r7_1_remove_and_unremove_with_explicit_pool_key_rejected_after_end(
        self, tmp_path, monkeypatch
    ):
        from fastapi import HTTPException
        from prompt_programs import program as prep
        from prompt_programs import slots, variant_pools
        from prompt_programs.store import ProgramStore
        from prompt_programs.variant_pools import VariantStore
        from routes import prompt_programs as rp

        pstore = ProgramStore(tmp_path / "prog")
        vstore = VariantStore(tmp_path / "pools")
        monkeypatch.setattr(prep, "store_for", lambda _pid=None: pstore)
        monkeypatch.setattr(variant_pools, "store_for", lambda _pid=None: vstore)
        monkeypatch.setattr(rp, "get_current_profile", lambda: "p-r7-1")

        live_chat: Dict[str, int] = {"tab-r7-1": 1601}

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)

        old_pool = "e" * 32
        vstore.append(old_pool, {"text": "old coat", "seeds": {}})

        async def fast_fp(_pid=None):
            return "test-model"

        monkeypatch.setattr(prep, "model_fingerprint", fast_fp)
        p1 = await slots._read_prompt(
            "a <coat> in rain", "p-r7-1", None, scope_key="tab-r7-1", create_session=False
        )
        assert p1 is not None and p1.session_id == "chat:1601"
        pstore.put(
            p1.key,
            {
                "key": p1.key,
                "prompt": "a <coat> in rain",
                "scope_key": "tab-r7-1",
                "session_id": "chat:1601",
                "slots": [
                    {
                        "id": "coat",
                        "words": "coat",
                        "state": "ready",
                        "span": [2, 8],
                        "pool": old_pool,
                    }
                ],
                "choices": [],
            },
        )

        # Pause model_fingerprint during /remove-variant WITH explicit pool_key (Use From Image path),
        # end chat:1601, open replacement chat:1602, then resume.
        paused = asyncio.Event()
        release = asyncio.Event()

        async def pausing_fp(_pid=None):
            paused.set()
            await release.wait()
            return "test-model"

        monkeypatch.setattr(prep, "model_fingerprint", pausing_fp)

        task = asyncio.create_task(
            rp.remove_variant(
                rp.RemoveVariantRequest(
                    prompt="a <coat> in rain",
                    tool_id="flux",
                    key=p1.key,
                    scope_key="tab-r7-1",
                    choice_id="coat",
                    text="old coat",
                    pool_key=old_pool,
                )
            )
        )
        await asyncio.wait_for(paused.wait(), timeout=2.0)

        assert await fluent_session.end_session("tab-r7-1", profile_id="p-r7-1") is True
        live_chat["tab-r7-1"] = 1602
        release.set()

        with pytest.raises(HTTPException) as exc_info:
            await task
        assert exc_info.value.status_code == 404
        assert "old coat" not in vstore.removed(old_pool)

        # Undo (/unremove-variant) with explicit pool_key after /end is also rejected.
        vstore.remove(old_pool, ["old coat"])
        monkeypatch.setattr(prep, "model_fingerprint", fast_fp)
        with pytest.raises(HTTPException) as undo_exc:
            await rp.unremove_variant(
                rp.RemoveVariantRequest(
                    prompt="a <coat> in rain",
                    tool_id="flux",
                    key=p1.key,
                    scope_key="tab-r7-1",
                    choice_id="coat",
                    text="old coat",
                    pool_key=old_pool,
                )
            )
        assert undo_exc.value.status_code == 404
        assert "old coat" in vstore.removed(old_pool)

    async def test_r7_2_element_resolve_paused_at_first_open_chat_across_end_and_replacement_does_not_run_in_new_chat(
        self, monkeypatch
    ):
        from elements import resolver as er

        live_chat: Dict[str, int] = {}
        turns: List[int] = []
        next_id = 1700
        open_paused = asyncio.Event()
        open_release = asyncio.Event()
        paused_once = False

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id, paused_once
            if not paused_once:
                paused_once = True
                open_paused.set()
                await open_release.wait()
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            turns.append(chat_id)
            return SimpleNamespace(text=json.dumps({"references": [{"element": 1, "key": "rain"}]}))

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        refs = [
            {"key": "main", "media_id": 10, "caption": "main look"},
            {"key": "rain", "media_id": 20, "caption": "rain coat"},
        ]
        elem = er.Element(asset_id=9, revision_id=1, name="Hero", kind="character", media=refs, members=refs)
        info = er.ToolInfo(tool_id="flux", task_type="t2i", model_family="flux", max_ref_images=1)

        async def fake_load(_session, _elements, _info, _ov):
            return [elem], []

        async def fake_fp(_pid):
            return "test-model"

        async def fake_paths(_session, result):
            return result

        monkeypatch.setattr(er, "load_elements", fake_load)
        monkeypatch.setattr(er, "model_fingerprint", fake_fp)
        monkeypatch.setattr(er, "_with_paths", fake_paths)

        task = asyncio.create_task(
            er.resolve(
                None,
                elements=[{"asset_id": 9}],
                tool_id="flux",
                prompt="old prompt before open_chat rollover",
                profile_id="p-r7-2",
                info=info,
                scope_key="tab-r7-2",
            )
        )
        await asyncio.wait_for(open_paused.wait(), timeout=2.0)

        # End the scope and open a replacement chat while the first resolve is paused inside open_chat
        await fluent_session.end_session("tab-r7-2", profile_id="p-r7-2")
        sid_new = await fluent_session.live_session_id("tab-r7-2", profile_id="p-r7-2", create=True)
        assert sid_new == "chat:1701"
        open_release.set()

        out = await task
        assert out["mode"] == "fallback"
        assert turns == []

    async def test_r7_3_edit_submit_ended_during_input_role_classification_does_not_reopen_fluent_for_finalization(
        self, generation_db_session, monkeypatch
    ):
        import input_roles
        import lora_notes
        from routes import generation as gen

        live_chat: Dict[str, int] = {}
        opened: List[int] = []
        forks: List[int] = []
        next_id = 1800

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
                opened.append(next_id)
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            # End the Fluent session while input-role classification is in flight
            await fluent_session.end_session("tab-r7-3", profile_id=profile_id)
            return SimpleNamespace(text='[{"image": 1, "role": "change"}]')

        async def fake_run_forked_turn(profile_id, chat_id, text, **kwargs):
            forks.append(chat_id)
            return SimpleNamespace(text="should never run in a reopened chat")

        async def fake_llm_cfg(_purpose, _project_id=None):
            return SimpleNamespace(get_model=lambda: "test-model")

        async def fake_lora_ctx(*_args, **_kwargs):
            return []

        async def fake_keyframe_audio(*_args, **_kwargs):
            return []

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_llm_cfg)
        monkeypatch.setattr(lora_notes, "lora_context_for", fake_lora_ctx)
        monkeypatch.setattr(gen, "keyframe_audio_media_ids", fake_keyframe_audio)
        monkeypatch.setattr(gen, "get_current_profile", lambda: "default")
        monkeypatch.setattr(
            gen,
            "get_database_registry",
            lambda: SimpleNamespace(
                get_database=lambda _pid: SimpleNamespace(async_session_maker=generation_db_session)
            ),
        )
        monkeypatch.setattr(
            gen,
            "prompt_enhance_context",
            lambda *_a, **_kw: {
                "model": "qwen-image-edit",
                "model_vendor": "qwen",
                "mode": "image-edit",
                "program_supported": False,
                "enhance": {
                    "is_video": False,
                    "is_audio": False,
                    "input_image_count": 1,
                    "audio_conditioned": False,
                },
            },
        )
        input_roles._memory.clear()
        input_roles._asking.clear()

        updated = await gen._apply_generation_prompt_pipeline(
            {"prompt": "make the jacket bright crimson"},
            tool_id="qwen-image-edit",
            task_type="i2i",
            prompt_options={
                "direct": True,
                "autoImprove": {"enabled": True, "level": "fill"},
                "fluentScopeKey": "tab-r7-3",
            },
            prompt_preload=None,
            project_id=1,
        )
        # Only the original session (1801) was ever opened; ending during role classification
        # prevented finalization from opening a second chat or running an improve fork.
        assert opened == [1801]
        assert forks == []
        assert updated["prompt"] == "make the jacket bright crimson"

    async def test_r7_4_ideogram_validator_does_not_chain_comma_separated_object_as_lettering(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_comma_object(req):
            calls.append(req.prompt)
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un panneau avec __VERBATIM_B__ derrière",
                    "compositional_deconstruction": {
                        "background": "Rue pluvieuse",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "néon"},
                            {"type": "obj", "desc": "__VERBATIM_B__ derrière le panneau"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_comma_object)
        out = await pp._to_ideogram_json(
            "A sign that displays [OPEN], [a blue doorway] behind it.",
            width=1024,
            height=1024,
            scope_key="tab-r7-4",
            target_language="French",
        )
        assert len(calls) == 1
        parsed = json.loads(out)
        assert parsed["compositional_deconstruction"]["elements"][0]["text"] == "OPEN"
        assert "a blue doorway" in parsed["compositional_deconstruction"]["elements"][1]["desc"]

    async def test_r8_1_direct_edit_batch_children_behind_concurrency_gate_do_not_reopen_ended_session(
        self, generation_db_session, monkeypatch
    ):
        import input_roles
        import lora_notes
        from routes import generation as gen

        live_chat: Dict[str, int] = {}
        opened: List[int] = []
        forks: List[int] = []
        next_id = 1900

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
                opened.append(next_id)
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            return SimpleNamespace(text='[{"image": 1, "role": "change"}]')

        async def fake_run_forked_turn(profile_id, chat_id, text, **kwargs):
            forks.append(chat_id)
            if len(forks) == 1:
                await fluent_session.end_session("tab-r8-1", profile_id=profile_id)
            return SimpleNamespace(text="improved prompt text")

        async def fake_llm_cfg(_purpose, _project_id=None):
            return SimpleNamespace(get_model=lambda: "test-model")

        async def fake_lora_ctx(*_args, **_kwargs):
            return []

        async def fake_keyframe_audio(*_args, **_kwargs):
            return []

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)
        monkeypatch.setattr(scoped, "run_forked_turn", fake_run_forked_turn)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_llm_cfg)
        monkeypatch.setattr(lora_notes, "lora_context_for", fake_lora_ctx)
        monkeypatch.setattr(gen, "keyframe_audio_media_ids", fake_keyframe_audio)
        monkeypatch.setattr(gen, "get_current_profile", lambda: "default")
        monkeypatch.setattr(
            gen,
            "get_database_registry",
            lambda: SimpleNamespace(
                get_database=lambda _pid: SimpleNamespace(async_session_maker=generation_db_session)
            ),
        )
        monkeypatch.setattr(
            gen,
            "prompt_enhance_context",
            lambda *_a, **_kw: {
                "model": "qwen-image-edit",
                "model_vendor": "qwen",
                "mode": "image-edit",
                "program_supported": False,
                "enhance": {
                    "is_video": False,
                    "is_audio": False,
                    "input_image_count": 1,
                    "audio_conditioned": False,
                },
            },
        )
        input_roles._memory.clear()
        input_roles._asking.clear()

        children = [{"prompt": f"edit jacket variant {i}"} for i in range(5)]
        req = SimpleNamespace(
            tool_id="qwen-image-edit",
            task_type="i2i",
            prompt_options={
                "direct": True,
                "autoImprove": {"enabled": True, "level": "fill"},
                "fluentScopeKey": "tab-r8-1",
            },
            prompt_preload=None,
            prompt_preloads=None,
            generator_instance_id=None,
            project_id=1,
        )
        created: List[Dict[str, Any]] = []

        async def create_child(params, _first, _err):
            created.append(params)
            return len(created)

        async def before_first():
            return None

        job_ids, any_failed = await gen._queue_children_as_ready(children, req, create_child, before_first)
        assert len(job_ids) == 5
        assert any_failed is False
        # Batch preflight bound chat:1901 once; ending during child 1 prevented queued child 5 from opening a second chat
        assert opened == [1901]
        assert all(cid == 1901 for cid in forks)

    async def test_r8_2_forever_warm_refill_preserves_session_id_and_signature_changes_on_rollover(
        self, generation_db_session, monkeypatch
    ):
        import generation_queue as gq
        import lora_notes
        from prompt_programs import program as prep
        from routes import generation as gen, prompt_enhancement as pe

        live_chat: Dict[str, int] = {}
        opened: List[int] = []
        calls: List[int] = []
        next_id = 2000

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
                opened.append(next_id)
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_cfg(*a, **kw):
            return SimpleNamespace(provider="openai", get_model=lambda: "mock-model")

        async def fake_complete(*, llm_config=None, messages=None, **kwargs):
            calls.append(1)
            return "improved forever prompt"

        async def fake_lora_ctx(*_args, **_kwargs):
            return []

        async def fake_keyframe_audio(*_args, **_kwargs):
            return []

        async def fake_fp(_pid=None):
            return "test-model"

        captured: List[tuple[str, Dict[str, Any]]] = []

        class FakeQueue:
            def consume_prompt_warm_pool(self, _gid):
                return None

            def take_fluent_draw(self, _gid, sig, spec_fn):
                captured.append((sig, spec_fn()))
                return None

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_cfg)
        monkeypatch.setattr(pe, "llm_complete_text", fake_complete)
        monkeypatch.setattr(lora_notes, "lora_context_for", fake_lora_ctx)
        monkeypatch.setattr(gen, "keyframe_audio_media_ids", fake_keyframe_audio)
        monkeypatch.setattr(prep, "model_fingerprint", fake_fp)
        monkeypatch.setattr(gen, "get_current_profile", lambda: "default")
        monkeypatch.setattr(gq, "get_generation_queue", lambda: FakeQueue())
        monkeypatch.setattr(
            gen,
            "get_database_registry",
            lambda: SimpleNamespace(
                get_database=lambda _pid: SimpleNamespace(async_session_maker=generation_db_session)
            ),
        )
        monkeypatch.setattr(
            gen,
            "prompt_enhance_context",
            lambda *_a, **_kw: {
                "model": "flux",
                "model_vendor": "bfl",
                "mode": "image",
                "program_supported": False,
                "enhance": {
                    "is_video": False,
                    "is_audio": False,
                    "input_image_count": 0,
                    "audio_conditioned": False,
                },
            },
        )

        # 1) First Direct forever submit under chat:2001 captures spec with session_id="chat:2001"
        await gen._apply_generation_prompt_pipeline(
            {"prompt": "a lone lantern in fog"},
            tool_id="flux",
            task_type="t2i",
            prompt_options={
                "direct": True,
                "autoImprove": {"enabled": True, "level": "fill"},
                "fluentScopeKey": "tab-r8-2",
            },
            prompt_preload=None,
            generator_instance_id="gen-r8-2",
            project_id=1,
            forever=True,
        )
        assert len(captured) == 1
        sig_1, spec_1 = captured[0]
        assert spec_1["improve"].get("session_id") == "chat:2001"
        assert opened == [2001]
        assert len(calls) == 1

        # 2) End session chat:2001 and replay warm refill using captured spec_1:
        # must NOT open chat:2002 or run an LLM call or populate hot["sent"].
        assert await fluent_session.end_session("tab-r8-2", profile_id="default") is True
        q = gq.GenerationQueue.__new__(gq.GenerationQueue)
        q._get_db = lambda _pid: SimpleNamespace(async_session_maker=generation_db_session)
        hot = {"filled": "a lone lantern in fog", "spans": []}
        ok = await q._improve_fluent_draw("gen-r8-2", hot, spec_1)
        assert ok is False
        assert "sent" not in hot
        assert opened == [2001]
        assert len(calls) == 1

        # 3) A fresh submit after rollover opens chat:2002 and produces a DIFFERENT Direct fill signature.
        await gen._apply_generation_prompt_pipeline(
            {"prompt": "a lone lantern in fog"},
            tool_id="flux",
            task_type="t2i",
            prompt_options={
                "direct": True,
                "autoImprove": {"enabled": True, "level": "fill"},
                "fluentScopeKey": "tab-r8-2",
            },
            prompt_preload=None,
            generator_instance_id="gen-r8-2",
            project_id=1,
            forever=True,
        )
        assert len(captured) == 2
        sig_2, spec_2 = captured[1]
        assert spec_2["improve"].get("session_id") == "chat:2002"
        assert sig_2 != sig_1

    async def test_r8_3_ideogram_validator_requires_all_items_in_serial_comma_lettering_list(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_serial_list(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                # Drops CLOSED and EXIT from rendered text elements (hiding them in obj desc) -> must retry
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Un panneau affichant __VERBATIM_A__",
                        "compositional_deconstruction": {
                            "background": "Mur de brique",
                            "elements": [
                                {"type": "text", "text": "__VERBATIM_A__", "desc": "néon"},
                                {"type": "obj", "desc": "étiquettes __VERBATIM_B__ et __VERBATIM_C__"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un panneau avec trois lignes de texte",
                    "compositional_deconstruction": {
                        "background": "Mur de brique",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "ligne 1"},
                            {"type": "text", "text": "__VERBATIM_B__", "desc": "ligne 2"},
                            {"type": "text", "text": "__VERBATIM_C__", "desc": "ligne 3"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_serial_list)
        out = await pp._to_ideogram_json(
            "A sign that displays [OPEN], [CLOSED], and [EXIT].",
            width=1024,
            height=1024,
            scope_key="tab-r8-3",
            target_language="French",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        rendered = [el["text"] for el in parsed["compositional_deconstruction"]["elements"]]
        assert rendered == ["OPEN", "CLOSED", "EXIT"]

    async def test_r9_1_warm_refill_valid_reply_after_end_is_not_published_and_inflight_submit_does_not_consume_ended_warm_fill(
        self, generation_db_session, monkeypatch
    ):
        import generation_queue as gq
        import lora_notes
        from prompt_programs import program as prep
        from routes import generation as gen, prompt_enhancement as pe

        live_chat: Dict[str, int] = {"tab-r9-1": 2101}
        opened: List[int] = []
        calls: List[int] = []
        next_id = 2101

        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            nonlocal next_id
            if key not in live_chat:
                next_id += 1
                live_chat[key] = next_id
                opened.append(next_id)
            return live_chat[key]

        async def fake_chat_for(profile_id, kind_name, key):
            return live_chat.get(key)

        async def fake_end_key(profile_id, kind_name, key):
            return live_chat.pop(key, None) is not None

        async def fake_cfg(*a, **kw):
            return SimpleNamespace(provider="openai", get_model=lambda: "mock-model")

        async def fake_complete(*, llm_config=None, messages=None, **kwargs):
            calls.append(1)
            # Session ends while the standalone improve call is in flight, yet it still returns a valid reply
            await fluent_session.end_session("tab-r9-1", profile_id="default")
            return "valid reply after session ended"

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "end_key", fake_end_key)
        monkeypatch.setattr("llm_resolver.get_effective_llm_config", fake_cfg)
        monkeypatch.setattr(pe, "llm_complete_text", fake_complete)

        # Part A: _improve_fluent_draw rechecks liveness before publishing and refuses the reply
        q = gq.GenerationQueue.__new__(gq.GenerationQueue)
        q._get_db = lambda _pid: SimpleNamespace(async_session_maker=generation_db_session)
        hot = {"filled": "a lone lantern in fog", "spans": []}
        spec = {
            "profile_id": "default",
            "project_id": 1,
            "improve": {
                "prompt_options": {
                    "direct": True,
                    "autoImprove": {"enabled": True, "level": "fill"},
                    "fluentScopeKey": "tab-r9-1",
                },
                "model": "flux",
                "model_vendor": "bfl",
                "profile_id": "default",
                "project_id": 1,
                "level": "fill",
                "session_id": "chat:2101",
            },
        }
        ok = await q._improve_fluent_draw("gen-r9-1", hot, spec)
        assert ok is False
        assert "sent" not in hot
        assert len(calls) == 1
        assert opened == []

        # Part B: an in-flight submit paused at improve_signature does NOT consume a pre-buffered
        # warm fill once its session ends before consumption
        live_chat["tab-r9-1b"] = 2102
        paused = asyncio.Event()
        release = asyncio.Event()

        async def pausing_fp(_pid=None):
            paused.set()
            await release.wait()
            return "test-model"

        async def fake_lora_ctx(*_args, **_kwargs):
            return []

        async def fake_keyframe_audio(*_args, **_kwargs):
            return []

        take_called = False

        class FakeWarmQueue:
            def consume_prompt_warm_pool(self, _gid):
                return None

            def take_fluent_draw(self, _gid, _sig, _spec_fn):
                nonlocal take_called
                take_called = True
                return {"filled": "a lone lantern in fog", "spans": [], "sent": "stale warm text", "improve": {}}

        monkeypatch.setattr(prep, "model_fingerprint", pausing_fp)
        monkeypatch.setattr(lora_notes, "lora_context_for", fake_lora_ctx)
        monkeypatch.setattr(gen, "keyframe_audio_media_ids", fake_keyframe_audio)
        monkeypatch.setattr(gen, "get_current_profile", lambda: "default")
        monkeypatch.setattr(gq, "get_generation_queue", lambda: FakeWarmQueue())
        monkeypatch.setattr(
            gen,
            "get_database_registry",
            lambda: SimpleNamespace(
                get_database=lambda _pid: SimpleNamespace(async_session_maker=generation_db_session)
            ),
        )
        monkeypatch.setattr(
            gen,
            "prompt_enhance_context",
            lambda *_a, **_kw: {
                "model": "flux",
                "model_vendor": "bfl",
                "mode": "image",
                "program_supported": False,
                "enhance": {
                    "is_video": False,
                    "is_audio": False,
                    "input_image_count": 0,
                    "audio_conditioned": False,
                },
            },
        )

        task = asyncio.create_task(
            gen._apply_generation_prompt_pipeline(
                {"prompt": "a lone lantern in fog"},
                tool_id="flux",
                task_type="t2i",
                prompt_options={
                    "direct": True,
                    "autoImprove": {"enabled": True, "level": "fill"},
                    "fluentScopeKey": "tab-r9-1b",
                },
                prompt_preload=None,
                generator_instance_id="gen-r9-1b",
                project_id=1,
                forever=True,
            )
        )
        await asyncio.wait_for(paused.wait(), timeout=2.0)
        assert await fluent_session.end_session("tab-r9-1b", profile_id="default") is True
        release.set()

        updated = await task
        assert take_called is False
        assert updated["prompt"] == "a lone lantern in fog"
        assert opened == []

    async def test_r9_2_ideogram_validator_promotes_comma_bridge_before_quoted_final_lettering_item(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_quoted_final(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                # Hides CLOSED in obj desc while rendering OPEN and EXIT -> must reject & retry
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Un panneau affichant __VERBATIM_A__ et __VERBATIM_C__",
                        "compositional_deconstruction": {
                            "background": "Mur",
                            "elements": [
                                {"type": "text", "text": "__VERBATIM_A__", "desc": "ligne 1"},
                                {"type": "obj", "desc": "étiquette __VERBATIM_B__"},
                                {"type": "text", "text": "__VERBATIM_C__", "desc": "ligne 3"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un panneau affichant trois lignes",
                    "compositional_deconstruction": {
                        "background": "Mur",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "ligne 1"},
                            {"type": "text", "text": "__VERBATIM_B__", "desc": "ligne 2"},
                            {"type": "text", "text": "__VERBATIM_C__", "desc": "ligne 3"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_quoted_final)
        out = await pp._to_ideogram_json(
            'A sign that displays [OPEN], [CLOSED], and "[EXIT]".',
            width=1024,
            height=1024,
            scope_key="tab-r9-2",
            target_language="French",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        rendered = [el["text"] for el in parsed["compositional_deconstruction"]["elements"]]
        assert rendered == ["OPEN", "CLOSED", "EXIT"]

    async def test_r10_1_end_session_cannot_race_chat_for_select_or_refill_error_path(
        self, monkeypatch, generation_db_session
    ):
        import generation_queue as gq
        import lora_notes
        import prompt_pipeline as pp
        from agent_runtime import scoped
        from prompt_programs import program as prep
        from prompt_programs import session as fluent_session
        from routes import generation as gen

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )
        monkeypatch.setattr(
            gen,
            "get_database_registry",
            lambda: SimpleNamespace(get_database=lambda _pid: fake_db),
        )
        monkeypatch.setattr(gen, "get_current_profile", lambda: "default")

        # Silence chat-cleanup hooks for this unit DB
        from agent_runtime import chats as runtime_chats

        async def noop_end_actors(*_a, **_kw):
            return []

        async def noop_forget_chats(*_a, **_kw):
            return None

        async def noop_after_deleted(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", noop_end_actors)
        monkeypatch.setattr(runtime_chats, "forget_chats", noop_forget_chats)
        monkeypatch.setattr(runtime_chats, "after_deleted", noop_after_deleted)

        # Part A1: Warm refill post-pipeline liveness check paused AFTER SQLite SELECT
        sid1 = await fluent_session.live_session_id("tab-r10-1a", profile_id="default", project_id=1, create=True)
        assert sid1.startswith("chat:")

        orig_find = scoped.find
        pause_armed = False
        select_paused = asyncio.Event()
        select_release = asyncio.Event()

        async def pausing_find(session, kind_name, scope_key):
            nonlocal pause_armed
            row = await orig_find(session, kind_name, scope_key)
            if pause_armed and scope_key == "tab-r10-1a" and row is not None:
                pause_armed = False
                select_paused.set()
                await select_release.wait()
            return row

        monkeypatch.setattr(scoped, "find", pausing_find)

        async def fake_pipeline_ok(_db, _prompt, _opts, **_kwargs):
            nonlocal pause_armed
            pause_armed = True
            return "improved text from ended session"

        monkeypatch.setattr(pp, "run_prompt_pipeline", fake_pipeline_ok)

        q = gq.GenerationQueue.__new__(gq.GenerationQueue)
        q._get_db = lambda _pid: fake_db
        hot = {"filled": "a lone lantern in fog", "spans": []}
        spec = {
            "profile_id": "default",
            "project_id": 1,
            "improve": {
                "prompt_options": {
                    "direct": True,
                    "autoImprove": {"enabled": True, "level": "fill"},
                    "fluentScopeKey": "tab-r10-1a",
                },
                "model": "flux",
                "model_vendor": "bfl",
                "profile_id": "default",
                "project_id": 1,
                "level": "fill",
                "session_id": sid1,
            },
        }
        refill_task = asyncio.create_task(q._improve_fluent_draw("gen-r10-1a", hot, spec))
        await asyncio.wait_for(select_paused.wait(), timeout=2.0)
        assert await fluent_session.end_session("tab-r10-1a", profile_id="default") is True
        select_release.set()

        ok = await refill_task
        assert ok is False
        assert "sent" not in hot

        # Part A2: Direct submit pre-consume liveness check paused AFTER SQLite SELECT
        sid2 = await fluent_session.live_session_id("tab-r10-1b", profile_id="default", project_id=1, create=True)
        assert sid2.startswith("chat:")

        find_hits = 0
        submit_paused = asyncio.Event()
        submit_release = asyncio.Event()

        async def pausing_find_submit(session, kind_name, scope_key):
            nonlocal find_hits
            row = await orig_find(session, kind_name, scope_key)
            if scope_key == "tab-r10-1b" and row is not None:
                find_hits += 1
                # Pause on the pre-consume post-improve_signature lookup (3rd SELECT for this scope:
                # 1st bind/check, 2nd direct_session_live before improve_signature, 3rd after improve_signature)
                if find_hits == 3:
                    submit_paused.set()
                    await submit_release.wait()
            return row

        monkeypatch.setattr(scoped, "find", pausing_find_submit)

        async def fast_fp(_pid=None):
            return "test-model"

        async def fake_lora_ctx(*_a, **_kw):
            return []

        async def fake_keyframe_audio(*_a, **_kw):
            return []

        take_called = False

        class FakeWarmQueue:
            def consume_prompt_warm_pool(self, _gid):
                return None

            def take_fluent_draw(self, _gid, _sig, _spec_fn):
                nonlocal take_called
                take_called = True
                return {"filled": "a lone lantern in fog", "spans": [], "sent": "stale warm text", "improve": {}}

        async def fallback_pipeline(_db, prompt, _opts, **_kwargs):
            return prompt

        monkeypatch.setattr(prep, "model_fingerprint", fast_fp)
        monkeypatch.setattr(lora_notes, "lora_context_for", fake_lora_ctx)
        monkeypatch.setattr(gen, "keyframe_audio_media_ids", fake_keyframe_audio)
        monkeypatch.setattr(gq, "get_generation_queue", lambda: FakeWarmQueue())
        monkeypatch.setattr(pp, "run_prompt_pipeline", fallback_pipeline)
        monkeypatch.setattr(
            gen,
            "prompt_enhance_context",
            lambda *_a, **_kw: {
                "model": "flux",
                "model_vendor": "bfl",
                "mode": "image",
                "program_supported": False,
                "enhance": {
                    "is_video": False,
                    "is_audio": False,
                    "input_image_count": 0,
                    "audio_conditioned": False,
                },
            },
        )

        submit_task = asyncio.create_task(
            gen._apply_generation_prompt_pipeline(
                {"prompt": "a lone lantern in fog"},
                tool_id="flux",
                task_type="t2i",
                prompt_options={
                    "direct": True,
                    "autoImprove": {"enabled": True, "level": "fill"},
                    "fluentScopeKey": "tab-r10-1b",
                },
                prompt_preload=None,
                generator_instance_id="gen-r10-1b",
                project_id=1,
                forever=True,
            )
        )
        await asyncio.wait_for(submit_paused.wait(), timeout=2.0)
        assert await fluent_session.end_session("tab-r10-1b", profile_id="default") is True
        submit_release.set()

        updated = await submit_task
        assert take_called is False
        assert updated["prompt"] == "a lone lantern in fog"

        # Part B: Exception inside run_prompt_pipeline after /end must NOT buffer the draw
        monkeypatch.setattr(scoped, "find", orig_find)
        sid3 = await fluent_session.live_session_id("tab-r10-1c", profile_id="default", project_id=1, create=True)
        assert sid3.startswith("chat:")

        async def failing_pipeline_after_end(_db, _prompt, _opts, **_kwargs):
            await fluent_session.end_session("tab-r10-1c", profile_id="default")
            raise RuntimeError("translation failed after end")

        monkeypatch.setattr(pp, "run_prompt_pipeline", failing_pipeline_after_end)
        hot_err = {"filled": "a lone lantern in fog", "spans": []}
        spec_err = {
            "profile_id": "default",
            "project_id": 1,
            "improve": {
                "prompt_options": {
                    "direct": True,
                    "autoImprove": {"enabled": True, "level": "fill"},
                    "fluentScopeKey": "tab-r10-1c",
                },
                "model": "flux",
                "model_vendor": "bfl",
                "profile_id": "default",
                "project_id": 1,
                "level": "fill",
                "session_id": sid3,
            },
        }
        assert await q._improve_fluent_draw("gen-r10-1c", hot_err, spec_err) is False
        assert "sent" not in hot_err

        # And a transient error while the session IS still live keeps the unimproved fallback (returns True)
        sid4 = await fluent_session.live_session_id("tab-r10-1d", profile_id="default", project_id=1, create=True)

        async def failing_pipeline_live(_db, _prompt, _opts, **_kwargs):
            raise RuntimeError("transient error")

        monkeypatch.setattr(pp, "run_prompt_pipeline", failing_pipeline_live)
        hot_live_err = {"filled": "a lone lantern in fog", "spans": []}
        spec_live_err = {
            "profile_id": "default",
            "project_id": 1,
            "improve": {
                "prompt_options": {
                    "direct": True,
                    "autoImprove": {"enabled": True, "level": "fill"},
                    "fluentScopeKey": "tab-r10-1d",
                },
                "model": "flux",
                "model_vendor": "bfl",
                "profile_id": "default",
                "project_id": 1,
                "level": "fill",
                "session_id": sid4,
            },
        }
        assert await q._improve_fluent_draw("gen-r10-1d", hot_live_err, spec_live_err) is True
        assert "sent" not in hot_live_err

    async def test_r10_2_ideogram_validator_keeps_comma_bridge_across_quoted_middle_item(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_quoted_middle(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                # Hides CLOSED in obj desc while rendering OPEN, EXIT, PUSH -> must reject & retry
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Un panneau affichant quatre lignes",
                        "compositional_deconstruction": {
                            "background": "Mur",
                            "elements": [
                                {"type": "text", "text": "__VERBATIM_A__", "desc": "ligne 1"},
                                {"type": "obj", "desc": "étiquette __VERBATIM_B__"},
                                {"type": "text", "text": "__VERBATIM_C__", "desc": "ligne 3"},
                                {"type": "text", "text": "__VERBATIM_D__", "desc": "ligne 4"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un panneau affichant quatre lignes",
                    "compositional_deconstruction": {
                        "background": "Mur",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "ligne 1"},
                            {"type": "text", "text": "__VERBATIM_B__", "desc": "ligne 2"},
                            {"type": "text", "text": "__VERBATIM_C__", "desc": "ligne 3"},
                            {"type": "text", "text": "__VERBATIM_D__", "desc": "ligne 4"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_quoted_middle)
        out = await pp._to_ideogram_json(
            'A sign that displays [OPEN], [CLOSED], "[EXIT]", and [PUSH].',
            width=1024,
            height=1024,
            scope_key="tab-r10-2",
            target_language="French",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        rendered = [el["text"] for el in parsed["compositional_deconstruction"]["elements"]]
        assert rendered == ["OPEN", "CLOSED", "EXIT", "PUSH"]

        # Without a closing conjunction, an intervening non-lettering clause is still NOT promoted
        segs = [
            {"placeholder": "__VERBATIM_A__", "value": "OPEN"},
            {"placeholder": "__VERBATIM_B__", "value": "a blue doorway"},
            {"placeholder": "__VERBATIM_C__", "value": "EXIT"},
        ]
        lettering = pp._lettering_placeholders(
            'A sign that displays __VERBATIM_A__, __VERBATIM_B__, "__VERBATIM_C__" behind it.',
            segs,
        )
        assert lettering == ["__VERBATIM_A__", "__VERBATIM_C__"]

    async def test_r11_1_concurrent_open_and_refill_paused_across_end_never_restores_deleted_id_or_publishes_warm_draw(
        self, monkeypatch, generation_db_session
    ):
        import generation_queue as gq
        import prompt_pipeline as pp
        from agent_runtime import chats as runtime_chats
        from agent_runtime import scoped
        from prompt_programs import session as fluent_session

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        async def noop_end_actors(*_a, **_kw):
            return []

        async def noop_forget_chats(*_a, **_kw):
            return None

        async def noop_after_deleted(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", noop_end_actors)
        monkeypatch.setattr(runtime_chats, "forget_chats", noop_forget_chats)
        monkeypatch.setattr(runtime_chats, "after_deleted", noop_after_deleted)

        sid1 = await fluent_session.live_session_id("tab-r11-1", profile_id="default", project_id=1, create=True)
        assert sid1.startswith("chat:")

        orig_find = scoped.find
        pause_budget = 0
        opener_paused = asyncio.Event()
        refill_paused = asyncio.Event()
        opener_release = asyncio.Event()
        refill_release = asyncio.Event()
        paused_count = 0

        async def pausing_find(session, kind_name, scope_key):
            nonlocal paused_count
            row = await orig_find(session, kind_name, scope_key)
            if scope_key == "tab-r11-1" and row is not None and paused_count < pause_budget:
                paused_count += 1
                which = paused_count
                if which == 1:
                    refill_paused.set()
                    await refill_release.wait()
                elif which == 2:
                    opener_paused.set()
                    await opener_release.wait()
            return row

        monkeypatch.setattr(scoped, "find", pausing_find)

        async def fake_pipeline(_db, _prompt, _opts, **_kwargs):
            nonlocal pause_budget
            # Arm pauses for both the refill's post-pipeline lookup and the concurrent opener
            pause_budget = 2
            return "stale improved text"

        monkeypatch.setattr(pp, "run_prompt_pipeline", fake_pipeline)
        monkeypatch.setattr(pp, "_profile_wildcards_and_segments", lambda _pid: ({}, {}))
        monkeypatch.setattr(pp, "draw_marked", lambda prompt, *_a: (prompt, []))

        q = gq.GenerationQueue.__new__(gq.GenerationQueue)
        q._get_db = lambda _pid: fake_db
        q._prompt_warm_ready = {}
        intent = {
            "kind": "fluent",
            "signature": "sig-r11-1",
            "concurrency": 1,
            "spec": {
                "direct": "a lone lantern in fog",
                "profile_id": "default",
                "project_id": 1,
                "improve": {
                    "prompt_options": {
                        "direct": True,
                        "autoImprove": {"enabled": True, "level": "fill"},
                        "fluentScopeKey": "tab-r11-1",
                    },
                    "model": "flux",
                    "model_vendor": "bfl",
                    "profile_id": "default",
                    "project_id": 1,
                    "level": "fill",
                    "session_id": sid1,
                },
            },
        }
        q._prompt_warm_intent = {"gen-r11-1": intent}

        refill_task = asyncio.create_task(q._refill_fluent_draws("gen-r11-1", intent))
        await asyncio.wait_for(refill_paused.wait(), timeout=2.0)

        # Start concurrent create=True opener and pause it right after selecting the old chat
        opener_task = asyncio.create_task(
            fluent_session.live_session_id("tab-r11-1", profile_id="default", project_id=1, create=True)
        )
        await asyncio.wait_for(opener_paused.wait(), timeout=2.0)

        # Commit /end while both lookups are paused on the old chat row
        assert await fluent_session.end_session("tab-r11-1", profile_id="default") is True

        # Resume opener first: must NOT restore deleted sid1 or leave a live chat behind
        opener_release.set()
        sid2 = await opener_task
        assert sid2.startswith("none:")
        assert await scoped.chat_for("default", fluent_session.KIND, "tab-r11-1") is None

        # A fresh open started AFTER /end opens a brand-new chat distinct from sid1
        sid3 = await fluent_session.live_session_id("tab-r11-1", profile_id="default", project_id=1, create=True)
        assert sid3.startswith("chat:")
        assert sid3 != sid1

        # Resume refill's post-pipeline lookup: must NOT publish stale improved text
        refill_release.set()
        await refill_task
        assert q._prompt_warm_ready.get("gen-r11-1", []) == []

    async def test_r11_2_ideogram_validator_handles_guillemets_and_cjk_brackets_in_lettering_lists(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_guillemet_middle(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Un panneau affichant quatre lignes",
                        "compositional_deconstruction": {
                            "background": "Mur",
                            "elements": [
                                {"type": "text", "text": "__VERBATIM_A__", "desc": "ligne 1"},
                                {"type": "obj", "desc": "étiquette __VERBATIM_B__"},
                                {"type": "text", "text": "__VERBATIM_C__", "desc": "ligne 3"},
                                {"type": "text", "text": "__VERBATIM_D__", "desc": "ligne 4"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un panneau affichant quatre lignes",
                    "compositional_deconstruction": {
                        "background": "Mur",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "ligne 1"},
                            {"type": "text", "text": "__VERBATIM_B__", "desc": "ligne 2"},
                            {"type": "text", "text": "__VERBATIM_C__", "desc": "ligne 3"},
                            {"type": "text", "text": "__VERBATIM_D__", "desc": "ligne 4"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_guillemet_middle)
        out = await pp._to_ideogram_json(
            "A sign that displays [OPEN], [CLOSED], «[EXIT]», and [PUSH].",
            width=1024,
            height=1024,
            scope_key="tab-r11-2",
            target_language="French",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        rendered = [el["text"] for el in parsed["compositional_deconstruction"]["elements"]]
        assert rendered == ["OPEN", "CLOSED", "EXIT", "PUSH"]

        segs = [
            {"placeholder": "__VERBATIM_A__", "value": "OPEN"},
            {"placeholder": "__VERBATIM_B__", "value": "CLOSED"},
            {"placeholder": "__VERBATIM_C__", "value": "EXIT"},
            {"placeholder": "__VERBATIM_D__", "value": "PUSH"},
        ]
        for variant in (
            "A sign that displays __VERBATIM_A__, __VERBATIM_B__, « __VERBATIM_C__ », and __VERBATIM_D__.",
            "A sign that displays __VERBATIM_A__, __VERBATIM_B__, 「__VERBATIM_C__」, and __VERBATIM_D__.",
        ):
            assert pp._lettering_placeholders(variant, segs) == [
                "__VERBATIM_A__",
                "__VERBATIM_B__",
                "__VERBATIM_C__",
                "__VERBATIM_D__",
            ]

    async def test_r12_1_concurrent_scoped_input_roles_isolated_across_profiles_when_profile_id_omitted(
        self, monkeypatch
    ):
        import input_roles
        from agent_runtime import scoped
        from core.profile_context import ProfileScope
        from prompt_programs import session as fluent_session

        fluent_session.reset()
        input_roles._asking.clear()

        # Both profiles share scope_key="tab-shared" and DB-local chat_id=1
        async def fake_open_chat(profile_id, kind_name, key, *, project_id=None):
            return 1

        async def fake_chat_for(profile_id, kind_name, key):
            return 1

        a_entered = asyncio.Event()
        a_release = asyncio.Event()
        parent_calls: List[str] = []

        async def fake_run_turn(profile_id, chat_id, text, *, timeout=120.0):
            parent_calls.append(profile_id)
            if profile_id == "profile-a":
                a_entered.set()
                await a_release.wait()
                return SimpleNamespace(text='{"images": [{"image": 1, "role": "reference", "gives": "A jacket"}]}')
            return SimpleNamespace(text='{"images": [{"image": 1, "role": "reference", "gives": "B skyline"}]}')

        monkeypatch.setattr(scoped, "open_chat", fake_open_chat)
        monkeypatch.setattr(scoped, "chat_for", fake_chat_for)
        monkeypatch.setattr(scoped, "run_turn", fake_run_turn)

        async def run_for(pid: str):
            with ProfileScope(pid):
                return await input_roles.classify_input_roles(
                    prompt="put this in the new scene",
                    instructions=None,
                    count=1,
                    scope_key="tab-shared",
                )

        task_a = asyncio.create_task(run_for("profile-a"))
        await asyncio.wait_for(a_entered.wait(), timeout=2.0)

        roles_b = await run_for("profile-b")
        a_release.set()
        roles_a = await task_a

        assert sorted(parent_calls) == ["profile-a", "profile-b"]
        assert roles_a[0].gives == "A jacket"
        assert roles_b[0].gives == "B skyline"

    async def test_r12_2_ideogram_validator_recognizes_localized_list_conjunctions(
        self, monkeypatch
    ):
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_french_list(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                # Hides FERMÉ and POUSSEZ in obj descriptions -> must reject & retry
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Un panneau indiquant quatre mots",
                        "compositional_deconstruction": {
                            "background": "Mur",
                            "elements": [
                                {"type": "text", "text": "__VERBATIM_A__", "desc": "ligne 1"},
                                {"type": "obj", "desc": "étiquette __VERBATIM_B__"},
                                {"type": "text", "text": "__VERBATIM_C__", "desc": "ligne 3"},
                                {"type": "obj", "desc": "bouton __VERBATIM_D__"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un panneau indiquant quatre mots",
                    "compositional_deconstruction": {
                        "background": "Mur",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "ligne 1"},
                            {"type": "text", "text": "__VERBATIM_B__", "desc": "ligne 2"},
                            {"type": "text", "text": "__VERBATIM_C__", "desc": "ligne 3"},
                            {"type": "text", "text": "__VERBATIM_D__", "desc": "ligne 4"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_french_list)
        out = await pp._to_ideogram_json(
            "Un panneau indique « [OUVERT] », [FERMÉ], « [SORTIE] » et [POUSSEZ].",
            width=1024,
            height=1024,
            scope_key="tab-r12-2",
            target_language="French",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        rendered = [el["text"] for el in parsed["compositional_deconstruction"]["elements"]]
        assert rendered == ["OUVERT", "FERMÉ", "SORTIE", "POUSSEZ"]

        segs = [
            {"placeholder": "__VERBATIM_A__", "value": "A"},
            {"placeholder": "__VERBATIM_B__", "value": "B"},
            {"placeholder": "__VERBATIM_C__", "value": "C"},
            {"placeholder": "__VERBATIM_D__", "value": "D"},
        ]
        for variant in (
            "Ein Schild zeigt __VERBATIM_A__, __VERBATIM_B__, «__VERBATIM_C__» und __VERBATIM_D__.",
            "Un cartel muestra __VERBATIM_A__, __VERBATIM_B__, «__VERBATIM_C__» y __VERBATIM_D__.",
            "看板「__VERBATIM_A__」、__VERBATIM_B__、「__VERBATIM_C__」と__VERBATIM_D__",
            "招牌「__VERBATIM_A__」、__VERBATIM_B__、「__VERBATIM_C__」和__VERBATIM_D__",
            "招牌「__VERBATIM_A__」，__VERBATIM_B__，「__VERBATIM_C__」和__VERBATIM_D__。",
        ):
            assert pp._lettering_placeholders(variant, segs) == [
                "__VERBATIM_A__",
                "__VERBATIM_B__",
                "__VERBATIM_C__",
                "__VERBATIM_D__",
            ]

    async def test_r13_1_first_inflight_open_paused_before_insert_cannot_leave_live_chat_after_end(
        self, monkeypatch, generation_db_session
    ):
        """R13 #3: when no chat exists yet, a first create=True open paused after find()
        returns None must NOT insert a live chat after /end completes."""
        from agent_runtime import chats as runtime_chats
        from agent_runtime import scoped

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        async def _no_stop(*_a, **_kw):
            return []

        async def _no_forget(*_a, **_kw):
            return None

        async def _no_after(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", _no_stop)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_forget)
        monkeypatch.setattr(runtime_chats, "after_deleted", _no_after)

        # Confirm zero chat exists initially
        assert await scoped.chat_for("default", fluent_session.KIND, "tab-r13-1") is None

        real_find = scoped.find
        opener_paused = asyncio.Event()
        opener_release = asyncio.Event()
        paused_once = False

        async def paused_first_find(session, kind_name, scope_key):
            nonlocal paused_once
            row = await real_find(session, kind_name, scope_key)
            if kind_name == fluent_session.KIND and scope_key == "tab-r13-1" and row is None and not paused_once:
                paused_once = True
                opener_paused.set()
                await opener_release.wait()
            return row

        monkeypatch.setattr(scoped, "find", paused_first_find)

        opener_task = asyncio.create_task(
            fluent_session.live_session_id("tab-r13-1", profile_id="default", project_id=1, create=True)
        )
        await asyncio.wait_for(opener_paused.wait(), timeout=2.0)

        # Complete /end while the first open is paused before INSERT
        assert await fluent_session.end_session("tab-r13-1", profile_id="default") is False

        # Release the first open: must abort with none:... and leave ZERO live chat in SQLite
        opener_release.set()
        sid_aborted = await opener_task
        assert sid_aborted.startswith("none:")
        assert await scoped.chat_for("default", fluent_session.KIND, "tab-r13-1") is None

        # A brand-new open started AFTER /end succeeds cleanly
        sid_fresh = await fluent_session.live_session_id(
            "tab-r13-1", profile_id="default", project_id=1, create=True,
        )
        assert sid_fresh.startswith("chat:")
        assert await scoped.chat_for("default", fluent_session.KIND, "tab-r13-1") == int(sid_fresh.split(":")[1])

    async def test_r13_2_ideogram_validator_handles_fullwidth_chinese_comma_in_lettering_lists(
        self, monkeypatch
    ):
        """R13 #4: full-width Chinese commas '，' in sign copy lists keep all items as lettering."""
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_cjk_fullwidth_list(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "一块霓虹招牌显示四个词",
                        "compositional_deconstruction": {
                            "background": "夜街墙面",
                            "elements": [
                                {"type": "text", "text": "__VERBATIM_A__", "desc": "第一行"},
                                {"type": "obj", "desc": "标牌上的 __VERBATIM_B__"},
                                {"type": "text", "text": "__VERBATIM_C__", "desc": "第三行"},
                                {"type": "text", "text": "__VERBATIM_D__", "desc": "第四行"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "一块霓虹招牌显示四个词",
                    "compositional_deconstruction": {
                        "background": "夜街墙面",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "第一行"},
                            {"type": "text", "text": "__VERBATIM_B__", "desc": "第二行"},
                            {"type": "text", "text": "__VERBATIM_C__", "desc": "第三行"},
                            {"type": "text", "text": "__VERBATIM_D__", "desc": "第四行"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_cjk_fullwidth_list)
        out = await pp._to_ideogram_json(
            "招牌「[入口]」，[出口]，「[开放]」和[关闭]。",
            width=1024,
            height=1024,
            scope_key="tab-r13-2",
            target_language="Chinese",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        rendered = [el["text"] for el in parsed["compositional_deconstruction"]["elements"]]
        assert rendered == ["入口", "出口", "开放", "关闭"]

    async def test_r14_1_inflight_submit_paused_at_keyframe_lookup_does_not_reopen_ended_session(
        self, monkeypatch, generation_db_session
    ):
        """R14-1: a generation submit paused at input lookup before binding its Fluent session
        must finish gracefully without opening a replacement chat after /end."""
        from agent_runtime import chats as runtime_chats
        from agent_runtime import scoped
        from routes import generation as gen_route

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        async def _no_stop(*_a, **_kw):
            return []

        async def _no_forget(*_a, **_kw):
            return None

        async def _no_after(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", _no_stop)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_forget)
        monkeypatch.setattr(runtime_chats, "after_deleted", _no_after)

        # Open chat:1 for the tab before the submit starts
        sid1 = await fluent_session.live_session_id("tab-r14-1", profile_id="default", project_id=1, create=True)
        assert sid1.startswith("chat:")

        lookup_paused = asyncio.Event()
        lookup_release = asyncio.Event()

        async def paused_keyframe_lookup(_params, _profile_id):
            lookup_paused.set()
            await lookup_release.wait()
            return set()

        async def no_loras(_tool_id, _params, _profile_id):
            return []

        monkeypatch.setattr(gen_route, "keyframe_audio_media_ids", paused_keyframe_lookup)
        monkeypatch.setattr("lora_notes.lora_context_for", no_loras)
        monkeypatch.setattr(
            gen_route,
            "prompt_enhance_context",
            lambda _params, _tool_id, _task_type, _opts, _audio=None: {
                "model": "flux",
                "model_vendor": "bfl",
                "mode": "text-to-image",
                "program_supported": True,
                "enhance": {
                    "is_video": False,
                    "is_audio": False,
                    "input_image_count": 0,
                    "audio_conditioned": False,
                    "media_id": None,
                    "h3_task": None,
                    "h3_duration": None,
                    "h3_media_ids": None,
                    "h3_reference_manifest": None,
                    "h3_generate_audio": None,
                },
            },
        )
        monkeypatch.setattr(
            gen_route,
            "get_database_registry",
            lambda: SimpleNamespace(get_database=lambda _pid: fake_db),
        )

        prompt_opts = {
            "direct": True,
            "autoImprove": {"enabled": True, "level": "fill"},
            "fluentScopeKey": "tab-r14-1",
        }
        submit_task = asyncio.create_task(
            gen_route._apply_generation_prompt_pipeline(
                {"prompt": "a lantern on a wooden pier"},
                tool_id="flux",
                task_type="text_to_image",
                prompt_options=prompt_opts,
                prompt_preload=None,
                project_id=1,
            )
        )
        await asyncio.wait_for(lookup_paused.wait(), timeout=2.0)

        # End the tab's Fluent session while the submit is paused at keyframe lookup
        assert await fluent_session.end_session("tab-r14-1", profile_id="default") is True
        assert await scoped.chat_for("default", fluent_session.KIND, "tab-r14-1") is None

        # Resume submit: must finish cleanly with the prompt as given and leave ZERO live chat
        lookup_release.set()
        result = await submit_task
        assert result["prompt"] == "a lantern on a wooden pier"
        assert await scoped.chat_for("default", fluent_session.KIND, "tab-r14-1") is None

        # Batch preflight crossing teardown from captured request-entry generation also opens nothing
        sid_b = await fluent_session.live_session_id("tab-r14-1b", profile_id="default", project_id=1, create=True)
        assert sid_b.startswith("chat:")
        batch_opts = {
            "direct": True,
            "autoImprove": {"enabled": True, "level": "fill"},
            "fluentScopeKey": "tab-r14-1b",
        }
        initial_gen = gen_route._capture_fluent_generation(batch_opts, "default")
        assert await fluent_session.end_session("tab-r14-1b", profile_id="default") is True
        fake_req = SimpleNamespace(
            tool_id="flux",
            task_type="text_to_image",
            project_id=1,
            prompt_options=batch_opts,
        )
        bound = await gen_route._batch_prompt_preflight(
            {"prompt": "a stone bridge in fog"},
            fake_req,
            initial_fluent_gen=initial_gen,
        )
        assert bound is not None and bound.startswith("ended:")
        assert await scoped.chat_for("default", fluent_session.KIND, "tab-r14-1b") is None

    async def test_r14_3_ideogram_validator_recognizes_unquoted_chinese_sign_lists_with_native_cues(
        self, monkeypatch
    ):
        """R14-3: unquoted Chinese sign copy introduced by native verbs like 写着 must require
        every listed item to appear in rendered text elements."""
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_chinese_unquoted(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "一块霓虹招牌写着三个词",
                        "compositional_deconstruction": {
                            "background": "街道墙面",
                            "elements": [
                                {"type": "text", "text": "__VERBATIM_A__", "desc": "第一行"},
                                {"type": "obj", "desc": "标牌上的 __VERBATIM_B__"},
                                {"type": "obj", "desc": "下方写着 __VERBATIM_C__"},
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "一块霓虹招牌写着三个词",
                    "compositional_deconstruction": {
                        "background": "街道墙面",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "第一行"},
                            {"type": "text", "text": "__VERBATIM_B__", "desc": "第二行"},
                            {"type": "text", "text": "__VERBATIM_C__", "desc": "第三行"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_chinese_unquoted)
        out = await pp._to_ideogram_json(
            "招牌写着[入口]，[出口]和[关闭]。",
            width=1024,
            height=1024,
            scope_key="tab-r14-3",
            target_language="Chinese",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        rendered = [el["text"] for el in parsed["compositional_deconstruction"]["elements"]]
        assert rendered == ["入口", "出口", "关闭"]

        segs3 = [
            {"placeholder": "__VERBATIM_A__", "value": "入口"},
            {"placeholder": "__VERBATIM_B__", "value": "出口"},
            {"placeholder": "__VERBATIM_C__", "value": "关闭"},
        ]
        for variant in (
            "招牌写着__VERBATIM_A__，__VERBATIM_B__和__VERBATIM_C__。",
            "招牌：__VERBATIM_A__，__VERBATIM_B__和__VERBATIM_C__。",
            "看板に書かれた__VERBATIM_A__、__VERBATIM_B__と__VERBATIM_C__",
        ):
            assert pp._lettering_placeholders(variant, segs3) == [
                "__VERBATIM_A__",
                "__VERBATIM_B__",
                "__VERBATIM_C__",
            ]
        # Bare comma without closing conjunction must still not chain onto non-lettering objects
        segs2 = segs3[:2]
        assert pp._lettering_placeholders(
            "招牌写着__VERBATIM_A__，__VERBATIM_B__在后面。", segs2
        ) == ["__VERBATIM_A__"]

    async def test_r15_1_scoped_classic_submit_with_preload_crossing_teardown_never_reopens_session(
        self, monkeypatch, generation_db_session
    ):
        """R15-1: a scoped classic submit carrying prompt_preload must still bind a Fluent
        session using the same preload eligibility rule as run_prompt_pipeline, so teardown
        during awaited input lookups never lets the pipeline open a replacement chat."""
        from agent_runtime import chats as runtime_chats
        from routes import generation as gen_route
        import prompt_pipeline as pp

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        async def _no_stop(*_a, **_kw):
            return []

        async def _no_forget(*_a, **_kw):
            return None

        async def _no_after(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", _no_stop)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_forget)
        monkeypatch.setattr(runtime_chats, "after_deleted", _no_after)
        monkeypatch.setattr(gen_route, "get_current_profile", lambda: "default")
        monkeypatch.setattr(pp, "_profile_wildcards_and_segments", lambda _pid=None: ([], []))

        sid1 = await fluent_session.live_session_id("tab-r15-1", profile_id="default", project_id=1, create=True)
        assert sid1.startswith("chat:")

        lookup_paused = asyncio.Event()
        lookup_release = asyncio.Event()

        async def paused_keyframe_lookup(_params, _profile_id):
            lookup_paused.set()
            await lookup_release.wait()
            return set()

        async def no_loras(_tool_id, _params, _profile_id):
            return []

        monkeypatch.setattr(gen_route, "keyframe_audio_media_ids", paused_keyframe_lookup)
        monkeypatch.setattr("lora_notes.lora_context_for", no_loras)
        monkeypatch.setattr(
            gen_route,
            "prompt_enhance_context",
            lambda _params, _tool_id, _task_type, _opts, _audio=None: {
                "model": "flux",
                "model_vendor": "bfl",
                "mode": "text-to-image",
                "program_supported": True,
                "enhance": {
                    "is_video": False,
                    "is_audio": False,
                    "input_image_count": 0,
                    "audio_conditioned": False,
                    "media_id": None,
                    "h3_task": None,
                    "h3_duration": None,
                    "h3_media_ids": None,
                    "h3_reference_manifest": None,
                    "h3_generate_audio": None,
                },
            },
        )
        monkeypatch.setattr(
            gen_route,
            "get_database_registry",
            lambda: SimpleNamespace(get_database=lambda _pid: fake_db),
        )

        # Classic scoped submit (direct=False, no program) WITH a non-None prompt_preload
        prompt_opts = {
            "autoImprove": {"enabled": True},
            "fluentScopeKey": "tab-r15-1",
        }
        preload = {
            "original_prompt": "a lantern on a wooden pier",
            "improved_prompt": "warm lantern glowing on a weathered wooden pier",
        }
        submit_task = asyncio.create_task(
            gen_route._apply_generation_prompt_pipeline(
                {"prompt": "a lantern on a wooden pier"},
                tool_id="flux",
                task_type="text_to_image",
                prompt_options=prompt_opts,
                prompt_preload=preload,
                project_id=1,
            )
        )
        await asyncio.wait_for(lookup_paused.wait(), timeout=2.0)

        # End chat:1 while submit is paused at keyframe lookup
        assert await fluent_session.end_session("tab-r15-1", profile_id="default") is True
        assert await scoped.chat_for("default", fluent_session.KIND, "tab-r15-1") is None

        # Resume submit: must NOT open chat:2
        lookup_release.set()
        result = await submit_task
        assert result["prompt"] == "a lantern on a wooden pier"
        assert await scoped.chat_for("default", fluent_session.KIND, "tab-r15-1") is None

    async def test_r15_4_ideogram_validator_recognizes_japanese_and_korean_verb_final_lettering_lists(
        self, monkeypatch
    ):
        """R15-4: SOV Japanese/Korean verb-final lettering cues (e.g. 看板に[入口]、[出口]および[閉鎖]と書いてある。)
        must identify every connected placeholder in the coordinated list as rendered lettering."""
        import prompt_pipeline as pp
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_japanese_sov(req):
            calls.append(req.prompt)
            if len(calls) == 1:
                # First reply puts all three placeholders inside an obj description and renders no text
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "看板の写真",
                        "compositional_deconstruction": {
                            "background": "街角",
                            "elements": [
                                {
                                    "type": "obj",
                                    "desc": "看板に __VERBATIM_A__、__VERBATIM_B__ および __VERBATIM_C__ と書いてある",
                                },
                            ],
                        },
                    })
                )
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "看板の写真",
                    "compositional_deconstruction": {
                        "background": "街角",
                        "elements": [
                            {"type": "text", "text": "__VERBATIM_A__", "desc": "上段"},
                            {"type": "text", "text": "__VERBATIM_B__", "desc": "中段"},
                            {"type": "text", "text": "__VERBATIM_C__", "desc": "下段"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_japanese_sov)
        out = await pp._to_ideogram_json(
            "看板に[入口]、[出口]および[閉鎖]と書いてある。",
            width=1024,
            height=1024,
            scope_key="tab-r15-4",
            target_language="Japanese",
        )
        assert len(calls) == 2
        parsed = json.loads(out)
        rendered = [el["text"] for el in parsed["compositional_deconstruction"]["elements"]]
        assert rendered == ["入口", "出口", "閉鎖"]

        segs3 = [
            {"placeholder": "__VERBATIM_A__", "value": "入口"},
            {"placeholder": "__VERBATIM_B__", "value": "出口"},
            {"placeholder": "__VERBATIM_C__", "value": "閉鎖"},
        ]
        for variant in (
            "看板に__VERBATIM_A__、__VERBATIM_B__および__VERBATIM_C__と書いてある。",
            "看板に__VERBATIM_A__、\"__VERBATIM_B__\"および__VERBATIM_C__と書かれた案内",
            "看板に__VERBATIM_A__・__VERBATIM_B__・__VERBATIM_C__と表示されている。",
            "간판에 __VERBATIM_A__, __VERBATIM_B__ 및 __VERBATIM_C__라고 적힌 표지판",
            "a __VERBATIM_A__, __VERBATIM_B__, and __VERBATIM_C__ sign",
        ):
            assert pp._lettering_placeholders(variant, segs3) == [
                "__VERBATIM_A__",
                "__VERBATIM_B__",
                "__VERBATIM_C__",
            ]

        # Bare comma without conjunction before a suffix-cued item must not chain onto non-lettering objects
        segs2 = segs3[:2]
        assert pp._lettering_placeholders(
            "__VERBATIM_A__、__VERBATIM_B__と書いてある。", segs2
        ) == ["__VERBATIM_B__"]
        assert pp._lettering_placeholders(
            "__VERBATIM_A__, __VERBATIM_B__ sign", segs2
        ) == ["__VERBATIM_B__"]

    async def test_r16_1_failed_teardown_still_running_fences_old_chat_until_replacement(
        self, monkeypatch, generation_db_session
    ):
        """R16-1: when end_actors() reports a running actor so scoped.end raises StillRunning,
        end_session must fence the old chat ID so neither live_session_id nor ask_parent/ask_forked
        can revive it, and the next open after the actor stops must delete it and create a new chat."""
        from agent_runtime import chats as runtime_chats

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        stuck_actors: set[int] = set()

        async def controlled_end_actors(chat_ids, _pid):
            return [cid for cid in chat_ids if cid in stuck_actors]

        async def _no_forget(*_a, **_kw):
            return None

        async def _no_after(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", controlled_end_actors)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_forget)
        monkeypatch.setattr(runtime_chats, "after_deleted", _no_after)

        # Open chat:1
        sid1 = await fluent_session.live_session_id("tab-r16-1", profile_id="default", project_id=1, create=True)
        assert sid1.startswith("chat:")
        cid1 = int(sid1.split(":", 1)[1])

        # Force end_actors() to report chat:1 still running during /end
        stuck_actors.add(cid1)
        assert await fluent_session.end_session("tab-r16-1", profile_id="default") is False

        # Old chat:1 must stay fenced: liveness fails and create=True must NOT revive chat:1
        assert fluent_session.is_session_live_sync("tab-r16-1", sid1, profile_id="default") is False
        assert await fluent_session.is_session_live("tab-r16-1", sid1, profile_id="default") is False
        reopened_while_stuck = await fluent_session.live_session_id(
            "tab-r16-1", profile_id="default", project_id=1, create=True
        )
        assert reopened_while_stuck != sid1
        assert reopened_while_stuck.startswith("none:")
        assert await fluent_session.is_session_live("tab-r16-1", sid1, profile_id="default") is False

        # Neither bound nor unbound turns may run on the fenced chat:1
        turn_calls: List[int] = []

        async def fail_if_fenced(_pid, chat_id, *_a, **_kw):
            turn_calls.append(chat_id)
            return SimpleNamespace(text="ok")

        monkeypatch.setattr(scoped, "run_turn", fail_if_fenced)
        monkeypatch.setattr(scoped, "run_forked_turn", fail_if_fenced)

        with pytest.raises(fluent_session.StaleSessionError):
            await fluent_session.ask_parent(
                "tab-r16-1", [{"role": "user", "content": "old"}],
                profile_id="default", project_id=1, expected_session_id=sid1,
            )
        with pytest.raises(fluent_session.StaleSessionError):
            await fluent_session.ask_parent(
                "tab-r16-1", [{"role": "user", "content": "remix"}],
                profile_id="default", project_id=1,
            )
        with pytest.raises(fluent_session.StaleSessionError):
            await fluent_session.ask_forked(
                "tab-r16-1", [{"role": "user", "content": "fork"}],
                profile_id="default", project_id=1,
            )
        assert turn_calls == []

        # Once the stuck actor stops, the next create=True finishes teardown and opens a NEW chat:2
        stuck_actors.clear()
        sid2 = await fluent_session.live_session_id("tab-r16-1", profile_id="default", project_id=1, create=True)
        assert sid2.startswith("chat:")
        assert sid2 != sid1
        assert await fluent_session.is_session_live("tab-r16-1", sid1, profile_id="default") is False
        assert await fluent_session.is_session_live("tab-r16-1", sid2, profile_id="default") is True

    async def test_r17_1_overlapping_end_during_fence_lookup_or_recovery_never_leaves_live_chat(
        self, monkeypatch, generation_db_session
    ):
        """R17-1: after an earlier /end leaves a fenced chat ID, an overlapping /end during
        _open_unfenced_chat()'s fence lookup or recovery must abort without inserting a
        replacement chat row in SQLite."""
        from agent_runtime import chats as runtime_chats
        from database import Chat
        from sqlalchemy import select

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        stuck_actors: set[int] = set()

        async def controlled_end_actors(chat_ids, _pid):
            return [cid for cid in chat_ids if cid in stuck_actors]

        async def _no_forget(*_a, **_kw):
            return None

        async def _no_after(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", controlled_end_actors)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_forget)
        monkeypatch.setattr(runtime_chats, "after_deleted", _no_after)

        async def live_rows(scope: str) -> List[int]:
            async with generation_db_session() as db:
                rows = (
                    await db.execute(
                        select(Chat.id).where(
                            Chat.scope_kind == fluent_session.KIND,
                            Chat.scope_key == scope,
                            Chat.deleted_at.is_(None),
                        )
                    )
                ).scalars().all()
                return list(rows)

        # Case A: earlier successful Remix left a fenced chat ID; second /end completes
        # while an in-flight create=True is paused in _open_unfenced_chat's chat_for().
        scope_a = "tab-r17-1-lookup"
        sid1 = await fluent_session.live_session_id(scope_a, profile_id="default", project_id=1, create=True)
        assert sid1.startswith("chat:")
        assert await fluent_session.end_session(scope_a, profile_id="default") is True
        sid2 = await fluent_session.live_session_id(scope_a, profile_id="default", project_id=1, create=True)
        assert sid2.startswith("chat:") and sid2 != sid1

        orig_chat_for = scoped.chat_for
        lookup_paused = asyncio.Event()
        release_lookup = asyncio.Event()
        armed = True

        async def pausing_chat_for(pid, kind_name, key):
            nonlocal armed
            res = await orig_chat_for(pid, kind_name, key)
            if armed and key == scope_a:
                armed = False
                lookup_paused.set()
                await release_lookup.wait()
            return res

        monkeypatch.setattr(scoped, "chat_for", pausing_chat_for)
        opener = asyncio.create_task(
            fluent_session.live_session_id(scope_a, profile_id="default", project_id=1, create=True)
        )
        await asyncio.wait_for(lookup_paused.wait(), timeout=2.0)

        # Complete second /end while opener is paused on its fence lookup
        assert await fluent_session.end_session(scope_a, profile_id="default") is True
        release_lookup.set()
        res_a = await opener
        assert res_a.startswith("none:")
        assert await live_rows(scope_a) == []
        monkeypatch.setattr(scoped, "chat_for", orig_chat_for)

        # Case B: failed StillRunning Remix left chat live & fenced; an overlapping /end
        # runs while recovery scoped.end() is in flight.
        scope_b = "tab-r17-1-recovery"
        sid_b1 = await fluent_session.live_session_id(scope_b, profile_id="default", project_id=1, create=True)
        cid_b1 = int(sid_b1.split(":", 1)[1])
        stuck_actors.add(cid_b1)
        assert await fluent_session.end_session(scope_b, profile_id="default") is False
        stuck_actors.clear()

        orig_end = scoped.end
        end_paused = asyncio.Event()
        release_end = asyncio.Event()
        arm_end = True

        async def pausing_end(pid, chat_id):
            nonlocal arm_end
            if arm_end and chat_id == cid_b1:
                arm_end = False
                end_paused.set()
                await release_end.wait()
            return await orig_end(pid, chat_id)

        monkeypatch.setattr(scoped, "end", pausing_end)
        recoverer = asyncio.create_task(
            fluent_session.live_session_id(scope_b, profile_id="default", project_id=1, create=True)
        )
        await asyncio.wait_for(end_paused.wait(), timeout=2.0)

        # Overlapping /end arrives before recovery finishes
        end_task = asyncio.create_task(fluent_session.end_session(scope_b, profile_id="default"))
        await asyncio.sleep(0.05)
        release_end.set()
        res_b = await recoverer
        await end_task
        assert res_b.startswith("none:")
        assert await live_rows(scope_b) == []

    async def test_r17_2_replay_key_stays_stable_across_fluent_sessions_and_matches_pre_upgrade_key(
        self, monkeypatch, tmp_path
    ):
        """R17-2: prepared entries keep session-specific cache keys while exposing a stable
        replay_key that matches pre-upgrade images and earlier Fluent sessions for the same
        prompt/settings, and changes when prompt or settings change."""
        from prompt_programs import program as prep
        from prompt_programs import slots
        from prompt_programs.store import ProgramStore
        from routes import prompt_programs as rp

        fluent_session.reset()
        store = ProgramStore(tmp_path / "r17-2-store")
        monkeypatch.setattr(prep, "store_for", lambda _pid=None: store)
        monkeypatch.setattr(prep, "model_fingerprint", lambda _proj=None: _async_val("model-fp"))
        monkeypatch.setattr(rp, "get_current_profile", lambda: "default")

        cur_sid = {"tab-r17-2": "chat:101"}

        async def fake_live_sid(scope_key, *, profile_id=None, project_id=None, create=False):
            return cur_sid[scope_key]

        monkeypatch.setattr(fluent_session, "live_session_id", fake_live_sid)

        prompt = "a <young woman> in a garden"
        unscoped = await slots.prepare(prompt, profile_id="default", project_id=1, start=False)
        sess1 = await slots.prepare(prompt, profile_id="default", project_id=1, start=False, scope_key="tab-r17-2")
        cur_sid["tab-r17-2"] = "chat:202"
        sess2 = await slots.prepare(prompt, profile_id="default", project_id=1, start=False, scope_key="tab-r17-2")

        # Cache keys stay isolated per scope and Fluent session
        assert len({unscoped["key"], sess1["key"], sess2["key"]}) == 3

        # Stable replay_key matches pre-upgrade unscoped key and across sessions
        assert unscoped["replay_key"] == unscoped["key"]
        assert sess1["replay_key"] == unscoped["key"]
        assert sess2["replay_key"] == unscoped["key"]
        assert rp.public(sess1, prompt)["replay_key"] == unscoped["key"]
        assert rp.public(sess2, prompt)["replay_key"] == unscoped["key"]

        # Changing prompt, mode, elements, or variety produces a different replay_key
        changed_prompt = await slots.prepare("an <old man> in a garden", profile_id="default", project_id=1, start=False, scope_key="tab-r17-2")
        changed_mode = await slots.prepare(prompt, profile_id="default", project_id=1, start=False, scope_key="tab-r17-2", modes={sess2["slots"][0]["id"]: "one"})
        changed_elements = await slots.prepare(prompt, profile_id="default", project_id=1, start=False, scope_key="tab-r17-2", elements="Hero: red cloak")
        changed_variety = await slots.prepare(prompt, profile_id="default", project_id=1, start=False, scope_key="tab-r17-2", variety=0.95)
        for other in (changed_prompt, changed_mode, changed_elements, changed_variety):
            assert other["replay_key"] != unscoped["key"]

    async def test_r18_1_concurrent_recovery_after_failed_end_opens_replacement_for_both(
        self, monkeypatch, generation_db_session
    ):
        """R18-1: when two requests concurrently recover a fenced chat after a failed /end,
        both must succeed and share the single replacement chat; calling scoped.end() on an
        already-deleted chat must not bump _scope_end_revs."""
        from agent_runtime import chats as runtime_chats
        from database import Chat
        from sqlalchemy import select

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        stuck_actors: set[int] = set()

        async def controlled_end_actors(chat_ids, _pid):
            return [cid for cid in chat_ids if cid in stuck_actors]

        async def _no_forget(*_a, **_kw):
            return None

        async def _no_after(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", controlled_end_actors)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_forget)
        monkeypatch.setattr(runtime_chats, "after_deleted", _no_after)

        scope = "tab-r18-1"
        sid1 = await fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True)
        cid1 = int(sid1.split(":", 1)[1])

        # First /end hits StillRunning, leaving chat:1 live & fenced
        stuck_actors.add(cid1)
        assert await fluent_session.end_session(scope, profile_id="default") is False
        stuck_actors.clear()

        # Two concurrent opens recover chat:1 and both receive the same replacement chat:2
        sid_a, sid_b = await asyncio.gather(
            fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True),
            fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True),
        )
        assert sid_a.startswith("chat:") and sid_a != sid1
        assert sid_b == sid_a

        cid2 = int(sid_a.split(":", 1)[1])
        async with generation_db_session() as db:
            live_ids = (
                await db.execute(
                    select(Chat.id).where(
                        Chat.scope_kind == fluent_session.KIND,
                        Chat.scope_key == scope,
                        Chat.deleted_at.is_(None),
                    )
                )
            ).scalars().all()
        assert list(live_ids) == [cid2]

        # Re-ending the already-deleted chat:1 must return False and leave _scope_end_revs unchanged
        rev_key = ("default", fluent_session.KIND, scope)
        rev_before = scoped._scope_end_revs.get(rev_key, 0)
        assert await scoped.end("default", cid1) is False
        assert scoped._scope_end_revs.get(rev_key, 0) == rev_before

    async def test_r18_2_explicit_draw_seed_replays_remembered_draw_across_fluent_sessions(
        self, monkeypatch, tmp_path
    ):
        """R18-2: _run_slots must store and look up remembered draw_seed draws under the stable
        replay_key so an explicit draw_seed reproduces the exact draw across Fluent sessions."""
        from prompt_programs import fix as fix_mod
        from prompt_programs import fluent as fluent_mod
        from prompt_programs import program as prep
        from prompt_programs import slots
        from prompt_programs import variant_pools as P
        from prompt_programs.store import ProgramStore
        from routes import generation as gen_route

        fluent_session.reset()
        store = ProgramStore(tmp_path / "r18-2-store")
        vstore = P.VariantStore(tmp_path / "r18-2-pools")
        monkeypatch.setattr(prep, "store_for", lambda _pid=None: store)
        monkeypatch.setattr(prep, "model_fingerprint", lambda _proj=None: _async_val("model-fp"))
        monkeypatch.setattr(fluent_mod, "_store", lambda _pid=None: vstore)
        monkeypatch.setattr(fluent_mod, "attach_writer", lambda *_a, **_kw: None)
        monkeypatch.setattr(fluent_mod, "count_draw", lambda *_a, **_kw: None)
        monkeypatch.setattr(fix_mod, "await_judge", lambda *_a, **_kw: _async_val(None))

        cur_sid = {"tab-r18-2": "chat:301"}

        async def fake_live_sid(scope_key, *, profile_id=None, project_id=None, create=False):
            return cur_sid[scope_key]

        monkeypatch.setattr(fluent_session, "live_session_id", fake_live_sid)

        prompt = "a {blue|red} vase"
        e1 = await slots.prepare(prompt, profile_id="default", project_id=1, start=False, scope_key="tab-r18-2")
        cur_sid["tab-r18-2"] = "chat:302"
        e2 = await slots.prepare(prompt, profile_id="default", project_id=1, start=False, scope_key="tab-r18-2")
        assert e1["key"] != e2["key"]
        assert e1["replay_key"] == e2["replay_key"]

        # Stub _read_slots and realize_and_fix to simulate session 1 drawing "blue" and session 2
        # defaulting to "red" unless fixed is populated from store.seeded(replay_key, 77).
        active_entry = {"entry": e1, "default": "blue"}

        async def fake_read_slots(*_a, **_kw):
            return active_entry["entry"]

        def fake_realize(entry, *, seed, fixed=None, **_kw):
            pick_id = entry["picks"][0]["id"]
            chosen_val = (fixed or {}).get(pick_id, active_entry["default"])
            draw = SimpleNamespace(id=pick_id, value=chosen_val, kind="pick", hidden=False, source="list")
            res = SimpleNamespace(
                prompt=f"a {chosen_val} vase",
                draws=[draw],
                to_dict=lambda: {"seed": seed, "draws": [{"id": pick_id, "value": chosen_val}]},
            )
            return res, None

        monkeypatch.setattr(gen_route, "_read_slots", fake_read_slots)
        monkeypatch.setattr(fix_mod, "realize_and_fix", fake_realize)
        monkeypatch.setattr(prep, "spans_of", lambda _r: [])

        rec1, prompt1, _ = await gen_route._run_slots(
            prompt,
            {"draw_seed": 77},
            profile_id="default",
            project_id=1,
            scope_key="tab-r18-2",
            session_id="chat:301",
        )
        assert prompt1 == "a blue vase"
        assert rec1["replay_key"] == e1["replay_key"]

        # New Fluent session with different cache key but identical replay_key: draw_seed=77
        # must replay "blue" instead of falling back to "red".
        active_entry["entry"] = e2
        active_entry["default"] = "red"
        rec2, prompt2, _ = await gen_route._run_slots(
            prompt,
            {"draw_seed": 77},
            profile_id="default",
            project_id=1,
            scope_key="tab-r18-2",
            session_id="chat:302",
        )
        assert prompt2 == "a blue vase"
        assert rec2["replay_key"] == e1["replay_key"]

    def test_r18_3_ideogram_modifier_before_sign_reading_is_not_classified_as_lettering(self):
        """R18-3: a bracketed visual modifier before 'sign reading [OPEN]' (or neon sign / poster
        followed by a forward lettering cue) must not be classified as rendered lettering."""
        import prompt_pipeline as pp

        segs2 = [
            {"placeholder": "__VERBATIM_A__", "text": "midnight blue"},
            {"placeholder": "__VERBATIM_B__", "text": "OPEN"},
        ]
        segs3 = [
            {"placeholder": "__VERBATIM_A__", "text": "midnight blue"},
            {"placeholder": "__VERBATIM_B__", "text": "OPEN"},
            {"placeholder": "__VERBATIM_C__", "text": "CLOSED"},
        ]

        # Modifiers before a sign/poster/banner introducing forward lettering are NOT lettering
        for src in (
            "a __VERBATIM_A__ sign reading __VERBATIM_B__",
            "a __VERBATIM_A__ sign that displays __VERBATIM_B__",
            "a __VERBATIM_A__ poster titled __VERBATIM_B__",
            "a __VERBATIM_A__ sign: __VERBATIM_B__",
            "a __VERBATIM_A__ sign with __VERBATIM_B__ written on it",
        ):
            assert pp._lettering_placeholders(src, segs2) == ["__VERBATIM_B__"], src

        assert pp._lettering_placeholders(
            "a __VERBATIM_A__ neon sign displaying __VERBATIM_B__ and __VERBATIM_C__",
            segs3,
        ) == ["__VERBATIM_B__", "__VERBATIM_C__"]

        # Valid Ideogram JSON preserving 'midnight blue' in description and 'OPEN' in text passes
        valid_json = {
            "elements": [
                {"type": "object", "description": "a __VERBATIM_A__ metal sign"},
                {"type": "text", "text": "__VERBATIM_B__"},
            ],
        }
        assert pp._ideogram_json_preserves_verbatim(
            valid_json,
            segs2,
            source_prompt="a __VERBATIM_A__ sign reading __VERBATIM_B__",
        ) is True

        # Dropping 'OPEN' from text elements still fails validation
        missing_text_json = {
            "elements": [
                {"type": "object", "description": "a __VERBATIM_A__ sign reading __VERBATIM_B__"},
            ],
        }
        assert pp._ideogram_json_preserves_verbatim(
            missing_text_json,
            segs2,
            source_prompt="a __VERBATIM_A__ sign reading __VERBATIM_B__",
        ) is False

        # True suffix-cued lettering without a forward lettering cue still counts as lettering
        stop_seg = [{"placeholder": "__VERBATIM_A__", "text": "STOP"}]
        assert pp._lettering_placeholders("a red __VERBATIM_A__ sign", stop_seg) == ["__VERBATIM_A__"]
        assert pp._lettering_placeholders(
            "a __VERBATIM_A__ sign with cracked paint", stop_seg
        ) == ["__VERBATIM_A__"]

    async def test_r19_1_concurrent_opener_arriving_mid_recovery_cleanup_shares_replacement(
        self, monkeypatch, generation_db_session
    ):
        """R19-1: a second opener arriving while caller 1 is awaiting after_deleted() inside
        scoped.end() during fenced-chat recovery must not observe a transient teardown revision
        bump and must share the replacement chat."""
        from agent_runtime import chats as runtime_chats

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        stuck_actors: set[int] = set()
        cleanup_entered = asyncio.Event()
        release_cleanup = asyncio.Event()
        arm_cleanup = False

        async def controlled_end_actors(chat_ids, _pid):
            return [cid for cid in chat_ids if cid in stuck_actors]

        async def _no_forget(*_a, **_kw):
            return None

        async def pausing_after_deleted(*_a, **_kw):
            nonlocal arm_cleanup
            if arm_cleanup:
                arm_cleanup = False
                cleanup_entered.set()
                await release_cleanup.wait()

        monkeypatch.setattr(runtime_chats, "end_actors", controlled_end_actors)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_forget)
        monkeypatch.setattr(runtime_chats, "after_deleted", pausing_after_deleted)

        scope = "tab-r19-1"
        sid1 = await fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True)
        cid1 = int(sid1.split(":", 1)[1])

        stuck_actors.add(cid1)
        assert await fluent_session.end_session(scope, profile_id="default") is False
        stuck_actors.clear()

        # Pause caller 1 inside after_deleted() after DB commit during fenced recovery
        arm_cleanup = True
        opener1 = asyncio.create_task(
            fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True)
        )
        await asyncio.wait_for(cleanup_entered.wait(), timeout=2.0)

        # Caller 2 arrives mid-cleanup and queues on the recovery lock
        opener2 = asyncio.create_task(
            fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True)
        )
        await asyncio.sleep(0.05)

        release_cleanup.set()
        res1, res2 = await asyncio.gather(opener1, opener2)
        assert res1.startswith("chat:") and res1 != sid1
        assert res2 == res1

    def test_r19_2_ideogram_with_the_phrase_and_with_the_message_require_text_element(self):
        """R19-2: 'sign with the phrase [OPEN]' and 'sign with the message [OPEN]' must classify
        [OPEN] as lettering (and exclude the color modifier) so object-only JSON is rejected."""
        import prompt_pipeline as pp

        segs2 = [
            {"placeholder": "__VERBATIM_A__", "text": "midnight blue"},
            {"placeholder": "__VERBATIM_B__", "text": "OPEN"},
        ]
        for src in (
            "a __VERBATIM_A__ sign with the phrase __VERBATIM_B__",
            "a __VERBATIM_A__ sign with the message __VERBATIM_B__",
            "a __VERBATIM_A__ sign with the copy __VERBATIM_B__",
            "a __VERBATIM_A__ sign with the words __VERBATIM_B__",
            "a __VERBATIM_A__ sign displaying the phrase __VERBATIM_B__",
        ):
            assert pp._lettering_placeholders(src, segs2) == ["__VERBATIM_B__"], src
            object_only = {
                "elements": [
                    {"type": "object", "description": "a __VERBATIM_A__ sign showing __VERBATIM_B__"},
                ],
            }
            assert pp._ideogram_json_preserves_verbatim(object_only, segs2, source_prompt=src) is False, src
            with_text = {
                "elements": [
                    {"type": "object", "description": "a __VERBATIM_A__ sign"},
                    {"type": "text", "text": "__VERBATIM_B__"},
                ],
            }
            assert pp._ideogram_json_preserves_verbatim(with_text, segs2, source_prompt=src) is True, src

    async def test_r20_1_concurrent_openers_after_idle_sweep_share_replacement_chat(
        self, monkeypatch, generation_db_session
    ):
        """R20-1: after an idle sweep deletes chat:1 via scoped.end(), two concurrent
        live_session_id(..., create=True) callers must both receive the replacement chat:2
        rather than the second caller mistaking the first caller's cache rollover for teardown."""
        from agent_runtime import chats as runtime_chats

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        async def _no_stuck(*_a, **_kw):
            return []

        async def _no_op(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", _no_stuck)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_op)
        monkeypatch.setattr(runtime_chats, "after_deleted", _no_op)

        scope = "tab-r20-1"
        sid1 = await fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True)
        assert sid1.startswith("chat:")
        cid1 = int(sid1.split(":", 1)[1])

        # Idle sweep ends chat:1 directly via scoped.end() (leaving session._last_chat_id at cid1)
        assert await scoped.end("default", cid1) is True
        gen_after_sweep = fluent_session.scope_generation(scope, profile_id="default")

        # Two concurrent openers race to reopen the scope
        res1, res2 = await asyncio.gather(
            fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True),
            fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True),
        )
        assert res1.startswith("chat:") and res1 != sid1
        assert res2 == res1
        # Observing the replacement chat must NOT look like a teardown to scope_generation()
        assert fluent_session.scope_generation(scope, profile_id="default") == gen_after_sweep

        # An actual overlapping end_session() STILL advances scope_generation() and rejects opens
        orig_open = scoped.open_chat
        entered = asyncio.Event()
        release = asyncio.Event()

        async def pausing_open(*args, **kwargs):
            entered.set()
            await release.wait()
            return await orig_open(*args, **kwargs)

        monkeypatch.setattr(scoped, "open_chat", pausing_open)
        opener = asyncio.create_task(
            fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True)
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        assert await fluent_session.end_session(scope, profile_id="default") is True
        release.set()
        res_after_end = await opener
        assert res_after_end.startswith("none:")
        assert fluent_session.scope_generation(scope, profile_id="default") != gen_after_sweep

    def test_r20_3_ideogram_indefinite_article_phrase_keeps_modifier_in_description(self):
        """R20-3: 'a [midnight blue] sign with a phrase [OPEN]' must keep 'midnight blue'
        as a non-lettering visual modifier and require only 'OPEN' as a text element."""
        import prompt_pipeline as pp

        segs2 = [
            {"placeholder": "__VERBATIM_A__", "text": "midnight blue"},
            {"placeholder": "__VERBATIM_B__", "text": "OPEN"},
        ]
        for src in (
            "a __VERBATIM_A__ sign with a phrase __VERBATIM_B__",
            "a __VERBATIM_A__ sign with a message __VERBATIM_B__",
            "a __VERBATIM_A__ sign with a slogan __VERBATIM_B__",
            "a __VERBATIM_A__ sign displaying a caption __VERBATIM_B__",
            "a __VERBATIM_A__ neon sign saying a phrase __VERBATIM_B__",
        ):
            assert pp._lettering_placeholders(src, segs2) == ["__VERBATIM_B__"], src
            with_text = {
                "elements": [
                    {"type": "object", "description": "a __VERBATIM_A__ sign"},
                    {"type": "text", "text": "__VERBATIM_B__"},
                ],
            }
            assert pp._ideogram_json_preserves_verbatim(with_text, segs2, source_prompt=src) is True, src
            object_only = {
                "elements": [
                    {"type": "object", "description": "a __VERBATIM_A__ sign with a phrase __VERBATIM_B__"},
                ],
            }
            assert pp._ideogram_json_preserves_verbatim(object_only, segs2, source_prompt=src) is False, src

    async def test_r21_2_work_starting_during_end_session_cannot_recreate_chat_after_close(
        self, monkeypatch, generation_db_session
    ):
        """R21-2: if end_session() is paused at scoped.chat_for() with no live chat yet,
        element resolution and generation submits that start mid-teardown must still see the
        generation advance when end_session() exits and must not open a replacement chat."""
        from elements import resolver as er
        from routes import generation as gen_routes

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        orig_chat_for = scoped.chat_for
        end_lookup_entered = asyncio.Event()
        release_end_lookup = asyncio.Event()
        arm_end_pause = True

        async def pausing_chat_for(pid, kind_name, key):
            nonlocal arm_end_pause
            if arm_end_pause and fluent_session.is_ending(key, profile_id=pid):
                arm_end_pause = False
                end_lookup_entered.set()
                await release_end_lookup.wait()
            return await orig_chat_for(pid, kind_name, key)

        monkeypatch.setattr(scoped, "chat_for", pausing_chat_for)

        scope = "tab-r21-2"
        end_task = asyncio.create_task(fluent_session.end_session(scope, profile_id="default"))
        await asyncio.wait_for(end_lookup_entered.wait(), timeout=2.0)

        # Mid-teardown: capture generation for a submit AND start resolve_elements paused in load_elements
        submit_gen = gen_routes._capture_fluent_generation(
            {"fluentScopeKey": scope}, profile_id="default"
        )
        load_entered = asyncio.Event()
        release_load = asyncio.Event()
        refs = [
            {"key": "main", "media_id": 10, "caption": "main"},
            {"key": "alt", "media_id": 20, "caption": "alt"},
        ]
        elem = er.Element(asset_id=7, revision_id=1, name="Hero", kind="character", media=refs, members=refs)
        info = er.ToolInfo(tool_id="flux", model_family="flux", task_type="t2i", max_ref_images=1)

        async def pausing_load(*_a, **_kw):
            load_entered.set()
            await release_load.wait()
            return [elem], []

        async def _fake_paths(_s, out):
            return out

        async def _fake_fp(_pid):
            return "model-fp"

        parent_calls: List[str] = []

        async def spy_ask_parent(*args, **kwargs):
            parent_calls.append(str(args))
            return json.dumps({"references": [{"element": 1, "key": "alt"}]})

        monkeypatch.setattr(er, "load_elements", pausing_load)
        monkeypatch.setattr(er, "_with_paths", _fake_paths)
        monkeypatch.setattr(er, "model_fingerprint", _fake_fp)
        monkeypatch.setattr(fluent_session, "ask_parent", spy_ask_parent)

        resolve_task = asyncio.create_task(
            er.resolve(
                None,
                elements=[{"asset_id": 7, "revision_id": 1}],
                tool_id="flux",
                task_type="t2i",
                prompt="hero in rain",
                info=info,
                profile_id="default",
                project_id=1,
                scope_key=scope,
            )
        )
        await asyncio.wait_for(load_entered.wait(), timeout=2.0)

        # Now let /end finish before either resolve_elements or submit binds the session
        release_end_lookup.set()
        assert await end_task is False
        release_load.set()

        plan = await resolve_task
        assert plan["mode"] == "fallback"
        assert parent_calls == []

        bound_sid = await gen_routes._bind_submit_fluent_session(
            scope, profile_id="default", project_id=1, initial_fluent_gen=submit_gen
        )
        assert bound_sid.startswith("ended:")
        assert await orig_chat_for("default", fluent_session.KIND, scope) is None

    async def test_r21_3_project_rollover_returns_new_live_chat_and_preserves_session_binding(
        self, monkeypatch, generation_db_session
    ):
        """R21-3: switching project_id on an active Fluent scope rolls over chat:1 -> chat:2
        and returns chat:2 to the rollover caller (and concurrent openers) instead of none:0."""
        from agent_runtime import chats as runtime_chats

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        async def _no_stuck(*_a, **_kw):
            return []

        async def _no_op(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", _no_stuck)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_op)
        monkeypatch.setattr(runtime_chats, "after_deleted", _no_op)

        scope = "tab-r21-3"
        sid1 = await fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True)
        assert sid1.startswith("chat:")

        # Roll over to project 2 — both single and concurrent callers must get chat:2
        sid2_a, sid2_b = await asyncio.gather(
            fluent_session.live_session_id(scope, profile_id="default", project_id=2, create=True),
            fluent_session.live_session_id(scope, profile_id="default", project_id=2, create=True),
        )
        assert sid2_a.startswith("chat:") and sid2_a != sid1
        assert sid2_b == sid2_a
        live_after = await fluent_session.live_session_id(scope, profile_id="default", create=False)
        assert live_after == sid2_a

    async def test_r21_4_ideogram_accepts_complete_lettering_alongside_non_lettering_verbatim(
        self, monkeypatch
    ):
        """R21-4: 'a [midnight blue] sign saying [WELCOME] to Paris' must accept complete
        lettering ('__VERBATIM_B__ to Paris') on the first attempt even when a non-lettering
        verbatim segment ('midnight blue') lives in an object description."""
        from routes import prompt_enhancement as pe

        calls: List[str] = []

        async def fake_to_ideogram(req):
            calls.append(req.prompt)
            return pe.IdeogramJsonResponse(
                json_prompt=json.dumps({
                    "high_level_description": "Un panneau __VERBATIM_A__ disant __VERBATIM_B__ to Paris",
                    "compositional_deconstruction": {
                        "background": "Rue parisienne",
                        "elements": [
                            {"type": "object", "description": "un panneau __VERBATIM_A__"},
                            {"type": "text", "text": "__VERBATIM_B__ to Paris", "desc": "lettres blanches"},
                        ],
                    },
                })
            )

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_to_ideogram)

        out = await pp._to_ideogram_json(
            "a [midnight blue] sign saying [WELCOME] to Paris",
            width=1024,
            height=1024,
            scope_key="tab-r21-4",
            target_language="French",
        )
        assert len(calls) == 1
        parsed = json.loads(out)
        elements = parsed["compositional_deconstruction"]["elements"]
        assert elements[0]["description"] == "un panneau midnight blue"
        assert elements[1]["text"] == "WELCOME to Paris"

    async def test_r22_2_element_resolution_rolls_over_existing_chat_on_project_change(
        self, monkeypatch, generation_db_session
    ):
        """R22-2: when a Fluent chat already exists for project 1, element resolution for
        project 2 must roll over to a new chat for project 2 and soft-delete chat 1."""
        from agent_runtime import chats as runtime_chats
        from elements import resolver as er

        fluent_session.reset()
        scoped.reset()

        fake_db = SimpleNamespace(async_session_maker=generation_db_session)
        monkeypatch.setattr(scoped, "_db", lambda _pid: fake_db)
        monkeypatch.setattr(
            scoped,
            "_ws",
            lambda: SimpleNamespace(broadcast=lambda *_a, **_kw: asyncio.sleep(0)),
        )

        async def _no_stuck(*_a, **_kw):
            return []

        async def _no_op(*_a, **_kw):
            return None

        monkeypatch.setattr(runtime_chats, "end_actors", _no_stuck)
        monkeypatch.setattr(runtime_chats, "forget_chats", _no_op)
        monkeypatch.setattr(runtime_chats, "after_deleted", _no_op)

        scope = "tab-r22-2"
        sid1 = await fluent_session.live_session_id(scope, profile_id="default", project_id=1, create=True)
        assert sid1.startswith("chat:")
        chat1_id = int(sid1.split(":", 1)[1])

        refs = [
            {"key": "main", "media_id": 10, "caption": "studio portrait"},
            {"key": "alt", "media_id": 20, "caption": "rainy night"},
        ]
        elem = er.Element(asset_id=9, revision_id=1, name="Hero", kind="character", media=refs, members=refs)
        info = er.ToolInfo(tool_id="flux", model_family="flux", task_type="t2i", max_ref_images=1)

        async def fake_load(*_a, **_kw):
            return [elem], []

        async def fake_paths(_s, out):
            return out

        async def fake_fp(_pid):
            return "model-fp"

        seen_sessions: list[str | None] = []
        seen_projects: list[int | None] = []

        async def fake_ask_parent(_scope, _messages, *, project_id=None, expected_session_id=None, **_kw):
            seen_sessions.append(expected_session_id)
            seen_projects.append(project_id)
            return json.dumps({"references": [{"element": 1, "key": "alt"}]})

        monkeypatch.setattr(er, "load_elements", fake_load)
        monkeypatch.setattr(er, "_with_paths", fake_paths)
        monkeypatch.setattr(er, "model_fingerprint", fake_fp)
        monkeypatch.setattr(fluent_session, "ask_parent", fake_ask_parent)

        plan = await er.resolve(
            None,
            elements=[{"asset_id": 9, "revision_id": 1}],
            tool_id="flux",
            task_type="t2i",
            prompt="hero in rain",
            info=info,
            profile_id="default",
            project_id=2,
            scope_key=scope,
        )

        assert plan["mode"] == "resolved"
        assert len(seen_sessions) == 1
        sid2 = seen_sessions[0]
        assert sid2 is not None and sid2.startswith("chat:") and sid2 != sid1
        assert seen_projects == [2]

        # Verify chat1 was soft-deleted and chat2 is live under project_id=2 in SQLite
        from database import Chat
        async with generation_db_session() as db:
            chat1 = await db.get(Chat, chat1_id)
            chat2 = await db.get(Chat, int(sid2.split(":", 1)[1]))
            assert chat1 is not None and chat1.deleted_at is not None
            assert chat2 is not None and chat2.deleted_at is None and chat2.project_id == 2

    async def test_r22_3_ideogram_quoted_span_detects_inner_verbatim_and_ignores_possessives(
        self, monkeypatch
    ):
        """R22-3: a verbatim span inside longer quoted copy (e.g. 'a sign saying \"Welcome [PARIS]!\"')
        counts as rendered lettering so object-only JSON is rejected, while possessives/contractions
        outside quotes do not falsely mark non-lettering verbatim spans as lettering."""
        from routes import prompt_enhancement as pe

        # 1) Quoted longer copy with verbatim inside: object-only rejected, text element accepted
        for prompt_text in (
            'a sign saying "Welcome [PARIS]!"',
            'a [midnight blue] sign saying "Welcome [PARIS]!"',
            "a sign saying 'Welcome to Joe's [PARIS]!'",
            "a sign saying 'Welcome to the teachers' lounge, [PARIS]!'",
            "a sign saying ‘Welcome to the teachers’ lounge, [PARIS]!’",
            "a sign saying 'Teachers' lounge, [PARIS] campus' above the door",
            "a sign saying ‘Teachers’ lounge, [PARIS] campus’ above the door",
            'a sign saying "Buy our 8" [PARIS] today!"',
            'a sign saying "Fits 8"x10" [PARIS] photos"',
            'a sign saying "Fits 8"×10" [PARIS] photos"',
            "a sign saying « Bienvenue à [PARIS] ! »",
        ):
            protected, segs = pp.extract_verbatim(prompt_text)
            paris_ph = next(s["placeholder"] for s in segs if s["original"] == "PARIS")
            lettering = pp._lettering_placeholders(protected, segs)
            assert paris_ph in lettering, f"expected {paris_ph} in lettering for {prompt_text!r}"
            for s in segs:
                if s["original"] == "midnight blue":
                    assert s["placeholder"] not in lettering

        # Full _to_ideogram_json roundtrip on quoted spans (including plural possessive & 8"x10")
        for quoted_prompt, expected_text in (
            ('a sign saying "Welcome [PARIS]!"', "Welcome PARIS!"),
            ("a sign saying 'Welcome to the teachers' lounge, [PARIS]!'", "Welcome to the teachers' lounge, PARIS!"),
            ("a sign saying 'Teachers' lounge, [PARIS] campus' above the door", "Teachers' lounge, PARIS campus"),
            ('a sign saying "Fits 8"x10" [PARIS] photos"', 'Fits 8"x10" PARIS photos'),
        ):
            calls: List[str] = []

            async def fake_quoted_retry(req, _expected=expected_text):
                calls.append(req.prompt)
                if len(calls) == 1:
                    return pe.IdeogramJsonResponse(
                        json_prompt=json.dumps({
                            "high_level_description": "Un panneau indiquant __VERBATIM_A__",
                            "compositional_deconstruction": {
                                "background": "Rue",
                                "elements": [
                                    {"type": "object", "description": "panneau avec __VERBATIM_A__"},
                                ],
                            },
                        })
                    )
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Un panneau de bienvenue",
                        "compositional_deconstruction": {
                            "background": "Rue",
                            "elements": [
                                {"type": "text", "text": _expected.replace("PARIS", "__VERBATIM_A__"), "desc": "lettres blanches"},
                            ],
                        },
                    })
                )

            monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_quoted_retry)
            out = await pp._to_ideogram_json(
                quoted_prompt,
                width=1024,
                height=1024,
                scope_key="tab-r22-3",
                target_language="French",
            )
            assert len(calls) == 2
            parsed = json.loads(out)
            assert parsed["compositional_deconstruction"]["elements"][0]["text"] == expected_text

        # 2) R23-1 & R24/R25: numeric inch/foot marks do not open quotes; trailing ambiguous marks
        # (teachers' lounge, 10" plaque, measuring 10", 10",) do not extend a closed quote over non-lettering spans
        for prompt_text in (
            'an 8" tall [oak] plaque that says "Welcome to [PARIS]!"',
            "a 6'2\" [oak] statue beside a sign saying 'Welcome to the teachers' lounge, [PARIS]!'",
            "a sign saying 'for teachers' beside an [oak] door and another saying '[PARIS]'",
            "a sign saying ‘for teachers’ beside an [oak] door and another saying ‘[PARIS]’",
            "a sign saying '[PARIS] Tours' with [oak] trim near the teachers' lounge",
            "a sign saying ‘[PARIS] Tours’ with [oak] trim near the teachers’ lounge",
            'a sign saying "[PARIS] 2026" with [oak] trim on a 10" plaque',
            'a sign saying "[PARIS] 2026" with [oak] trim on a 10" plaque that says "Hello"',
            'a sign saying "[PARIS] 2026" with [oak] trim on a plaque measuring 10"',
            'a sign saying "[PARIS] 2026" with [oak] trim on a plaque measuring 10", mounted on brick',
        ):
            protected, segs = pp.extract_verbatim(prompt_text)
            oak_ph = next(s["placeholder"] for s in segs if s["original"] == "oak")
            paris_ph = next(s["placeholder"] for s in segs if s["original"] == "PARIS")
            lettering = pp._lettering_placeholders(protected, segs)
            assert oak_ph not in lettering, f"did not expect {oak_ph} (oak) in lettering for {prompt_text!r}"
            assert paris_ph in lettering, f"expected {paris_ph} (PARIS) in lettering for {prompt_text!r}"

        # Full _to_ideogram_json accepts valid JSON on first attempt for R23-1 & R24/R25 trailing-mark cases
        for valid_prompt, obj_text, sign_text in (
            ('an 8" tall [oak] plaque that says "Welcome to [PARIS]!"', "plaque en __VERBATIM_A__", "Welcome to __VERBATIM_B__!"),
            ("a sign saying '[PARIS] Tours' with [gold trim] near the teachers' lounge", "bordure __VERBATIM_B__", "__VERBATIM_A__ Tours"),
            ('a sign saying "[PARIS] 2026" with [gold trim] on a 10" plaque', "bordure __VERBATIM_B__", "__VERBATIM_A__ 2026"),
            ('a sign saying "[PARIS] 2026" with [gold trim] on a plaque measuring 10"', "bordure __VERBATIM_B__", "__VERBATIM_A__ 2026"),
            ('a sign saying "[PARIS] 2026" with [gold trim] on a plaque measuring 10", in rain', "bordure __VERBATIM_B__", "__VERBATIM_A__ 2026"),
        ):
            r23_calls: List[str] = []

            async def fake_r23_valid(req, _obj=obj_text, _sign=sign_text):
                r23_calls.append(req.prompt)
                return pe.IdeogramJsonResponse(
                    json_prompt=json.dumps({
                        "high_level_description": "Scène avec panneau",
                        "compositional_deconstruction": {
                            "background": "Mur",
                            "elements": [
                                {"type": "object", "description": _obj},
                                {"type": "text", "text": _sign, "desc": "lettres gravées"},
                            ],
                        },
                    })
                )

            monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_r23_valid)
            out_r23 = await pp._to_ideogram_json(
                valid_prompt,
                width=1024,
                height=1024,
                scope_key="tab-r23-1",
                target_language="French",
            )
            assert len(r23_calls) == 1
            parsed_r23 = json.loads(out_r23)
            assert "PARIS" in parsed_r23["compositional_deconstruction"]["elements"][1]["text"]

        # 3) Possessives / plural possessives outside quotes must NOT create fake quoted spans
        for non_lettering_prompt in (
            "a baker's [midnight blue] coat beside Maria's [red] door",
            "the girls' [midnight blue] umbrella beside the boys' [red] door",
        ):
            protected, segs = pp.extract_verbatim(non_lettering_prompt)
            assert pp._quoted_spans(protected) == []
            assert pp._lettering_placeholders(protected, segs) == []


async def _async_val(val):
    return val




# ---------------------------------------------------------------------------
# 7. Deleted legacy surfaces stay gone
# ---------------------------------------------------------------------------


class TestLegacyRemovals:
    def test_llm_judge_module_is_deleted(self):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module("prompt_programs.llm_judge")

    def test_legacy_enhance_and_agent_end_routes_are_removed(self, generation_app):
        paths = {getattr(r, "path", "") for r in generation_app.routes}
        assert "/api/prompt/enhance" not in paths
        assert "/api/prompt/agent/end" not in paths
