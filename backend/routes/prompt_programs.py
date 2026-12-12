"""Prompt programs: prepare a prompt into a program, and preview a run of it."""

from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from core.logging import get_logger
from core.profile_context import get_current_profile

log = get_logger(__name__)

router = APIRouter(prefix="/api/prompt-programs", tags=["prompt-programs"])

# What a slot and a choice say to the editor (the program text itself stays server-side unless asked for).
_SLOT_KEYS = ("id", "n", "kind", "label", "words", "span", "line", "stated", "degraded", "state", "one", "mode", "kind_of")
_CHOICE_KEYS = ("id", "kind", "label", "options", "slot")


class PrepareRequest(BaseModel):
    tool_id: str
    prompt: str
    # The generation's parameters (inputs, size): structured prompt formats aren't prepared.
    parameters: Dict[str, Any] = Field(default_factory=dict)
    task_type: Optional[str] = None
    project_id: Optional[int] = None
    include_program: bool = False
    # cache_only: what is ready now, starting no background reading. Prepare never waits on
    # a model either way.
    cache_only: bool = False
    # force: read the prompt's slots again, even those already read.
    force: bool = False
    # retry: Try again on parts that stand as their words because their reading or their
    # variants failed: read those again and write their variants again at once; the rest keep
    # what they have.
    retry: bool = False
    # The program the cards are showing. Options and pools work on it even while a newer
    # version of the prompt is being prepared, and a prepare keeps its readings for the parts
    # the new version still has.
    key: Optional[str] = None
    # What the user chose in the chooser, per choice (prompt_programs.choices). Preparing reads
    # only each slot's `mode` (Add Detail or Add Variety); the pools and draws read the rest.
    choices: Dict[str, Any] = Field(default_factory=dict)
    # The elements attached on the tool ({elements: [{name, instructions: {fluent}}]}): the variant
    # writer keeps to what they fix (elements.resolver.fluent_element_text).
    element_context: Optional[Dict[str, Any]] = None
    # Continuous 0.0-1.0 Fluent variety dial (quantized into coarse pool write buckets; exact float used at draw time).
    variety: Optional[float] = None
    # Tab's Fluent session scope key (separate from tool_screen chat).
    scope_key: Optional[str] = Field(default=None, max_length=256)
    # Number of attached input images on the tab (triggers parent input-role classification when > 0).
    input_image_count: Optional[int] = Field(default=None, ge=0)
    # Editor signal when accepting a cache-only replacement prompt (slotless/cached/unsupported)
    # so obsolete in-flight reads for the previous prompt are canceled without starting new work.
    cancel_obsolete: bool = False


class PreviewRequest(PrepareRequest):
    seed: Optional[int] = None


def program_http_error(e: Exception, failed: str = "program_failed") -> Optional[HTTPException]:
    """The HTTP error for a prepare or option-writing failure, or None for a real bug (left
    to the app's handler). The chat model failing to answer, or answering with a reading
    that can't be used, is a 424 the client offers Try again or Direct for, never a 500
    with a crash report."""
    from llm_resolver import LLMNotConfiguredError, LLMUnavailableError
    from prompt_programs.program import ProgramError, model_failure
    from prompt_programs.reader import ReaderFailed

    from elements.bundle import ElementError

    if isinstance(e, ElementError):
        return HTTPException(status_code=422, detail={"code": failed, "message": str(e)})
    if isinstance(e, ReaderFailed):
        return HTTPException(status_code=424, detail={"code": e.code, "message": str(e)})
    e = model_failure(e) or e
    if isinstance(e, ProgramError):
        return HTTPException(status_code=422, detail={"code": getattr(e, "code", failed), "message": str(e)})
    if isinstance(e, LLMUnavailableError):  # its code says which: not set up, no balance, unreachable
        code = "llm_not_configured" if isinstance(e, LLMNotConfiguredError) else (e.code or "llm_unavailable")
        return HTTPException(status_code=424, detail={"code": code, "message": str(e)})
    return None


async def _prepare(req: PrepareRequest) -> Optional[Dict[str, Any]]:
    from prompt_programs import slots
    from elements.resolver import fluent_element_text
    from prompt_programs.choices import modes
    from routes.generation import prompt_enhance_context
    from routes.prompt_enhancement import _EDIT_MODES

    ctx = prompt_enhance_context(
        req.parameters,
        req.tool_id,
        req.task_type,
        None,
        input_image_count=req.input_image_count,
    )
    img_count = int((ctx.get("enhance") or {}).get("input_image_count") or 0)
    if not ctx["program_supported"]:
        if req.scope_key and (not req.cache_only or req.cancel_obsolete):
            slots.cancel_scope(req.scope_key, profile_id=get_current_profile())
        if (
            req.scope_key
            and not req.cache_only
            and img_count > 0
            and ctx["mode"] in _EDIT_MODES
            and (req.prompt or "").strip()
        ):
            await slots._schedule_input_roles(
                req.scope_key,
                req.prompt,
                img_count,
                profile_id=get_current_profile(),
                project_id=req.project_id,
            )
        return {"unsupported": ctx["mode"]}
    try:
        return await slots.prepare(req.prompt, profile_id=get_current_profile(), project_id=req.project_id,
                                   start=not req.cache_only, force=req.force, shown=req.key,
                                   modes=modes(req.choices), elements=fluent_element_text(req.element_context),
                                   variety=req.variety, scope_key=req.scope_key,
                                   input_image_count=img_count,
                                   cancel_obsolete=bool(req.cancel_obsolete))
    except Exception as e:
        http = program_http_error(e)
        if http is None:
            raise
        raise http from None


def public(entry: Dict[str, Any], prompt: str) -> Dict[str, Any]:
    """A prepared prompt as the editor reads it: its slots (spans in the prompt as typed, each
    with its state: reading, writing, ready or as_written), one choice per slot and per user
    list (stimma-plans VARIANTS_IMPL.md section 4)."""
    from prompt_programs.fluent import _writer, slot_state
    from prompt_programs.seeding import _people_like
    from prompt_programs.slots import raw_spans
    writer = _writer(get_current_profile())
    slots = []
    for s, raw in zip(entry.get("slots") or [], raw_spans(prompt, entry)):
        out = {k: s[k] for k in _SLOT_KEYS if k in s}
        out["span"], out["line"] = (list(raw[0]), raw[1]) if raw else (None, None)
        out["state"] = slot_state(entry, s, writer)
        if _people_like(s.get("kind")):   # a person's age, gender and descent can be picked
            out["people"] = True
        slots.append(out)
    # Which part of the program the editor showed each one is (slots.prepare's `was`): the
    # editor moves what was chosen, and the options it shows, over to the part's id here.
    was = entry.get("was") or {}
    ids = was.get("ids") or {}
    edited = was.get("edited") or {}
    for out in slots:
        if out["id"] in ids:
            out["was"] = ids[out["id"]]
        elif out["id"] in edited:   # the same slot with its words edited: picks that aren't words follow
            out["edited"] = edited[out["id"]]
    choices = []
    for c in entry.get("choices") or []:
        out = {k: c[k] for k in _CHOICE_KEYS if k in c}
        if c.get("source") == "list":
            out.update(source="list", line=c.get("line"))
        if c["id"] in ids:
            out["was"] = ids[c["id"]]
        choices.append(out)
    replay_key = entry.get("replay_key")
    return {"key": entry.get("key"), "slots": slots, "choices": choices,
            "reading": bool(entry.get("reading")), "working": bool(entry.get("working")),
            **({"replay_key": replay_key} if replay_key and replay_key != entry.get("key") else {}),
            **({"from": was["from"]} if was.get("from") else {})}


@router.post("/prepare")
async def prepare(req: PrepareRequest) -> Dict[str, Any]:
    entry = await _prepare(req)
    if entry.get("unsupported"):  # structured formats are still enhanced per image
        return {"key": None, "unsupported": entry["unsupported"]}
    if entry.get("rolled_over"):
        return {"key": None, "rolled_over": True}
    if not entry.get("key"):   # nothing in the prompt varies
        return {"key": None, "slots": [], "choices": []}
    # Readings and seeds that land start their pools (slots._settle); a slot whose pool isn't
    # written yet stands as its words.
    if req.retry and not req.cache_only:
        from prompt_programs import program as prep
        prep.on_prepared(entry, project_id=req.project_id, profile_id=get_current_profile(), retry=True)
        # What is read again now stands as being read: answer with that.
        entry = await _prepare(req.model_copy(update={"cache_only": True, "retry": False}))
    out = public(entry, req.prompt)
    from prompt_programs.events import watch
    watch(entry, get_current_profile())
    if req.include_program:   # the dev dialog: what each part was read as, its seeds, and one draw
        from prompt_programs.program import realize
        out["readings"] = entry.get("readings")
        out["seeds"] = entry.get("seeds")
        try:
            out["example"] = realize(entry, seed=0, profile_id=get_current_profile(), project_id=req.project_id,
                                     variety=req.variety).prompt
        except Exception as e:
            out["example"] = f"(couldn't draw: {e})"
    return out


class OptionsRequest(PrepareRequest):
    # The slot to write more variants for (More like these). What the user chose (`choices`)
    # steers the batch: their picked seeds.
    choice_id: str


async def _shown(req: PrepareRequest) -> Optional[Dict[str, Any]]:
    """The prompt the cards are showing: the one in the request as it stands now, else (the
    prompt moved on since the cards were made) the entry stored under req.key — never crossing
    Fluent tab scopes or ended sessions."""
    from prompt_programs import session as fluent_session
    profile_id = get_current_profile()
    cleaned_scope = fluent_session.normalize_scope_key(req.scope_key)
    initial_epoch = fluent_session.scope_epoch(cleaned_scope, profile_id=profile_id) if cleaned_scope else None
    initial_sid = (
        await fluent_session.live_session_id(cleaned_scope, profile_id=profile_id, create=False)
        if cleaned_scope
        else None
    )
    entry = await _prepare(req.model_copy(update={"cache_only": True}))
    live_sid: Optional[str] = None
    if cleaned_scope:
        live_sid = await fluent_session.live_session_id(cleaned_scope, profile_id=profile_id, create=False)
        live_epoch = fluent_session.scope_epoch(cleaned_scope, profile_id=profile_id)
        if live_epoch != initial_epoch or (
            initial_sid and initial_sid.startswith("chat:") and live_sid != initial_sid
        ):
            return None
        if entry.get("session_id") and entry.get("session_id") != live_sid:
            return None
    if req.key and entry.get("key") != req.key:
        from prompt_programs.program import store_for
        stored = store_for(profile_id).get(req.key)
        if stored:
            if cleaned_scope:
                stored_scope = fluent_session.normalize_scope_key(stored.get("scope_key"))
                stored_sid = stored.get("session_id")
                if stored_scope == cleaned_scope and stored_sid and stored_sid == live_sid:
                    return stored
            elif not stored.get("scope_key"):
                return stored
    return entry if entry.get("key") or entry.get("unsupported") else None


@router.post("/options")
async def options(req: OptionsRequest) -> Dict[str, Any]:
    """More like these: one more batch of variants for a slot, awaited; the new ones."""
    from prompt_programs.choices import expand
    from prompt_programs.fluent import more_like_these
    entry = await _shown(req)
    if entry is None or entry.get("unsupported"):
        raise HTTPException(status_code=404, detail={"code": "not_prepared", "message": "This prompt isn't prepared yet."})
    _, _, chosen = expand(entry, req.choices)
    try:
        out = await more_like_these(entry, req.choice_id, profile_id=get_current_profile(), project_id=req.project_id,
                                    chosen=chosen)
    except Exception as e:
        http = program_http_error(e, failed="options_failed")
        if http is None:
            raise
        raise http from None
    return {"options": out}


@router.post("/pools")
async def pools(req: PreviewRequest) -> Dict[str, Any]:
    """What each slot's picker shows: its state, its variants with their seeds and use counts,
    the user's own, the choice as read, and for a person the descent and gender pickers
    (VARIANTS_IMPL.md section 4). Starts the writes it needs; never waits on a model."""
    from prompt_programs.choices import expand
    from prompt_programs.fluent import attach_writer, pool_view
    entry = await _shown(req)
    if entry is None or entry.get("unsupported"):
        return {"choices": {}, "more": []}
    from prompt_programs.events import watch
    attach_writer(entry, get_current_profile())
    watch(entry, get_current_profile())
    _, _, chosen = expand(entry, req.choices)
    return pool_view(entry, chosen, profile_id=get_current_profile(), project_id=req.project_id)


class RemoveVariantRequest(PrepareRequest):
    # The slot, and the variant to remove (or restore) from its pool.
    choice_id: str
    text: str = Field(min_length=1, max_length=4000)
    # Optional pool key fallback (from a draw record) when the slot's current entry moved on.
    pool_key: Optional[str] = Field(default=None, max_length=128)


async def _variant_pools_for(req: RemoveVariantRequest) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Resolve the pool key(s) for a remove/unremove request: the slot's pool and stand-in
    (omitted while age classification is pending), plus any valid fallback `pool_key` from a
    draw record. When scoped to a Fluent tab session, never mutate pools after the session
    ends or rolls over — even when `req.pool_key` is supplied."""
    from prompt_programs import session as fluent_session
    from prompt_programs.program import store_for as program_store_for
    from prompt_programs.seeding import age_pending
    from prompt_programs.store import valid_key

    profile_id = get_current_profile()
    cleaned_scope = fluent_session.normalize_scope_key(req.scope_key)
    initial_epoch = fluent_session.scope_epoch(cleaned_scope, profile_id=profile_id) if cleaned_scope else None
    initial_sid = (
        await fluent_session.live_session_id(cleaned_scope, profile_id=profile_id, create=False)
        if cleaned_scope
        else None
    )
    entry = await _shown(req)
    if cleaned_scope:
        live_sid = await fluent_session.live_session_id(cleaned_scope, profile_id=profile_id, create=False)
        live_epoch = fluent_session.scope_epoch(cleaned_scope, profile_id=profile_id)
        stale = (
            live_epoch != initial_epoch
            or live_sid != initial_sid
            or not live_sid.startswith(("chat:", "mem:"))
            or entry is None
        )
        if not stale and req.key and entry.get("key") != req.key:
            stored = program_store_for(profile_id).get(req.key)
            if stored is not None:
                stored_scope = fluent_session.normalize_scope_key(stored.get("scope_key"))
                if stored_scope != cleaned_scope or stored.get("session_id") != live_sid:
                    stale = True
        if stale:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_prepared", "message": "That part of the prompt isn't there any more."},
            )
    s = next((x for x in (entry or {}).get("slots") or [] if x.get("id") == req.choice_id), None)
    pending_age = bool(entry and s and age_pending(entry, req.choice_id))
    raw: List[Optional[str]] = (
        []
        if pending_age
        else [s.get("pool") if s else None, s.get("stand_in") if s else None]
    )
    if req.pool_key and valid_key(req.pool_key):
        raw.append(req.pool_key)
    pools = list(dict.fromkeys(str(k) for k in raw if k))
    if not pools:
        raise HTTPException(status_code=404, detail={"code": "not_prepared", "message": "That part of the prompt isn't there any more."})
    return entry, pools


@router.post("/remove-variant")
async def remove_variant(req: RemoveVariantRequest) -> Dict[str, Any]:
    """Remove one variant from a slot's pool for good: it is never drawn or listed again, and a
    later batch that writes the same text doesn't bring it back."""
    from prompt_programs.events import prompt_changed
    from prompt_programs.variant_pools import store_for
    entry, pools = await _variant_pools_for(req)
    store = store_for(get_current_profile())
    for pool in pools:
        store.remove(pool, [req.text])
    if entry and entry.get("key"):
        prompt_changed(entry.get("key"), get_current_profile())
    return {"removed": True}


@router.post("/unremove-variant")
async def unremove_variant(req: RemoveVariantRequest) -> Dict[str, Any]:
    """Restore a previously removed variant to a slot's pool (also unremoving from its stand-in
    pool if present)."""
    from prompt_programs.events import prompt_changed
    from prompt_programs.variant_pools import store_for
    entry, pools = await _variant_pools_for(req)
    store = store_for(get_current_profile())
    for pool in pools:
        store.unremove(pool, [req.text])
    if entry and entry.get("key"):
        prompt_changed(entry.get("key"), get_current_profile())
    return {"restored": True}


@router.get("/vocabulary")
async def vocabulary_tree() -> Dict[str, Any]:
    """The whole vocabulary (nodes, leaves, values with tiers and facet tags), for the dev browser."""
    from prompt_programs.vocab import vocabulary
    return vocabulary().to_dict()


@router.post("/preview")
async def preview(req: PreviewRequest) -> Dict[str, Any]:
    import asyncio
    from prompt_programs.choices import expand
    from prompt_programs.fix import realize_and_fix
    from prompt_programs.program import DrawAborted, ProgramError, draw_seed
    entry = await _prepare(req)
    if entry is None or entry.get("unsupported") or not entry.get("key"):
        raise HTTPException(status_code=404, detail={"code": "not_prepared", "message": "This prompt isn't prepared yet."})
    try:
        from prompt_programs.fix import await_judge
        from prompt_programs.fluent import attach_writer
        attach_writer(entry, get_current_profile())
        await await_judge(entry, project_id=req.project_id)
        # In a thread: a judge on CPU must not hold up the event loop.
        pins, edits, chosen = expand(entry, req.choices)
        result, fix = await asyncio.to_thread(realize_and_fix, entry, seed=draw_seed(req.seed), pins=pins,
                                              edits=edits, chosen=chosen, profile_id=get_current_profile(),
                                              project_id=req.project_id, variety=req.variety)
    except DrawAborted as e:  # e.g. "Nothing left to draw for Hairstyle": shown at the choice
        raise HTTPException(status_code=422, detail=e.to_dict()) from None
    except ProgramError as e:
        raise HTTPException(status_code=422, detail={"code": "program_failed", "message": str(e)}) from None
    replay_key = entry.get("replay_key")
    return {"key": entry["key"], **result.to_dict(),
            **({"replay_key": replay_key} if replay_key and replay_key != entry["key"] else {}),
            **({"fix": fix} if fix is not None else {})}


# --------------------------------------------------------------------------- the fix judge

class FixJudgeRequest(BaseModel):
    # "default" (the pinned pick judge), a model directory on this machine, or empty /
    # "off" to turn the fix pass off
    model: str = ""


def _fix_judge_status(model: str, threads: int) -> Dict[str, Any]:
    """The judge's state: the pinned judge's download and load (never starts it), or,
    for a model directory, a load (once) to say whether it works."""
    from prompt_programs.fix import FixJudgeUnavailable, fix_judge, fix_mode
    mode = fix_mode(model)
    if mode == "off":
        return {"model": model, "status": "off"}
    if mode == "default":
        from prompt_programs import pick_judge
        return {"model": model, **pick_judge.status()}
    try:
        j = fix_judge(model, threads)
    except FixJudgeUnavailable as e:
        return {"model": model, "status": "error", "error": str(e)}
    return {"model": model, "status": "ready", "version": j.version, "cut": j.cut}


@router.get("/fix-judge")
async def get_fix_judge(start: bool = False, retry: bool = False) -> Dict[str, Any]:
    """The configured judge's state. `start`: also start the pinned judge's download or
    load if it isn't under way; `retry`: and end a pause between retries now. Neither
    ever waits."""
    import asyncio
    from prompt_programs.fix import fix_mode
    from prompt_programs.judge import settings
    s = settings()
    if (start or retry) and fix_mode(s.fix_model) == "default":
        from prompt_programs import pick_judge
        pick_judge.kick(s.fix_threads, retry=retry)
    return await asyncio.to_thread(_fix_judge_status, s.fix_model, s.fix_threads)


@router.put("/fix-judge")
async def put_fix_judge(req: FixJudgeRequest) -> Dict[str, Any]:
    import asyncio
    import config_writer
    from config import get_settings
    model = req.model.strip()
    cfg = get_settings()
    section = cfg.fluent.model_dump()
    section["fix_model"] = model
    config_writer.patch_global_section("fluent", section)
    cfg.fluent.fix_model = model
    return await asyncio.to_thread(_fix_judge_status, model, cfg.fluent.fix_threads)


class PeopleFromRequest(BaseModel):
    # A country code of the places table, or "anywhere"
    value: str = Field(max_length=16)


def _people_from() -> Dict[str, Any]:
    from config import get_settings
    from prompt_programs.places import choices
    return {"value": get_settings().fluent.people_from, "places": choices()}


@router.get("/people-from")
async def get_people_from() -> Dict[str, Any]:
    """Where people in a picture are from when the prompt doesn't say: the setting (None while
    unset, before the app first sets it from the browser's region) and the places to pick from."""
    return _people_from()


@router.put("/people-from")
async def put_people_from(req: PeopleFromRequest) -> Dict[str, Any]:
    """Set where people are from by default: a place's code, or "anywhere". App-wide, so the
    agent and MCP draws follow it too."""
    import config_writer
    from config import get_settings
    from prompt_programs.places import ANYWHERE
    from prompt_programs.vocab import vocabulary
    value = req.value.strip()
    value = ANYWHERE if value.lower() == ANYWHERE else value.upper()
    if value != ANYWHERE and value not in vocabulary().places:
        raise HTTPException(status_code=400, detail=f"{req.value!r} is not a place")
    cfg = get_settings()
    section = cfg.fluent.model_dump()
    section["people_from"] = value
    config_writer.patch_global_section("fluent", section)
    cfg.fluent.people_from = value
    return _people_from()


# --------------------------------------------------------------------------- suggest

class SuggestRequest(BaseModel):
    prompt: str = Field(max_length=20000)
    project_id: Optional[int] = None
    # Raw mode sends the prompt as typed: nothing in it varies, so nothing is suggested.
    raw: bool = False
    # What the editor shows now ({phrases: [{text, way, kind, mode, label}], adds: [key]}): kept where it
    # still fits, so chips stay put from one answer to the next.
    previous: Optional[Dict[str, Any]] = None
    scope_key: Optional[str] = Field(default=None, max_length=256)


@router.post("/suggest")
async def suggest_slots(req: SuggestRequest) -> Dict[str, Any]:
    """Phrases in the prompt worth varying (Add Detail or Add Variety, with their kind and label) and slots to add."""
    from prompt_programs import session as fluent_session
    from prompt_programs.suggest import EMPTY, cache_for, model_name, suggest

    profile_id = get_current_profile()
    cleaned_scope = fluent_session.normalize_scope_key(req.scope_key)

    async def _run() -> Dict[str, Any]:
        sid = None
        if cleaned_scope and req.prompt.strip() and not req.raw:
            sid = await fluent_session.live_session_id(
                cleaned_scope, profile_id=profile_id, project_id=req.project_id, create=True,
            )
        model = await model_name(req.project_id) if req.prompt.strip() and not req.raw else ""
        return await suggest(req.prompt, cache=cache_for(profile_id), project_id=req.project_id,
                             model=model, raw=req.raw, previous=req.previous,
                             scope_key=cleaned_scope, profile_id=profile_id, session_id=sid)

    try:
        if cleaned_scope and req.prompt.strip() and not req.raw:
            result, canceled = await fluent_session.run_scoped_suggest(
                cleaned_scope, _run, profile_id=profile_id,
            )
            if canceled or result is None:
                return {**{k: [] for k in EMPTY}, "canceled": True}
            return result
        return await _run()
    except Exception as e:
        http = program_http_error(e, failed="suggest_failed")
        if http is None:
            raise
        raise http from None


class SuggestKindRequest(BaseModel):
    prompt: str = Field(max_length=20000)
    start: int
    end: int
    project_id: Optional[int] = None
    scope_key: Optional[str] = Field(default=None, max_length=256)


@router.post("/suggest-kind")
async def suggest_kind(req: SuggestKindRequest) -> Dict[str, Any]:
    """The kind of the words at [start, end) of the prompt, for "Any <kind>"."""
    from prompt_programs import session as fluent_session
    from prompt_programs.suggest import _MARKS, cache_for, kind_of, model_name
    try:
        profile_id = get_current_profile()
        cleaned_scope = fluent_session.normalize_scope_key(req.scope_key)
        words = req.prompt[req.start:req.end].strip() if 0 <= req.start < req.end <= len(req.prompt) else ""
        sid = None
        if cleaned_scope and words and not _MARKS.search(words):
            sid = await fluent_session.live_session_id(
                cleaned_scope, profile_id=profile_id, project_id=req.project_id, create=True,
            )
        model = await model_name(req.project_id)
        return {"kind": await kind_of(req.prompt, req.start, req.end, cache=cache_for(profile_id),
                                      project_id=req.project_id, model=model,
                                      scope_key=cleaned_scope, profile_id=profile_id, session_id=sid)}
    except Exception as e:
        http = program_http_error(e, failed="suggest_failed")
        if http is None:
            raise
        raise http from None


class EndSessionRequest(BaseModel):
    scope_key: str = Field(min_length=1, max_length=256)


@router.post("/end")
async def end_fluent_session(req: EndSessionRequest) -> Dict[str, Any]:
    """End the tab's Fluent scoped chat and clear its in-memory session state."""
    from prompt_programs import session as fluent_session
    ended = await fluent_session.end_session(req.scope_key, profile_id=get_current_profile())
    return {"ended": ended}


@router.get("/session-trace")
async def get_fluent_session_trace(
    scope_key: str = Query(..., min_length=1, max_length=256),
    limit_sessions: int = Query(20, ge=1, le=50),
) -> Dict[str, Any]:
    """Read-only inspection of a Fluent tab scope's sessions, parent turns, and ephemeral forks."""
    from prompt_programs import session as fluent_session
    cleaned = fluent_session.normalize_scope_key(scope_key)
    if not cleaned:
        raise HTTPException(status_code=400, detail="scope_key must not be empty")
    return await fluent_session.inspect_scope(
        cleaned,
        profile_id=get_current_profile(),
        limit_sessions=limit_sessions,
    )
