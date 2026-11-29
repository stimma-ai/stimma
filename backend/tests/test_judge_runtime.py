"""Fluent Pick Judge Runtime Upgrade tests:
- Accelerated ONNX Execution Provider auto-selection, env overrides, and CPU fallback
- Sequence-length bucketing on CPU with exact order/score preservation
- Unified two-axis scoring (p_broken, weirdness) for contract 1 and contract 2 (v5)
- Variety dial (0.0-1.0) weirdness modulation with hard broken enforcement
- MIN_JUDGED = 1, background ONNX pool pre-scoring, and draw-time auto-quarantine
"""

from __future__ import annotations

import argparse
import json
import logging

import numpy as np
import pytest

from prompt_programs import fix, fluent, llm_judge, pick_judge, program as prep, variant_pools as P
from prompt_programs.fix import (
    AUTO_QUARANTINE_REJECTIONS,
    DEFAULT_VARIETY,
    MIN_JUDGED,
    PREFERRED_PROVIDERS,
    PRESCORE_QUARANTINE_CUT,
    QUARANTINE_MIN_POOL,
    SKIPPED_ALONE,
    Item,
    OnnxJudge,
    Score,
    _bucket_indices,
    broken_refused,
    fix_draw,
    prescore_pool,
    realize_and_fix,
    score_draw_axes,
    select_providers,
    weirdness_cut,
    weirdness_weight,
)
from prompt_programs.judge import FluentSettings
from prompt_programs.variant_pools import Choice, Job, PoolWriter, VariantStore, drawable
from prompt_programs.variants import Seeds, Slot
from tests.test_models_release import mr
from tests.test_prompt_program_fix import (
    PROFILE,
    USER,
    draw,
    entry_for,
    profile,  # noqa: F401
    seed_where,
    tiny_model,
    values,
)


# --------------------------------------------------------------------------- tiny ONNX model helpers

def tiny_v1_three_class(tmp_path, *, probs=True, labels=None, odd_token="quirky"):
    """A contract-1 ONNX model where 'moonlight' is wrong (broken), `odd_token` is odd (weird),
    and everything else is fine."""
    onnx = pytest.importorskip("onnx")
    from onnx import TensorProto, helper, numpy_helper
    from tokenizers import Tokenizer, models, pre_tokenizers, processors

    words = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "moonlight", odd_token, "dawn", "noon", "sun", "light", "nun"]
    vocab = {w: i for i, w in enumerate(words)}
    tok = Tokenizer(models.WordLevel(vocab, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.post_processor = processors.TemplateProcessing(
        single="[CLS] $A [SEP]",
        pair="[CLS] $A [SEP] $B:1 [SEP]:1",
        special_tokens=[("[CLS]", vocab["[CLS]"]), ("[SEP]", vocab["[SEP]"])],
    )
    d = tmp_path / "judge-v1"
    d.mkdir(parents=True, exist_ok=True)
    tok.save(str(d / "tokenizer.json"))
    (d / "tokenizer_config.json").write_text(json.dumps({"pad_token": "[PAD]"}))
    labels = labels or ["fine", "odd", "wrong"]
    n_cls = len(labels)
    emb = np.zeros((len(words), n_cls), dtype=np.float32)
    emb[:, 0] = 4.0  # fine default
    if n_cls == 3:
        emb[vocab["moonlight"]] = [0.0, 0.0, 10.0]   # wrong ~ 0.9999
        emb[vocab[odd_token]] = [0.0, 5.0, 0.0]      # odd ~ 0.987, wrong ~ 0.0066
    else:
        emb[vocab["moonlight"]] = [0.0, 10.0]
        emb[vocab[odd_token]] = [2.0, 0.0]
    out_name = "probs" if probs else "logits"
    nodes = [
        helper.make_node("Gather", ["E", "input_ids"], ["g"]),
        helper.make_node("Cast", ["token_type_ids"], ["tf"], to=TensorProto.FLOAT),
        helper.make_node("Unsqueeze", ["tf", "ax"], ["tu"]),
        helper.make_node("Mul", ["g", "tu"], ["m"]),
        helper.make_node("ReduceMax", ["m"], ["z"], axes=[1], keepdims=0),
        helper.make_node("Softmax", ["z"], [out_name], axis=1) if probs else helper.make_node("Identity", ["z"], [out_name]),
    ]
    inputs = [
        helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["b", "t"]),
        helper.make_tensor_value_info("attention_mask", TensorProto.INT64, ["b", "t"]),
        helper.make_tensor_value_info("token_type_ids", TensorProto.INT64, ["b", "t"]),
    ]
    graph = helper.make_graph(
        nodes,
        "tiny_v1",
        inputs,
        [helper.make_tensor_value_info(out_name, TensorProto.FLOAT, ["b", n_cls])],
        [numpy_helper.from_array(emb, "E"), numpy_helper.from_array(np.array([2], dtype=np.int64), "ax")],
    )
    m = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    m.ir_version = 8
    onnx.save(m, str(d / "model.onnx"))
    io = {"kind": "enc", "output": out_name, "maxlen": 128, "cut": 0.5, "labels": labels}
    (d / "io.json").write_text(json.dumps(io))
    return d


def tiny_v2_model(tmp_path, *, logits=False, heads=None, second=None, name="judge-v2"):
    """A contract-2 two-head ONNX model emitting [N, 2] floats (post-sigmoid or logits).
    'moonlight' -> high broken, low weirdness; 'neon' -> low broken, high weirdness;
    'one' (from mode_tag '[one]') bumps weirdness slightly so mode propagation is observable."""
    onnx = pytest.importorskip("onnx")
    from onnx import TensorProto, helper, numpy_helper
    from tokenizers import Tokenizer, models, pre_tokenizers, processors

    words = [
        "[PAD]", "[UNK]", "[CLS]", "[SEP]",
        "moonlight", "neon", "dawn", "noon", "sun", "light", "one", "kind", "suit", "beach",
    ]
    vocab = {w: i for i, w in enumerate(words)}
    tok = Tokenizer(models.WordLevel(vocab, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.post_processor = processors.TemplateProcessing(
        single="[CLS] $A [SEP]",
        pair="[CLS] $A [SEP] $B:1 [SEP]:1",
        special_tokens=[("[CLS]", vocab["[CLS]"]), ("[SEP]", vocab["[SEP]"])],
    )
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    tok.save(str(d / "tokenizer.json"))
    (d / "tokenizer_config.json").write_text(json.dumps({"pad_token": "[PAD]"}))
    heads = list(heads or ["broken", "weirdness"])
    b_col = heads.index("broken")
    w_col = heads.index("weirdness")

    def pair(b_val, w_val):
        row = [0.0, 0.0]
        row[b_col] = b_val
        row[w_col] = w_val
        return row

    if logits:
        # Logits fed into OnnxJudge's sigmoid: -3 -> 0.0474, +3 -> 0.9526, +1.5 -> 0.8176, -0.5 -> 0.3775
        emb = np.tile(np.array([pair(-3.0, -3.0)], dtype=np.float32), (len(words), 1))
        emb[vocab["moonlight"]] = pair(3.0, -2.0)
        emb[vocab["neon"]] = pair(-3.0, 1.5)
        emb[vocab["one"]] = pair(-3.0, -0.5)
        out_name = "broken_weird_logits"
    else:
        # Post-sigmoid probabilities directly in [0, 1]
        emb = np.tile(np.array([pair(0.05, 0.08)], dtype=np.float32), (len(words), 1))
        emb[vocab["moonlight"]] = pair(0.95, 0.15)
        emb[vocab["neon"]] = pair(0.08, 0.82)
        emb[vocab["one"]] = pair(0.05, 0.42)
        out_name = "broken_weird"

    # Use ReduceMax over the second segment (token_type_ids == 1); shift non-seg2 to -100 so negative logits work.
    nodes = [
        helper.make_node("Gather", ["E", "input_ids"], ["g"]),
        helper.make_node("Cast", ["token_type_ids"], ["tf"], to=TensorProto.FLOAT),
        helper.make_node("Unsqueeze", ["tf", "ax"], ["tu"]),
        helper.make_node("Sub", ["one_c", "tu"], ["inv"]),
        helper.make_node("Mul", ["inv", "neg_inf"], ["mask_shift"]),
        helper.make_node("Mul", ["g", "tu"], ["seg2"]),
        helper.make_node("Add", ["seg2", "mask_shift"], ["masked"]),
        helper.make_node("ReduceMax", ["masked"], [out_name], axes=[1], keepdims=0),
    ]
    inputs = [
        helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["b", "t"]),
        helper.make_tensor_value_info("attention_mask", TensorProto.INT64, ["b", "t"]),
        helper.make_tensor_value_info("token_type_ids", TensorProto.INT64, ["b", "t"]),
    ]
    graph = helper.make_graph(
        nodes,
        "tiny_v2",
        inputs,
        [helper.make_tensor_value_info(out_name, TensorProto.FLOAT, ["b", 2])],
        [
            numpy_helper.from_array(emb, "E"),
            numpy_helper.from_array(np.array([2], dtype=np.int64), "ax"),
            numpy_helper.from_array(np.array(1.0, dtype=np.float32), "one_c"),
            numpy_helper.from_array(np.array(-100.0, dtype=np.float32), "neg_inf"),
        ],
    )
    m = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    m.ir_version = 8
    onnx.save(m, str(d / "model.onnx"))
    io = {
        "contract": 2,
        "kind": "enc",
        "inputs": ["input_ids", "attention_mask", "token_type_ids"],
        "output": out_name,
        "heads": heads,
        "maxlen": 128,
        "cut": 0.5,
    }
    if second is not None:
        io["second"] = second
    (d / "io.json").write_text(json.dumps(io))
    (d / "LICENSE").write_text("Apache-2.0")
    return d


class AxisJudge:
    """Stubbed two-axis judge returning Score(broken, weirdness) per item."""

    version = "stub-axes-1"
    cut = 0.5

    def __init__(self, rule):
        self.rule = rule
        self.batches = []

    def scores(self, items):
        self.batches.append(list(items))
        return [self.rule(it) for it in items]

    def p_wrong(self, items):
        return [s.broken for s in self.scores(items)]


# --------------------------------------------------------------------------- 1. ONNX providers & fallback

class TestOnnxProviders:
    def test_auto_selects_accelerated_providers_in_priority_order(self, monkeypatch):
        monkeypatch.delenv("STIMMA_PICK_JUDGE_CPU", raising=False)
        monkeypatch.delenv("STIMMA_PICK_JUDGE_PROVIDERS", raising=False)
        fake_ort = type("ORT", (), {
            "get_available_providers": staticmethod(
                lambda: ["CPUExecutionProvider", "OpenVINOExecutionProvider", "CUDAExecutionProvider"]
            )
        })()
        assert select_providers(fake_ort) == [
            "CUDAExecutionProvider",
            "OpenVINOExecutionProvider",
            "CPUExecutionProvider",
        ]
        # Full priority ordering
        all_ort = type("ORT", (), {
            "get_available_providers": staticmethod(
                lambda: list(reversed(PREFERRED_PROVIDERS)) + ["CPUExecutionProvider"]
            )
        })()
        assert select_providers(all_ort) == [*PREFERRED_PROVIDERS, "CPUExecutionProvider"]

    def test_cpu_override_and_custom_provider_list(self, monkeypatch):
        fake_ort = type("ORT", (), {
            "get_available_providers": staticmethod(
                lambda: ["CUDAExecutionProvider", "CoreMLExecutionProvider", "CPUExecutionProvider"]
            )
        })()
        monkeypatch.setenv("STIMMA_PICK_JUDGE_CPU", "1")
        assert select_providers(fake_ort) == ["CPUExecutionProvider"]

        monkeypatch.delenv("STIMMA_PICK_JUDGE_CPU", raising=False)
        monkeypatch.setenv("STIMMA_PICK_JUDGE_PROVIDERS", "CoreMLExecutionProvider,NonExistentEP")
        assert select_providers(fake_ort) == ["CoreMLExecutionProvider", "CPUExecutionProvider"]

    def test_gpu_init_failure_falls_back_cleanly_to_cpu_and_logs_provider(self, tmp_path, monkeypatch, caplog):
        import onnxruntime as ort

        d = tiny_model(tmp_path)
        monkeypatch.delenv("STIMMA_PICK_JUDGE_CPU", raising=False)
        monkeypatch.delenv("STIMMA_PICK_JUDGE_PROVIDERS", raising=False)
        monkeypatch.setattr(ort, "get_available_providers", lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"])

        real_session = ort.InferenceSession
        attempts = []

        def flaky_session(path, sess_options=None, providers=None, **kw):
            attempts.append(list(providers or []))
            if providers and providers[0] != "CPUExecutionProvider":
                raise RuntimeError("cuda init failed")
            return real_session(path, sess_options=sess_options, providers=providers, **kw)

        monkeypatch.setattr(ort, "InferenceSession", flaky_session)
        with caplog.at_level(logging.INFO):
            j = OnnxJudge(d)
        assert attempts == [["CUDAExecutionProvider", "CPUExecutionProvider"], ["CPUExecutionProvider"]]
        assert j.providers == ["CPUExecutionProvider"]
        assert j.stats()["providers"] == ["CPUExecutionProvider"]
        assert any("CPUExecutionProvider" in r.getMessage() and "loaded" in r.getMessage() for r in caplog.records)
        assert j.p_wrong([Item("s", "Light", "", "moonlight", "u")])[0] > 0.99


# --------------------------------------------------------------------------- 2. Sequence-length bucketing

class TestSequenceBucketing:
    def test_bucket_indices_groups_similar_lengths_and_respects_max_batch(self):
        # Uniform lengths stay in one bucket
        single = _bucket_indices([10, 12, 11, 13, 12, 10])
        assert len(single) == 1 and sorted(single[0]) == [0, 1, 2, 3, 4, 5]
        # Mixed lengths split into multiple buckets
        lens = [10, 100, 12, 95, 11, 105, 13, 14]
        buckets = _bucket_indices(lens, max_bucket=16, max_pad_ratio=1.5)
        assert len(buckets) >= 2
        assert sorted(i for b in buckets for i in b) == list(range(len(lens)))
        for b in buckets:
            assert max(lens[i] for i in b) / min(lens[i] for i in b) <= 1.5

    def test_onnx_judge_buckets_mixed_lengths_without_overpadding_and_preserves_order(self, tmp_path):
        d = tiny_v1_three_class(tmp_path)
        j = OnnxJudge(d)

        shapes = []
        orig_run = j.session.run

        def spy_run(output_names, feed):
            shapes.append(tuple(feed["input_ids"].shape))
            return orig_run(output_names, feed)

        j.session.run = spy_run

        long_ctx = "nun light dawn noon sun " * 18
        items = [
            Item("A nun under [Light]", "Light", "", "moonlight", "u"),
            Item(f"{long_ctx} [Light]", "Light", "", "dawn", "u"),
            Item("A nun under [Light]", "Light", "", "quirky", "u"),
            Item("A nun under [Light]", "Light", "", "noon", "u"),
            Item(f"{long_ctx} extra [Light]", "Light", "", "moonlight", "u"),
            Item("A nun under [Light]", "Light", "", "sun", "u"),
            Item("A nun under [Light]", "Light", "", "dawn", "u"),
            Item("A nun under [Light]", "Light", "", "light", "u"),
        ]
        batch_scores = j.scores(items)
        # Multiple sub-batches executed; short items were NOT padded to the long item's token length
        assert len(shapes) >= 2
        widths = [w for _, w in shapes]
        assert min(widths) * 2 < max(widths)

        # Verify exact score and order equivalence against unbatched single-item runs
        j_ref = OnnxJudge(d)
        single_scores = [j_ref.scores([it])[0] for it in items]
        assert len(batch_scores) == len(single_scores)
        for got, ref in zip(batch_scores, single_scores):
            assert got.broken == pytest.approx(ref.broken, abs=1e-5)
            assert got.weirdness == pytest.approx(ref.weirdness, abs=1e-5)


# --------------------------------------------------------------------------- 3. Contract 1 & 2 two-axis scoring

class TestContractsAndTwoAxisScoring:
    def test_contract_1_maps_wrong_to_broken_and_odd_to_weirdness(self, tmp_path):
        j = OnnxJudge(tiny_v1_three_class(tmp_path))
        assert j.contract == 1
        sc = j.scores([
            Item("s", "Light", "", "moonlight", "u"),
            Item("s", "Light", "", "quirky", "u"),
            Item("s", "Light", "", "dawn", "u"),
        ])
        assert sc[0].broken > 0.99 and sc[0].weirdness < 0.05
        assert sc[1].broken < 0.05 and sc[1].weirdness > 0.70
        assert sc[2].broken < 0.05 and sc[2].weirdness < 0.05
        # p_wrong compatibility wrapper matches broken exactly
        assert j.p_wrong([Item("s", "Light", "", "moonlight", "u")])[0] == pytest.approx(sc[0].broken)

    def test_contract_1_without_odd_class_defaults_weirdness_to_zero(self, tmp_path):
        j = OnnxJudge(tiny_v1_three_class(tmp_path / "two", labels=["fine", "wrong"]))
        sc = j.scores([Item("s", "Light", "", "moonlight", "u"), Item("s", "Light", "", "dawn", "u")])
        assert sc[0].broken > 0.99 and sc[0].weirdness == 0.0
        assert sc[1].broken < 0.05 and sc[1].weirdness == 0.0

    def test_contract_2_post_sigmoid_and_logits_and_head_order_and_mode_tag(self, tmp_path):
        # Post-sigmoid broken_weird
        j = OnnxJudge(tiny_v2_model(tmp_path, logits=False, name="v2-probs"))
        assert j.contract == 2
        assert j.output_mode == "broken_weird"
        # Default contract-2 second template includes mode_tag
        assert j.texts(Item("s", "Light", "", "dawn", "u", mode="one"))[1] == "Light [one]: dawn"
        assert j.texts(Item("s", "Light", "", "dawn", "u", mode="kind"))[1] == "Light [kind]: dawn"
        assert j.texts(Item("s", "Light", "", "dawn", "u", mode=""))[1] == "Light: dawn"

        sc = j.scores([
            Item("s", "Light", "", "moonlight", "u", mode="kind"),
            Item("s", "Light", "", "neon", "u", mode="kind"),
            Item("s", "Light", "", "dawn", "u", mode="one"),
            Item("s", "Light", "", "dawn", "u", mode="kind"),
        ])
        assert sc[0] == Score(pytest.approx(0.95, abs=1e-4), pytest.approx(0.15, abs=1e-4))
        assert sc[1] == Score(pytest.approx(0.08, abs=1e-4), pytest.approx(0.82, abs=1e-4))
        # mode="one" injected token "one" into segment 2 -> weirdness bumped to 0.42 vs 0.08 for mode="kind"
        assert sc[2].weirdness == pytest.approx(0.42, abs=1e-4)
        assert sc[3].weirdness == pytest.approx(0.08, abs=1e-4)

        # Logits broken_weird_logits + reversed head order ["weirdness", "broken"]
        j_log = OnnxJudge(tiny_v2_model(tmp_path, logits=True, heads=["weirdness", "broken"], name="v2-logits"))
        assert j_log.contract == 2 and j_log.output_mode == "broken_weird_logits"
        sc_log = j_log.scores([
            Item("s", "Light", "", "moonlight", "u"),
            Item("s", "Light", "", "neon", "u"),
        ])
        assert sc_log[0].broken > 0.90 and sc_log[0].weirdness < 0.20
        assert sc_log[1].broken < 0.10 and sc_log[1].weirdness > 0.75

    def test_contract_2_release_pack_and_selftest_verification(self, tmp_path):
        assert pick_judge.CONTRACTS == (1, 2)
        src = tiny_v2_model(tmp_path, logits=False, name="v2-rel-src")
        out = tmp_path / "rel" / "2026-11-29.1"
        mr.pack(argparse.Namespace(
            model_dir=str(src),
            version="2026-11-29.1",
            model=str(src / "model.onnx"),
            license=None,
            cut=0.45,
            out=str(out),
            base_model="base/v5",
            license_id="Apache-2.0",
            metrics=None,
        ))
        m = json.loads((out / "manifest.json").read_text())
        assert m["contract"] == 2
        assert m["output"] == "broken_weird"
        assert m["heads"] == ["broken", "weirdness"]
        assert m["second"] == "{head}{mode_tag}: {value}"
        assert len(m["selftest"]["p_wrong"]) == len(m["selftest"]["items"])
        assert len(m["selftest"]["weirdness"]) == len(m["selftest"]["items"])

        # check_release with selftest=True passes on contract 2
        mr.check_release(out, selftest=True)

        # pick_judge.verify_selftest catches weirdness drift too
        import model_cache
        j = OnnxJudge(out, manifest=m)
        pick_judge.verify_selftest(j, m)
        bad_m = json.loads(json.dumps(m))
        bad_m["selftest"]["weirdness"][0] = 1.0 - bad_m["selftest"]["weirdness"][0]
        with pytest.raises(model_cache.BundleError, match="weirdness"):
            pick_judge.verify_selftest(j, bad_m)

    def test_cache_reuses_two_axis_tuples_across_variety_changes(self, tmp_path):
        j = OnnxJudge(tiny_v2_model(tmp_path, logits=False, name="v2-cache"))
        entry = entry_for(pools={
            "outfit": ["a black habit", "a gray habit", "a red swimsuit"],
            "light": ["dawn", "neon", "noon", "sun"],
        })
        s, r0 = seed_where(entry, lambda v: v["light"] == "neon")

        def redraw(seed, fixed, edits):
            return prep.realize(entry, seed=seed, fixed=fixed, edits=edits, profile_id=PROFILE)

        # First evaluation at variety=0.55 runs ONNX (rerolls 'neon' because weirdness=0.82 > ~0.65)
        out_mid, rec_mid = fix.fix_draw(
            r0, judge=j, redraw=redraw, seed=s, user_prompt=entry["prompt"], cut=j.cut, variety=0.55
        )
        assert values(out_mid)["light"] != "neon" and rec_mid["rerolls"] >= 1
        passes_after_first = j.passes
        # Dragging variety to 1.0 on the exact same draw hits the cache (0 new ONNX passes)
        out_wild, rec_wild = fix.fix_draw(
            r0, judge=j, redraw=redraw, seed=s, user_prompt=entry["prompt"], cut=j.cut, variety=1.0
        )
        assert values(out_wild)["light"] == "neon" and rec_wild["rerolls"] == 0
        assert j.passes == passes_after_first


# --------------------------------------------------------------------------- 4. Variety dial

def _seed_where_v(entry, pred, *, variety=DEFAULT_VARIETY, limit=5000):
    for s in range(limit):
        r = prep.realize(entry, seed=s, profile_id=PROFILE, variety=variety)
        if pred(values(r)):
            return s, r
    raise AssertionError(f"no seed matched at variety={variety}")


class TestVarietyDial:
    def test_weirdness_cut_and_weight_curves_are_smooth_and_monotonic(self):
        cuts = [weirdness_cut(v) for v in (0.0, 0.25, 0.55, 0.80, 1.0)]
        assert cuts[0] == pytest.approx(0.20, abs=1e-4)
        assert 0.62 <= cuts[2] <= 0.68
        assert cuts[-1] == 1.0
        assert all(a < b for a, b in zip(cuts, cuts[1:]))

        # Weight helper
        assert weirdness_weight(0.9, 1.0) == 1.0
        assert weirdness_weight(0.0, 0.0) == 1.0
        ws = [weirdness_weight(w, 0.2) for w in (0.0, 0.3, 0.6, 0.9)]
        assert all(a > b > 0.0 for a, b in zip(ws, ws[1:]))
        # Higher variety penalizes the same weirdness less
        assert weirdness_weight(0.7, 0.8) > weirdness_weight(0.7, 0.1)

    def test_variety_modulates_weirdness_while_broken_always_blocks(self):
        entry = entry_for(pools={
            "outfit": ["a black habit", "a gray habit", "green scrubs"],
            "light": ["dawn light", "mild weird", "high weird", "broken light"],
        })

        def rule(it):
            if it.value == "broken light":
                return Score(0.92, 0.05)
            if it.value == "high weird":
                return Score(0.05, 0.82)
            if it.value == "mild weird":
                return Score(0.05, 0.45)
            return Score(0.05, 0.08)

        # Mild weirdness (0.45): blocked at variety=0.0, allowed at default 0.55
        s_mild0, _ = _seed_where_v(entry, lambda v: v["light"] == "mild weird", variety=0.0)
        out0, rec0 = realize_and_fix(entry, seed=s_mild0, judge=AxisJudge(rule), variety=0.0, profile_id=PROFILE)
        assert values(out0)["light"] != "mild weird" and rec0["rerolls"] >= 1
        assert rec0["variety"] == 0.0 and rec0["weird_cut"] == pytest.approx(0.20, abs=1e-3)
        assert rec0["rounds"][0]["weirdness"]["light"] == pytest.approx(0.45, abs=1e-3)

        s_mild55, _ = _seed_where_v(entry, lambda v: v["light"] == "mild weird", variety=0.55)
        out_def, rec_def = realize_and_fix(entry, seed=s_mild55, judge=AxisJudge(rule), variety=0.55, profile_id=PROFILE)
        assert values(out_def)["light"] == "mild weird" and rec_def["rerolls"] == 0

        # High weirdness (0.82): blocked at 0.55, allowed at variety=1.0
        s_high55, _ = _seed_where_v(entry, lambda v: v["light"] == "high weird", variety=0.55)
        out_mid, rec_mid = realize_and_fix(entry, seed=s_high55, judge=AxisJudge(rule), variety=0.55, profile_id=PROFILE)
        assert values(out_mid)["light"] != "high weird" and rec_mid["rerolls"] >= 1

        s_high10, _ = _seed_where_v(entry, lambda v: v["light"] == "high weird", variety=1.0)
        out_wild, rec_wild = realize_and_fix(entry, seed=s_high10, judge=AxisJudge(rule), variety=1.0, profile_id=PROFILE)
        assert values(out_wild)["light"] == "high weird" and rec_wild["rerolls"] == 0 and rec_wild["weird_cut"] == 1.0

        # Broken (0.92): ALWAYS blocked even at variety=1.0
        s_brk10, _ = _seed_where_v(entry, lambda v: v["light"] == "broken light", variety=1.0)
        out_brk, rec_brk = realize_and_fix(entry, seed=s_brk10, judge=AxisJudge(rule), variety=1.0, profile_id=PROFILE)
        assert values(out_brk)["light"] != "broken light" and rec_brk["rerolls"] >= 1

    def test_program_realize_and_runtime_for_accept_optional_variety(self):
        entry = entry_for()
        rt_default = fluent.runtime_for(entry, profile_id=PROFILE)
        assert rt_default.variety == DEFAULT_VARIETY
        rt_custom = fluent.runtime_for(entry, profile_id=PROFILE, variety=0.85)
        assert rt_custom.variety == 0.85
        r = prep.realize(entry, seed=1, profile_id=PROFILE, variety=0.2)
        assert r.prompt


# --------------------------------------------------------------------------- 5. MIN_JUDGED=1, pre-scoring, auto-quarantine

class TestSingleSlotPrescoreAndQuarantine:
    def test_min_judged_is_1_single_slot_judged_and_zero_parts_skipped(self):
        assert MIN_JUDGED == 1
        person = {"n": 1, "kind": "free", "label": "Person", "lead": " a", "category": "",
                  "free": {"about": "the person", "kinds": [], "instead": [], "lists": []}}
        entry = entry_for(
            "Portrait of a <person>.",
            (person,),
            {"person": ["a wooden chair", "a young woman", "an old fisherman"]},
            key="single1",
        )
        j = AxisJudge(lambda it: Score(0.95, 0.1) if it.value == "a wooden chair" else Score(0.05, 0.1))
        s, _ = seed_where(entry, lambda v: v["person"] == "a wooden chair")
        out, rec = realize_and_fix(entry, seed=s, judge=j, profile_id=PROFILE)
        assert values(out)["person"] != "a wooden chair"
        assert rec["rerolls"] >= 1 and "rounds" in rec

        # Zero judged parts (fixed single slot) skips cleanly with SKIPPED_ALONE
        out_pin, rec_pin = realize_and_fix(entry, seed=s, fixed={"person": "a young woman"}, judge=j, profile_id=PROFILE)
        assert out_pin.prompt == "Portrait of a young woman."
        assert rec_pin == {"judge": j.version, "skipped": SKIPPED_ALONE}

    async def test_background_prescore_only_runs_when_local_onnx_is_ready_and_never_uses_llm(self, tmp_path, monkeypatch):
        store = VariantStore(tmp_path / "pools")
        kicked = []
        llm_called = []

        class SpyLlm(llm_judge.LlmJudge):
            def __init__(self):
                pass

            def p_wrong(self, items):
                llm_called.append(items)
                return [0.0] * len(items)

        monkeypatch.setattr(pick_judge, "kick", lambda *a, **kw: kicked.append(True))
        monkeypatch.setattr(pick_judge, "loaded_judge", lambda *a, **kw: None)
        monkeypatch.setattr(llm_judge, "current", lambda project_id=None: SpyLlm())
        monkeypatch.setattr(P, "TURN", 4)

        async def fake_ask(messages, project_id, max_tokens, temperature=0.8):
            rows = [
                {"n": 1, "text": "moonlight", "idea": ""},
                {"n": 2, "text": "dawn light", "idea": ""},
                {"n": 3, "text": "noon light", "idea": ""},
                {"n": 4, "text": "sun light", "idea": ""},
            ]
            return "\n".join(json.dumps(r) for r in rows)

        writer = PoolWriter(store, ask=fake_ask)
        writer.attach()
        slot = Slot(words="light", prompt="A field under <light>.", span=(14, 21), kind="free", category="light")
        job = Job(
            key="a" * 32,
            slot=slot,
            seeds=Seeds(),
            role="early",
            label="Light",
            template="A field under [Light].",
        )
        writer.submit(job)
        await writer.drain()
        assert len(store.variants(job.key)) == 4
        assert not kicked
        assert not llm_called
        assert store.judge_scores(job.key) == {}
        assert store.quarantined(job.key) == {}

    async def test_background_prescore_quarantines_broken_and_hits_cache_on_single_slot_draw(self, tmp_path, monkeypatch):
        j = OnnxJudge(tiny_v2_model(tmp_path, logits=False, name="v2-prescore"))
        monkeypatch.setattr(fix, "ready_onnx_judge", lambda cfg=None: j)
        monkeypatch.setattr(P, "TURN", 4)

        light = {"n": 1, "kind": "free", "label": "Light", "lead": " under", "category": "light",
                 "free": {"about": "the light", "kinds": [], "instead": [], "lists": []}}
        from prompt_programs.slots import compose, parse
        entry = compose(parse("A field under <light>."), {1: light}, {})
        entry["key"] = "prescore1"
        s0 = entry["slots"][0]
        s0["pool"] = "b" * 32
        entry["seeds"] = {s0["id"]: {"banks": []}}

        store = P.store_for(PROFILE)

        async def fake_ask(messages, project_id, max_tokens, temperature=0.8):
            rows = [
                {"n": 1, "text": "moonlight", "idea": ""},
                {"n": 2, "text": "neon light", "idea": ""},
                {"n": 3, "text": "dawn light", "idea": ""},
                {"n": 4, "text": "noon light", "idea": ""},
            ]
            return "\n".join(json.dumps(r) for r in rows)

        writer = PoolWriter(store, ask=fake_ask)
        writer.attach()
        job = fluent.slot_job(entry, s0)
        assert job is not None
        assert job.template == "A field under [Light]."
        job.role = "early"
        writer.submit(job)
        await writer.drain()

        # Pre-scoring persisted scores and soft-quarantined 'moonlight' (broken=0.95 > 0.80)
        scores = store.judge_scores(job.key)
        assert set(scores) == {"moonlight", "neon light", "dawn light", "noon light"}
        assert scores["moonlight"]["broken"] > PRESCORE_QUARANTINE_CUT
        assert scores["neon light"]["weirdness"] > 0.75
        assert "moonlight" in store.quarantined(job.key)
        assert "neon light" not in store.quarantined(job.key)

        # Variant dicts carry metadata and drawable() excludes quarantined 'moonlight'
        vs = store.variants(job.key)
        by_text = {v["text"]: v for v in vs}
        assert by_text["moonlight"]["quarantined"] is True
        assert by_text["neon light"]["judge"]["weirdness"] > 0.75
        assert "moonlight" not in [v["text"] for v in drawable(vs, Choice())]

        # Draw-time single-slot scoring hits OnnxJudge._cache -> ZERO extra ONNX passes!
        passes_before_draw = j.passes
        assert passes_before_draw >= 1
        out, rec = realize_and_fix(entry, seed=1, judge=j, variety=1.0, profile_id=PROFILE)
        assert values(out)["light"] != "moonlight"
        assert rec["rerolls"] == 0
        assert j.passes == passes_before_draw

        # Soft-quarantined variants are restorable via unquarantine()
        restored = store.unquarantine(job.key, ["moonlight"])
        assert restored == ["moonlight"]
        assert "moonlight" in [v["text"] for v in drawable(store.variants(job.key), Choice())]

    def test_prescore_and_auto_quarantine_respect_minimum_pool_floor(self, tmp_path):
        store = VariantStore(tmp_path / "floor")
        key3 = "c" * 32
        store.append(key3, {"batch": 0, "role": "first",
                            "variants": [{"text": "bad one"}, {"text": "bad two"}, {"text": "bad three"}]})
        # All 3 exceed quarantine_cut -> only worst 1 quarantined so QUARANTINE_MIN_POOL (2) remain active
        q = store.save_judge_scores(
            key3,
            {"bad one": (0.98, 0.1), "bad two": (0.91, 0.1), "bad three": (0.85, 0.1)},
            judge_version="v2",
            quarantine_cut=0.80,
            min_pool=QUARANTINE_MIN_POOL,
        )
        assert q == ["bad one"]
        assert [v["text"] for v in drawable(store.variants(key3), Choice())] == ["bad two", "bad three"]

        # 2-variant pool: floor prevents quarantining either
        key2 = "d" * 32
        store.append(key2, {"batch": 0, "role": "first",
                            "variants": [{"text": "alpha"}, {"text": "beta"}]})
        assert store.save_judge_scores(key2, {"alpha": (0.99, 0.1), "beta": (0.95, 0.1)}) == []
        assert store.record_rejections(key2, ["alpha"]) == []
        assert store.record_rejections(key2, ["alpha"]) == []
        assert store.quarantined(key2) == {}

    def test_draw_time_auto_quarantine_tracks_broken_only_and_skips_weird_only_rerolls(self):
        entry = entry_for(pools={
            "outfit": ["a black habit", "a gray habit", "green scrubs"],
            "light": ["dawn light", "noon sun", "weird light", "broken light"],
        })
        light_pool = next(s["pool"] for s in entry["slots"] if s["id"] == "light")
        store = P.store_for(PROFILE)

        def rule(it):
            if it.value == "broken light":
                return Score(0.92, 0.05)
            if it.value == "weird light":
                return Score(0.05, 0.85)
            return Score(0.05, 0.05)

        j = AxisJudge(rule)

        # Weird-only rerolls do NOT count toward auto-quarantine
        s_weird, _ = seed_where(entry, lambda v: v["light"] == "weird light")
        for _ in range(3):
            out, rec = realize_and_fix(entry, seed=s_weird, judge=j, variety=0.55, profile_id=PROFILE)
            assert values(out)["light"] != "weird light" and rec["rerolls"] >= 1
            assert broken_refused(rec) == {}
        assert store.rejections(light_pool) == {}
        assert store.quarantined(light_pool) == {}

        # Broken rejections auto-quarantine on the 2nd draw (AUTO_QUARANTINE_REJECTIONS == 2)
        assert AUTO_QUARANTINE_REJECTIONS == 2
        s_brk, _ = seed_where(entry, lambda v: v["light"] == "broken light")

        # Draw 1: rejected once -> NOT yet quarantined
        out1, rec1 = realize_and_fix(entry, seed=s_brk, judge=j, variety=0.55, profile_id=PROFILE)
        assert values(out1)["light"] != "broken light" and rec1["rerolls"] >= 1
        assert store.rejections(light_pool).get("broken light") == 1
        assert "broken light" not in store.quarantined(light_pool)

        # Draw 2: rejected a 2nd time -> auto-quarantined!
        out2, rec2 = realize_and_fix(entry, seed=s_brk, judge=j, variety=0.55, profile_id=PROFILE)
        assert values(out2)["light"] != "broken light" and rec2["rerolls"] >= 1
        assert store.rejections(light_pool).get("broken light") == 2
        assert store.quarantined(light_pool)["broken light"]["reason"] == "auto"

        # Draw 3: 'broken light' is no longer drawn at all (0 rerolls on a clean variety=1.0 draw)
        for seed in range(20):
            out3, rec3 = realize_and_fix(entry, seed=seed, judge=j, variety=1.0, profile_id=PROFILE)
            assert values(out3)["light"] != "broken light" and rec3["rerolls"] == 0

    def test_pool_draw_downweights_prescored_weirdness_by_variety(self):
        import random
        items = [
            {"text": "ordinary", "judge": {"broken": 0.05, "weirdness": 0.05}},
            {"text": "eccentric", "judge": {"broken": 0.05, "weirdness": 0.95}},
        ]
        # At low variety (0.0), high weirdness is strongly down-weighted
        low_ecc = sum(
            P._draw(random.Random(s), items, {}, variety=0.0)["text"] == "eccentric"
            for s in range(200)
        )
        # At variety=1.0, weirdness weight is flat 1.0 (equal typicality -> roughly half)
        wild_ecc = sum(
            P._draw(random.Random(s), items, {}, variety=1.0)["text"] == "eccentric"
            for s in range(200)
        )
        assert low_ecc < 25
        assert wild_ecc > 60
        assert wild_ecc > low_ecc

