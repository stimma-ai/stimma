"""Server-side generate-time prompt pipeline (prompt_pipeline.py) — must stay
behaviorally identical to the frontend's promptProcessor.ts + useSubmissionQueue."""

from types import SimpleNamespace

import prompt_pipeline as pp
import pytest


# --- promptProcessor.ts ports (pure functions) --------------------------------

class TestVerbatim:
    def test_extract_and_restore_roundtrip(self):
        processed, segments = pp.extract_verbatim("a [red car] on a [wet road]")
        assert processed == "a __VERBATIM_A__ on a __VERBATIM_B__"
        assert [s["original"] for s in segments] == ["red car", "wet road"]
        assert pp.restore_verbatim(processed, segments) == "a [red car] on a [wet road]"

    def test_verify_detects_dropped_placeholder(self):
        _, segments = pp.extract_verbatim("[keep me]")
        assert pp.verify_verbatim_preserved("text __VERBATIM_A__ text", segments)
        assert not pp.verify_verbatim_preserved("text without placeholder", segments)

    def test_h3_existing_structure_is_not_mistaken_for_verbatim(self):
        prompt = (
            "integrated_multimodal_description: [Shot 1] A woman says: "
            "<d>[Hindi] [exact words]</d>"
        )
        processed, segments = pp.extract_verbatim(prompt, preserve_h3_structure=True)
        assert "[Shot 1]" in processed
        assert "<d>[Hindi]" in processed
        assert "__VERBATIM_A__" in processed
        assert [segment["original"] for segment in segments] == ["exact words"]

    def test_unwrap(self):
        assert pp.unwrap_verbatim("a [red car] here") == "a red car here"


class TestComments:
    def test_strips_comment_lines_and_collapses_blanks(self):
        prompt = "a cat\n# style note\n\n\n\nsitting on a mat\n  # indented comment"
        assert pp.strip_comments(prompt) == "a cat\n\nsitting on a mat"


class TestWildcards:
    def test_inline_expansion_picks_an_option(self):
        out = pp.expand_wildcards("a {red|blue} car")
        assert out in ("a red car", "a blue car")

    def test_single_option_unwraps(self):
        assert pp.expand_wildcards("a {red} car") == "a red car"

    def test_unresolved_named_token_survives_inline_pass(self):
        assert pp.expand_wildcards("a {{unknown}} thing") == "a {{unknown}} thing"

    def test_named_wildcard_random_pick(self):
        out = pp.expand_named_wildcards("a {{color}} car", [{"name": "color", "values": ["teal"]}])
        assert out == "a teal car"

    def test_segments_win_over_wildcards_and_match_case_insensitively(self):
        out = pp.expand_named_wildcards(
            "{{Style}}",
            [{"name": "style", "values": ["from-wildcard"]}],
            [{"name": "STYLE", "content": "from-segment"}],
        )
        assert out == "from-segment"

    def test_unknown_name_left_as_is(self):
        assert pp.expand_named_wildcards("{{nope}}", [{"name": "other", "values": ["x"]}]) == "{{nope}}"


class TestProcessFinalPrompt:
    def test_resolve_wildcards_for_llm_preserves_comments_and_verbatim(self):
        out = pp.resolve_wildcards_for_llm(
            "{{scene}}\n# keep as guidance\n[exact {tone|tone}]",
            wildcards=[],
            segments=[{"name": "scene", "content": "a {red|red} fox"}],
        )
        assert out == "a red fox\n# keep as guidance\n[exact tone]"


class TestH3ReferenceContextValidation:
    def test_requires_every_model_visible_reference_tag(self):
        manifest = [
            {"label": "Picture 1", "kind": "image"},
            {"label": "Audio 1", "kind": "video_audio"},
            {"label": "Video 1", "kind": "video"},
            {"label": "Audio 2", "kind": "audio"},
        ]
        complete = (
            "integrated_multimodal_description: <Picture 1> supplies the subject; "
            "<Audio 1> supplies the voice; <Video 1> supplies the movement; "
            "<Audio 2> supplies the score.\n"
            "overall_soundscape: Use the referenced voice.\n"
            "non_diegetic_music: Use the referenced score."
        )

        assert pp._valid_h3_context_ir(complete, "ref2va", 8, manifest)
        assert not pp._valid_h3_context_ir(
            complete.replace("<Video 1>", "the video"),
            "ref2va",
            8,
            manifest,
        )

    def test_rejects_dialogue_not_grounded_in_user_input(self):
        silent = (
            "integrated_multimodal_description: [Shot 1] The sign reads \"OPEN LATE\".\n\n"
            "overall_soundscape: Room tone.\n\nnon_diegetic_music: N/A"
        )
        invented = silent.replace(
            "The sign reads \"OPEN LATE\".",
            "The sign reads \"OPEN LATE\" as a woman (S1) says: <d>[English] Welcome.</d>",
        )
        assert pp._valid_h3_context_ir(
            silent, "t2va", 5, source_prompt='the sign reads "OPEN LATE"'
        )
        assert not pp._valid_h3_context_ir(
            invented, "t2va", 5, source_prompt='the sign reads "OPEN LATE"'
        )

    def test_accepts_only_user_supplied_dialogue_words(self):
        supplied = (
            "integrated_multimodal_description: [Shot 1] A woman (S1) says: "
            "<d>[English] Welcome.</d>\n\noverall_soundscape: Room tone.\n\n"
            "non_diegetic_music: N/A"
        )
        assert pp._valid_h3_context_ir(
            supplied, "t2va", 5, source_prompt='a woman says "Welcome."'
        )
        assert not pp._valid_h3_context_ir(
            supplied.replace("Welcome.", "Welcome home."),
            "t2va",
            5,
            source_prompt='a woman says "Welcome."',
        )

    def test_full_resolution_order(self):
        # {{name}} expands first so segment content gets further processing.
        out = pp.process_final_prompt(
            "{{scene}}\n# a comment\n[verbatim text] and {only}",
            wildcards=[],
            segments=[{"name": "scene", "content": "# seg comment\na {lone} wolf"}],
        )
        assert out == "a lone wolf\nverbatim text and only"


class TestIdeogramDetection:
    def test_matches_toolview_isideogram4(self):
        assert pp.is_ideogram4("ideogram", "ideogram:4@0")
        assert pp.is_ideogram4("Ideogram", "Ideogram 4.0")
        assert not pp.is_ideogram4("ideogram", "ideogram:3@1")
        assert not pp.is_ideogram4("openai", "ideogram:4@0")
        assert not pp.is_ideogram4(None, "ideogram:4@0")


# --- Orchestration (mirrors submitJobAsync steps 1-4) ---------------------------

def _db(session_factory=None):
    return SimpleNamespace(async_session_maker=session_factory)


class TestRunPromptPipeline:
    async def test_h3_context_reaches_enhancer_and_skips_generic_translation(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        seen = {}

        async def fake_improve(request, session):
            seen["request"] = request
            return pe.ImprovePromptResponse(
                improved_prompt="How the reference pictures align with the target video — "
                "Picture 1 (from Shot 1) aligns with the 0.00-second mark of the target video; "
                "Picture 2 (from Shot 1) aligns with the 8.00-second mark of the target video.\n\n"
                "integrated_multimodal_description: [Shot 1] A cyclist rides.\n\n"
                "overall_soundscape: Wind and tires.\n\nnon_diegetic_music: N/A"
            )

        async def fail_translate(request):
            raise AssertionError("H3 Context-IR must remain English and must not be generically translated")

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        monkeypatch.setattr(pe, "translate_prompt", fail_translate)

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a cyclist rides",
            {
                "autoImprove": {"enabled": True},
                "translate": {"enabled": True, "language": "zh-Hans"},
            },
            model="minimax-h3-i2v",
            is_video=True,
            h3_task="fl2va",
            h3_duration=8,
            h3_media_ids=[11, 22],
            h3_generate_audio=False,
            prompt_preload={
                "originalPrompt": "a cyclist rides",
                "processedPrompt": "a cyclist rides",
                "improvedPrompt": "stale generic warm result",
                "instructions": None,
                "model": "minimax-h3-i2v",
                "isVideo": True,
                "isAudio": False,
                "inputImageCount": 0,
                "promptSourcesSignature": pp.prompt_sources_signature([], []),
            },
        )

        request = seen["request"]
        assert request.h3_task == "fl2va"
        assert request.h3_duration == 8
        assert request.h3_media_ids == [11, 22]
        assert request.h3_generate_audio is False
        assert out.startswith("How the reference pictures align with the target video —")
        assert "[Shot 1]" in out

    async def test_h3_retries_when_context_ir_shape_is_missing(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        attempts = []

        async def fake_improve(request, session):
            attempts.append(request)
            if len(attempts) == 1:
                return pe.ImprovePromptResponse(improved_prompt="a generic cinematic paragraph")
            return pe.ImprovePromptResponse(
                improved_prompt="integrated_multimodal_description: [Shot 1] A baker works.\n\n"
                "overall_soundscape: Quiet room tone.\n\nnon_diegetic_music: N/A"
            )

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a baker works",
            {"autoImprove": {"enabled": True}},
            model="minimax-h3-t2v",
            is_video=True,
            h3_task="t2va",
            h3_duration=5,
        )

        assert len(attempts) == 2
        assert out.startswith("integrated_multimodal_description:")
        assert "[Shot 1]" in out

    async def test_h3_sends_the_prompt_as_given_when_every_attempt_invents_dialogue(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        attempts = []

        async def fake_improve(request, session):
            attempts.append(request)
            return pe.ImprovePromptResponse(
                improved_prompt="integrated_multimodal_description: [Shot 1] "
                "A baker (S1) says: <d>[English] Fresh bread!</d>\n\n"
                "overall_soundscape: Quiet room tone.\n\nnon_diegetic_music: N/A"
            )

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        original = "a baker opens the shop"
        outcome = {}
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            original,
            {"autoImprove": {"enabled": True}},
            model="minimax-h3-t2v",
            is_video=True,
            h3_task="t2va",
            h3_duration=5,
            outcome=outcome,
        )
        assert len(attempts) == 3
        # A bad rewrite never stops the run: the caller's own words go.
        assert out == original
        assert outcome["improved"] == "fallback"
        assert outcome["reason"] == "the rewrite kept adding spoken lines that were not asked for"
        # Later attempts are told what went wrong.
        assert attempts[0].instructions is None
        assert "did not supply" in attempts[1].instructions

    async def test_h3_talking_scene_without_words_is_shown_not_voiced(
        self, generation_app, generation_db_session, monkeypatch
    ):
        """Talking asked for with no words given is shown, not voiced: a rewrite with no
        dialogue blocks keeps the request, so it is used."""
        import routes.prompt_enhancement as pe

        attempts = []

        async def fake_improve(request, session):
            attempts.append(request)
            return pe.ImprovePromptResponse(
                improved_prompt="integrated_multimodal_description: [Shot 1] "
                "A baker talks warmly to the camera.\n\n"
                "overall_soundscape: Quiet room tone.\n\nnon_diegetic_music: N/A"
            )

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        original = "a baker speaks to the camera about the morning bread"
        outcome = {}
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            original,
            {"autoImprove": {"enabled": True}},
            model="minimax-h3-t2v",
            is_video=True,
            h3_task="t2va",
            h3_duration=5,
            outcome=outcome,
        )
        assert len(attempts) == 1
        assert out.startswith("integrated_multimodal_description: [Shot 1] A baker talks warmly")
        assert outcome["improved"] == "true"

    async def test_h3_retries_dropped_lines_when_words_were_given(
        self, generation_app, generation_db_session, monkeypatch
    ):
        """Dropping quoted lines is the model's slip: retrying can fix it."""
        import routes.prompt_enhancement as pe

        attempts = []

        async def fake_improve(request, session):
            attempts.append(request)
            line = "" if len(attempts) == 1 else " (S1) says: <d>[English] Fresh bread!</d>"
            return pe.ImprovePromptResponse(
                improved_prompt=f"integrated_multimodal_description: [Shot 1] A baker{line}\n\n"
                "overall_soundscape: Quiet room tone.\n\nnon_diegetic_music: N/A"
            )

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            'a baker says "Fresh bread!"',
            {"autoImprove": {"enabled": True}},
            model="minimax-h3-t2v",
            is_video=True,
            h3_task="t2va",
            h3_duration=5,
        )
        assert len(attempts) == 2
        assert "<d>[English] Fresh bread!</d>" in out
        assert "dropped the spoken lines" in attempts[1].instructions

    async def test_h3_pinned_speech_is_described_not_quoted(
        self, generation_app, generation_db_session, monkeypatch
    ):
        """Speech pinned as sound carries the words: the rewriter is told so, a rewrite
        with no lines passes on the first attempt, and an invented line is refused."""
        import routes.prompt_enhancement as pe

        attempts = []
        replies = [
            "integrated_multimodal_description: [Shot 1] A baker (S1) says: "
            "<d>[English] Knead it slowly.</d>\n\noverall_soundscape: Room tone.\n\nnon_diegetic_music: N/A",
            "integrated_multimodal_description: [Shot 1] A baker talks warmly to the camera, "
            "lips moving with her words.\n\noverall_soundscape: Room tone.\n\nnon_diegetic_music: N/A",
        ]

        async def fake_improve(request, session):
            attempts.append(request)
            return pe.ImprovePromptResponse(improved_prompt=replies[len(attempts) - 1])

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        manifest = [{"kind": "keyframe", "at": 0.0, "length": 5.17, "sound": True, "picture": False}]
        outcome = {}
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a baker speaks to the camera about kneading",
            {"autoImprove": {"enabled": True}},
            model="minimax-h3-t2v",
            is_video=True,
            h3_task="t2va",
            h3_duration=5,
            h3_reference_manifest=manifest,
            outcome=outcome,
        )
        assert len(attempts) == 2
        assert "<d>" not in out and "lips moving" in out
        assert outcome["improved"] == "true"
        # The retry keeps the person talking; it only asks for no new lines.
        retry = attempts[1].instructions
        assert "still talk" in retry and "no new <d> blocks" in retry
        # Pinned sound isn't always speech: narration and music keep their role.
        assert "narration, music" in retry
        assert "nonverbal" not in retry
        # The rewriter's own instructions name the pinned span and ask for no lines.
        guidance = pe._h3_dialogue_guidance(attempts[0].prompt, attempts[0].h3_reference_manifest)
        assert "from 0.00 to 5.17 seconds" in guidance
        assert "no <d> blocks" in guidance
        assert "PRESERVING DIALOGUE" not in guidance
        assert "music" in guidance and "lip-syncs" not in guidance

    async def test_h3_failure_names_the_attempt_count(
        self, generation_app, generation_db_session, monkeypatch
    ):
        """Classic Improve without an outcome still learns why, in plain words."""
        import routes.prompt_enhancement as pe
        from fastapi import HTTPException

        async def fake_improve(request, session):
            return pe.ImprovePromptResponse(
                improved_prompt="integrated_multimodal_description: [Shot 1] A baker talks.\n\n"
                "overall_soundscape: Room tone.\n\nnon_diegetic_music: N/A"
            )

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        with pytest.raises(HTTPException) as raised:
            await pp._improve_with_verbatim_protection(
                _db(generation_db_session), 'a baker says "fresh bread"', instructions=None,
                model="minimax-h3-t2v", is_video=True, is_audio=False, input_image_count=0,
                audio_conditioned=False, media_id=None, h3_task="t2va", h3_duration=5, h3_media_ids=None,
                h3_reference_manifest=None, h3_generate_audio=True, project_id=None,
            )
        message = raised.value.detail["message"]
        assert message.startswith("Prompt enhancement failed after 3 attempts: the rewrite dropped the spoken lines")
        assert pp._unusable_reply_reason(raised.value) == "the rewrite dropped the spoken lines"

    async def test_h3_preserves_structure_but_unwraps_user_verbatim(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        async def fake_improve(request, session):
            assert "__VERBATIM_A__" in request.prompt
            return pe.ImprovePromptResponse(
                improved_prompt="integrated_multimodal_description: [Shot 1] "
                "The sign reads __VERBATIM_A__.\n\noverall_soundscape: Room tone.\n\n"
                "non_diegetic_music: N/A"
            )

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "the sign reads [OPEN LATE]",
            {"autoImprove": {"enabled": True}},
            model="minimax-h3-t2v",
            is_video=True,
            h3_task="t2va",
            h3_duration=5,
        )

        assert "[Shot 1]" in out
        assert "<d>" not in out
        assert "reads OPEN LATE" in out
        assert "[OPEN LATE]" not in out

    async def test_enhance_then_translate_then_resolve(self, generation_app, generation_db_session, monkeypatch):
        import routes.prompt_enhancement as pe

        calls = []

        async def fake_improve(request, session):
            calls.append(("improve", request))
            return pe.ImprovePromptResponse(improved_prompt="ENHANCED {a|a} prompt")

        async def fake_translate(request):
            calls.append(("translate", request))
            return pe.TranslatePromptResponse(translated_prompt=request.prompt.replace("ENHANCED", "TRANSLATED"))

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        monkeypatch.setattr(pe, "translate_prompt", fake_translate)

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "orbit the camera slowly",
            {
                "autoImprove": {"enabled": True, "instructions": "keep it short"},
                "translate": {"enabled": True, "language": "zh-Hans"},
            },
            model="wan-2.7",
            is_video=True,
            media_id=123,
        )

        # Order: improve → translate → final resolve (inline wildcard expanded last)
        assert [name for name, _ in calls] == ["improve", "translate"]
        improve_req = calls[0][1]
        assert improve_req.prompt == "orbit the camera slowly"
        assert improve_req.instructions == "keep it short"
        assert improve_req.is_video is True
        assert improve_req.media_id == 123
        translate_req = calls[1][1]
        assert translate_req.prompt == "ENHANCED {a|a} prompt"
        assert translate_req.target_language == "Simplified Chinese"
        assert out == "TRANSLATED a prompt"

    async def test_resolves_wildcards_before_enhance(self, generation_app, generation_db_session, monkeypatch):
        import routes.prompt_enhancement as pe

        monkeypatch.setattr(
            pp,
            "_profile_wildcards_and_segments",
            lambda profile_id: (
                [{"name": "animal", "values": ["fox"]}],
                [{"name": "scene", "content": "with {red|red} fur"}],
            ),
        )

        seen = {}

        async def fake_improve(request, session):
            seen["prompt"] = request.prompt
            return pe.ImprovePromptResponse(improved_prompt=f"better {request.prompt} plus {{spark|spark}}")

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a {{animal}} {{scene}}\n# lighting note\n[exact words]",
            {"autoImprove": {"enabled": True, "instructions": ""}},
            profile_id="profile-test",
        )

        assert seen["prompt"] == "a fox with red fur\n# lighting note\n__VERBATIM_A__"
        assert out == "better a fox with red fur\nexact words plus spark"

    async def test_verbatim_survives_enhance_via_retry(self, generation_app, generation_db_session, monkeypatch):
        import routes.prompt_enhancement as pe

        attempts = []

        async def fake_improve(request, session):
            attempts.append(request.prompt)
            # Drop the placeholder twice, keep it on the third attempt.
            if len(attempts) < 3:
                return pe.ImprovePromptResponse(improved_prompt="rewrite without placeholder")
            return pe.ImprovePromptResponse(improved_prompt=f"better {request.prompt}")

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "[exact words] and more",
            {"autoImprove": {"enabled": True, "instructions": ""}},
        )
        assert len(attempts) == 3
        # The LLM saw placeholders, never the bracket text.
        assert "__VERBATIM_A__" in attempts[0]
        assert "[exact words]" not in attempts[0]
        # Restored, then unwrapped by final processing.
        assert "exact words" in out
        assert "__VERBATIM_A__" not in out

    async def test_enhance_sends_the_prompt_as_given_when_verbatim_never_survives(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        async def fake_improve(request, session):
            return pe.ImprovePromptResponse(improved_prompt="always drops it")

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)

        outcome = {}
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "[exact words] scene",
            {"autoImprove": {"enabled": True, "instructions": ""}},
            outcome=outcome,
        )
        assert out == "exact words scene"
        assert outcome["improved"] == "fallback"
        assert "protected text" in outcome["reason"]

    async def test_unknown_translate_language_is_noop(self, generation_app, monkeypatch):
        import routes.prompt_enhancement as pe

        async def fail(request):
            raise AssertionError("translate must be skipped for unknown codes")

        monkeypatch.setattr(pe, "translate_prompt", fail)

        out = await pp.run_prompt_pipeline(
            _db(),
            "as stored",
            {"autoImprove": {"enabled": False, "instructions": ""}, "translate": {"enabled": True, "language": "xx"}},
        )
        assert out == "as stored"

    async def test_final_processing_runs_without_any_options(self, generation_app):
        out = await pp.run_prompt_pipeline(
            _db(),
            "# comment\na [red] {dog|dog}",
            None,
        )
        assert out == "a red dog"

    async def test_ideogram_json_mode_skips_text_rewrite_and_runs_last(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        async def fail_improve(request, session):
            raise AssertionError("text rewrite must not run in ideogram-json mode")

        seen = {}

        async def fake_json(request):
            seen["prompt"] = request.prompt
            seen["size"] = (request.width, request.height)
            return pe.IdeogramJsonResponse(json_prompt='{"scene": "resolved"}')

        monkeypatch.setattr(pe, "improve_prompt", fail_improve)
        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_json)

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a {sign|sign} that says [OPEN]",
            {"autoImprove": {"enabled": True, "instructions": ""}},
            model="ideogram:4@0",
            model_vendor="ideogram",
            width=1024,
            height=768,
        )
        # JSON conversion sees the fully-resolved prompt and the real canvas.
        assert seen["prompt"] == "a sign that says OPEN"
        assert seen["size"] == (1024, 768)
        assert out == '{"scene": "resolved"}'

    async def test_ideogram_json_mode_honors_explicit_frontend_mode(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        async def fail_improve(request, session):
            raise AssertionError("explicit ideogram-json mode must skip text rewrite")

        async def fake_json(request):
            return pe.IdeogramJsonResponse(json_prompt='{"scene": "from mode"}')

        monkeypatch.setattr(pe, "improve_prompt", fail_improve)
        monkeypatch.setattr(pe, "prompt_to_ideogram_json", fake_json)

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a poster",
            {"autoImprove": {"enabled": True, "mode": "ideogram-json"}},
            model=None,
            model_vendor=None,
        )

        assert out == '{"scene": "from mode"}'

    async def test_profile_wildcards_are_used(self, generation_app, monkeypatch):
        monkeypatch.setattr(
            pp,
            "_profile_wildcards_and_segments",
            lambda profile_id: (
                [{"name": "animal", "values": ["fox"]}],
                [{"name": "style", "content": "watercolor"}],
            ),
        )
        out = await pp.run_prompt_pipeline(
            _db(),
            "a {{animal}} in {{style}}",
            None,
            profile_id="profile-test",
        )
        assert out == "a fox in watercolor"

    async def test_matching_prompt_preload_skips_live_improve(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        wildcards = [{"name": "animal", "values": ["fox"]}]
        segments = [{"name": "style", "content": "watercolor"}]
        monkeypatch.setattr(pp, "_profile_wildcards_and_segments", lambda profile_id: (wildcards, segments))

        async def fail_improve(request, session):
            raise AssertionError("matching preload should skip live improve")

        monkeypatch.setattr(pe, "improve_prompt", fail_improve)

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a {{animal}} in {{style}}",
            {"autoImprove": {"enabled": True, "instructions": "make it vivid"}},
            model="flux-dev",
            profile_id="profile-test",
            prompt_preload={
                "originalPrompt": "a {{animal}} in {{style}}",
                "processedPrompt": "a fox in watercolor",
                "improvedPrompt": "a vivid fox in watercolor",
                "instructions": "make it vivid",
                "model": "flux-dev",
                "isVideo": False,
                "isAudio": False,
                "inputImageCount": 0,
                "promptSourcesSignature": pp.prompt_sources_signature(wildcards, segments),
            },
        )

        assert out == "a vivid fox in watercolor"

    async def test_prompt_preload_normalizes_instruction_whitespace(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        async def fail_improve(request, session):
            raise AssertionError("matching preload should tolerate instruction whitespace")

        monkeypatch.setattr(pe, "improve_prompt", fail_improve)

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a handbag",
            {"autoImprove": {"enabled": True, "instructions": "  make it vivid  "}},
            model="flux-dev",
            prompt_preload={
                "originalPrompt": "a handbag",
                "processedPrompt": "a handbag",
                "improvedPrompt": "a vivid handbag",
                "instructions": "make it vivid",
                "model": "flux-dev",
                "isVideo": False,
                "isAudio": False,
                "inputImageCount": 0,
                "promptSourcesSignature": pp.prompt_sources_signature([], []),
            },
        )

        assert out == "a vivid handbag"

    async def test_stale_prompt_preload_falls_back_to_live_improve(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        calls = []

        async def fake_improve(request, session):
            calls.append(request)
            return pe.ImprovePromptResponse(improved_prompt="live improved prompt")

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "original prompt",
            {"autoImprove": {"enabled": True, "instructions": "current instructions"}},
            model="flux-dev",
            prompt_preload={
                "originalPrompt": "original prompt",
                "processedPrompt": "original prompt",
                "improvedPrompt": "stale improved prompt",
                "instructions": "old instructions",
                "model": "flux-dev",
                "isVideo": False,
                "isAudio": False,
                "inputImageCount": 0,
                "promptSourcesSignature": pp.prompt_sources_signature([], []),
            },
        )

        assert out == "live improved prompt"
        assert len(calls) == 1
        assert calls[0].instructions == "current instructions"

    async def test_preload_warmed_without_audio_is_not_reused_once_a_track_is_attached(
        self, generation_app, generation_db_session, monkeypatch
    ):
        """A supplied soundtrack changes the enhancement, so a pool warmed before
        the user attached one must not be served to that submit."""
        import routes.prompt_enhancement as pe

        calls = []

        async def fake_improve(request, session):
            calls.append(request)
            return pe.ImprovePromptResponse(improved_prompt="live improved prompt")

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)

        preload = {
            "originalPrompt": "she turns to the camera",
            "processedPrompt": "she turns to the camera",
            "improvedPrompt": "warmed improved prompt",
            "instructions": None,
            "model": "ltx-2.3",
            "isVideo": True,
            "isAudio": False,
            "inputImageCount": 0,
            "audioConditioned": False,
            "promptSourcesSignature": pp.prompt_sources_signature([], []),
        }

        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "she turns to the camera",
            {"autoImprove": {"enabled": True}},
            model="ltx-2.3",
            is_video=True,
            audio_conditioned=True,
            prompt_preload=preload,
        )
        assert out == "live improved prompt"
        assert len(calls) == 1
        assert calls[0].audio_conditioned is True

        # Same preload, same flag → reused without an LLM call.
        preload["audioConditioned"] = True
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "she turns to the camera",
            {"autoImprove": {"enabled": True}},
            model="ltx-2.3",
            is_video=True,
            audio_conditioned=True,
            prompt_preload=preload,
        )
        assert out == "warmed improved prompt"
        assert len(calls) == 1


class TestUnconfiguredLlm:
    """Enabled enhancement requires a working assistant."""

    async def test_not_configured_blocks_enabled_enhancement(
        self, generation_app, generation_db_session, monkeypatch
    ):
        from fastapi import HTTPException
        import routes.prompt_enhancement as pe

        async def not_configured_improve(request, session):
            raise HTTPException(
                status_code=400,
                detail={"code": "llm_not_configured", "message": "No chat model is configured."},
            )

        async def not_configured_translate(request):
            raise HTTPException(
                status_code=400,
                detail={"code": "llm_not_configured", "message": "No chat model is configured."},
            )

        monkeypatch.setattr(pe, "improve_prompt", not_configured_improve)
        monkeypatch.setattr(pe, "translate_prompt", not_configured_translate)

        with pytest.raises(HTTPException) as exc:
            out = await pp.run_prompt_pipeline(
                _db(generation_db_session),
                "a red fox in the snow",
                {
                    "autoImprove": {"enabled": True},
                    "translate": {"enabled": True, "language": "zh-Hans"},
                },
            )
        assert exc.value.detail["code"] == "llm_not_configured"

    async def test_other_llm_failures_still_propagate(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import pytest
        from fastapi import HTTPException
        import routes.prompt_enhancement as pe

        async def broken_improve(request, session):
            raise HTTPException(
                status_code=400,
                detail={"code": "llm_insufficient_balance", "message": "No credits."},
            )

        monkeypatch.setattr(pe, "improve_prompt", broken_improve)

        with pytest.raises(HTTPException) as exc:
            await pp.run_prompt_pipeline(
                _db(generation_db_session),
                "a red fox in the snow",
                {"autoImprove": {"enabled": True}},
            )
        assert exc.value.detail["code"] == "llm_insufficient_balance"


def test_image_tags_in_range_rejects_invented_references_only():
    from prompt_pipeline import _image_tags_in_range

    assert _image_tags_in_range("Replace the sky in <image1> with <image2>'s sunset", 2, "sunset sky")
    assert not _image_tags_in_range("Dress <image1> in the coat from <image3>", 2, "coat swap")
    # A tag the user wrote survives even when it points past the inputs.
    assert _image_tags_in_range("Use <image4> as the style", 1, "style from <image4>")

@pytest.mark.parametrize(('candidate', 'source', 'context', 'reason'), [
    ('', 'a cat', {}, 'empty prompt'),
    ('   ', 'a cat', {}, 'empty prompt'),
    ('a generic paragraph', 'a cyclist rides', {'h3_task': 't2va', 'is_video': True}, 'wrong layout for this video model'),
    ('Use <image3>', 'edit the photo', {'input_image_count': 1}, 'image that was not supplied'),
])
async def test_invalid_enhancement_submits_the_prompt_as_given(
    generation_client, output_folder, monkeypatch, candidate, source, context, reason
):
    import routes.prompt_enhancement as pe
    from unittest.mock import AsyncMock, patch

    improve = AsyncMock(return_value=pe.ImprovePromptResponse(improved_prompt=candidate))
    monkeypatch.setattr(pe, 'improve_prompt', improve)
    queue = AsyncMock()
    queue.submit_job = AsyncMock(return_value=7)
    with patch('generation_queue.get_generation_queue', return_value=queue):
        # Supply the model context at the descriptor boundary, then run the real
        # submission and prompt pipeline to prove nothing reaches the queue.
        model = 'minimax-h3' if context.get('h3_task') else 'flux1-dev'
        schema = {'input_images': {'type': 'array'}} if context.get('input_image_count') else {}
        parameters = {'prompt': source}
        if context.get('input_image_count'):
            parameters['input_images'] = ['input.png']
        with patch('routes.generation._prompt_pipeline_context', return_value=(
            model, None, 'text-to-video' if context.get('is_video') else 'image-to-image', schema
        )):
            response = await generation_client.post('/api/generate/submit', json={
                'tool_id': 'test:text-to-image', 'parameters': parameters,
                'folder_path': output_folder, 'task_type': 'text-to-video' if context.get('is_video') else 'image-to-image',
                'prompt_options': {'autoImprove': {'enabled': True}},
            })
    assert response.status_code == 200, response.text
    assert improve.await_count == 3
    queue.submit_job.assert_awaited_once()
    assert queue.submit_job.await_args.kwargs['parameters']['prompt'] == source

async def test_unchanged_cached_rewrite_runs_live_enhancement(
    generation_app, generation_db_session, monkeypatch
):
    import routes.prompt_enhancement as pe
    from unittest.mock import AsyncMock

    prompt = 'Joshua posing for a photo in a room'
    improve = AsyncMock(return_value=pe.ImprovePromptResponse(improved_prompt='A detailed portrait of Joshua.'))
    monkeypatch.setattr(pe, 'improve_prompt', improve)
    result = await pp.run_prompt_pipeline(
        _db(generation_db_session), prompt, {'autoImprove': {'enabled': True}},
        prompt_preload={
            'originalPrompt': prompt, 'processedPrompt': prompt, 'improvedPrompt': prompt,
            'promptSourcesSignature': pp.prompt_sources_signature([], []),
        },
    )
    assert result == 'A detailed portrait of Joshua.'
    improve.assert_awaited_once()


def test_h3_problem_codes_and_text_free_stats():
    body = (
        "integrated_multimodal_description: [Shot 1] A baker (S1) says: <d>[English] {line}</d>\n\n"
        "overall_soundscape: Room tone.\n\nnon_diegetic_music: N/A"
    )
    source = 'A baker says "Fresh bread, come and get it."'
    assert pp._h3_context_ir_problem(
        body.format(line="Fresh bread, come and get it."), "t2va", 5, source_prompt=source
    ) is None
    assert pp._h3_context_ir_problem(
        body.format(line="Fresh warm bread, come and get it."), "t2va", 5, source_prompt=source
    ) == "dialogue_changed"
    assert pp._h3_context_ir_problem(
        body.format(line="Hello."), "t2va", 5, source_prompt="a baker opens the shop"
    ) == "dialogue_invented"
    assert pp._h3_context_ir_problem("no fields here", "t2va", 5) == "format"

    pinned = [{"kind": "keyframe", "at": 0.0, "length": 5.0, "sound": True, "picture": False}]
    assert pp._h3_context_ir_problem(
        body.format(line="Hello."), "t2va", 5, source_prompt="a baker talks", reference_manifest=pinned
    ) == "dialogue_over_pinned_speech"
    assert "nonverbal" not in pp._H3_PROBLEM_FEEDBACK["dialogue_over_pinned_speech"][2]

    stats = pp._h3_dialogue_stats(body.format(line="Fresh warm bread."), source)
    assert stats == "dialogue_blocks=1 ungrounded=1 source_quotes=1"
    assert "bread" not in stats.lower()


LORA_CONTEXT = [{"name": "mara", "trigger_words": ["ohwx mara"], "notes": "A specific person."}]


class TestLoraContext:
    @pytest.mark.asyncio
    async def test_enhancer_receives_notes_and_its_writing_is_trusted(
        self, generation_app, generation_db_session, monkeypatch
    ):
        """The improver is told the triggers and works them in itself (a phrase in its
        own words), so nothing is checked or added after it."""
        import routes.prompt_enhancement as pe

        seen = []

        async def fake_improve(request, session):
            seen.append(request)
            return pe.ImprovePromptResponse(improved_prompt="a woman reading on a train")

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "reading on a train",
            {"autoImprove": {"enabled": True}},
            lora_context=LORA_CONTEXT,
        )
        assert seen[0].lora_context == LORA_CONTEXT
        assert out == "a woman reading on a train"

    @pytest.mark.asyncio
    async def test_a_failed_improve_puts_triggers_at_the_front(
        self, generation_app, generation_db_session, monkeypatch
    ):
        import routes.prompt_enhancement as pe

        async def fake_improve(request, session):
            raise RuntimeError("the chat model is down")

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        outcome = {}
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "reading on a train",
            {"autoImprove": {"enabled": True}},
            lora_context=LORA_CONTEXT,
            level="expand",
            outcome=outcome,
        )
        assert outcome["improved"] == "fallback"
        assert out == "ohwx mara, reading on a train"

    @pytest.mark.asyncio
    async def test_a_kept_trigger_is_not_doubled_when_nothing_is_improved(
        self, generation_app, generation_db_session
    ):
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "[OHWX Mara] reading on a train",
            {"autoImprove": {"enabled": True}},
            lora_context=LORA_CONTEXT,
            level="off",
        )
        assert out == "OHWX Mara reading on a train"

    @pytest.mark.asyncio
    async def test_enhance_off_is_verbatim(self, generation_app, generation_db_session):
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session), "reading on a train", {}, lora_context=LORA_CONTEXT
        )
        assert out == "reading on a train"

    @pytest.mark.asyncio
    async def test_preload_for_other_loras_falls_through(self, generation_app, generation_db_session, monkeypatch):
        import routes.prompt_enhancement as pe
        from lora_notes import lora_context_signature

        calls = []

        async def fake_improve(request, session):
            calls.append(request)
            return pe.ImprovePromptResponse(improved_prompt="fresh ohwx mara")

        monkeypatch.setattr(pe, "improve_prompt", fake_improve)
        preload = {
            "originalPrompt": "reading",
            "processedPrompt": "reading",
            "promptSourcesSignature": pp.prompt_sources_signature([], []),
            "improvedPrompt": "warmed ohwx mara",
            "loraContextSignature": "",
        }
        options = {"autoImprove": {"enabled": True}}
        db = _db(generation_db_session)
        with_wrong = await pp.run_prompt_pipeline(db, "reading", options, lora_context=LORA_CONTEXT, prompt_preload=preload)
        assert with_wrong == "fresh ohwx mara"
        assert len(calls) == 1

        preload["loraContextSignature"] = lora_context_signature(LORA_CONTEXT)
        with_right = await pp.run_prompt_pipeline(db, "reading", options, lora_context=LORA_CONTEXT, prompt_preload=preload)
        assert with_right == "warmed ohwx mara"
        assert len(calls) == 1

    def test_guidance_appears_in_system_prompt_text(self):
        from routes.prompt_enhancement import _lora_guidance

        text = _lora_guidance(LORA_CONTEXT)
        assert "ohwx mara" in text and "A specific person." in text
        assert _lora_guidance([]) == ""


async def test_raw_prompts_pass_through_untouched():
    prompt = "a {red|blue} car, {{style}} [verbatim]\n# a note for the model"
    options = {"raw": True, "autoImprove": {"enabled": True}, "translate": {"enabled": True, "language": "fr"}}
    assert await pp.run_prompt_pipeline(None, prompt, options) == prompt


class TestModelReplyFallbacks:
    """A bad model reply in translation or Ideogram JSON sends the user's own
    words instead of failing the run (with or without a per-image level)."""

    async def test_ideogram_json_failure_sends_resolved_prompt(self, generation_app, generation_db_session, monkeypatch):
        from fastapi import HTTPException
        import routes.prompt_enhancement as pe

        async def bad_json(request):
            raise HTTPException(status_code=502, detail="The model returned invalid JSON for Ideogram. Try again.")

        monkeypatch.setattr(pe, "prompt_to_ideogram_json", bad_json)
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a {sign|sign} that says [OPEN]",
            {"autoImprove": {"enabled": True, "mode": "ideogram-json"}},
        )
        assert out == "a sign that says OPEN"

    @pytest.mark.parametrize("reply", ["", "   "])
    async def test_blank_translation_keeps_the_prompt(self, generation_app, generation_db_session, monkeypatch, reply):
        import routes.prompt_enhancement as pe

        async def blank(request):
            return pe.TranslatePromptResponse(translated_prompt=reply)

        monkeypatch.setattr(pe, "translate_prompt", blank)
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a red fox in the snow",
            {"translate": {"enabled": True, "language": "zh-Hans"}},
        )
        assert out == "a red fox in the snow"

    async def test_translation_timeout_keeps_the_prompt(self, generation_app, generation_db_session, monkeypatch):
        from fastapi import HTTPException
        import routes.prompt_enhancement as pe

        async def timeout(request):
            raise HTTPException(status_code=504, detail="Request timed out")

        monkeypatch.setattr(pe, "translate_prompt", timeout)
        out = await pp.run_prompt_pipeline(
            _db(generation_db_session),
            "a red fox in the snow",
            {"translate": {"enabled": True, "language": "zh-Hans"}},
        )
        assert out == "a red fox in the snow"


def test_h3_rewrite_gets_the_fixed_opening_line_from_code():
    """The model starts at the first field; the task's opening line is ours to add.
    Whatever came before the field (its own try at the line, copied instructions, a
    stray fence label) is dropped."""
    from routes.prompt_enhancement import h3_tidy_rewrite

    opening = (
        "For the target video, at 0.00 seconds into the target video, <Picture 1> "
        "(from [Shot 1]) is fully referenced."
    )
    body = (
        "integrated_multimodal_description: [Shot 1] The woman in Picture 1 turns.\n"
        "overall_soundscape: N/A\nnon_diegetic_music: N/A"
    )
    echoed = (
        f"{opening}\nPicture 1 already sets the style, the subjects, the place.\n\n"
        "Do not describe what the pictures show.\n\n" + body
    )
    assert h3_tidy_rewrite(echoed, "i2va", 5) == f"{opening}\n\n{body}"
    assert h3_tidy_rewrite(f"{opening}\n\n{body}", "i2va", 5) == f"{opening}\n\n{body}"
    assert h3_tidy_rewrite(body, "i2va", 5) == f"{opening}\n\n{body}"
    assert h3_tidy_rewrite("text\n" + body, "i2va", 5) == f"{opening}\n\n{body}"
    assert h3_tidy_rewrite("Here it is:\n" + body, "t2va", 5) == body
    assert h3_tidy_rewrite("no fields at all", "i2va", 5) == "no fields at all"


def test_h3_opening_line_names_the_final_shot():
    import prompt_pipeline as pp
    from routes.prompt_enhancement import h3_tidy_rewrite

    body = (
        "integrated_multimodal_description: [Shot 1] She turns. [Shot 2] At 00:03.000, the camera cuts "
        "to her hands.\n\noverall_soundscape: N/A\n\nnon_diegetic_music: N/A"
    )
    out = h3_tidy_rewrite(body, "fl2va", 8)
    assert "Picture 2 (from Shot 2) aligns with the 8.00-second mark" in out
    assert pp._h3_context_ir_problem(out, "fl2va", 8) is None
    out = h3_tidy_rewrite(body, "l2va", 6.5)
    assert "<Picture 1> (from [Shot 2]) aligns with the 6.50-second mark" in out
    assert pp._h3_context_ir_problem(out, "l2va", 6.5) is None


def test_h3_dialogue_blocks_are_tidied():
    """A speaker ID inside the block moves in front of it; quote marks around the line go."""
    import prompt_pipeline as pp
    from routes.prompt_enhancement import h3_tidy_rewrite

    body = (
        'integrated_multimodal_description: [Shot 1] She says <d>[English] (S1) "hello there"</d> and '
        'he answers <d>(S2) [English] Hi.</d> She adds <d>[English] He said "no" twice.</d>\n\n'
        "overall_soundscape: N/A\n\nnon_diegetic_music: N/A"
    )
    out = h3_tidy_rewrite(body, "t2va", 5)
    assert "She says (S1) <d>[English] hello there</d>" in out
    assert "he answers (S2) <d>[English] Hi.</d>" in out
    assert '<d>[English] He said "no" twice.</d>' in out
    source = 'she says "hello there", he says "Hi." and she says "He said no twice."'
    assert pp._h3_dialogue_problem(out, source) is None


@pytest.mark.parametrize("prompt, sent", [
    ("[flat] I never {liked|liked} him. [sighs]\n# tired", "[flat] I never liked him. [sighs]"),
    ("[Verse]\nhello\n[Chorus]\nhey", "[Verse]\nhello\n[Chorus]\nhey"),
])
async def test_audio_tools_keep_their_brackets(monkeypatch, prompt, sent):
    """[sighs] directs a speech model and [Verse] a music one; the rest of the prompt
    box's syntax still works there, and other tools still unwrap [exact text]."""
    monkeypatch.setattr(pp, "_profile_wildcards_and_segments", lambda profile_id: ([], []))
    assert await pp.run_prompt_pipeline(None, prompt, None, is_audio=True) == sent
    assert "[" not in await pp.run_prompt_pipeline(None, prompt, None)
