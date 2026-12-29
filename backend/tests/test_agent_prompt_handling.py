"""How an agent's (and an MCP client's, a flow's) prompt reaches the image model.

Default: exactly as written; the prompt box's syntax is a person's, not an agent's. vary:
the person's prepared prompt, with keep_choices as pins and draw_seed as Same draws. These run the
real pipeline (routes.generation / prompt_pipeline / prompt_programs) with the chat
model stubbed.
"""

import pytest

import routes.generation as gen
from agent.v2 import prompt_handling as ph
from agent.v2.prompt_handling import PromptHandlingError, PromptRequest, prepare_prompt
from tests.test_slots_fill import PORCH_PROMPT as PROMPT, PORCH_READING
from tests.test_slots_reader import FakeModel, _reply, _use, profile, ready  # noqa: F401 (profile is a fixture)

SCHEMA = {"prompt": {"type": "string"}}


WILDCARDS = [{"name": "outfit", "values": ["a red raincoat"]}]
SEGMENTS = [{"name": "house style", "content": "soft window light"}]


@pytest.fixture
def lists(monkeypatch):
    monkeypatch.setattr("prompt_pipeline._profile_wildcards_and_segments", lambda profile_id: (WILDCARDS, SEGMENTS))


@pytest.fixture
def prose_model(monkeypatch, lists):
    """A plain prose model: no prompt format of its own, programs supported."""
    monkeypatch.setattr(gen, "prompt_enhance_context", lambda *a, **k: {
        "model": "m", "model_vendor": None, "effective_task": "text-to-image", "schema_props": SCHEMA,
        "mode": "prose", "program_supported": True, "enhance": {}})
    monkeypatch.setattr(gen, "native_prompt_format", lambda *a, **k: None)
    calls = []

    async def no_rewrite(*a, **k):
        calls.append((a, k))
        raise AssertionError("no rewrite expected")

    monkeypatch.setattr(gen, "enhance_tool_prompt", no_rewrite)
    return calls


async def _direct(prompt, enhance=False, **kw):
    out = await prepare_prompt({"prompt": prompt, "seed": 1}, tool_id="t", task_type="text-to-image",
                               request=PromptRequest(enhance=enhance, **kw), project_id=None)
    return out


# Every mark the prompt box reads, as an agent might mean it for the model.
MARKED = "# Scene 1\n[flat] I never liked {him|her}. [sighs] <softly> {{hairstyle}}\n\n\n[Verse] arr[0]"


class TestAsWrittenByDefault:
    async def test_plain_prompt_is_byte_exact(self, prose_model):
        text = "  A lighthouse at dusk, oil on canvas.  "
        out = await _direct(text, enhance="auto")
        assert out.params["prompt"] == text
        assert out.params["prompt_metadata"] == {"original_prompt": text, "auto_improve_enabled": False, "literal": True}
        assert out.choices is None and out.draw_seed is None

    @pytest.mark.parametrize("enhance", ["auto", False])
    async def test_no_character_is_syntax(self, prose_model, enhance):
        out = await _direct(MARKED, enhance=enhance)
        assert out.params["prompt"] == MARKED and out.note is None

    @pytest.mark.parametrize("task_type", ["text-to-speech", "text-to-music"])
    async def test_delivery_tags_reach_an_audio_model(self, monkeypatch, lists, task_type):
        """The real context for an audio tool: [sighs] is a direction, not a word to say."""
        monkeypatch.setattr(gen, "_prompt_pipeline_context", lambda *a, **k: ("eleven_v4", "elevenlabs", task_type, SCHEMA))
        script = "[flat] I never liked him. [sighs] But [pause] here we are."
        out = await prepare_prompt({"prompt": script}, tool_id="t", task_type=task_type,
                                   request=PromptRequest(), project_id=None)
        assert out.params["prompt"] == script
        assert "prompt_way" not in out.params["prompt_metadata"]  # Tool View keeps them too

    async def test_opens_in_tool_view_as_raw_only_when_it_would_change_there(self, prose_model):
        for text in ("a [b] c", "a {b|c}", "# note\na", "a <young woman>"):
            assert (await _direct(text)).params["prompt_metadata"]["prompt_way"] == "raw", text
        for text in ("a cat", "f(x) < 3 at #1", '{"scene": "a door"}'):
            assert "prompt_way" not in (await _direct(text)).params["prompt_metadata"], text

    async def test_a_persons_typed_prompt_keeps_its_meaning(self, prose_model):
        out = await _direct("[Shot on Portra 400] a woman in {{outfit}}, {{House Style}}\n# calm", typed=True)
        assert out.params["prompt"] == "Shot on Portra 400 a woman in a red raincoat, soft window light"
        assert "literal" not in out.params["prompt_metadata"]

    async def test_unknown_name_stops_a_varied_call(self, prose_model):
        with pytest.raises(PromptHandlingError) as e:
            await _direct("a woman in {{hairstyle}}", vary=True)
        assert str(e.value) == ("{{hairstyle}} isn't one of your saved lists. Write its options as {a|b|c}, "
                                "or write it as <hairstyle> with vary=True for options to be found. Nothing was generated.")

    async def test_json_prompt_untouched(self, prose_model):
        text = '{"scene": "a {red|blue} door", "layout": [1, 2]}'
        assert (await _direct(text)).params["prompt"] == text

    async def test_h3_untouched(self, prose_model, monkeypatch):
        monkeypatch.setattr(gen, "prompt_enhance_context", lambda *a, **k: {
            "model": "h3", "mode": "minimax-h3", "program_supported": False, "schema_props": {}, "enhance": {}})
        text = "Shot 1: [Picture 1] {{unknown}} walks in"
        assert (await _direct(text)).params["prompt"] == text

    async def test_keep_choices_needs_vary(self, prose_model):
        with pytest.raises(PromptHandlingError, match="only work with vary=True"):
            await _direct("a cat", keep_choices={"outfit": "x"})
        with pytest.raises(PromptHandlingError, match="only work with vary=True"):
            await _direct("a cat", draw_seed=4)

    async def test_format_models_still_rewrite_by_default(self, lists, monkeypatch):
        monkeypatch.setattr(gen, "prompt_enhance_context", lambda *a, **k: {
            "model": "q", "mode": "qwen-image-2.1", "program_supported": True, "schema_props": {}, "enhance": {}})
        monkeypatch.setattr(gen, "native_prompt_format", lambda *a, **k: "Qwen-Image-2.1")
        seen = {}

        async def rewrite(params, **kw):
            seen["params"] = params
            return {**params, "prompt": "REWRITTEN"}

        monkeypatch.setattr(gen, "enhance_tool_prompt", rewrite)
        out = await _direct("a cat", enhance="auto")
        assert out.params["prompt"] == "REWRITTEN" and "rewritten for Qwen-Image-2.1" in out.note
        assert out.params["prompt_metadata"] == {"original_prompt": "a cat", "auto_improve_enabled": True, "literal": True}
        # False sends it as written, no rewrite.
        seen.clear()
        out = await _direct("a {cat|cat}", enhance=False)
        assert out.params["prompt"] == "a {cat|cat}" and not seen

    @pytest.mark.parametrize("typed", [False, True])
    async def test_a_rewrite_reads_an_agents_prompt_as_plain_text(self, lists, monkeypatch, typed):
        """The real pipeline with the rewriter stubbed: it sees the agent's prompt whole and
        its reply goes out whole. A person's typed prompt is filled and cleaned as before."""
        import routes.prompt_enhancement as pe
        monkeypatch.setattr(gen, "_prompt_pipeline_context", lambda *a, **k: ("krea-2", None, "text-to-image", SCHEMA))
        asked = []

        async def improve(request, session):
            asked.append((request.prompt, request.literal))
            return pe.ImprovePromptResponse(improved_prompt=request.prompt + " [soft light]")

        class _Session:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return False

        async def no_context(*a, **k):
            return []

        monkeypatch.setattr(pe, "improve_prompt", improve)
        monkeypatch.setattr("lora_notes.lora_context_for", no_context)
        monkeypatch.setattr(gen, "get_database_registry", lambda: type("R", (), {
            "get_database": lambda self, p: type("D", (), {"async_session_maker": _Session})()})())
        text = "# Poster\n[NOIR] a woman in {{outfit}}"
        out = await _direct(text, enhance=True, typed=typed)
        if typed:
            assert asked == [("# Poster\n__VERBATIM_A__ a woman in a red raincoat", False)]
            assert out.params["prompt"] == "NOIR a woman in a red raincoat soft light"
        else:
            assert asked == [(text, True)]
            assert out.params["prompt"] == text + " [soft light]"


def test_the_rewriter_is_told_an_agents_marks_are_text():
    from routes.prompt_enhancement import _protected_text_guidance
    typed, literal = (_protected_text_guidance(MARKED, literal=x) for x in (False, True))
    assert "are notes to you" in typed and "wildcards" in typed
    assert "part of this request" in literal and "notes to you" not in literal and "wildcards" not in literal
    assert "keep the brackets" in typed and "keep the brackets" in literal


class TestSameAcrossReleaseBranches:
    """Without vary, nothing an agent, MCP client or flow sends depends on the release
    branch: no prepared program, same prompt."""

    @pytest.mark.parametrize("branch", ["dev", "canary", "beta", "production"])
    @pytest.mark.parametrize("enhance", ["auto", True, False])
    async def test_no_program_without_vary(self, branch, enhance, lists, monkeypatch):
        import user_agent
        monkeypatch.setattr(user_agent, "_app_branch", branch)
        monkeypatch.setattr(gen, "prompt_enhance_context", lambda *a, **k: {
            "model": "q", "mode": "qwen-image-2.1", "program_supported": True, "schema_props": {}, "enhance": {}})
        monkeypatch.setattr(gen, "native_prompt_format", lambda *a, **k: "Qwen-Image-2.1")
        seen = []

        async def spy(parameters, **kw):
            seen.append(kw.get("prompt_options"))
            return {**parameters, "prompt": "REWRITTEN"}

        async def no_program(*a, **k):
            raise AssertionError("no program may be prepared without vary")

        monkeypatch.setattr(gen, "_apply_generation_prompt_pipeline", spy)
        monkeypatch.setattr(gen, "_run_slots", no_program)
        out = await _direct("a [red] {cat|cat}", enhance=enhance)
        assert "prompt_program" not in out.params
        assert all("program" not in (o or {}) for o in seen)
        expected = "REWRITTEN" if enhance in ("auto", True) else "a [red] {cat|cat}"
        assert out.params["prompt"] == expected


@pytest.fixture
async def writer(monkeypatch, profile, prose_model):  # noqa: F811
    """The chat model that reads the prompt's slots, stubbed (as tests/test_slots_reader.py),
    and the improver, which keeps what it is given; returns the reader's calls."""
    import prompt_programs.fix as fix
    import routes.prompt_enhancement as pe

    async def no_context(tool_id, parameters, profile_id=None):
        return []

    async def no_judge(entry, project_id=None):
        return None

    async def improve(request, session):
        return pe.ImprovePromptResponse(improved_prompt=request.prompt)

    class _Session:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr("lora_notes.lora_context_for", no_context)
    monkeypatch.setattr(fix, "await_judge", no_judge)
    monkeypatch.setattr(pe, "improve_prompt", improve)
    monkeypatch.setattr(gen, "get_current_profile", lambda: profile)
    monkeypatch.setattr(gen, "get_database_registry", lambda: type("R", (), {
        "get_database": lambda self, p: type("D", (), {"async_session_maker": _Session})()})())
    model = _use(monkeypatch, FakeModel(_reply(PORCH_READING)))
    await ready(PROMPT, profile)
    return model.asked


async def _vary(**kw):
    return await prepare_prompt({"prompt": PROMPT, "seed": 7}, tool_id="t", task_type="text-to-image",
                                request=PromptRequest(vary=True, **kw), project_id=None)


class TestVary:
    async def test_fresh_choices_reported_and_recorded(self, writer):
        out = await _vary()
        record = out.params["prompt_program"]
        assert out.draw_seed == record["draw_seed"]
        assert out.choices and "pet" in out.choices and "list1" in out.choices
        assert out.params["prompt_metadata"] == {"original_prompt": PROMPT, "auto_improve_enabled": False}
        line = ph.choices_line(out.choices, out.draw_seed)
        assert line.startswith("choices: ") and f"(draw_seed {out.draw_seed})" in line and "pet = " in line

    async def test_unchecked_choices_are_mentioned_only_when_it_happened(self, writer, monkeypatch):
        from prompt_programs import fix as fx
        real = fx.realize_and_fix

        def judged(*a, **k):
            result, _ = real(*a, **k)
            return result, None

        monkeypatch.setattr(fx, "realize_and_fix", judged)
        assert (await _vary()).note is None  # checked, or no check configured: nothing said

        def unjudged(*a, **k):  # the judge couldn't be had for this run
            result, _ = real(*a, **k)
            return result, {"judge": "pick-judge/v", "skipped": "unavailable"}

        monkeypatch.setattr(fx, "realize_and_fix", unjudged)
        out = await _vary()
        assert out.params["prompt_program"]["fix"]["skipped"] == "unavailable"
        assert out.note == ph.UNCHECKED_NOTE and out.choices

        def alone(*a, **k):  # one choice: nothing to fit together, so nothing is said
            result, _ = real(*a, **k)
            return result, {"judge": "llm", "skipped": fx.SKIPPED_ALONE}

        monkeypatch.setattr(fx, "realize_and_fix", alone)
        assert (await _vary()).note is None

    async def test_one_prepare_for_many_calls(self, writer):
        import asyncio
        outs = await asyncio.gather(*[_vary() for _ in range(6)])
        assert len(writer) == 3   # each part read once, before any of them
        assert len({o.params["prompt_program"]["key"] for o in outs}) == 1

    async def test_draw_seed_repeats_the_choices(self, writer):
        first = await _vary()
        again = await _vary(draw_seed=first.draw_seed)
        assert again.choices == first.choices and again.params["prompt"] == first.params["prompt"]

    async def test_keep_choices_hold(self, writer):
        for _ in range(8):
            out = await _vary(keep_choices={"pet": "gray parrot"})
            assert out.choices["pet"] == "gray parrot"
        out = await _vary(keep_choices={"Season": ["summer"]})  # by label
        assert out.choices["list1"] == "summer"

    async def test_unknown_choice_names_the_real_ones(self, writer):
        with pytest.raises(PromptHandlingError) as e:
            await _vary(keep_choices={"hat": "bowler"})
        msg = str(e.value)
        assert msg.startswith('"hat" isn\'t a choice in this prompt. Its choices are: ')
        assert "pet" in msg and msg.endswith("Nothing was generated.")

    async def test_detail_level_follows_enhance_prompt(self, writer, monkeypatch):
        seen = []
        import prompt_pipeline
        real = prompt_pipeline.run_prompt_pipeline

        async def spy(*a, **kw):
            seen.append(kw.get("level"))
            return await real(*a, **kw)

        monkeypatch.setattr(prompt_pipeline, "run_prompt_pipeline", spy)
        await _vary()                       # prose model, omitted: Yours
        await _vary(enhance=False)          # Yours
        await _vary(enhance=True)           # High
        monkeypatch.setattr(gen, "native_prompt_format", lambda *a, **k: "FLUX.3 Klein")
        await _vary()                       # a model with its own format, omitted: Medium
        assert seen == ["off", "off", "expand", "fill"]

    async def test_no_chat_model_still_runs_on_the_filled_prompt(self, writer, monkeypatch):
        """Neither the slot reader nor Improve stops a run: with no chat model the prompt
        goes as filled, and the record says Improve fell back."""
        from fastapi import HTTPException
        from prompt_programs import program
        import routes.prompt_enhancement as pe

        async def unconfigured(*a, **kw):
            raise HTTPException(status_code=424, detail={"code": "llm_not_configured",
                                                         "message": "No chat model is set up."})

        monkeypatch.setattr(program, "ask_model", unconfigured)
        monkeypatch.setattr(pe, "improve_prompt", unconfigured)
        out = await _vary(enhance=True)
        record = out.params["prompt_program"]
        assert record["improve"]["improved"] == "fallback" and out.params["prompt"] == record["sent"]

    @pytest.mark.parametrize("mode", ["audio", "minimax-h3", "edit"])
    async def test_tools_that_cant_vary_say_so_and_generate_nothing(self, prose_model, monkeypatch, mode):
        monkeypatch.setattr(gen, "prompt_enhance_context", lambda *a, **k: {
            "model": "m", "mode": mode, "program_supported": False, "schema_props": {}, "enhance": {}})
        with pytest.raises(PromptHandlingError) as e:
            await _direct("hello <friend> {{nobody}}", vary=True)
        assert str(e.value) == ph.CANT_VARY and not prose_model

    async def test_vary_needs_a_prompt(self, prose_model):
        with pytest.raises(PromptHandlingError, match="needs a prompt"):
            await _direct("  ", vary=True)

    def test_which_tools_offer_vary(self, monkeypatch):
        def offered(model, task, vendor=None):
            monkeypatch.setattr(gen, "_prompt_pipeline_context", lambda *a, **k: (model, vendor, task, {}))
            return gen.can_vary_prompt("t", task)

        assert offered("krea-2", "text-to-image") and offered("wan", "image-to-video")
        assert not offered("eleven_v4", "text-to-speech") and not offered("music_v2_5", "text-to-music")
        assert not offered("qwen-image-2.1", "image-to-image") and not offered("MiniMax H3", "text-to-video")
        assert not offered("ideogram:4@0", "text-to-image", "ideogram")


class TestRequestArguments:
    def test_popped_from_the_tool_call(self):
        kw = {"prompt": "x", "vary": "true", "keep_choices": '{"a": "b"}', "draw_seed": "12"}
        req = ph.request_from(kw, "auto")
        assert kw == {"prompt": "x"} and req.vary and req.keep_choices == {"a": "b"} and req.draw_seed == 12

    def test_bad_values_say_how_to_fix(self):
        with pytest.raises(PromptHandlingError, match="keep_choices must map"):
            ph.request_from({"keep_choices": ["outfit"]}, "auto")
        with pytest.raises(PromptHandlingError, match="draw_seed must be a whole number"):
            ph.request_from({"draw_seed": "soon"}, "auto")
