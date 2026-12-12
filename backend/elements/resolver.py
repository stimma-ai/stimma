"""The element resolver: which reference images and LoRAs the attached elements put on a tool.

ToolView sends the attached elements, the tool, the prompt and what the user owns
(how many of their own reference images there are, and the element images they checked
or unchecked). The answer is a plan: every element's images (``members``), the ones that
go out with the run (``selected_refs``: element by element, each element's checks before
its own picks; the user's checks take the room first), the LoRAs to switch on, guidance for the prompt writer, and
each element's instructions rendered for Enhance, Fluent and the tool's agent.

The element never writes into the user's images: ToolView sends the user's images first
and the selected refs after them, so the guidance's ``{ref:N}`` (N: a place in
``selected_refs``) is numbered after the user's images.

Three ways to a plan, cheapest first:

1. **Deterministic** (no model): nothing needs judging. Every element's references fit
   the free slots, none is one of several alternatives, and each element has at most
   one LoRA for this tool. The prompt isn't part of the answer, so it's instant.
2. **Cached**: the same inputs were judged before (``store``, keyed by everything that
   shaped the answer, prompt included).
3. **Resolved**: one model call sees all the elements together, so they share the slot
   budget coherently. A reply that can't be used, a timeout or no model at all falls
   back to a deterministic plan: a bad reply never stops a run.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from core.logging import get_logger
from elements import template
from elements.bundle import ElementError, bundle_instructions, element_asset, element_detail, strip_frontmatter
from prompt_programs.store import ProgramStore, program_key

log = get_logger(__name__)

RESOLVER_VERSION = 5   # 2: guidance names chosen images as {ref:N}; 3: pick per shot; 4: don't re-describe what an image shows; 5: the user's checks are selected refs, in element order
SURFACES = ("enhance", "fluent", "tool_agent")
LLM_TIMEOUT_SECONDS = 40.0
_MAX_REASON = 160

AskModel = Callable[[list[dict[str, Any]]], Awaitable[str]]


# --------------------------------------------------------------------------- inputs

@dataclass
class ToolInfo:
    tool_id: str
    model_family: str = "unknown"
    task_type: str = ""
    media_kind: str = "image"
    max_ref_images: int = 0
    # The tool's LoRA values (paths) and, when the provider reports them, their fingerprints.
    lora_values: list[str] = field(default_factory=list)
    lora_fingerprints: dict[str, Optional[str]] = field(default_factory=dict)


@dataclass
class Overrides:
    """What the user decided on the tool.

    ``user_ref_count``: the user's own reference images (Run sends them first).
    ``pinned_refs``: element images the user checked, in the order they checked them.
    ``excluded_refs``: element images the user unchecked; the element doesn't pick them.
    ``max_ref_images``: the slot count ToolView fills now (0 when element images can't go,
    e.g. batch mode); None means the tool's own.
    """
    user_ref_count: int = 0
    pinned_refs: list[tuple[int, str]] = field(default_factory=list)
    excluded_refs: list[tuple[int, str]] = field(default_factory=list)
    pinned_loras: list[tuple[int, str]] = field(default_factory=list)
    excluded_loras: list[tuple[int, str]] = field(default_factory=list)
    max_ref_images: Optional[int] = None

    @classmethod
    def parse(cls, raw: Optional[dict[str, Any]]) -> "Overrides":
        raw = raw if isinstance(raw, dict) else {}

        def pairs(name: str, key_field: str, ordered: bool = False) -> list[tuple[int, str]]:
            out = []
            items = raw.get(name)
            for item in items if isinstance(items, list) else []:
                try:
                    out.append((int(item["element_asset_id"]), str(item[key_field])))
                except (KeyError, TypeError, ValueError):
                    continue
            return list(dict.fromkeys(out)) if ordered else sorted(set(out))

        def count(name: str) -> Optional[int]:
            value = raw.get(name)
            if value is None:
                return None
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                return None

        excluded = pairs("excluded_refs", "member_key")
        return cls(
            user_ref_count=count("user_ref_count") or 0,
            # A check and an uncheck of the same image: the uncheck wins.
            pinned_refs=[p for p in pairs("pinned_refs", "member_key", ordered=True) if p not in excluded],
            excluded_refs=excluded,
            pinned_loras=pairs("pinned_loras", "lora_key"),
            excluded_loras=pairs("excluded_loras", "lora_key"),
            max_ref_images=count("max_ref_images"),
        )

    def as_key(self) -> dict[str, Any]:
        return {
            "user": self.user_ref_count,
            "pr": self.pinned_refs, "xr": self.excluded_refs,
            "pl": self.pinned_loras, "xl": self.excluded_loras,
            "max": self.max_ref_images,
        }


@dataclass
class LoraMatch:
    key: str
    path: str
    weight: float
    trigger: str = ""
    notes: str = ""


@dataclass
class Element:
    """One attached element, as the resolver sees it."""
    asset_id: int
    revision_id: int
    name: str
    kind: str = ""
    instructions: str = ""          # ELEMENT.md source, front matter removed
    media: list[dict[str, Any]] = field(default_factory=list)   # what the element may pick: usable, not checked or unchecked
    members: list[dict[str, Any]] = field(default_factory=list)  # every usable image, in menu order
    pinned: list[dict[str, Any]] = field(default_factory=list)   # the ones the user checked, in their order
    cover_key: Optional[str] = None
    media_id: Optional[int] = None  # the element's own library item (its bundle)
    cover_media_id: Optional[int] = None
    has_loras: bool = False
    loras: list[LoraMatch] = field(default_factory=list)        # matching this tool, not excluded
    lora_elsewhere: bool = False    # has LoRAs, none for this tool
    referenced_vars: frozenset[str] = frozenset()


# --------------------------------------------------------------------------- tool facts

def _max_items(prop: dict[str, Any]) -> int:
    for name in ("x-max-items", "maxItems"):
        value = prop.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            return max(0, value)
    return 0


# A reference-image slot without a declared limit takes this many, as ToolView's picker
# shows it (useToolSchemaFeatures: x-max-items || maxItems || 3).
DEFAULT_REF_SLOTS = 3


def ref_slots(prop: Optional[dict[str, Any]]) -> int:
    """How many images a tool's input_images slot takes (0: no slot)."""
    if not prop:
        return 0
    return _max_items(prop) or DEFAULT_REF_SLOTS


async def tool_info(tool_id: str, task_type: Optional[str] = None) -> ToolInfo:
    """What the resolver needs to know about a tool. Never raises: an unknown tool has no slots."""
    from lora_notes import LORAS_PARAMETER, _fetch_fingerprints, _lora_values
    from model_family import model_family
    from routes.generation import _prompt_pipeline_context

    info = ToolInfo(tool_id=tool_id)
    try:
        model, _vendor, effective_task, schema_props = _prompt_pipeline_context(tool_id, task_type, None)
        info.model_family = model_family(model)
        info.task_type = effective_task or ""
        info.media_kind = "video" if "video" in info.task_type else ("audio" if "audio" in info.task_type else "image")
        refs = schema_props.get("input_images") or {}
        info.max_ref_images = ref_slots(refs)
        from providers.registry import ProviderRegistry
        found = ProviderRegistry.get_instance().get_tool(tool_id)
        if found and LORAS_PARAMETER in schema_props:
            info.lora_values = _lora_values(found[1])
            snapshot = await _fetch_fingerprints(tool_id)
            if snapshot is not None:
                info.lora_fingerprints = dict(snapshot.fingerprints)
    except Exception as exc:  # the plan degrades to "no slots", never fails
        log.warning(f"[elements] No tool facts for {tool_id}: {exc}")
    return info


def _norm(text: Any) -> str:
    return re.sub(r"[\s_-]+", " ", str(text or "")).strip().lower()


def match_loras(entries: list[dict[str, Any]], info: ToolInfo) -> tuple[list[LoraMatch], bool]:
    """The element's LoRAs this tool has: same file (fingerprint) first, else the same name.

    Returns (matches, has_loras_for_other_models).
    """
    from lora_notes import display_name

    by_fingerprint = {fp: value for value, fp in info.lora_fingerprints.items() if fp}
    by_name: dict[str, str] = {}
    for value in info.lora_values:
        by_name.setdefault(_norm(display_name(value)), value)
        by_name.setdefault(_norm(value), value)
    matches: list[LoraMatch] = []
    other_family = False
    for entry in entries:
        family = _norm(entry.get("model_family"))
        if family and info.model_family not in ("unknown", "other") and family != _norm(info.model_family):
            other_family = True
            continue
        path = by_fingerprint.get(entry.get("fingerprint") or "")
        if path is None and entry.get("display_name"):
            path = by_name.get(_norm(entry["display_name"])) or by_name.get(_norm(display_name(entry["display_name"])))
        if path is None:
            other_family = other_family or bool(family)
            continue
        weight = entry.get("default_weight")
        matches.append(LoraMatch(
            key=str(entry.get("key")),
            path=path,
            weight=float(weight) if isinstance(weight, (int, float)) and not isinstance(weight, bool) else 1.0,
            trigger=str(entry.get("trigger") or ""),
            notes=str(entry.get("notes") or ""),
        ))
    return matches, other_family and not matches


# --------------------------------------------------------------------------- loading

async def load_elements(session, specs: list[dict[str, Any]], info: ToolInfo, overrides: Overrides) -> tuple[list[Element], list[str]]:
    """The attached elements at their current versions. Missing ones are skipped with a warning."""
    out: list[Element] = []
    warnings: list[str] = []
    seen: set[int] = set()
    for spec in specs:
        try:
            asset_id = int(spec["asset_id"])
        except (KeyError, TypeError, ValueError):
            continue
        if asset_id in seen:
            continue
        seen.add(asset_id)
        try:
            detail = await element_detail(session, asset_id)
            _asset, _revision, bundle = await element_asset(session, asset_id)
        except ElementError:
            warnings.append("An attached element is no longer in the library.")
            continue
        excluded_refs = {k for a, k in overrides.excluded_refs if a == asset_id}
        pinned_keys = [k for a, k in overrides.pinned_refs if a == asset_id]
        members = [
            m for m in detail["media"]
            if m["status"] == "canonical" and not m["missing"] and m["media_id"] is not None
        ]
        by_key = {m["key"]: m for m in members}
        pinned = [by_key[k] for k in pinned_keys if k in by_key]
        media = [m for m in members if m["key"] not in excluded_refs and m["key"] not in pinned_keys]
        excluded_loras = {k for a, k in overrides.excluded_loras if a == asset_id}
        pinned_loras = {k for a, k in overrides.pinned_loras if a == asset_id}
        entries = [e for e in detail["loras"] if e.get("key") not in excluded_loras and e.get("key") not in pinned_loras]
        loras, elsewhere = match_loras(entries, info)
        source = strip_frontmatter(bundle_instructions(bundle))
        out.append(Element(
            asset_id=asset_id,
            revision_id=detail["revision_id"],
            name=detail["name"],
            kind=detail["kind"],
            instructions=source,
            media=media,
            members=members,
            pinned=pinned,
            cover_key=(detail.get("cover") or {}).get("key"),
            media_id=detail.get("media_id"),
            cover_media_id=(detail.get("cover") or {}).get("media_id"),
            has_loras=bool(detail["loras"]),
            loras=loras,
            lora_elsewhere=elsewhere and not pinned_loras,
            referenced_vars=template.referenced_vars(source),
        ))
    return out, warnings


# --------------------------------------------------------------------------- rendering

def _orientation(parameters: dict[str, Any]) -> Optional[str]:
    try:
        w, h = float(parameters.get("width") or 0), float(parameters.get("height") or 0)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return "landscape" if w > h * 1.05 else ("portrait" if h > w * 1.05 else "square")


def template_context(info: ToolInfo, parameters: dict[str, Any], surface: str, *,
                     lora_available: bool, lora_active: Optional[bool],
                     refs_active: Optional[bool] = None) -> dict[str, Any]:
    ctx: dict[str, Any] = {
        "model_family": info.model_family,
        "task_type": info.task_type,
        "media_kind": info.media_kind,
        "supports_images": info.max_ref_images > 0,
        "max_ref_images": info.max_ref_images,
        "lora_available": lora_available,
        "lora_active": lora_active,
        "refs_active": refs_active,
        "surface": surface,
        "orientation": _orientation(parameters),
    }
    if isinstance(parameters.get("aspect_ratio"), str):
        ctx["aspect_ratio"] = parameters["aspect_ratio"]
    return ctx


def render_for(element: Element, info: ToolInfo, parameters: dict[str, Any], surface: str,
               lora_active: Optional[bool], refs_active: Optional[bool] = None) -> str:
    ctx = template_context(info, parameters, surface, lora_available=bool(element.loras), lora_active=lora_active,
                           refs_active=refs_active)
    return template.render(element.instructions, ctx).text


def _param_key(elements: list[Element], parameters: dict[str, Any]) -> dict[str, Any]:
    """Only the tool parameters some element's instructions ask about."""
    wanted = set().union(*(e.referenced_vars for e in elements)) if elements else set()
    out: dict[str, Any] = {}
    if "aspect_ratio" in wanted and isinstance(parameters.get("aspect_ratio"), str):
        out["aspect_ratio"] = parameters["aspect_ratio"]
    if "orientation" in wanted:
        out["orientation"] = _orientation(parameters)
    return out


# --------------------------------------------------------------------------- planning

def slot_cap(info: ToolInfo, overrides: Overrides) -> int:
    """The images the elements may send: the tool's slots (as ToolView fills them) less the user's own."""
    cap = info.max_ref_images if overrides.max_ref_images is None else min(info.max_ref_images, overrides.max_ref_images)
    return max(0, cap - overrides.user_ref_count)


def pinned_refs(elements: list[Element], cap: int) -> list[dict[str, Any]]:
    """The user's checks that fit, in element order (each element's in the order they were checked)."""
    out: list[dict[str, Any]] = []
    for e in elements:
        for m in e.pinned:
            if len(out) < cap:
                out.append(_ref_out(e, m, pinned=True))
    return out


def needs_judgment(elements: list[Element], remaining: int) -> bool:
    """Whether a model must choose. Structural only: counts and flags, never the prompt's words.

    Any element with more than one image to offer is a choice for the shot, even when all of
    them would fit: the prompt decides which ones help, not the slot count.
    """
    refs = [m for e in elements for m in e.media] if remaining > 0 else []
    if any(m.get("conditional") for m in refs):
        return True
    if len(refs) > remaining:
        return True
    if remaining > 0 and any(len(e.media) > 1 for e in elements):
        return True
    return any(len(e.loras) > 1 for e in elements)


def _ref_out(element: Element, entry: dict[str, Any], reason: str = "", pinned: bool = False) -> dict[str, Any]:
    return {
        "element_asset_id": element.asset_id,
        "member_key": entry["key"],
        "asset_id": entry.get("asset_id"),
        "media_id": entry.get("media_id"),
        "file_hash": entry.get("file_hash"),
        "file_format": entry.get("file_format"),
        "width": entry.get("width"),
        "height": entry.get("height"),
        "title": entry.get("title") or "",
        "reason": reason,
        "pinned": pinned,
    }


def _member_out(entry: dict[str, Any]) -> dict[str, Any]:
    """One of an element's images, as the tool's browser shows it."""
    return {
        "member_key": entry["key"],
        "title": entry.get("title") or "",
        "labels": list(entry.get("labels") or []),
        "usage_hint": entry.get("usage_hint") or "",
        "asset_id": entry.get("asset_id"),
        "media_id": entry.get("media_id"),
        "file_hash": entry.get("file_hash"),
        "file_format": entry.get("file_format"),
        "width": entry.get("width"),
        "height": entry.get("height"),
        "is_cover": bool(entry.get("is_cover")),
    }


def _in_element_order(refs: list[dict[str, Any]], elements: list[Element], guidance: str) -> tuple[list[dict[str, Any]], str]:
    """The refs as Run sends them: element by element, each element's checks before its picks.
    The guidance's {ref:N} follow the images to their new places."""
    rank = {e.asset_id: i for i, e in enumerate(elements)}
    order = sorted(range(len(refs)), key=lambda i: (rank.get(refs[i]["element_asset_id"], len(rank)),
                                                     not refs[i].get("pinned"), i))
    places = {old + 1: new + 1 for new, old in enumerate(order)}
    return [refs[i] for i in order], _retoken(guidance, _REF_TOKEN, places)


def _lora_out(element: Element, lora: LoraMatch, weight: Optional[float] = None, reason: str = "") -> dict[str, Any]:
    return {
        "element_asset_id": element.asset_id,
        "lora_key": lora.key,
        "path": lora.path,
        "weight": round(float(weight if weight is not None else lora.weight), 3),
        "trigger": lora.trigger,
        "reason": reason,
    }


def deterministic_plan(elements: list[Element], remaining: int, *, fallback: bool = False,
                       pinned: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """Refs and LoRAs without a model, after the user's checks (``pinned``).

    Not a fallback: everything fits, so every reference goes on in menu order.
    Fallback: each element's first LoRA, and its main image (the cover, else its first
    reference that isn't one of several alternatives) taken in turns within the budget.
    """
    refs: list[dict[str, Any]] = []
    if remaining > 0:
        if not fallback:
            for e in elements:
                for m in e.media:
                    refs.append(_ref_out(e, m))
            refs = refs[:remaining]
        else:
            queues = []
            for e in elements:
                ordered = sorted(e.media, key=lambda m: (m["key"] != e.cover_key, bool(m.get("conditional"))))
                queues.append([(e, m) for m in ordered[:1]])
            while len(refs) < remaining and any(queues):
                for q in queues:
                    if q and len(refs) < remaining:
                        e, m = q.pop(0)
                        refs.append(_ref_out(e, m))
    loras = [_lora_out(e, e.loras[0]) for e in elements if e.loras]
    ordered, _ = _in_element_order([*(pinned or []), *refs], elements, "")
    return {"selected_refs": ordered, "selected_loras": loras, "resolved_guidance": ""}


_SYSTEM = """You help set up an image or video generation. The user attached elements: reusable \
characters, products, places, styles or brands. Each element has instructions, a menu of reference \
images and sometimes LoRAs (add-on model weights that draw it).

Choose, for the user's prompt:
- references: only the reference images this shot needs. Use each image's description and \
its "use when" note. An image that shows an angle, expression, outfit or setting the prompt doesn't \
call for works against it, so leave it out; most shots need one or two images per element, never \
every image just because there is room. Never choose more than the number of free slots; when elements compete, share \
the slots so each element that matters to the prompt gets its most useful image. If the prompt \
leaves something open (an expression, a pose), prefer a neutral, versatile image.
- loras: which of each element's LoRAs to switch on, and at what weight (default unless the \
instructions say otherwise). At most one per element unless its instructions ask for more.
- guidance: two to four plain sentences for the writer who turns the prompt into the final text: \
what must stay the same, and what each reference image is for (write [image N] for each: the \
images the user already chose come first, numbered as listed, then your references in order). A chosen image or an active LoRA already carries how the \
subject looks: say to point at the image ("the woman in [image 1]") and never to describe the face, \
hair, build or product it shows, since a second description drifts from the image. Spend the words on \
what changes in this shot. Name things as a person would; never write keys, file names or the word LoRA. No lists, no headings.

Reply with JSON only, exactly this shape:
{"references": [{"element": 1, "key": "...", "why": "..."}], "loras": [{"element": 1, "key": "...", "weight": 0.8}], "guidance": "..."}"""


def _describe(m: dict[str, Any], cover_key: Optional[str]) -> list[str]:
    bits = []
    if m.get("title"):
        bits.append(m["title"])
    if m.get("labels"):
        bits.append("labels: " + ", ".join(m["labels"]))
    if m.get("usage_hint"):
        bits.append("use when: " + m["usage_hint"])
    if m["key"] == cover_key:
        bits.append("main image")
    return bits


def build_messages(elements: list[Element], info: ToolInfo, prompt: str, remaining: int,
                   parameters: dict[str, Any], overrides: Overrides,
                   pinned: Optional[list[dict[str, Any]]] = None) -> list[dict[str, Any]]:
    pinned = pinned or []
    parts = [
        f"Model: {info.model_family}. Task: {info.task_type or 'image'}.",
        f"Free reference image slots: {remaining}.",
        "",
        "Prompt:",
        prompt.strip() or "(empty)",
    ]
    if pinned:
        names = {e.asset_id: e for e in elements}
        parts += ["", "Images the user already chose (they go out with the run; don't choose them again):"]
        for n, r in enumerate(pinned, 1):
            e = names[r["element_asset_id"]]
            entry = next(m for m in e.pinned if m["key"] == r["member_key"])
            parts.append("; ".join([f"- [image {n}] {e.name}"] + _describe(entry, e.cover_key)))
    for n, e in enumerate(elements, 1):
        parts += ["", f"## Element {n}: {e.name}" + (f" ({e.kind})" if e.kind else "")]
        rendered = render_for(e, info, parameters, "resolver", None).strip()
        if rendered:
            parts += ["Instructions:", rendered]
        if e.media and remaining > 0:
            parts.append("Reference images:")
            for m in e.media:
                parts.append("; ".join([f'- key "{m["key"]}"'] + _describe(m, e.cover_key)))
        if e.loras:
            parts.append("LoRAs:")
            for lo in e.loras:
                bits = [f'- key "{lo.key}"', f"default weight {lo.weight:g}"]
                if lo.trigger:
                    bits.append(f'trigger word "{lo.trigger}"')
                if lo.notes:
                    bits.append(lo.notes)
                parts.append("; ".join(bits))
    return [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": "\n".join(parts)}]


def _json_object(text: str) -> Optional[dict[str, Any]]:
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _element_for(raw: Any, elements: list[Element]) -> Optional[Element]:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    if 1 <= n <= len(elements):
        return elements[n - 1]
    return next((e for e in elements if e.asset_id == n), None)


_MODEL_IMAGE = re.compile(r"\[image\s*(\d+)\]", re.I)
_REF_TOKEN = re.compile(r"\{ref:(\d+)\}")


def _retoken(text: str, pattern: re.Pattern, places: dict[int, int]) -> str:
    """Image references in guidance re-pointed: `places` maps an image's old place to its place in
    selected_refs (1-based), written {ref:N} for ToolView to number as the images are placed."""
    def sub(m: re.Match) -> str:
        place = places.get(int(m.group(1)))
        return f"{{ref:{place}}}" if place else "a reference image"
    return pattern.sub(sub, text)


def parse_reply(text: str, elements: list[Element], remaining: int,
                pinned: Optional[list[dict[str, Any]]] = None) -> tuple[Optional[dict[str, Any]], list[str]]:
    """The model's plan, kept to what exists and what fits. None when nothing usable came back.

    The model numbers the user's checks (``pinned``) first, then its own references."""
    data = _json_object(text)
    if data is None:
        return None, []
    pinned = list(pinned or [])
    warnings: list[str] = []
    refs: list[dict[str, Any]] = list(pinned)
    seen: set[tuple[int, str]] = {(r["element_asset_id"], r["member_key"]) for r in pinned}
    places: dict[int, int] = {n: n for n in range(1, len(pinned) + 1)}   # the model's numbering -> place in refs
    dropped = 0
    for n, item in enumerate(data.get("references") or [], len(pinned) + 1):
        if not isinstance(item, dict):
            continue
        e = _element_for(item.get("element"), elements)
        key = str(item.get("key") or "")
        entry = next((m for m in e.media if m["key"] == key), None) if e else None
        if entry is None:
            dropped += 1
            continue
        if (e.asset_id, key) in seen:
            place = next((i for i, r in enumerate(refs, 1) if (r["element_asset_id"], r["member_key"]) == (e.asset_id, key)), None)
            if place:
                places[n] = place
            continue
        seen.add((e.asset_id, key))
        refs.append(_ref_out(e, entry, str(item.get("why") or "")[:_MAX_REASON]))
        places[n] = len(refs)
    if dropped:
        log.info(f"[elements] resolver named {dropped} reference(s) that don't exist; dropped")
    refs = refs[:len(pinned) + remaining]
    loras: list[dict[str, Any]] = []
    lseen: set[tuple[int, str]] = set()
    for item in data.get("loras") or []:
        if not isinstance(item, dict):
            continue
        e = _element_for(item.get("element"), elements)
        key = str(item.get("key") or "")
        lora = next((lo for lo in e.loras if lo.key == key), None) if e else None
        if lora is None or (e.asset_id, key) in lseen:
            continue
        lseen.add((e.asset_id, key))
        weight = item.get("weight")
        if not isinstance(weight, (int, float)) or isinstance(weight, bool) or not (-4.0 <= weight <= 4.0):
            weight = lora.weight
        loras.append(_lora_out(e, lora, weight))
    guidance = data.get("guidance")
    guidance = guidance.strip() if isinstance(guidance, str) else ""
    guidance = _retoken(guidance, _MODEL_IMAGE, {n: p for n, p in places.items() if p <= len(refs)})
    if len(refs) == len(pinned) and not loras and not guidance:
        return None, warnings
    refs, guidance = _in_element_order(refs, elements, guidance)
    return {"selected_refs": refs, "selected_loras": loras, "resolved_guidance": guidance}, warnings


async def default_ask_model(messages: list[dict[str, Any]], project_id: Optional[int]) -> str:
    """The chat model Fluent and Enhance use for background work, without reasoning."""
    from llm import llm_complete_text
    from llm_correlation import llm_correlation_context
    from llm_resolver import get_effective_llm_config

    cfg = await get_effective_llm_config("tool_assistant", project_id)
    with llm_correlation_context("element-resolver"):
        return await llm_complete_text(config=cfg, messages=messages, max_tokens=2500, temperature=0.2,
                                       enable_thinking=False, retry_reasoning=False)


async def model_fingerprint(project_id: Optional[int]) -> Optional[str]:
    try:
        from llm_resolver import get_effective_llm_config
        cfg = await get_effective_llm_config("tool_assistant", project_id)
        return cfg.get_model() if cfg is not None else None
    except Exception:
        return None


# --------------------------------------------------------------------------- the store

_memory: dict[tuple[str, str], dict[str, Any]] = {}   # by (_scope, key)
_MEMORY_LIMIT = 256
_inflight: dict[tuple[str, str], asyncio.Future] = {}


def store_for(profile_id: Optional[str]) -> ProgramStore:
    import app_dirs
    from core.profile_context import get_current_profile
    return ProgramStore(app_dirs.get_profile_dir(profile_id or get_current_profile()) / "element_resolutions")


def _scope(session, profile_id: Optional[str]) -> str:
    """Whose plans these are: media and asset ids mean something only in one profile's library."""
    try:
        from core.profile_context import get_current_profile
        profile = profile_id or get_current_profile()
    except Exception:
        profile = profile_id
    bind = getattr(session, "bind", None)
    return f"{profile or ''}|{getattr(bind, 'url', '') or ''}"


def _rehydrate(plan: dict[str, Any], elements: list[Element], remaining: int, cap: Optional[int] = None) -> dict[str, Any]:
    """A stored plan's choices (by element and member key) bound to the menus as loaded now: a
    linked image follows its asset's current revision, and a choice gone from the menu (removed,
    or checked or unchecked since) is dropped with its guidance reference. The user's checks
    bind to the images they checked."""
    by_id = {e.asset_id: e for e in elements}
    cap = remaining if cap is None else cap
    refs: list[dict[str, Any]] = []
    places: dict[int, int] = {}
    picks = 0
    for n, r in enumerate(plan.get("selected_refs") or [], 1):
        e = by_id.get(r.get("element_asset_id"))
        pinned = bool(r.get("pinned"))
        menu = (e.pinned if pinned else e.media) if e else []
        entry = next((m for m in menu if m["key"] == r.get("member_key")), None)
        if entry is None or len(refs) >= cap or (not pinned and picks >= remaining):
            continue
        refs.append(_ref_out(e, entry, str(r.get("reason") or ""), pinned=pinned))
        picks += 0 if pinned else 1
        places[n] = len(refs)
    loras: list[dict[str, Any]] = []
    for lo in plan.get("selected_loras") or []:
        e = by_id.get(lo.get("element_asset_id"))
        match = next((x for x in e.loras if x.key == lo.get("lora_key")), None) if e else None
        if match is not None:
            loras.append(_lora_out(e, match, lo.get("weight")))
    guidance = _retoken(str(plan.get("resolved_guidance") or ""), _REF_TOKEN, places)
    return {"selected_refs": refs, "selected_loras": loras, "resolved_guidance": guidance}


def _remember(key: tuple[str, str], entry: dict[str, Any]) -> None:
    _memory[key] = entry
    while len(_memory) > _MEMORY_LIMIT:
        _memory.pop(next(iter(_memory)))


def _cached(store: Optional[ProgramStore], key: str, scope: str) -> Optional[dict[str, Any]]:
    if (scope, key) in _memory:
        return _memory[(scope, key)]
    entry = store.get(key) if store is not None else None
    if entry is not None:
        _remember((scope, key), entry)
    return entry


# --------------------------------------------------------------------------- resolve

def _finish(plan: dict[str, Any], elements: list[Element], info: ToolInfo, parameters: dict[str, Any],
            overrides: Overrides, warnings: list[str], enhance_enabled: bool) -> dict[str, Any]:
    """Stage two: each element's instructions rendered with its LoRA's and images' actual state, per surface."""
    active = {lo["element_asset_id"] for lo in plan["selected_loras"]} | {a for a, _k in overrides.pinned_loras}
    with_refs = {r["element_asset_id"] for r in plan["selected_refs"]}
    out_elements = []
    for e in elements:
        rendered = {s: render_for(e, info, parameters, s, e.asset_id in active, e.asset_id in with_refs)
                    for s in SURFACES}
        out_elements.append({
            "asset_id": e.asset_id, "revision_id": e.revision_id, "name": e.name, "kind": e.kind,
            "media_id": e.media_id,
            "cover_media_id": e.cover_media_id,
            "instructions": rendered,
            # Every image the element has, for the tool's browser; selected_refs says which go out.
            "members": [_member_out(m) for m in e.members],
            "lora_elsewhere": e.lora_elsewhere,
            # Acts only through the prompt: no images and no LoRAs at all.
            "prompt_only": not e.members and not e.has_loras,
        })
        if e.lora_elsewhere:
            warnings.append(f"{e.name}'s LoRA is for another model.")
        if not enhance_enabled and not e.media and not e.loras and rendered["enhance"].strip():
            warnings.append(f"{e.name} works through the prompt: turn on Enhance to use it.")
    guidance = plan.get("resolved_guidance") or ""
    return {**plan, "resolved_guidance": guidance, "elements": out_elements, "warnings": warnings}


async def _with_paths(session, result: dict[str, Any]) -> dict[str, Any]:
    """Each chosen reference's file, as a tool slot takes it."""
    from sqlalchemy import select

    from database import MediaItem

    ids = [r["media_id"] for r in result["selected_refs"] if r.get("media_id")]
    if not ids:
        return result
    rows = {m.id: m for m in await session.scalars(select(MediaItem).where(MediaItem.id.in_(ids)))}
    refs = []
    for r in result["selected_refs"]:
        media = rows.get(r.get("media_id"))
        if media is None:
            continue
        refs.append({**r, "file_path": media.file_path, "file_hash": media.file_hash,
                     "width": media.width, "height": media.height})
    return {**result, "selected_refs": refs}


async def resolve(
    session,
    *,
    elements: list[dict[str, Any]],
    tool_id: str,
    prompt: str,
    parameters: Optional[dict[str, Any]] = None,
    task_type: Optional[str] = None,
    enhance_enabled: bool = True,
    overrides: Optional[dict[str, Any]] = None,
    project_id: Optional[int] = None,
    profile_id: Optional[str] = None,
    info: Optional[ToolInfo] = None,
    ask_model: Optional[AskModel] = None,
    store: Optional[ProgramStore] = None,
    use_store: bool = True,
    timeout: float = LLM_TIMEOUT_SECONDS,
    scope_key: Optional[str] = None,
) -> dict[str, Any]:
    """The resolution plan. Never raises for model trouble: that is a fallback plan."""
    from prompt_programs import session as fluent_session

    cleaned_scope = fluent_session.normalize_scope_key(scope_key)
    initial_gen: Optional[tuple[int, int]] = None
    initial_sid: Optional[str] = None
    if cleaned_scope:
        initial_gen = fluent_session.scope_generation(cleaned_scope, profile_id=profile_id)
        initial_sid = await fluent_session.live_session_id(
            cleaned_scope, profile_id=profile_id, create=False,
        )

    parameters = parameters or {}
    ov = Overrides.parse(overrides)
    info = info or await tool_info(tool_id, task_type)
    loaded, warnings = await load_elements(session, elements, info, ov)
    cap = slot_cap(info, ov)
    pinned = pinned_refs(loaded, cap)
    remaining = max(0, cap - len(pinned))

    base_key = {
        "v": RESOLVER_VERSION,
        "elements": [(e.asset_id, e.revision_id) for e in loaded],
        "tool": (tool_id, info.model_family, info.task_type, cap, remaining,
                 sorted(lo.path for e in loaded for lo in e.loras)),
        "overrides": ov.as_key(),
        "params": _param_key(loaded, parameters),
    }

    if not loaded or not needs_judgment(loaded, remaining):
        plan = deterministic_plan(loaded, remaining, pinned=pinned)
        result = _finish(plan, loaded, info, parameters, ov, warnings, enhance_enabled)
        return await _with_paths(session, {**result, "mode": "deterministic", "key": program_key(base_key)})

    effective_use_store = use_store and not cleaned_scope
    model = await model_fingerprint(project_id) if ask_model is None else "injected"
    key = program_key({**base_key, "prompt": " ".join((prompt or "").split()), "model": model})
    if effective_use_store and store is None:
        try:
            store = store_for(profile_id)
        except Exception:
            store = None
    scope = _scope(session, profile_id)
    hit = _cached(store if effective_use_store else None, key, scope) if effective_use_store else None
    if hit is not None:
        hit = _rehydrate(hit, loaded, remaining, cap)
        result = _finish(hit, loaded, info, parameters, ov, list(warnings), enhance_enabled)
        return await _with_paths(session, {**result, "mode": "cached", "key": key})

    sid: Optional[str] = None
    if cleaned_scope:
        current_sid = await fluent_session.live_session_id(
            cleaned_scope, profile_id=profile_id, create=False,
        )
        current_gen = fluent_session.scope_generation(cleaned_scope, profile_id=profile_id)
        rolled_over = (
            fluent_session.is_ending(cleaned_scope, profile_id=profile_id)
            or current_gen != initial_gen
            or bool(initial_sid and initial_sid.startswith("chat:") and current_sid != initial_sid)
        )
        if rolled_over:
            plan = deterministic_plan(loaded, remaining, fallback=True, pinned=pinned)
            warnings = [*warnings, "Picked each element's main image; the assistant wasn't available."]
            result = _finish(plan, loaded, info, parameters, ov, warnings, enhance_enabled)
            return await _with_paths(session, {**result, "mode": "fallback", "key": key})
        if ask_model is None:
            sid = await fluent_session.live_session_id(
                cleaned_scope, profile_id=profile_id, project_id=project_id, create=True,
            )
            post_gen = fluent_session.scope_generation(cleaned_scope, profile_id=profile_id)
            post_sid = await fluent_session.live_session_id(
                cleaned_scope, profile_id=profile_id, create=False,
            )
            if post_gen != initial_gen or post_sid != sid or not sid.startswith(("chat:", "mem:")):
                plan = deterministic_plan(loaded, remaining, fallback=True, pinned=pinned)
                warnings = [*warnings, "Picked each element's main image; the assistant wasn't available."]
                result = _finish(plan, loaded, info, parameters, ov, warnings, enhance_enabled)
                return await _with_paths(session, {**result, "mode": "fallback", "key": key})
        else:
            sid = current_sid

    # One model call per key within the live Fluent session: a debounced re-resolve and Run's wait
    # share it, while a new session after rollover runs its own turn instead of awaiting the old one.
    flight_scope = f"{scope}|{cleaned_scope}|{sid}" if cleaned_scope else scope
    flight = (flight_scope, key)
    pending = _inflight.get(flight)
    if pending is None:
        pending = asyncio.ensure_future(_judge(loaded, info, prompt, remaining, parameters, ov, project_id,
                                               ask_model, timeout, pinned,
                                               scope_key=cleaned_scope, profile_id=profile_id,
                                               session_id=sid))
        _inflight[flight] = pending
        pending.add_done_callback(lambda _f, k=flight: _inflight.pop(k, None))
    plan, judged = await asyncio.shield(pending)
    if judged:
        if effective_use_store:
            _remember((scope, key), plan)
            if store is not None:
                try:
                    store.put(key, plan)
                except OSError as exc:
                    log.warning(f"[elements] Could not store a resolution: {exc}")
        mode = "resolved"
    else:
        mode = "fallback"
        warnings = [*warnings, "Picked each element's main image; the assistant wasn't available."]
    result = _finish(plan, loaded, info, parameters, ov, warnings, enhance_enabled)
    return await _with_paths(session, {**result, "mode": mode, "key": key})


async def _judge(elements: list[Element], info: ToolInfo, prompt: str, remaining: int,
                 parameters: dict[str, Any], ov: Overrides, project_id: Optional[int],
                 ask_model: Optional[AskModel], timeout: float,
                 pinned: Optional[list[dict[str, Any]]] = None, *,
                 scope_key: Optional[str] = None, profile_id: Optional[str] = None,
                 session_id: Optional[str] = None) -> tuple[dict[str, Any], bool]:
    messages = build_messages(elements, info, prompt, remaining, parameters, ov, pinned)
    try:
        if ask_model is not None:
            reply = await asyncio.wait_for(ask_model(messages), timeout)
        elif scope_key:
            from prompt_programs import session as fluent_session
            deadline = time.monotonic() + timeout
            if session_id:
                sid = session_id
            else:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise asyncio.TimeoutError()
                sid = await asyncio.wait_for(
                    fluent_session.live_session_id(
                        scope_key, profile_id=profile_id, project_id=project_id, create=True,
                    ),
                    left,
                )
            if not sid:
                return deterministic_plan(elements, remaining, fallback=True, pinned=pinned), False
            left = deadline - time.monotonic()
            if left <= 0:
                raise asyncio.TimeoutError()
            label = f"Resolve elements ({len(elements)})"
            with fluent_session.trace_call("element_resolve", label):
                reply = await fluent_session.ask_parent(
                    scope_key, messages, profile_id=profile_id, project_id=project_id,
                    timeout=left, expected_session_id=sid,
                )
        else:
            reply = await asyncio.wait_for(default_ask_model(messages, project_id), timeout)
        plan, _w = parse_reply(reply, elements, remaining, pinned)
        if plan is not None:
            return plan, True
        log.warning(f"[elements] resolver reply wasn't usable; using the main images: {(reply or '')[:200]!r}")
    except asyncio.TimeoutError:
        log.warning("[elements] resolver timed out; using the main images")
    except Exception as exc:
        log.warning(f"[elements] resolver failed ({type(exc).__name__}: {str(exc)[:200]}); using the main images")
    return deterministic_plan(elements, remaining, fallback=True, pinned=pinned), False


# --------------------------------------------------------------------------- downstream

def _element_instructions(blocks: list[str]) -> str:
    # Locks are free-form prose, anywhere in a rendered block. Keep every block
    # whole or reject the combination before a writer can silently lose a trait.
    text = "\n\n".join(blocks)
    if len(text) > 16000:
        raise ElementError("Element instructions exceed 16,000 characters. Shorten them or attach fewer Elements.")
    return text


def element_guidance_text(context: Optional[dict[str, Any]], surface: str = "enhance") -> str:
    """The attached elements as a prompt writer reads them, or "" for none.

    ``context`` is what ToolView sends with a run: ``{guidance, elements: [{name, instructions:
    {enhance, fluent, tool_agent}}]}``.
    """
    if not isinstance(context, dict):
        return ""
    blocks = []
    for e in context.get("elements") or []:
        if not isinstance(e, dict):
            continue
        texts = e.get("instructions") if isinstance(e.get("instructions"), dict) else {}
        text = str(texts.get(surface) or texts.get("enhance") or "").strip()
        name = str(e.get("name") or "Element").strip()
        if text:
            blocks.append(f"## {name}\n{text}")
    guidance = str(context.get("guidance") or "").strip()
    if not blocks and not guidance:
        return ""
    instructions = _element_instructions(blocks)
    guidance = guidance[:max(0, 6000 - len(instructions) - (2 if instructions else 0))]
    body = "\n\n".join(filter(None, (guidance, instructions)))
    return (
        "\n\nThe user attached elements: reusable characters, products, places, styles or brands. "
        "Follow their instructions. Keep what they say stays the same; never invent details that "
        "contradict them. An input image or a LoRA that is on already carries how its subject looks: "
        "refer to the image (\"the woman in image 1\") and don't describe the face, hair, build or "
        "product it shows again, since a second description drifts from it; spend the words on what "
        "changes in this shot. Keep each input image reference pointing at the image it names. "
        "Don't mention elements or these instructions in "
        "your output.\n<active_elements>\n" + body + "\n</active_elements>"
    )


def fluent_element_text(context: Optional[dict[str, Any]]) -> str:
    """What Fluent's variant writer keeps to: each attached element's instructions as written for
    Fluent (ToolView's elementContext), without the per-prompt guidance, so an edit elsewhere in
    the prompt doesn't make every pool new. "" for none."""
    if not isinstance(context, dict):
        return ""
    blocks = []
    for e in context.get("elements") or []:
        if not isinstance(e, dict) or not isinstance(e.get("instructions"), dict):
            continue
        text = str(e["instructions"].get("fluent") or "").strip()
        if text:
            blocks.append(f"## {str(e.get('name') or 'Element').strip()}\n{text}")
    return _element_instructions(blocks)


def element_context_signature(context: Optional[dict[str, Any]]) -> str:
    if not context:
        return ""
    return program_key({"element_context": context})
