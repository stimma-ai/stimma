"""Ideogram 4.6: edits are written as its instruction caption, generations as its caption."""
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import prompt_pipeline as pp
import routes.prompt_enhancement as pe

_CAPTION = {
    "instruction_caption": {
        "high_level_instruction": "The dog from image 1 on a beach",
        "content_change_instructions": [
            {"type": "background_variation", "desc": "Replace the lawn with pale sand."}
        ],
        "content_that_stay_the_same": [
            {"type": "character_reference:character_same", "desc": "The dog from image 1."}
        ],
        "style_change_instructions": [],
        "style_that_stay_the_same": [],
    }
}


# --- Detection ------------------------------------------------------------------

def test_ideogram_46_is_in_the_ideogram_4_line_and_detected_on_its_own():
    for model in ("ideogram-v4.6", "Ideogram 4.6", "ideogram:4.6@0"):
        assert pp.is_ideogram4("ideogram", model), model
        assert pp.is_ideogram46("ideogram", model), model
    for model in ("ideogram:4@0", "Ideogram 4.0", "ideogram-v4"):
        assert pp.is_ideogram4("ideogram", model), model
        assert not pp.is_ideogram46("ideogram", model), model
    assert not pp.is_ideogram46("other", "ideogram-v4.6")
    assert not pp.is_ideogram46("ideogram", "ideogram:3@1")


# --- Output shape ---------------------------------------------------------------

def test_instruction_caption_is_normalized_to_the_trained_shape():
    reply = {
        "target_canvas": {"aspect_ratio": "4:3"},
        "instruction_caption": {
            "style_that_stays_the_same": [{"desc": "The photographic look of image 1.", "type": "style_reference"}],
            "content_change_instructions": [
                {"desc": "Add a red ball at the bottom-left.", "bbox": [1, 2, 3, 4], "type": "object_add"},
                {"type": "object_add"},  # no desc: dropped
            ],
            "high_level_instruction": "  The dog from image 1 with a red ball  ",
        },
    }
    caption = pe._normalize_instruction_caption(reply)
    assert list(caption) == ["instruction_caption"]
    inner = caption["instruction_caption"]
    assert list(inner) == list(pe._INSTRUCTION_CAPTION_KEYS)
    assert inner["high_level_instruction"] == "The dog from image 1 with a red ball"
    assert inner["content_change_instructions"] == [
        {"type": "object_add", "desc": "Add a red ball at the bottom-left."}
    ]
    assert list(inner["content_change_instructions"][0]) == ["type", "desc"]
    assert inner["content_that_stay_the_same"] == []
    assert inner["style_that_stay_the_same"] == [
        {"type": "style_reference", "desc": "The photographic look of image 1."}
    ]
    out = pe._serialize_instruction_caption(caption)
    assert out.startswith('{"instruction_caption":{"high_level_instruction":')
    assert "target_canvas" not in out and "bbox" not in out


def test_instruction_caption_without_its_wrapper_or_any_change_is_handled():
    unwrapped = pe._normalize_instruction_caption(_CAPTION["instruction_caption"])
    assert unwrapped == _CAPTION
    for bad in (
        {"target_canvas": {"aspect_ratio": "1:1"}},
        {"instruction_caption": {"high_level_instruction": "", "content_change_instructions": []}},
        {"instruction_caption": {"high_level_instruction": "x", "content_change_instructions": "add a hat"}},
        {"instruction_caption": {"high_level_instruction": "x", "content_change_instructions": [],
                                 "style_change_instructions": []}},
        [1, 2],
    ):
        with pytest.raises(ValueError):
            pe._normalize_instruction_caption(bad)


def test_parse_instruction_caption_keeps_non_ascii_and_reads_fenced_replies():
    caption = json.loads(json.dumps(_CAPTION))
    caption["instruction_caption"]["content_change_instructions"][0]["desc"] = 'Add a sign that says "Café ¡Hola!"'
    raw = "Here it is:\n```json\n" + json.dumps(caption, indent=2) + "\n```"
    out = pe._parse_instruction_caption(raw)
    assert '"Café ¡Hola!"' not in out  # quotes inside a JSON string are escaped
    assert 'Café ¡Hola!' in out and "\\u" not in out
    with pytest.raises(ValueError):
        pe._parse_instruction_caption("make the sky purple")


def test_looks_like_instruction_caption():
    assert pe._looks_like_instruction_caption(json.dumps(_CAPTION))
    assert not pe._looks_like_instruction_caption('{"high_level_description": "a cat"}')
    assert not pe._looks_like_instruction_caption("make it winter")
    # Already-JSON checks recognize it, so it is never treated as prose.
    assert pe._looks_like_ideogram_json(json.dumps(_CAPTION))


def test_caption_of_the_whole_image_gets_the_trained_key_order():
    reply = {
        "aspect_ratio": "16:9",
        "compositional_deconstruction": {
            "elements": [
                {"desc": "Bold title.", "text": "OPEN", "bbox": [1, 2, 3, 4], "type": "text",
                 "color_palette": ["#ff6b35"]},
                {"desc": "A fox.", "type": "obj"},
            ],
            "background": "A snowy field.",
        },
        "style_description": {"medium": "photograph", "photo": "35mm", "color_palette": ["#aabbcc"],
                              "lighting": "overcast", "aesthetics": "quiet"},
        "high_level_description": "A fox in a snowy field.",
    }
    out = pe._normalize_ideogram_caption(reply)
    assert list(out) == ["high_level_description", "style_description", "compositional_deconstruction"]
    assert list(out["style_description"]) == ["aesthetics", "lighting", "photo", "medium", "color_palette"]
    assert out["style_description"]["color_palette"] == ["#AABBCC"]
    assert list(out["compositional_deconstruction"]) == ["background", "elements"]
    assert list(out["compositional_deconstruction"]["elements"][0]) == ["type", "bbox", "text", "desc", "color_palette"]
    assert out["compositional_deconstruction"]["elements"][0]["color_palette"] == ["#FF6B35"]
    art = pe._normalize_ideogram_caption(
        {"style_description": {"art_style": "flat vector", "medium": "illustration", "lighting": "flat",
                               "aesthetics": "bold"}}
    )
    assert list(art["style_description"]) == ["aesthetics", "lighting", "medium", "art_style"]


def test_reference_aspect_ratios_are_reduced_and_clamped():
    assert pe._ideogram_aspect_ratio(1920, 1080) == "16:9"
    assert pe._ideogram_aspect_ratio(1000, 1000) == "1:1"
    assert pe._ideogram_aspect_ratio(7000, 1000) == "6:1"
    assert pe._ideogram_aspect_ratio(100, 900) == "1:6"


# --- The writer ---------------------------------------------------------------

@pytest.fixture
def writer(monkeypatch):
    import llm_resolver

    seen = {"prompt_keys": [], "messages": [], "replies": []}

    async def fake_llm_config(role, project_id=None):
        return {"provider": "test"}

    def fake_get_prompt(namespace, key):
        seen["prompt_keys"].append(key)
        return f"SYSTEM_KEY:{key}\nThe image will be rendered on a {{canvas}}."

    async def fake_complete(messages, *, llm_config, max_tokens, temperature):
        seen["messages"].append(messages)
        return seen["replies"].pop(0)

    async def fake_load(session, media_id, max_size=1024, prepared_path=None, crop_shape=None):
        sizes = {11: (1920, 1080), 33: (800, 1000)}
        if media_id not in sizes:
            return None
        return f"image-{media_id}", sizes[media_id]

    monkeypatch.setattr(llm_resolver, "get_effective_llm_config", fake_llm_config)
    monkeypatch.setattr(pe, "get_prompt", fake_get_prompt)
    monkeypatch.setattr(pe, "_complete_enhancement_text", fake_complete)
    monkeypatch.setattr(pe, "_load_source_image", fake_load)
    return seen


async def test_edit_writes_an_instruction_caption_seeing_the_labeled_references(writer):
    writer["replies"] = [json.dumps({"target_canvas": {"aspect_ratio": "16:9"}, **_CAPTION})]
    out = await pe.prompt_to_ideogram_json(
        pe.IdeogramJsonRequest(
            prompt="put the dog from image 1 on the beach in image 3",
            input_image_count=3,
            # A non-library input keeps its slot, so image numbers hold.
            input_media_ids=[11, None, 33],
        ),
        session=object(),
    )
    assert writer["prompt_keys"] == ["ideogram_instruction_system_prompt"]
    assert out.json_prompt == pe._serialize_instruction_caption(_CAPTION)
    system, user = writer["messages"][0]
    assert system["content"].startswith("SYSTEM_KEY:ideogram_instruction_system_prompt")
    content = user["content"]
    text = content[0]["text"]
    assert "receives 3 reference images. They are attached below, labeled by number." in text
    assert "REFERENCE IMAGE ASPECT RATIOS:\n  image 1: 16:9\n  image 3: 4:5\n\nUSER PROMPT:\n" in text
    assert text.index("REFERENCE IMAGE ASPECT RATIOS") < text.index("USER PROMPT")
    assert [part["text"] for part in content[1::2]] == ["Image 1:", "Image 3:"]
    assert [part["image_url"]["url"] for part in content[2::2]] == [
        "data:image/jpeg;base64,image-11",
        "data:image/jpeg;base64,image-33",
    ]


async def test_an_instruction_caption_is_refined_in_place(writer):
    writer["replies"] = [json.dumps(_CAPTION)]
    await pe.prompt_to_ideogram_json(
        pe.IdeogramJsonRequest(prompt=json.dumps(_CAPTION), input_image_count=1, input_media_ids=[11]),
        session=object(),
    )
    assert writer["prompt_keys"] == ["ideogram_instruction_refine_system_prompt"]
    assert writer["messages"][0][1]["content"][0]["text"].startswith("Refine my Ideogram instruction caption")


async def test_generation_keeps_the_caption_of_the_whole_image(writer):
    writer["replies"] = ['{"compositional_deconstruction": {"elements": [], "background": "snow"}, '
                         '"style_description": {"medium": "photograph"}, '
                         '"high_level_description": "a fox", "aspect_ratio": "1:1"}']
    out = await pe.prompt_to_ideogram_json(pe.IdeogramJsonRequest(prompt="a fox", width=1024, height=1024))
    assert writer["prompt_keys"] == ["ideogram_json_system_prompt"]
    assert list(json.loads(out.json_prompt)) == [
        "high_level_description", "style_description", "compositional_deconstruction"]


_WHOLE_IMAGE = {
    "high_level_description": "A fox in a snowy field.",
    "style_description": {"aesthetics": "quiet", "medium": "photograph"},
    "compositional_deconstruction": {"background": "A snowy field.", "elements": [{"type": "obj", "desc": "A fox."}]},
}


@pytest.mark.parametrize("bad", [
    {"high_level_description": "A fox"},
    {**_WHOLE_IMAGE, "high_level_description": "  "},
    {**_WHOLE_IMAGE, "style_description": "quiet photo"},
    {**_WHOLE_IMAGE, "compositional_deconstruction": {"elements": []}},
    {**_WHOLE_IMAGE, "compositional_deconstruction": {"background": "snow"}},
    {**_WHOLE_IMAGE, "compositional_deconstruction": {"background": "snow", "elements": "a fox"}},
    {**_WHOLE_IMAGE, "compositional_deconstruction": {"background": "snow", "elements": ["SALE"]}},
    {**_WHOLE_IMAGE, "compositional_deconstruction": {"background": "snow", "elements": [{"desc": "A fox."}]}},
    {**_WHOLE_IMAGE, "compositional_deconstruction": {"background": "snow",
                                                      "elements": [{"type": "text", "desc": "Bold title."}]}},
    {**_WHOLE_IMAGE, "compositional_deconstruction": {"background": "snow",
                                                      "elements": [{"type": "text", "text": " ", "desc": "Title."}]}},
    ["not", "an", "object"],
])
def test_a_caption_of_the_whole_image_missing_its_structure_is_unusable(bad):
    with pytest.raises(ValueError):
        pe._parse_ideogram_caption(json.dumps(bad))
    assert json.loads(pe._parse_ideogram_caption(json.dumps(_WHOLE_IMAGE))) == _WHOLE_IMAGE


async def test_a_malformed_caption_reply_gets_one_retry_then_fails_as_a_bad_reply(writer):
    writer["replies"] = ['{"high_level_description": "A fox"}', json.dumps(_WHOLE_IMAGE)]
    out = await pe.prompt_to_ideogram_json(pe.IdeogramJsonRequest(prompt="a fox"))
    assert json.loads(out.json_prompt) == _WHOLE_IMAGE
    assert len(writer["messages"]) == 2

    writer["replies"] = ['{"high_level_description": "A fox"}', '{"high_level_description": "A fox"}']
    with pytest.raises(HTTPException) as exc:
        await pe.prompt_to_ideogram_json(pe.IdeogramJsonRequest(prompt="a fox"))
    assert exc.value.status_code == 502


async def test_references_only_writer_gets_new_composition_and_chosen_canvas(writer, no_profile_lists):
    writer["replies"] = [json.dumps(_CAPTION)]
    await pp.run_prompt_pipeline(
        _db(), "Close-up of Mira and Jules in the courtyard", {"autoImprove": {"enabled": True}},
        model="ideogram-v4.6", model_vendor="ideogram", input_image_count=3, input_media_ids=[11, 33, 44],
        width=1536, height=1024, references_only=True,
        element_context={"guidance": "Image 1: Jules\nImage 2: Mira\nImage 3: Courtyard",
                         "elements": [{"name": "Courtyard", "instructions": {"enhance": "Keep the arch."}}]},
    )
    text = writer["messages"][0][1]["content"][0]["text"]
    assert "Image 1: Jules\nImage 2: Mira\nImage 3: Courtyard" in text and "Keep the arch." in text
    assert "There is no edit target" in text and "OUTPUT CANVAS: 3:2" in text


async def test_edit_writer_is_told_the_canvas_only_when_editing_at_resolution(writer):
    writer["replies"] = [json.dumps(_CAPTION)] * 3
    request = dict(prompt="put the dog from image 1 into the room from image 2",
                   input_image_count=2, input_media_ids=[11, 33])
    await pe.prompt_to_ideogram_json(
        pe.IdeogramJsonRequest(**request, width=1536, height=1024, edit_at_resolution=True), session=object())
    assert "OUTPUT CANVAS: 3:2\n\nUSER PROMPT:" in writer["messages"][0][1]["content"][0]["text"]
    # The default size is always sent, but the tool draws on image 1's shape without
    # edit_at_resolution, which the prompt tells the writer to compose for.
    await pe.prompt_to_ideogram_json(pe.IdeogramJsonRequest(**request, width=1024, height=1024), session=object())
    assert "OUTPUT CANVAS" not in writer["messages"][1][1]["content"][0]["text"]
    await pe.prompt_to_ideogram_json(pe.IdeogramJsonRequest(**request, edit_at_resolution=True), session=object())
    assert "OUTPUT CANVAS" not in writer["messages"][2][1]["content"][0]["text"]


@pytest.mark.parametrize("flag, expected", [(True, True), ("true", True), (False, False), (None, False)])
@pytest.mark.parametrize("key", ["edit_at_resolution", "references_only"])
def test_edit_at_resolution_flows_from_the_tool_params(monkeypatch, flag, expected, key):
    import routes.generation as gen

    monkeypatch.setattr(gen, "_prompt_pipeline_context",
                        lambda *a: ("ideogram-v4.6", "ideogram", "text-to-image,image-to-image", {}))
    params = {"input_media_ids": [11], "width": 1024, "height": 1024}
    if flag is not None:
        params[key] = flag
    ctx = gen.prompt_enhance_context(params, "t", None, None, input_image_count=1)
    assert ctx["enhance"][key] is expected


@pytest.mark.parametrize("flag", [True, False])
async def test_pipeline_threads_edit_at_resolution_to_the_writer(monkeypatch, no_profile_lists, flag):
    seen = {}

    async def fake_json(request, session=None):
        seen.update(flag=request.edit_at_resolution, size=(request.width, request.height))
        return pe.IdeogramJsonResponse(json_prompt=pe._serialize_instruction_caption(_CAPTION))

    monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_json)
    await pp.run_prompt_pipeline(
        _db(), "make it winter", {"autoImprove": {"enabled": True}},
        model="ideogram-v4.6", model_vendor="ideogram", input_image_count=1, input_media_ids=[11],
        width=1536, height=1024, edit_at_resolution=flag,
    )
    assert seen == {"flag": flag, "size": (1536, 1024)}


def test_edit_canvas_guidance_composes_for_image_1_or_the_given_canvas():
    from prompts import get_prompt

    text = get_prompt("prompt_enhancement", "ideogram_instruction_system_prompt")
    assert "target_canvas" not in text
    assert "OUTPUT CANVAS" in text and "shape of image 1" in text
    assert "the canvas is Y" not in text


async def test_a_bad_edit_reply_gets_one_retry_then_fails_as_a_bad_reply(writer):
    writer["replies"] = ["not json", json.dumps(_CAPTION)]
    out = await pe.prompt_to_ideogram_json(
        pe.IdeogramJsonRequest(prompt="make it winter", input_image_count=1, input_media_ids=[11]), session=object()
    )
    assert out.json_prompt == pe._serialize_instruction_caption(_CAPTION)

    writer["replies"] = ['{"target_canvas": {"aspect_ratio": "1:1"}}', "still not json"]
    with pytest.raises(HTTPException) as exc:
        await pe.prompt_to_ideogram_json(
            pe.IdeogramJsonRequest(prompt="make it winter", input_image_count=1, input_media_ids=[11]),
            session=object(),
        )
    # 502 is a bad model reply: the pipeline sends the user's own words.
    assert exc.value.status_code == 502


async def test_edit_whose_references_cant_be_shown_still_writes_an_instruction_caption(writer):
    writer["replies"] = [json.dumps(_CAPTION)]
    await pe.prompt_to_ideogram_json(
        pe.IdeogramJsonRequest(prompt="make it winter", input_image_count=1, input_media_ids=[None]),
        session=object(),
    )
    content = writer["messages"][0][1]["content"]
    assert len(content) == 1
    assert "can't be shown to you" in content[0]["text"]
    assert "REFERENCE IMAGE ASPECT RATIOS" not in content[0]["text"]


# --- The generate-time pipeline ---------------------------------------------------

def _db():
    @asynccontextmanager
    async def session_maker():
        yield "db-session"

    return SimpleNamespace(async_session_maker=session_maker)


@pytest.fixture
def no_profile_lists(monkeypatch):
    monkeypatch.setattr(pp, "_profile_wildcards_and_segments", lambda profile_id: ([], []))


async def test_pipeline_routes_an_edit_to_the_instruction_caption(monkeypatch, no_profile_lists):
    seen = {}

    async def fake_json(request, session=None):
        seen.update(count=request.input_image_count, ids=request.input_media_ids,
                    paths=request.input_image_paths, session=session, prompt=request.prompt)
        return pe.IdeogramJsonResponse(json_prompt=pe._serialize_instruction_caption(_CAPTION))

    monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_json)
    out = await pp.run_prompt_pipeline(
        _db(),
        "make it {winter|winter}",
        {"autoImprove": {"enabled": True, "mode": "ideogram-json"}},
        model="ideogram-v4.6",
        model_vendor="ideogram",
        input_image_count=2,
        input_media_ids=[11, 22],
        input_image_paths=[None, "/prepared/b.png"],
    )
    assert seen == {"count": 2, "ids": [11, 22], "paths": [None, "/prepared/b.png"],
                    "session": "db-session", "prompt": "make it winter"}
    assert out == pe._serialize_instruction_caption(_CAPTION)


@pytest.mark.parametrize("caption", [
    _CAPTION,
    {"high_level_description": "A fox.", "style_description": {"medium": "photograph"},
     "compositional_deconstruction": {"background": "Snow.", "elements": [{"type": "obj", "desc": "A fox."}]}},
])
@pytest.mark.parametrize("serialize", [pe._serialize_instruction_caption, lambda c: json.dumps(c, indent=2)])
async def test_pipeline_hands_a_reused_caption_to_the_writer_intact(monkeypatch, caption, serialize):
    # Profile lists present, so list syntax would run if the caption weren't kept whole.
    monkeypatch.setattr(pp, "_profile_wildcards_and_segments",
                        lambda profile_id: ([{"name": "season", "values": ["winter"]}], []))
    reused = serialize(caption)
    seen = {}

    async def fake_json(request, session=None):
        seen["prompt"] = request.prompt
        return pe.IdeogramJsonResponse(json_prompt=request.prompt)

    monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_json)
    images = dict(input_image_count=1, input_media_ids=[11]) if "instruction_caption" in caption else {}
    out = await pp.run_prompt_pipeline(
        _db(), reused, {"autoImprove": {"enabled": True}},
        model="ideogram-v4.6", model_vendor="ideogram", profile_id="p", **images,
    )
    assert seen["prompt"] == reused
    assert json.loads(out) == caption

    # Enhance off: the caption goes to the tool as written.
    out = await pp.run_prompt_pipeline(
        _db(), reused, {"autoImprove": {"enabled": False}},
        model="ideogram-v4.6", model_vendor="ideogram", profile_id="p", **images,
    )
    assert out == reused


async def test_pipeline_still_resolves_lists_in_prose_for_ideogram(monkeypatch, no_profile_lists):
    seen = {}

    async def fake_json(request, session=None):
        seen["prompt"] = request.prompt
        return pe.IdeogramJsonResponse(json_prompt=json.dumps(_WHOLE_IMAGE))

    monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_json)
    await pp.run_prompt_pipeline(
        _db(), "a {fox|fox} in snow", {"autoImprove": {"enabled": True}},
        model="ideogram-v4.6", model_vendor="ideogram",
    )
    assert seen["prompt"] == "a fox in snow"


async def test_pipeline_generation_sends_no_references(monkeypatch, no_profile_lists):
    seen = {}

    async def fake_json(request):
        seen["count"] = request.input_image_count
        return pe.IdeogramJsonResponse(json_prompt='{"high_level_description": "a fox"}')

    monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_json)
    await pp.run_prompt_pipeline(
        _db(), "a fox", {"autoImprove": {"enabled": True}}, model="ideogram-v4.6", model_vendor="ideogram",
    )
    assert seen["count"] == 0


async def test_pipeline_sends_the_edit_as_written_when_the_caption_fails(monkeypatch, no_profile_lists):
    async def bad_json(request, session=None):
        raise HTTPException(status_code=502, detail="The model returned invalid JSON for Ideogram. Try again.")

    monkeypatch.setattr(pe, "prompt_to_ideogram_json", bad_json)
    out = await pp.run_prompt_pipeline(
        _db(), "make it [WINTER SALE]", {"autoImprove": {"enabled": True}},
        model="ideogram-v4.6", model_vendor="ideogram", input_image_count=1, input_media_ids=[11],
    )
    assert out == "make it WINTER SALE"


async def test_translated_edit_restores_protected_text_and_stays_minified(monkeypatch):
    async def fake_json(request, session=None):
        assert "[" not in request.prompt  # the protected text went as a placeholder
        token = next(t for t in request.prompt.split() if t.startswith("__VERBATIM_"))
        caption = json.loads(json.dumps(_CAPTION))
        caption["instruction_caption"]["content_change_instructions"][0]["desc"] = f'Ajoute "{token}" en haut.'
        return pe.IdeogramJsonResponse(json_prompt=pe._serialize_instruction_caption(caption))

    monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_json)
    out = await pp._to_ideogram_json(
        "add a banner that says [WINTER SALE]", None, None, None,
        target_language="French", db=_db(), input_image_count=1, input_media_ids=[11],
    )
    assert out.startswith('{"instruction_caption":{')
    assert 'Ajoute \\"WINTER SALE\\" en haut.' in out


async def test_translated_edit_without_a_fluent_scope_still_checks_its_lettering(monkeypatch, no_profile_lists):
    # A chain step's translated edit runs with no Fluent scope: the writer must still get
    # the lettering protected, so a caption that drops it is retried, never sent.
    seen = []

    async def fake_translate(*args, **kwargs):
        raise AssertionError("translated in the caption writer, not before it")

    async def fake_json(request, session=None):
        seen.append((request.prompt, request.target_language))
        token = next(t for t in request.prompt.split() if t.startswith("__VERBATIM_"))
        caption = json.loads(json.dumps(_CAPTION))
        desc = f'Ajoute "{token}" en haut.' if len(seen) > 1 else "Ajoute une banderole."
        caption["instruction_caption"]["content_change_instructions"][0]["desc"] = desc
        return pe.IdeogramJsonResponse(json_prompt=pe._serialize_instruction_caption(caption))

    monkeypatch.setattr(pp, "_translate_with_verbatim_protection", fake_translate)
    monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_json)
    out = await pp.run_prompt_pipeline(
        _db(), "add a banner that says [WINTER SALE]",
        {"autoImprove": {"enabled": True}, "translate": {"enabled": True, "language": "fr"}},
        model="ideogram-v4.6", model_vendor="ideogram", input_image_count=1, input_media_ids=[11],
    )
    assert len(seen) == 2 and all(lang == "French" and "[" not in prompt for prompt, lang in seen)
    assert 'Ajoute \\"WINTER SALE\\" en haut.' in out


def test_verbatim_check_on_an_instruction_caption_needs_no_text_elements():
    segments = [{"placeholder": "__VERBATIM_A__", "original": "OPEN"}]
    caption = json.loads(json.dumps(_CAPTION))
    caption["instruction_caption"]["content_change_instructions"][0]["desc"] = 'Add a sign reading "__VERBATIM_A__".'
    assert pp._ideogram_json_preserves_verbatim(caption, segments, source_prompt='a sign that says "__VERBATIM_A__"')
    assert not pp._ideogram_json_preserves_verbatim(_CAPTION, segments, source_prompt="x")


def test_edit_lettering_must_be_quoted_in_an_instruction_desc():
    segments = [{"placeholder": "__VERBATIM_A__", "original": "WINTER SALE"}]
    source = "add a sign that says __VERBATIM_A__"
    caption = json.loads(json.dumps(_CAPTION))
    inner = caption["instruction_caption"]
    inner["high_level_instruction"] = "Add a sign reading __VERBATIM_A__"
    # Only in the unquoted summary: the model is never told to render it.
    assert not pp._ideogram_json_preserves_verbatim(caption, segments, source_prompt=source)
    inner["content_change_instructions"][0]["desc"] = "Add a red sign reading __VERBATIM_A__ at the top-center."
    assert not pp._ideogram_json_preserves_verbatim(caption, segments, source_prompt=source)
    inner["content_change_instructions"][0]["desc"] = 'Add a red sign reading "__VERBATIM_A__" at the top-center.'
    assert pp._ideogram_json_preserves_verbatim(caption, segments, source_prompt=source)
    # Protected text that isn't lettering only has to survive.
    plain = [{"placeholder": "__VERBATIM_B__", "original": "Fido"}]
    inner["content_change_instructions"][0]["desc"] = "Add the dog __VERBATIM_B__ at the left."
    assert pp._ideogram_json_preserves_verbatim(caption, plain, source_prompt="add my dog __VERBATIM_B__")


# --- Submit context, agent label, chain steps --------------------------------------

def test_generation_context_routes_ideogram_46_edits(monkeypatch):
    import routes.generation as gen

    monkeypatch.setattr(gen, "_prompt_pipeline_context",
                        lambda *a: ("ideogram-v4.6", "ideogram", "text-to-image,image-to-image", {}))
    edit = gen.prompt_enhance_context({"input_media_ids": [None, 33]}, "t", None, None, input_image_count=2)
    assert edit["mode"] == "ideogram-edit"
    assert edit["enhance"]["input_media_ids"] == [None, 33]
    assert edit["program_supported"] is False
    generate = gen.prompt_enhance_context({}, "t", None, None, input_image_count=0)
    assert generate["mode"] == "ideogram"
    assert generate["program_supported"] is False


async def test_chain_step_shows_its_input_to_an_ideogram_edit(monkeypatch):
    from unittest.mock import patch

    from postprocessing import executor

    descriptor = SimpleNamespace(model="ideogram-v4.6", model_vendor="ideogram", task_type="image-to-image",
                                 parameter_schema={"properties": {"prompt": {}, "input_images": {}}})
    registry = SimpleNamespace(get_tool=lambda tool_id: (None, descriptor))
    seen = {}

    async def fake_pipeline(db, prompt, options, **kwargs):
        seen.update(kwargs)
        return prompt

    with patch("providers.registry.ProviderRegistry.get_instance", return_value=registry):
        monkeypatch.setattr(pp, "run_prompt_pipeline", fake_pipeline)
        await executor._apply_prompt_pipeline(
            None, prompt="make it winter", prompt_options=None, tool_id="t", task_type=None,
            input_media_id=7, parameters={},
        )
    assert seen["input_image_count"] == 1
    assert seen["input_media_ids"] == [7]
    assert seen["edit_at_resolution"] is False

    with patch("providers.registry.ProviderRegistry.get_instance", return_value=registry):
        await executor._apply_prompt_pipeline(
            None, prompt="make it winter", prompt_options=None, tool_id="t", task_type=None,
            input_media_id=7, parameters={"edit_at_resolution": True, "width": 1536, "height": 1024},
        )
    assert seen["edit_at_resolution"] is True
    assert (seen["width"], seen["height"]) == (1536, 1024)


# --- Plain file references and packaging ------------------------------------------

def test_plain_file_inputs_without_a_library_id_are_shown_to_the_writer(tmp_path):
    from routes.generation import _prompt_input_image_paths

    on_disk = tmp_path / "ref.png"
    on_disk.write_bytes(b"png")
    # An agent's on-disk input: a readable path with no library id.
    assert _prompt_input_image_paths({"input_images": [str(on_disk)]}) == [str(on_disk)]
    assert _prompt_input_image_paths({
        "input_images": [str(on_disk), str(tmp_path / "missing.png"), "/lib/b.png"],
        "input_media_ids": [None, None, 22],
    }) == [str(on_disk), None, None]
    # A library input goes by its id, as before.
    assert _prompt_input_image_paths({"input_images": [str(on_disk)], "input_media_ids": [22]}) == []


def test_desktop_builds_ship_third_party_prompt_licenses_beside_prompts_yaml():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for source in (root / "third_party").iterdir():
        assert (source / "LICENSE").is_file() and (source / "NOTICE").is_file(), source.name
    posix = (root / "scripts" / "build-portable-backend.sh").read_text()
    assert 'cp -R "$PROJECT_ROOT/third_party" "$OUTPUT_DIR/third_party"' in posix
    windows = (root / "tools" / "stimma.ts").read_text()
    assert 'await copyDir(join(repoRoot, "third_party"), join(outputDir, "third_party"));' in windows


@pytest.mark.parametrize("lock", ["auto", "area"])
async def test_reference_only_chain_keeps_the_requested_size(lock):
    from unittest.mock import patch
    from postprocessing.executor import _adapt_resolution_to_input

    params = {"references_only": True, "width": 1024, "height": 1024}
    with patch("providers.registry.ProviderRegistry.get_instance", side_effect=AssertionError("no adaptation")):
        await _adapt_resolution_to_input(None, "t", {"resolutionLock": lock}, params, 11)
    assert (params["width"], params["height"]) == (1024, 1024)
