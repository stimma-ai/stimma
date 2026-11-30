"""Optimistic-then-fix draws: a small local judge checks each finished draw.

A draw is made as usual. Then every varying pick is scored in full context: the
finished prompt with only that pick masked as [Label], plus the user's own prompt,
asked as one batch. The worst pick whose P(wrong) is above the cut is rerolled: the
draw runs again on a new seed with every other value kept (`fixed`) and the rejected
values removed (`edits`). A pick whose pool depends on the rerolled one is redrawn by
the engine when its kept value isn't in its new pool, and phases keep their order
because the whole program runs again. Up to `rounds` rerolls; when a draw is still
flagged after that, the best draw seen ships (fewest flagged picks, then the lowest
worst score) and the run record says it is unresolved.

The judge (`OnnxJudge`) is a classifier exported to ONNX (int8 is the expected build)
with a fast tokenizer, run on CPU with onnxruntime. A model directory holds:

    model.int8.onnx       (or model_quantized.onnx / model.onnx, or judge.json "model")
    tokenizer.json        a Hugging Face fast tokenizer (tokenizer_config.json names its pad token)
    io.json               optional, written by the exporter: {"kind": "enc"|"dec", "maxlen": N, "cut": x, "output": ...}
    judge.json            optional overrides of everything below

An encoder ("enc") reads (first, second) as a tokenizer pair, truncating only the first;
a decoder classifier ("dec") reads one string, first + "\n\nDetail: " + second. An
output named like "probs" is already a distribution; anything else is softmaxed. The
answer is P(wrong); a pick is flagged at P(wrong) > cut.

judge.json keys (all optional):
    model         ONNX file name
    kind          enc | dec (io.json's, else enc)
    max_length    tokens per input (io.json's maxlen, else 512)
    output        probs | logits (by the output's name when unset)
    first         the first text's template, with the user's prompt  ("The user wrote: {user_prompt}\\n\\nPrompt: {state}")
    first_bare    the same without a user prompt ("{state}")
    second        the second text's template ("{head}: {value}"; head is "Label (about)", or
                  "Label" when about is empty or the same as the label)
    user_prompt   whether the model reads the user's prompt (true)
    labels        output classes in order (["fine", "odd", "wrong"]); a single logit is P(wrong)
    wrong         the class that means wrong ("wrong")
    cut           P(wrong) above this rerolls a pick (io.json's, else 0.5); the fix_cut setting overrides it
    pad_id        padding token id (else the tokenizer's [PAD] / <pad>, else 0)
    name          a short name for the run record (the directory name)
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Generator, List, Optional, Sequence, Tuple

from core.logging import get_logger

log = get_logger(__name__)

MODEL_FILES = ("model.int8.onnx", "model_quantized.onnx", "model_int8.onnx", "model.onnx")
PREFERRED_PROVIDERS = (
    "CUDAExecutionProvider",
    "CoreMLExecutionProvider",
    "DmlExecutionProvider",
    "ROCMExecutionProvider",
    "OpenVINOExecutionProvider",
)
DECODER_JOIN = "\n\nDetail: "
DEFAULT_SECOND_V1 = "{head}: {value}"
DEFAULT_SECOND_V2 = "{head}{mode_tag}: {value}"
DEFAULTS: Dict[str, Any] = {
    "contract": 1,
    "kind": "enc",
    "max_length": 512,
    "first": "The user wrote: {user_prompt}\n\nPrompt: {state}",
    "first_bare": "{state}",
    "second": DEFAULT_SECOND_V1,
    "user_prompt": True,
    "labels": ["fine", "odd", "wrong"],
    "wrong": "wrong",
    "odd": "odd",
    "heads": ["broken", "weirdness"],
    "cut": 0.5,
}
DEFAULT_VARIETY = 0.55
WEIRD_CUT_MIN = 0.20
WEIRD_CUT_MAX = 1.0
WEIRD_CUT_EXP = 0.96
PRESCORE_QUARANTINE_CUT = 0.80
AUTO_QUARANTINE_REJECTIONS = 2
QUARANTINE_MIN_POOL = 2
REROLL_STRIDE = 10007   # reroll r draws on seed + stride * r
DEFAULT_ROUNDS = 4
MAX_BATCH = 64          # pairs per model call; a bigger pass runs as several
MIN_JUDGED = 1          # judge 1+ judged parts so single-slot (prompt, variant) clashes are caught too
SKIPPED_ALONE = "one part"   # the fix record's "skipped" for a draw with fewer than MIN_JUDGED judged parts


class FixJudgeUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Item:
    """One pick to score: the finished prompt with this pick masked, and the pick."""
    state: str
    label: str
    about: str
    value: str
    user_prompt: str = ""
    mode: str = ""   # a slot's way of varying ("one", "kind"), for contract 2 & stand-in judge; "" for a list


@dataclass(frozen=True)
class Score:
    """Two-axis judgment for one pick: broken (hard clash) and weirdness (soft oddity)."""
    broken: float
    weirdness: float = 0.0


def clamp_variety(variety: Any) -> float:
    """Clamp variety to [0.0, 1.0], defaulting to DEFAULT_VARIETY (0.55) when unset or invalid."""
    if variety is None or isinstance(variety, bool):
        return DEFAULT_VARIETY
    try:
        v = float(variety)
    except (TypeError, ValueError):
        return DEFAULT_VARIETY
    if math.isnan(v) or math.isinf(v):
        return DEFAULT_VARIETY
    return max(0.0, min(1.0, v))


def weirdness_cut(variety: Optional[float] = None) -> float:
    """Smooth monotonic map variety in [0, 1] -> weirdness ceiling in [0.20, 1.0]:
    - 0.00 -> 0.20 (strict/typical: blocks odd picks aggressively)
    - 0.55 -> ~0.65 (balanced default: allows quirky picks, blocks jarring clashes)
    - 1.00 -> 1.00 (unhinged/wild: weirdness never triggers a reroll; only broken blocks)."""
    v = clamp_variety(variety)
    if v >= 1.0:
        return WEIRD_CUT_MAX
    if v <= 0.0:
        return WEIRD_CUT_MIN
    return WEIRD_CUT_MIN + (WEIRD_CUT_MAX - WEIRD_CUT_MIN) * (v ** WEIRD_CUT_EXP)


def weirdness_weight(weirdness: float, variety: Optional[float] = None) -> float:
    """Smooth sampling weight in (0, 1] for pool drawing: down-weights high-weirdness
    variants at low/medium variety, flat 1.0 at variety = 1.0."""
    v = clamp_variety(variety)
    if v >= 1.0:
        return 1.0
    w = max(0.0, min(1.0, float(weirdness)))
    strength = 4.0 * ((1.0 - v) ** 1.5)
    return math.exp(-strength * w)


def head(label: str, about: str) -> str:
    about = (about or "").strip()
    return label + (f" ({about})" if about and about.lower() != label.lower() else "")


def locate(prompt: str, value: str, first: bool = False) -> Optional[int]:
    """Where a pick's value stands in the finished prompt: its one occurrence, else its one
    whole-word occurrence (short values like "10"), else (`first`) the first whole-word
    one. None when it isn't found that way. The judge masks this span, and the
    generation details highlight it."""
    hits = [m.start() for m in re.finditer(re.escape(value), prompt, re.I)]
    if len(hits) != 1:
        hits = [m.start() for m in re.finditer(r"(?<![\w-])" + re.escape(value) + r"(?![\w-])", prompt, re.I)]
        if not hits or (len(hits) > 1 and not first):
            return None
    return hits[0]


def mask(prompt: str, value: str, label: str, first: bool = False) -> Optional[str]:
    """The finished prompt with this pick's value shown as [label], every other pick
    filled. None when the value's text isn't found exactly once. `first`: a user-list
    value that generated text repeats masks its first occurrence, where the user's
    template put it."""
    from prompt_programs.program import emitted_as
    value = emitted_as(value, prompt) or value  # "a olive coat" reads "an olive coat" once tidied
    i = locate(prompt, value, first)
    if i is None:
        return None
    return prompt[:i] + f"[{label}]" + prompt[i + len(value):]


def shown_picks(result: Any) -> List[Any]:
    """The picks a reader sees in the prompt: visible, drawn, with text."""
    return [d for d in result.draws
            if d.kind == "pick" and not d.hidden and d.value is not None and str(d.value).strip()]


def prompt_view(result: Any) -> Dict[str, Any]:
    """A draw as the generation details show it: the prompt the image model read, where
    each visible pick's value stands in it ([start, end, id], in order, never
    overlapping), and each visible pick's value."""
    from prompt_programs.program import emitted_as, realized_text
    text = realized_text(result.prompt)
    found: List[Tuple[int, int, str]] = []
    picks = shown_picks(result)
    # longer values first, so one that contains another keeps its whole span
    for d in sorted(picks, key=lambda d: -len(str(d.value))):
        v = emitted_as(str(d.value), text) or str(d.value)
        i = locate(text, v, first=d.source == "list" or bool(getattr(d, "shared", False)))
        if i is None or any(i < e and s < i + len(v) for s, e, _ in found):
            continue
        found.append((i, i + len(v), d.id))
    return {"text": text, "spans": [list(x) for x in sorted(found)],
            "values": {d.id: str(d.value) for d in picks}}


# --------------------------------------------------------------------------- the ONNX judge

def _read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        v = json.loads(path.read_text())
    except ValueError as e:
        raise FixJudgeUnavailable(f"{path.name} isn't valid JSON ({e})") from None
    return v if isinstance(v, dict) else {}


def _file_digest(path: Path) -> str:
    """A cheap fingerprint of a large file: its size and its first and last 4 MB."""
    h = hashlib.sha256()
    size = path.stat().st_size
    h.update(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(4 << 20))
        if size > 8 << 20:
            f.seek(-(4 << 20), os.SEEK_END)
            h.update(f.read())
    return h.hexdigest()[:12]


def default_threads() -> int:
    """onnxruntime threads for the judge when fix_threads is unset: up to 8 (past that,
    more threads cost one batch of a draw's picks more than they gave)."""
    return max(1, min(8, os.cpu_count() or 1))


def select_providers(ort: Any) -> List[str]:
    """Choose the best available ONNX Runtime execution providers, honoring env overrides:
    - STIMMA_PICK_JUDGE_CPU=1 forces CPUExecutionProvider.
    - STIMMA_PICK_JUDGE_PROVIDERS="A,B" selects providers in that order (filtered to available
      ones, falling back to CPUExecutionProvider if none are available).
    - Otherwise prefers accelerated providers in PREFERRED_PROVIDERS order before CPU."""
    cpu_only = (os.environ.get("STIMMA_PICK_JUDGE_CPU") or "").strip().lower()
    if cpu_only in ("1", "true", "yes", "on"):
        return ["CPUExecutionProvider"]
    try:
        avail = list(ort.get_available_providers())
    except Exception:
        avail = ["CPUExecutionProvider"]
    env_override = (os.environ.get("STIMMA_PICK_JUDGE_PROVIDERS") or "").strip()
    if env_override:
        wanted = [p.strip() for p in env_override.split(",") if p.strip()]
        chosen = list(dict.fromkeys(p for p in wanted if not avail or p in avail))
        if "CPUExecutionProvider" not in chosen and ("CPUExecutionProvider" in avail or not chosen):
            chosen.append("CPUExecutionProvider")
        return chosen or ["CPUExecutionProvider"]
    chosen = [p for p in PREFERRED_PROVIDERS if p in avail]
    if "CPUExecutionProvider" in avail or not chosen:
        if "CPUExecutionProvider" not in chosen:
            chosen.append("CPUExecutionProvider")
    return chosen


def _bucket_indices(lengths: Sequence[int], *, max_pad_delta: int = 32,
                    max_pad_ratio: float = 1.5, max_bucket: int = MAX_BATCH) -> List[List[int]]:
    """Group sequence indices by tokenized length so one long item doesn't pad a whole
    batch to max length. Close lengths stay together as one pass."""
    if not lengths:
        return []
    order = sorted(range(len(lengths)), key=lambda i: (lengths[i], i))
    buckets: List[List[int]] = []
    cur: List[int] = [order[0]]
    cur_min = lengths[order[0]]
    for idx in order[1:]:
        n = lengths[idx]
        if len(cur) >= max_bucket or (n - cur_min > max_pad_delta and n > cur_min * max_pad_ratio):
            buckets.append(cur)
            cur = [idx]
            cur_min = n
        else:
            cur.append(idx)
    buckets.append(cur)
    return buckets


def _parse_output_mode(raw: Any, contract: int, out_name: str) -> str:
    """Resolve the model output mode:
    - contract 2: 'broken_weird' (post-sigmoid [N, 2]) or 'broken_weird_logits' (pre-sigmoid [N, 2])
    - contract 1: 'probs' (already softmaxed) or 'logits' (needs softmax / sigmoid)."""
    s = raw.strip().lower() if isinstance(raw, str) else ""
    if s.startswith("broken_weird_logit"):
        return "broken_weird_logits"
    if s.startswith("broken_weird"):
        return "broken_weird"
    if contract == 2:
        if "logit" in s or (not s and "logit" in out_name):
            return "broken_weird_logits"
        return "broken_weird"
    if s:
        return "probs" if s.startswith("prob") else "logits"
    return "probs" if "prob" in out_name else "logits"


@dataclass
class _Ask:
    todo: List[Tuple[str, str]]
    got: Dict[Tuple[str, str], Tuple[float, float]] = field(default_factory=dict)
    error: Optional[BaseException] = None
    done: bool = False
    lead: bool = False


class OnnxJudge:
    """Two-axis (broken, weirdness) scorer for (masked prompt, pick) pairs in ONNX.
    Supports contract 1 ([fine, odd, wrong]) and contract 2 (2-head [p_broken, weirdness])."""

    def __init__(self, model_dir: str | os.PathLike, threads: int = 0, cache_items: int = 20_000,
                 manifest: Optional[Dict[str, Any]] = None):
        """`manifest`: a judge release's manifest (tools/models_release.py). Its contract, kind,
        maxlen, output, labels, wrong class, heads, second template, cut and model file win over
        the directory's io.json."""
        d = Path(os.path.expanduser(str(model_dir)))
        if not d.is_dir():
            raise FixJudgeUnavailable(f"no judge model directory at {d}")
        cfg = dict(DEFAULTS)
        io = _read_json(d / "io.json")
        judge_cfg = _read_json(d / "judge.json")
        if manifest:
            io = {**io, **{k: manifest[k] for k in ("contract", "kind", "maxlen", "cut", "output", "heads", "second")
                           if k in manifest}}
        if isinstance(io.get("contract"), int) and not isinstance(io.get("contract"), bool):
            cfg["contract"] = int(io["contract"])
        if io.get("kind") in ("enc", "dec"):
            cfg["kind"] = io["kind"]
        if io.get("maxlen"):
            cfg["max_length"] = int(io["maxlen"])
        if isinstance(io.get("cut"), (int, float)) and not isinstance(io.get("cut"), bool):
            cfg["cut"] = float(io["cut"])
        if isinstance(io.get("output"), str):
            cfg["output"] = io["output"]
        if isinstance(io.get("labels"), list) and io["labels"]:
            cfg["labels"] = [str(x) for x in io["labels"]]
        if isinstance(io.get("wrong"), str) and io["wrong"]:
            cfg["wrong"] = io["wrong"]
        if isinstance(io.get("odd"), str) and io["odd"]:
            cfg["odd"] = io["odd"]
        if isinstance(io.get("heads"), list) and io["heads"]:
            cfg["heads"] = [str(x) for x in io["heads"]]
        if isinstance(io.get("second"), str) and io["second"]:
            cfg["second"] = io["second"]
        cfg.update(judge_cfg)
        if manifest:
            cfg.update({k: manifest[k] for k in ("contract", "labels", "wrong", "odd", "heads", "second", "model")
                        if manifest.get(k)})
        self.contract = int(cfg.get("contract") or 1)
        explicit_second = any(isinstance(src.get("second"), str) and src["second"]
                              for src in (io, judge_cfg, manifest or {}))
        if not explicit_second:
            cfg["second"] = DEFAULT_SECOND_V2 if self.contract == 2 else DEFAULT_SECOND_V1
        model = d / cfg["model"] if cfg.get("model") else next((d / f for f in MODEL_FILES if (d / f).exists()), None)
        if model is None or not model.exists():
            raise FixJudgeUnavailable(f"no ONNX model in {d} (looked for {', '.join(MODEL_FILES)})")
        if not (d / "tokenizer.json").exists():
            raise FixJudgeUnavailable(f"no tokenizer.json in {d}")
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as e:
            raise FixJudgeUnavailable(f"the judge needs onnxruntime and tokenizers ({e})") from None
        started = time.monotonic()
        self.np = np
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.no_padding()
        self.kind = "dec" if cfg.get("kind") == "dec" else "enc"
        self.max_length = int(cfg["max_length"])
        self.tok.enable_truncation(self.max_length, strategy="only_first" if self.kind == "enc" else "longest_first")
        pad = cfg.get("pad_id")
        if pad is None:
            tc = _read_json(d / "tokenizer_config.json").get("pad_token")
            tc = tc.get("content") if isinstance(tc, dict) else tc
            pad = next((self.tok.token_to_id(t) for t in (tc, "[PAD]", "<pad>") if t and self.tok.token_to_id(t) is not None), 0)
        self.pad_id = int(pad)
        so = ort.SessionOptions()
        so.intra_op_num_threads = int(threads) if threads else default_threads()
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        providers = select_providers(ort)
        try:
            self.session = ort.InferenceSession(str(model), so, providers=providers)
        except Exception as e:
            if providers == ["CPUExecutionProvider"]:
                raise
            log.warning(f"[fluent-fix] ONNX providers {providers} failed ({e}); falling back to CPUExecutionProvider")
            self.session = ort.InferenceSession(str(model), so, providers=["CPUExecutionProvider"])
        self.providers = list(self.session.get_providers()) if hasattr(self.session, "get_providers") else list(providers)
        self.inputs = {i.name: (np.int32 if "int32" in i.type else np.int64) for i in self.session.get_inputs()}
        if "input_ids" not in self.inputs:
            raise FixJudgeUnavailable(f"{model.name} has no input_ids input")
        out_name = self.session.get_outputs()[0].name.lower()
        self.output_mode = _parse_output_mode(cfg.get("output"), self.contract, out_name)
        self.probs_out = self.output_mode in ("probs", "broken_weird")
        labels = [str(x) for x in cfg["labels"]]
        self.wrong_index = labels.index(str(cfg["wrong"])) if str(cfg["wrong"]) in labels else len(labels) - 1
        odd_label = str(cfg.get("odd") or "odd")
        self.odd_index: Optional[int] = (
            labels.index(odd_label) if odd_label in labels and labels.index(odd_label) != self.wrong_index else None
        )
        heads = [str(x).strip().lower() for x in (cfg.get("heads") or ["broken", "weirdness"])]
        self.broken_index = heads.index("broken") if "broken" in heads else 0
        self.weirdness_index: Optional[int] = (
            heads.index("weirdness") if "weirdness" in heads else (1 if len(heads) > 1 else None)
        )
        self.cfg = cfg
        self.cut = float(cfg["cut"])
        self.reads_user_prompt = bool(cfg["user_prompt"])
        name = str(cfg.get("name") or d.name)
        if manifest and manifest.get("name") and manifest.get("version"):
            from prompt_programs.pick_judge import version_of
            self.version = version_of(manifest)
        else:
            self.version = f"onnx:{name}@{_file_digest(model)}"
        self.load_seconds = round(time.monotonic() - started, 2)
        self._cache: "OrderedDict[Tuple[str, str], Tuple[float, float]]" = OrderedDict()
        self._cache_items = cache_items
        self._lock = threading.Lock()       # the cache
        # Passes asked for while one runs wait for it, then run together as the next one:
        # one pass uses every thread, and a batch costs far less than its parts run apart.
        self._turn = threading.Condition()
        self._waiting: List["_Ask"] = []
        self._busy = False
        self.passes = 0
        self.questions = 0
        self.hits = 0
        self.seconds = 0.0
        log.info(f"[fluent-fix] loaded {self.version} in {self.load_seconds}s (providers: {', '.join(self.providers)})")

    def texts(self, it: Item) -> Tuple[str, str]:
        """The input pair for one item, per the model directory's templates."""
        if self.reads_user_prompt and it.user_prompt:
            first = self.cfg["first"].format(user_prompt=it.user_prompt, state=it.state)
        else:
            first = self.cfg["first_bare"].format(user_prompt=it.user_prompt, state=it.state)
        mode = it.mode or ""
        mode_tag = f" [{mode}]" if mode else ""
        second = self.cfg["second"].format(
            head=head(it.label, it.about), label=it.label, about=it.about or "",
            value=it.value, mode=mode, mode_tag=mode_tag,
        )
        return first, second

    def _encode(self, pairs: Sequence[Tuple[str, str]]) -> List[Any]:
        if self.kind == "dec":
            return self.tok.encode_batch([a + DECODER_JOIN + b for a, b in pairs])
        try:
            return self.tok.encode_batch(list(pairs))
        except Exception:  # a second text too long for only_first: truncate both, one by one
            out = []
            for a, b in pairs:
                try:
                    out.append(self.tok.encode(a, b))
                except Exception:
                    self.tok.enable_truncation(self.max_length, strategy="longest_first")
                    try:
                        out.append(self.tok.encode(a, b))
                    finally:
                        self.tok.enable_truncation(self.max_length, strategy="only_first")
            return out

    def _run_encoded(self, enc: Sequence[Any]) -> List[Tuple[float, float]]:
        np = self.np
        n = max(len(e.ids) for e in enc)
        ids = np.full((len(enc), n), self.pad_id, dtype=np.int64)
        att = np.zeros((len(enc), n), dtype=np.int64)
        typ = np.zeros((len(enc), n), dtype=np.int64)
        for i, e in enumerate(enc):
            ids[i, : len(e.ids)] = e.ids
            att[i, : len(e.ids)] = 1
            typ[i, : len(e.ids)] = e.type_ids
        feed = {}
        for name, dt in self.inputs.items():
            src = ids if name == "input_ids" else att if name == "attention_mask" else typ if name == "token_type_ids" else None
            if src is None:
                raise FixJudgeUnavailable(f"the judge model wants an input this backend doesn't know: {name}")
            feed[name] = src.astype(dt)
        arr = np.asarray(self.session.run(None, feed)[0], dtype=np.float64)
        if arr.ndim == 1:
            arr = arr[:, None]
        if self.output_mode in ("broken_weird", "broken_weird_logits"):
            if self.output_mode == "broken_weird_logits":
                arr = 1.0 / (1.0 + np.exp(-np.clip(arr, -60.0, 60.0)))
            out: List[Tuple[float, float]] = []
            for row in arr:
                b = float(row[self.broken_index]) if self.broken_index < len(row) else float(row[0])
                w = float(row[self.weirdness_index]) if (self.weirdness_index is not None and self.weirdness_index < len(row)) else 0.0
                out.append((b, w))
            return out
        if arr.shape[1] == 1:
            if self.probs_out:
                return [(float(x), 0.0) for x in arr[:, 0]]
            return [(float(1.0 / (1.0 + math.exp(-max(-60.0, min(60.0, float(x)))))), 0.0) for x in arr[:, 0]]
        if self.probs_out:
            p = arr
        else:
            z = arr - arr.max(axis=1, keepdims=True)
            p = np.exp(z)
            p /= p.sum(axis=1, keepdims=True)
        out = []
        for row in p:
            b = float(row[self.wrong_index])
            w = float(row[self.odd_index]) if self.odd_index is not None and self.odd_index < len(row) else 0.0
            out.append((b, w))
        return out

    def _run(self, pairs: Sequence[Tuple[str, str]]) -> List[Tuple[float, float]]:
        if not pairs:
            return []
        if self.kind == "dec" and len(pairs) > 1:  # last-token pooling: never pad a decoder
            return [s for pr in pairs for s in self._run([pr])]
        enc = self._encode(pairs)
        if len(enc) <= 1:
            return self._run_encoded(enc)
        buckets = _bucket_indices([len(e.ids) for e in enc])
        if len(buckets) == 1 and buckets[0] == list(range(len(enc))):
            return self._run_encoded(enc)
        out: List[Optional[Tuple[float, float]]] = [None] * len(enc)
        for bucket in buckets:
            got = self._run_encoded([enc[i] for i in bucket])
            for idx, val in zip(bucket, got):
                out[idx] = val
        return out  # type: ignore[return-value]

    def scores(self, items: Sequence[Item]) -> List[Score]:
        """Two-axis Score(broken, weirdness) per item. Uncached pairs run in one shared
        model pass; cached (broken, weirdness) tuples avoid re-running ONNX when variety changes."""
        pairs = [self.texts(it) for it in items]
        out: List[Optional[Tuple[float, float]]] = []
        with self._lock:
            for k in pairs:
                v = self._cache.get(k)
                if v is not None:
                    self._cache.move_to_end(k)
                out.append(v)
        todo = list(dict.fromkeys(k for k, v in zip(pairs, out) if v is None))
        self.hits += len(pairs) - sum(1 for v in out if v is None)
        if todo:
            got = self._ask(todo)
            out = [got[k] if v is None else v for k, v in zip(pairs, out)]
        return [Score(float(v[0]), float(v[1])) for v in out]  # type: ignore[index]

    def p_wrong(self, items: Sequence[Item]) -> List[float]:
        """P(wrong) / broken per item. Thin compatibility wrapper around scores()."""
        return [s.broken for s in self.scores(items)]

    def _ask(self, todo: List[Tuple[str, str]]) -> Dict[Tuple[str, str], Tuple[float, float]]:
        """Score pairs in the next pass. A caller arriving while a pass runs waits; when it
        ends, the first waiting caller runs one pass for everyone who waited."""
        ask = _Ask(todo)
        with self._turn:
            self._waiting.append(ask)
            while self._busy and not ask.done and not ask.lead:
                self._turn.wait()
            if not ask.done:
                self._busy = True
                batch, self._waiting = self._waiting, []
        if not ask.done:
            pairs = list(dict.fromkeys(k for a in batch for k in a.todo))
            started = time.monotonic()
            got: Dict[Tuple[str, str], Tuple[float, float]] = {}
            error: Optional[BaseException] = None
            try:
                for i in range(0, len(pairs), MAX_BATCH):
                    chunk = pairs[i:i + MAX_BATCH]
                    got.update(zip(chunk, self._run(chunk)))
            except BaseException as e:  # every caller in the pass hears it
                error = e
            self.seconds += time.monotonic() - started
            self.passes += 1
            self.questions += len(pairs)
            if error is None:
                with self._lock:
                    for k, v in got.items():
                        self._cache[k] = v
                        while len(self._cache) > self._cache_items:
                            self._cache.popitem(last=False)
            with self._turn:
                for a in batch:
                    a.got, a.error, a.done = got, error, True
                if self._waiting:
                    self._waiting[0].lead = True
                else:
                    self._busy = False
                self._turn.notify_all()
        if ask.error is not None:
            raise ask.error
        return ask.got

    def stats(self) -> Dict[str, Any]:
        return {"version": self.version, "passes": self.passes, "questions": self.questions, "hits": self.hits,
                "providers": list(self.providers),
                "ms_per_pass": round(1000 * self.seconds / self.passes, 1) if self.passes else None}


_judges: Dict[Tuple[str, int, float], Any] = {}
_failed: Dict[Tuple[str, int, float], str] = {}
_load_lock = threading.Lock()


def fix_judge(model_dir: str, threads: int = 0) -> OnnxJudge:
    """The judge for a model directory, loaded once (blocking: call from a worker
    thread). A directory that fails to load fails fast until it changes on disk."""
    p = Path(os.path.expanduser(model_dir))
    try:
        stamp = max([p.stat().st_mtime] + [f.stat().st_mtime for f in p.iterdir()]) if p.is_dir() else 0.0
    except OSError:
        stamp = 0.0
    k = (str(p), int(threads), stamp)
    with _load_lock:
        if k in _judges:
            return _judges[k]
        if k in _failed:
            raise FixJudgeUnavailable(_failed[k])
        try:
            j = OnnxJudge(p, threads)
        except Exception as e:
            _failed[k] = str(e) if isinstance(e, FixJudgeUnavailable) else f"the judge model didn't load ({e})"
            log.warning(f"[fluent-fix] {_failed[k]}")
            raise FixJudgeUnavailable(_failed[k]) from None
        for old in [x for x in _judges if x[0] == k[0]]:
            _judges.pop(old, None)
        _judges[k] = j
        return j


def ready_onnx_judge(cfg: Any = None) -> Optional[OnnxJudge]:
    """Return an already-loaded local ONNX judge without triggering downloads, disk loads,
    or LLM stand-in fallback. Used for zero-cost background pool pre-scoring."""
    try:
        if cfg is None:
            from prompt_programs.judge import settings
            cfg = settings()
        mode = fix_mode(cfg.fix_model)
        if mode == "off":
            return None
        if mode == "default":
            from prompt_programs import pick_judge
            j = pick_judge.loaded_judge(cfg.fix_threads)
            return j if isinstance(j, OnnxJudge) else None
        p = str(Path(os.path.expanduser(cfg.fix_model)))
        threads = int(cfg.fix_threads)
        with _load_lock:
            for (kp, kt, _), j in _judges.items():
                if kp == p and kt == threads and isinstance(j, OnnxJudge):
                    return j
        return None
    except Exception:
        return None


# --------------------------------------------------------------------------- which judge

DEFAULT_JUDGE = "default"          # fix_model naming the pinned pick judge (prompt_programs.pick_judge)
OFF = ("", "off", "none")


def fix_mode(model: Optional[str]) -> str:
    """fix_model's meaning: "off" ("", off, none), "default" (the pinned pick judge, with the
    Tool View model standing in until it's loaded: the default), or "dir" (a local
    classifier's directory: evals)."""
    m = (model or "").strip().lower()
    if m in OFF:
        return "off"
    return "default" if m == DEFAULT_JUDGE else "dir"


def kick_judge(cfg: Any = None) -> None:
    """Start the pinned judge's download (or its load from disk) in the background, if
    that's the configured judge. Never blocks."""
    try:
        if cfg is None:
            from prompt_programs.judge import settings
            cfg = settings()
        if fix_mode(cfg.fix_model) == "default":
            from prompt_programs import pick_judge
            pick_judge.kick(cfg.fix_threads)  # a cached copy loads on that thread too
    except Exception as e:
        log.debug(f"[fluent-fix] couldn't start the pick judge: {e}")


def preload_judge() -> None:
    """At launch: start getting the pinned judge so it's ready, or on its way, by the first
    image. Privacy Lockdown applies as to every model download. Never blocks."""
    kick_judge()


def default_judge(cfg: Any, project_id: Optional[int] = None) -> Any:
    """The judge `fix_model: default` gives a draw now: the pinned pick judge once it's
    loaded, else the Tool View model standing in (readied by await_judge), else None.
    Never waits on the network; a verified copy on disk loads here (about a second)."""
    from prompt_programs import llm_judge, pick_judge
    j = pick_judge.ready(cfg.fix_threads)
    if j is not None:
        return j
    pick_judge.note_stand_in()
    return llm_judge.current(project_id)


def needs_judge(entry: Dict[str, Any], cfg: Any = None) -> bool:
    """Whether drawing `entry` is judged by the default judge: a program with draws, and
    that judge configured (off and a model directory never are)."""
    from prompt_programs.fluent import has_draws
    if not has_draws(entry):
        return False
    if cfg is None:
        from prompt_programs.judge import settings
        cfg = settings()
    return fix_mode(cfg.fix_model) == "default"


async def await_judge(entry: Dict[str, Any], cfg: Any = None, project_id: Optional[int] = None) -> None:
    """Before drawing `entry` in a worker thread: start the pinned judge's download if it
    isn't under way, and, while it isn't loaded, make the stand-in judge for the Tool View
    model on this event loop, so the worker's fix pass can hand its calls back here. Never
    waits on the download, never raises: without a judge the draw ships unjudged and its
    record says so."""
    import asyncio
    try:
        if cfg is None:
            from prompt_programs.judge import settings
            cfg = settings()
        if not needs_judge(entry, cfg):
            return
        from prompt_programs import llm_judge, pick_judge
        pick_judge.kick(cfg.fix_threads)
        if pick_judge.loaded(cfg.fix_threads):
            return
        await llm_judge.ready(project_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.debug(f"[fluent-fix] couldn't ready the judge: {e}")


def judge_identity(cfg: Any, project_id: Optional[int] = None) -> str:
    """The configured judge as a draw depends on it: off, the pinned judge's version and
    readiness (or the Tool View model standing in), or a model directory. Part of the
    hot-draw signature."""
    mode = fix_mode(cfg.fix_model)
    if mode == "default":
        from prompt_programs import llm_judge, pick_judge
        pinned = pick_judge.identity()
        if pinned.endswith(":ready"):
            return pinned
        j = llm_judge.current(project_id)
        return f"{pinned}|{j.version if j is not None else 'llm'}"
    return "off" if mode == "off" else f"dir:{cfg.fix_model}"


# --------------------------------------------------------------------------- the fix loop

def judged_picks(result: Any, skip: Sequence[str] = (), rerolled: Sequence[str] = ()) -> List[Any]:
    """The picks a fix pass scores: visible picks that had a choice (or were rerolled
    down to one), not pinned, not kept by the user, not drawing the user's own words
    (said=) or an option of their own (added, or kept for its list), with an id that
    appears once."""
    counts: Dict[str, int] = {}
    for d in result.draws:
        counts[d.id] = counts.get(d.id, 0) + 1
    skip_set, rerolled_set = set(skip), set(rerolled)
    return [d for d in result.draws
            if d.kind == "pick" and not d.hidden and not d.pinned and d.value is not None and str(d.value).strip()
            and (len(d.options) >= 2 or d.id in rerolled_set) and d.id not in skip_set and counts[d.id] == 1
            and not (getattr(d, "said", "") and str(d.value) == d.said) and not getattr(d, "own", False)]


def _judge_scores(judge: Any, items: Sequence[Item]) -> List[Score]:
    """Score items via judge.scores() when available, else wrap judge.p_wrong() as Score(broken, 0.0)."""
    if not items:
        return []
    if hasattr(judge, "scores"):
        raw = judge.scores(items)
        out: List[Score] = []
        for s in raw:
            if isinstance(s, Score):
                out.append(Score(float(s.broken), float(s.weirdness)))
            elif isinstance(s, (tuple, list)) and len(s) >= 2:
                out.append(Score(float(s[0]), float(s[1])))
            else:
                out.append(Score(float(s), 0.0))
        return out
    return [Score(float(p), 0.0) for p in judge.p_wrong(items)]


def _questions(result: Any, user_prompt: str, skip: Sequence[str] = (),
               rerolled: Sequence[str] = ()) -> Tuple[List[Item], List[str], Dict[str, Optional[Score]]]:
    """What scoring a finished draw asks the judge: one item per judged pick that can be
    masked, their ids, and None for the ones that can't."""
    from prompt_programs.program import realized_text
    text = realized_text(result.prompt)
    items: List[Item] = []
    ids: List[str] = []
    out: Dict[str, Optional[Score]] = {}
    for d in judged_picks(result, skip, rerolled):
        st = mask(text, str(d.value), d.label, first=d.source == "list" or bool(getattr(d, "shared", False)))
        if st is None:
            out[d.id] = None
            continue
        items.append(Item(st, d.label, d.about or "", str(d.value), user_prompt, getattr(d, "mode", "") or ""))
        ids.append(d.id)
    return items, ids, out


def score_draw_axes(judge: Any, result: Any, user_prompt: str, skip: Sequence[str] = (),
                    rerolled: Sequence[str] = ()) -> Dict[str, Optional[Score]]:
    """Two-axis Score(broken, weirdness) per judged pick of a finished draw (None when unmasked)."""
    items, ids, out = _questions(result, user_prompt, skip, rerolled)
    for cid, s in zip(ids, _judge_scores(judge, items) if items else []):
        out[cid] = s
    return out


def score_draw(judge: Any, result: Any, user_prompt: str, skip: Sequence[str] = (),
               rerolled: Sequence[str] = ()) -> Dict[str, Optional[float]]:
    """P(wrong) / broken per judged pick of a finished draw (None when it can't be masked)."""
    return {cid: (None if s is None else s.broken) for cid, s in score_draw_axes(judge, result, user_prompt, skip, rerolled).items()}


def prescore_pool(
    store: Any,
    pool_key: str,
    *,
    label: str,
    about: str,
    template: str,
    user_prompt: str = "",
    mode: str = "",
    judge: Any = None,
    cfg: Any = None,
    texts: Optional[Sequence[str]] = None,
    quarantine_cut: float = PRESCORE_QUARANTINE_CUT,
    min_pool: int = QUARANTINE_MIN_POOL,
) -> Dict[str, Score]:
    """Score candidate variants of a pool against the prompt template using a local ONNX
    judge only (never triggers downloads and never falls back to the LLM stand-in).
    Persists (broken, weirdness) metadata and soft-quarantines clearly broken variants
    (p_broken > quarantine_cut) while preserving a minimum pool floor."""
    from prompt_programs.llm_judge import LlmJudge
    if judge is None:
        judge = ready_onnx_judge(cfg)
    if judge is None or isinstance(judge, LlmJudge):
        return {}
    variants = store.variants(pool_key)
    if not variants:
        return {}
    jver = str(getattr(judge, "version", "") or "")
    existing = store.judge_scores(pool_key) if hasattr(store, "judge_scores") else {}
    want_set = {" ".join(str(t).split()).lower() for t in texts} if texts is not None else None
    todo: List[Dict[str, Any]] = []
    for v in variants:
        txt = str(v.get("text") or "").strip()
        if not txt:
            continue
        norm = " ".join(txt.split()).lower()
        if want_set is not None and norm not in want_set:
            continue
        prev = existing.get(norm)
        if prev is not None and (not jver or prev.get("judge") == jver):
            continue
        todo.append(v)
    if not todo:
        return {}
    items = [
        Item(state=template, label=label, about=about, value=str(v["text"]),
             user_prompt=user_prompt, mode=mode)
        for v in todo
    ]
    got = _judge_scores(judge, items)
    scored = {str(v["text"]): s for v, s in zip(todo, got)}
    if scored and hasattr(store, "save_judge_scores"):
        store.save_judge_scores(
            pool_key,
            {t: (s.broken, s.weirdness) for t, s in scored.items()},
            judge_version=jver,
            quarantine_cut=quarantine_cut,
            min_pool=min_pool,
        )
    return scored


def broken_refused(fix: Any) -> Dict[str, List[str]]:
    """Per slot id, the values rejected for broken (p_broken > cut) in a fix record.
    Weirdness-only rerolls are excluded so variety-dependent odd picks aren't quarantined."""
    out: Dict[str, List[str]] = {}
    if not isinstance(fix, dict):
        return out
    cut = fix.get("cut")
    rounds = fix.get("rounds")
    if not isinstance(rounds, list) or not isinstance(cut, (int, float)):
        return out
    for step in rounds:
        if not isinstance(step, dict):
            continue
        r = step.get("rerolled")
        scores = step.get("scores") if isinstance(step.get("scores"), dict) else {}
        if not isinstance(r, dict):
            continue
        for x in [r, *(r.get("with") or [])]:
            if not isinstance(x, dict):
                continue
            cid = str(x.get("id") or "")
            val = x.get("value")
            if not cid or not isinstance(val, str) or not val.strip():
                continue
            sc = scores.get(cid)
            if isinstance(sc, (int, float)) and sc > cut:
                out.setdefault(cid, []).append(val)
    return out


def _record_broken_rejections(entry: Dict[str, Any], store: Any, fix: Any) -> None:
    """Track per-variant broken rejections in the pool store; auto-quarantines variants
    rejected >= AUTO_QUARANTINE_REJECTIONS times across draws (respecting min_pool)."""
    if store is None or not hasattr(store, "record_rejections"):
        return
    vetoed = broken_refused(fix)
    if not vetoed:
        return
    slots = {s["id"]: s for s in entry.get("slots") or [] if isinstance(s, dict) and s.get("id")}
    for sid, vals in vetoed.items():
        s = slots.get(sid)
        if not s:
            continue
        pool_key = str(s.get("pool") or "")
        if pool_key and not store.has(pool_key) and s.get("stand_in"):
            pool_key = str(s["stand_in"])
        if not pool_key:
            continue
        try:
            store.record_rejections(
                pool_key, list(dict.fromkeys(vals)),
                threshold=AUTO_QUARANTINE_REJECTIONS, min_pool=QUARANTINE_MIN_POOL,
            )
        except Exception as e:
            log.debug(f"[fluent-fix] couldn't record rejections for {pool_key}: {e}")


def _merge_edits(user: Dict[str, Any], removed: Dict[str, List[str]]) -> Dict[str, Any]:
    out = {k: dict(v) for k, v in user.items() if isinstance(v, dict)}
    for cid, vals in removed.items():
        e = out.setdefault(cid, {})
        e["remove"] = list(dict.fromkeys([*(e.get("remove") or []), *vals]))
    return out


Redraw = Callable[[int, Dict[str, Any], Dict[str, Any]], Any]
# One draw's fix loop, as steps: it yields the items it needs scored and is sent their
# scores, so several draws can share each judge pass. It returns (draw, record).
Fixer = Generator[List[Item], List[Score], Tuple[Any, Dict[str, Any]]]


def _unmasked(result: Any, exact: Optional[Dict[str, str]]) -> Any:
    """The draw with the user's [exact text] back in its prompt (a copy; the draw itself
    keeps its [EXACT_n] tokens, which is all the judge ever reads)."""
    if not exact:
        return result
    from prompt_programs.program import unmask_exact
    return dataclasses.replace(result, prompt=unmask_exact(result.prompt, exact))


def _fixer(result: Any, *, judge: Any, redraw: Redraw, seed: int, user_prompt: str, cut: float,
           rounds: int = DEFAULT_ROUNDS, fixed: Optional[Dict[str, Any]] = None,
           edits: Optional[Dict[str, Any]] = None, exact: Optional[Dict[str, str]] = None,
           variety: Optional[float] = None) -> Fixer:
    """`result`, `redraw` and `user_prompt` carry [exact text] masked; the rolls recorded
    for the generation details show it unmasked (`exact`). `broken` is always enforced
    against `cut`; `weirdness` is modulated by `variety` (0.0 -> ~0.20, 0.55 -> ~0.65,
    1.0 -> 1.0 never blocking)."""
    from prompt_programs.fill import ProgramError
    started = time.monotonic()
    eff_variety = clamp_variety(variety)
    weird_cut = weirdness_cut(eff_variety)
    user_fixed = {str(k): v for k, v in (fixed or {}).items()}
    user_edits = {str(k): v for k, v in (edits or {}).items() if isinstance(v, dict)}
    skip = list(user_fixed)  # values the user asked to keep are never rerolled
    removed: Dict[str, List[str]] = {}
    history: List[Dict[str, Any]] = []
    cur = result
    best: Optional[Tuple[Tuple[int, int, float], int, Any]] = None
    stop = ""
    for rnd in range(rounds + 1):
        items, ids, scores = _questions(cur, user_prompt, skip, list(removed))
        got = (yield items) if items else []
        for cid, s in zip(ids, got):
            scores[cid] = s
        flagged: List[Tuple[int, float, str]] = []
        for cid, s in scores.items():
            if s is None:
                continue
            is_broken = s.broken > cut
            is_weird = (weird_cut < 1.0) and (s.weirdness > weird_cut)
            if is_broken or is_weird:
                flagged.append((1 if is_broken else 0, s.broken if is_broken else s.weirdness, cid))
        flagged.sort(reverse=True)
        # Each roll's prompt and values: what the generation details show, row by row.
        step: Dict[str, Any] = {
            "scores": {cid: (None if s is None else round(s.broken, 4)) for cid, s in scores.items()},
            "weirdness": {cid: (None if s is None else round(s.weirdness, 4)) for cid, s in scores.items()},
            **prompt_view(_unmasked(cur, exact)),
        }
        history.append(step)
        n_broken = sum(1 for is_b, _, _ in flagged if is_b)
        key = (n_broken, len(flagged), flagged[0][1] if flagged else 0.0)
        if best is None or key < best[0]:
            best = (key, rnd, cur)
        if not flagged or rnd == rounds:
            break
        # A judge that answers in words (llm_judge) rerolls everything it refused at once: each
        # round is a model call. A classifier's scores reroll the worst pick, one a round.
        target_ids = [cid for _, _, cid in flagged] if getattr(judge, "reroll_all", False) else [flagged[0][2]]
        targets = [next(d for d in cur.draws if d.id == cid) for cid in target_ids]
        for t in targets:
            removed.setdefault(t.id, []).append(str(t.value))
        keep = {**user_fixed, **{d.id: d.value for d in cur.draws if d.id not in target_ids and d.value is not None}}
        step["rerolled"] = {"id": targets[0].id, "label": targets[0].label, "value": str(targets[0].value)}
        if len(targets) > 1:
            step["rerolled"]["with"] = [{"id": t.id, "label": t.label, "value": str(t.value)} for t in targets[1:]]
        try:
            cur = redraw((seed + REROLL_STRIDE * (rnd + 1)) % (2**31), keep, _merge_edits(user_edits, removed))
        except ProgramError as e:  # nothing left to draw for that pick: keep the best so far
            step["rerolled"]["failed"] = True
            stop = str(e)[:200]
            break
    assert best is not None
    (_, n_flagged, _), chosen, out = best
    record: Dict[str, Any] = {
        "judge": getattr(judge, "version", type(judge).__name__),
        "cut": cut,
        "weird_cut": round(weird_cut, 4),
        "variety": round(eff_variety, 4),
        "rerolls": sum(1 for h in history if "rerolled" in h and not h["rerolled"].get("failed")),
        "unresolved": n_flagged > 0,
        "chosen": chosen,
        "rounds": history,
        "ms": round(1000 * (time.monotonic() - started), 1),
    }
    if stop:
        record["stopped"] = stop
    return out, record


def _drive(judge: Any, fixers: Sequence[Fixer]) -> List[Any]:
    """Run fix loops in lockstep: each round, every loop still going asks its items in
    one shared judge pass. A loop's outcome is (draw, record), or the exception it (or
    its judge pass) raised. Each loop sees exactly the scores it would alone."""
    outcome: List[Any] = [None] * len(fixers)
    asks: Dict[int, List[Item]] = {}

    def advance(i: int, scores: Optional[List[Score]]) -> None:
        try:
            asks[i] = fixers[i].send(scores)  # type: ignore[arg-type]
        except StopIteration as done:
            outcome[i] = done.value
            asks.pop(i, None)
        except Exception as e:
            outcome[i] = e
            asks.pop(i, None)

    for i in range(len(fixers)):
        advance(i, None)
    while asks:
        order = list(asks)
        flat = [it for i in order for it in asks[i]]
        try:
            ps = _judge_scores(judge, flat)
        except Exception as e:
            for i in order:
                outcome[i] = e
                asks.pop(i, None)
            break
        at = 0
        for i in order:
            n = len(asks[i])
            got, at = ps[at:at + n], at + n
            advance(i, got)
    return outcome


def fix_draw(result: Any, *, judge: Any, redraw: Redraw, seed: int, user_prompt: str, cut: float,
             rounds: int = DEFAULT_ROUNDS, fixed: Optional[Dict[str, Any]] = None,
             edits: Optional[Dict[str, Any]] = None, variety: Optional[float] = None) -> Tuple[Any, Dict[str, Any]]:
    """Score a finished draw and reroll flagged picks. `redraw(seed, fixed, edits)` draws
    the program again. Returns the draw to ship and what the fix did, for the run record.
    Pass the draw with [exact text] masked (see realize_and_fix_many)."""
    (out,) = _drive(judge, [_fixer(result, judge=judge, redraw=redraw, seed=seed, user_prompt=user_prompt, cut=cut,
                                   rounds=rounds, fixed=fixed, edits=edits, variety=variety)])
    if isinstance(out, Exception):
        raise out
    return out


def realize_and_fix(entry: Dict[str, Any], *, seed: int, pins: Optional[Dict[str, Any]] = None,
                    fixed: Optional[Dict[str, Any]] = None, edits: Optional[Dict[str, Any]] = None,
                    profile_id: Optional[str] = None, project_id: Optional[int] = None,
                    revision: Optional[Dict[str, Any]] = None, cfg: Any = None,
                    judge: Any = None, canceled: Optional[Callable[[], bool]] = None,
                    chosen: Optional[Dict[str, Any]] = None,
                    variety: Optional[float] = None) -> Tuple[Any, Optional[Dict[str, Any]]]:
    """realize(), then the fix pass when a fix judge is set (fix_model) and the program
    has pick specs. An exact replay (`revision`) is never fixed. Returns the result and
    the fix record (None when no fix ran; {"judge", "skipped"} when the draw has fewer than
    MIN_JUDGED judged parts or the judge can't be had; {"judge", "error"} when a classifier
    can't be loaded). Blocking, and the judge's model calls run on the event loop: run
    it in a worker thread, after await_judge."""
    if revision:
        from prompt_programs.program import realize
        return realize(entry, seed=seed, pins=pins, fixed=fixed, edits=edits,
                       profile_id=profile_id, project_id=project_id, revision=revision, chosen=chosen,
                       variety=variety), None
    out = realize_and_fix_many(entry, seeds=[seed], pins=pins, fixed=fixed, edits=edits,
                               profile_id=profile_id, project_id=project_id, cfg=cfg, judge=judge,
                               canceled=canceled, chosen=chosen, variety=variety)[0]
    if isinstance(out, Exception):
        raise out
    return out


def realize_and_fix_many(entry: Dict[str, Any], *, seeds: Sequence[int], pins: Optional[Dict[str, Any]] = None,
                         fixed: Optional[Dict[str, Any]] = None, edits: Optional[Dict[str, Any]] = None,
                         profile_id: Optional[str] = None, project_id: Optional[int] = None,
                         cfg: Any = None, judge: Any = None,
                         canceled: Optional[Callable[[], bool]] = None,
                         chosen: Optional[Dict[str, Any]] = None,
                         variety: Optional[float] = None) -> List[Any]:
    """realize_and_fix() for several seeds of one program, their fix loops sharing each
    judge pass. Per seed: (result, fix record or None), exactly what realize_and_fix
    gives for that seed alone, or the exception its draw raised. Blocking.
    The judge reads every draw with the user's [exact text] masked, as every other model
    step does (entry["prompt"] is already masked); the shipped prompts have it back."""
    from prompt_programs.fluent import has_draws, runtime_for
    from prompt_programs.judge import settings
    from prompt_programs.program import realize

    eff_variety = clamp_variety(entry.get("variety") if variety is None else variety)
    # One runtime for the batch: each first draw is noted, so the next takes another variant.
    rt = runtime_for(entry, chosen=chosen, profile_id=profile_id, project_id=project_id, variety=eff_variety)

    def draw_once(s: int, fx: Optional[Dict[str, Any]], ed: Optional[Dict[str, Any]]) -> Any:
        return realize(entry, seed=s, pins=pins, fixed=fx, edits=ed, profile_id=profile_id,
                       project_id=project_id, unmask=False, runtime=rt, variety=eff_variety)

    exact = entry.get("exact") or {}

    def shipped(r: Any) -> Any:  # the image model reads the user's [exact text]
        if isinstance(r, Exception):
            return r
        if isinstance(r, tuple):
            return (_unmasked(r[0], exact), r[1])
        return (_unmasked(r, exact), None)

    out: List[Any] = []
    for s in seeds:
        try:
            out.append(draw_once(s, fixed, edits))
            rt.note(entry, out[-1])
        except Exception as e:
            out.append(e)
    drawn = [i for i, r in enumerate(out) if not isinstance(r, Exception)]
    if not has_draws(entry):
        return [shipped(r) for r in out]
    cfg = cfg or settings()
    mode = fix_mode(cfg.fix_model)
    if judge is None and mode == "off":
        return [shipped(r) for r in out]
    from contextlib import nullcontext
    from core.profile_context import ProfileScope

    scope = ProfileScope(profile_id) if profile_id is not None else nullcontext()
    with scope:
        if judge is None and mode == "default":  # the pinned judge, or the Tool View model standing in (await_judge)
            judge = default_judge(cfg, project_id)
            if judge is None:
                from prompt_programs import pick_judge
                unjudged = {"judge": pick_judge.label(), "skipped": "unavailable"}
        # A draw with fewer than MIN_JUDGED judged parts has nothing to judge: it ships unjudged,
        # with no model call, and its record says why.
        alone = [i for i in drawn if len(judged_picks(out[i], list(fixed or {}))) < MIN_JUDGED]
        if alone:
            name = (getattr(judge, "version", "") if judge is not None
                    else unjudged["judge"] if mode == "default" else judge_identity(cfg, project_id))
            for i in alone:
                out[i] = (out[i], {"judge": name, "skipped": SKIPPED_ALONE})
            drawn = [i for i in drawn if i not in set(alone)]
            if not drawn:
                return [shipped(r) for r in out]
    if judge is None:
        if mode == "default":
            return [shipped((r, dict(unjudged)) if i in drawn else r) for i, r in enumerate(out)]
        else:
            try:
                judge = fix_judge(cfg.fix_model, cfg.fix_threads)
            except FixJudgeUnavailable as e:
                return [shipped((r, {"error": str(e)}) if i in drawn else r) for i, r in enumerate(out)]
    cut = float(cfg.fix_cut) if cfg.fix_cut else float(getattr(judge, "cut", DEFAULTS["cut"]))
    user_prompt = str(entry.get("prompt") or "")
    fixers = [_fixer(out[i], judge=judge, redraw=draw_once, seed=seeds[i], user_prompt=user_prompt, cut=cut,
                     rounds=cfg.fix_rounds, fixed=fixed, edits=edits, exact=exact, variety=eff_variety) for i in drawn]
    for i, res in zip(drawn, _drive(judge, fixers)):
        if isinstance(res, Exception):  # the judge failing must never cost the image: ship the draw as made
            why = str(res) or type(res).__name__   # a timeout says nothing of itself
            log.warning(f"[fluent-fix] fix pass failed, keeping the draw as made: {why}")
            out[i] = (out[i], {"judge": getattr(judge, "version", ""), "error": f"the fix pass failed ({why})"})
        else:
            out[i] = res
            _record_broken_rejections(entry, getattr(rt, "store", None), res[1])
    return [shipped(r) for r in out]


__all__ = [
    "AUTO_QUARANTINE_REJECTIONS", "DEFAULT_JUDGE", "DEFAULT_VARIETY", "FixJudgeUnavailable", "Item",
    "MIN_JUDGED", "PREFERRED_PROVIDERS", "PRESCORE_QUARANTINE_CUT", "QUARANTINE_MIN_POOL",
    "SKIPPED_ALONE", "Score", "await_judge", "broken_refused", "clamp_variety", "default_judge",
    "default_threads", "fix_draw", "fix_judge", "fix_mode", "judge_identity", "judged_picks",
    "kick_judge", "locate", "mask", "needs_judge", "preload_judge", "prescore_pool", "prompt_view",
    "ready_onnx_judge", "realize_and_fix", "realize_and_fix_many", "score_draw", "score_draw_axes",
    "select_providers", "shown_picks", "weirdness_cut", "weirdness_weight",
]
