"""Profile-level prompt history rules at the queue and media boundaries."""

import json

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from config import ProfileConfig, Settings, detect_config_changes, get_settings
from database import GenerationJob, MediaItem
from prompt_history_rewrite import ReplacementPlan, Rule, rewrite_structured_text
from prompt_rewrite import PromptRewrite
from providers.base import ExecutionResult


def test_profile_local_yaml_and_reload(tmp_path, monkeypatch):
    monkeypatch.setattr("app_dirs.get_profile_dir", lambda pid: tmp_path / pid)
    path = tmp_path / "config.yaml"
    path.write_text(r"""
server: {port: 0, log_level: WARNING}
clip: {model: ViT-g-14, pretrained: laion2b_s12b_b42k, batch_size: 50}
face_detection: {enabled: false}
profiles:
  - id: plain
    name: Plain
  - id: special
    name: Special
    prompt_rewrite:
      replace:
        - ['Jane Doe', 'a person']
        - ['Jane', 'someone']
      ignore_case: true
      word_boundary: true
      regex:
        - ['\b[A-Z]{2}\d{4}\b', '[id]']
""")
    settings = Settings.load_config(path)
    assert settings.get_profile("plain").prompt_rewrite is None
    special = settings.get_profile("special")
    assert special.prompt_rewrite.text("JANE DOE, jane_ab1234 Janet") == "a person, someone_ab1234 Janet"
    assert special.prompt_rewrite.text("ab1234") == "[id]"
    assert "Jane" not in repr(special)
    assert "prompt_rewrite" not in special.model_dump()
    path.write_text(path.read_text().replace("a person", "someone else"))
    assert "profiles" in detect_config_changes(settings, Settings.load_config(path))


@pytest.mark.parametrize("rules", [
    {"replace": [["", "x"]]},
    {"replace": [["Sensitive", "Sensitive too"]]},
    {"replace": [["Sensitive", "ok"], ["sensitive", "ok"]], "ignore_case": True},
    {"regex": [["(Sensitive", "x"]]},
    {"regex": [["Sensitive*", "x"]], "typo": "Sensitive"},
    {"regex": [[".*", "x"]]},
])
def test_bad_rules_are_rejected_without_echoing_values(rules):
    with pytest.raises(ValidationError) as exc:
        ProfileConfig(id="p", name="P", database="test.db", prompt_rewrite=rules)
    assert "Sensitive" not in str(exc.value)


@pytest.mark.parametrize("ignore_case", [False, True])
@pytest.mark.parametrize("word_boundary", [False, True])
def test_matches_cli_literals_and_nested_json(ignore_case, word_boundary):
    pairs = [("age", "years"), ("age 19", "adult"), ("|14", "|x"), ("José", "J")]
    flags = dict(ignore_case=ignore_case, word_boundary=word_boundary)
    rules = PromptRewrite(replace=pairs, **flags)
    cli = ReplacementPlan([Rule(*pair) for pair in pairs], **flags)
    for value in [
        "age 19 / AGE 19 / page 19 / age 190 / _age_19 / x|14 / |140 / José",
        json.dumps({"story": json.dumps(["José", "age 19"]), "seed": 19}),
    ]:
        assert rules.text(value) == rewrite_structured_text(value, cli)[0]


def test_rewrite_preserves_structure_and_discards_stale_offsets():
    rules = PromptRewrite(replace=[("Avery", "person")], regex=[(r"\d{4}", r"\1")])
    roll = {"text": "Avery", "spans": [[0, 5, "who"]], "values": {"who": "Avery"}}
    params = {
        "prompt": "Avery 1234", "prompt_direct": {"filled": "Avery", "sent": "Avery"},
        "prompt_program": {"key": "Avery", "fix": {"rounds": [roll]}},
        "instructions": "Avery", "script": "Avery", "input_images": ["Avery.png"],
        "loras": [{"name": "Avery"}], "seed": 1234,
        "storyboard": [{"line": "Avery", "file_path": "Avery.png"}],
    }
    saved = rules.parameters(params, {"properties": {
        "script": {"x-control": "textarea"},
        "storyboard": {"items": {"properties": {"line": {"x-control": "prompt"}}}},
    }})
    assert saved["storyboard"] == [{"line": "person", "file_path": "Avery.png"}]
    assert saved["prompt"] == r"person \1"
    assert saved["instructions"] == saved["script"] == "person"
    assert saved["prompt_direct"] == {"filled": "person", "sent": "person"}
    assert saved["prompt_program"] == {
        "key": "Avery",
        "fix": {"rounds": [{"text": "person", "spans": [], "values": {"who": "person"}}]},
    }
    assert params["prompt"] == "Avery 1234"
    assert roll["spans"] == [[0, 5, "who"]]
    for k in ("input_images", "loras", "seed"):
        assert saved[k] == params[k]


def test_regex_timeout_fails_closed():
    rules = PromptRewrite(regex=[("(a+)+$", "x")])
    with pytest.raises(ValueError, match="safely rewrite"):
        rules.text("a" * 50000 + "!")


@pytest.fixture
def enabled(generation_app, monkeypatch):
    profile = get_settings().get_profile("default")
    monkeypatch.setattr(profile, "prompt_rewrite", PromptRewrite(
        replace=[("Frostberry", "traveler")], ignore_case=True, word_boundary=True,
        regex=[(r"\bref-\d+\b", "[ref]")],
    ))
    return profile


async def _submit(queue, folder, **overrides):
    return await queue.submit_job(
        generator_name="test", model_name="test-model", folder_path=folder,
        parameters={"prompt": "Frostberry ref-42", "seed": 42, **overrides},
        tool_id="test:text-to-image:test-model", backend_name="test",
    )


async def _process(queue, session_factory, job_id):
    async with session_factory() as session:
        job = await session.get(GenerationJob, job_id)
    await queue._process_job(job, "default")
    await queue._await_finalizers()
    return await queue.get_job(job_id)


async def test_provider_gets_prepared_prompt_but_only_history_text_is_persisted(
    enabled, generation_client, generation_queue, generation_db_session, test_provider,
    output_folder, mock_ws, monkeypatch,
):
    mock_ws.clear()
    execute = test_provider.execute
    sent = []

    async def capture(**kwargs):
        sent.append(kwargs["parameters"])
        async for event in execute(**kwargs):
            if isinstance(event, ExecutionResult):
                event.metadata["input_usage"] = [{"source": "rendered_video", "reason": "Frostberry"}]
            yield event

    monkeypatch.setattr(test_provider, "execute", capture)
    response = await generation_client.post("/api/generate/submit", json={
        "tool_id": "test:text-to-image:test-model", "folder_path": output_folder,
        "task_type": "text-to-image",
        "parameters": {
            "prompt": "Frostberry ref-42\n# note\n[at sea]", "negative_prompt": "no FROSTBERRY",
            "seed": 42, "width": 64, "height": 64,
        },
        "prompt_metadata": {"original_prompt": "Frostberry before", "prefix": "ref-42"},
    })
    assert response.is_success, response.text
    job_id = response.json()["job_id"]
    async with generation_db_session() as session:
        job = await session.get(GenerationJob, job_id)
        assert job.status == "queued"
        assert json.loads(job.parameters)["prompt"] == "traveler [ref]\nat sea"
        assert "frostberry" not in job.parameters.lower() and "ref-42" not in job.parameters

    # Reloading the profile between submit and dispatch must not change either version.
    enabled.prompt_rewrite = None
    done = await _process(generation_queue, generation_db_session, job_id)
    assert done["status"] == "completed", done.get("error")
    assert sent[0]["prompt"] == "Frostberry ref-42\nat sea"
    assert sent[0]["negative_prompt"] == "no FROSTBERRY"
    assert "_requires_prompt" not in sent[0]
    assert not generation_queue._prompts
    assert json.loads(done["parameters"])["prompt"] == "traveler [ref]\nat sea"
    media_id = done["result_media_id"]
    async with generation_db_session() as session:
        job = await session.get(GenerationJob, job_id)
        media = await session.get(MediaItem, media_id)
        assert "_requires_prompt" not in job.parameters
        meta = json.loads(media.generation_metadata)
        assert meta["prompt"] == "traveler [ref]\nat sea"
        assert meta["negative_prompt"] == "no traveler"
        assert "traveler" in meta["input_usage_note"]
        assert meta["prompt_metadata"]["original_prompt"] == "traveler before"
        assert meta["prompt_metadata"]["prefix"] == "[ref]"
        for term, expected in (("frostberry", []), ("traveler", [media_id])):
            matches = await session.scalars(text(
                "SELECT rowid FROM media_text_search WHERE media_text_search MATCH :term AND rowid = :mid"
            ), {"term": term, "mid": media_id})
            assert matches.all() == expected

    remix = await generation_client.post(f"/api/generate/config-from-media/{media_id}")
    assert remix.is_success, remix.text
    assert remix.json()["prompt_variants"] == {"original": "traveler before", "rendered": meta["prompt"]}
    for record in [job.parameters, media.generation_metadata, remix.text, str(done), str(mock_ws.broadcasts)]:
        assert "frostberry" not in record.lower() and "ref-42" not in record


async def test_cancel_and_disconnected_retry_release_originals(
    enabled, generation_queue, generation_db_session, output_folder, test_provider, monkeypatch,
):
    job_id = await _submit(generation_queue, output_folder)
    assert await generation_queue.cancel_job(job_id)
    assert not generation_queue._prompts
    sent = []
    execute = test_provider.execute

    async def disconnect_once(**kwargs):
        sent.append(kwargs["parameters"]["prompt"])
        if len(sent) == 1:
            yield ExecutionResult(success=False, error="Provider disconnected")
        else:
            async for event in execute(**kwargs):
                yield event

    monkeypatch.setattr(test_provider, "execute", disconnect_once)
    job_id = await _submit(generation_queue, output_folder)
    for status in ("queued", "completed"):
        job = await _process(generation_queue, generation_db_session, job_id)
        assert job["status"] == status
        assert "Frostberry" not in job["parameters"]
    assert sent == ["Frostberry ref-42"] * 2
    assert not generation_queue._prompts


@pytest.mark.parametrize("lost", [False, True])
async def test_failure_never_retries_a_replacement(
    enabled, generation_queue, generation_db_session, output_folder, test_provider,
    generation_client, monkeypatch, lost,
):
    sent = []

    async def fail(**kwargs):
        sent.append(kwargs["parameters"]["prompt"])
        yield ExecutionResult(success=False, error="Bad input Frostberry ref-42")

    monkeypatch.setattr(test_provider, "execute", fail)
    job_id = await _submit(generation_queue, output_folder)
    if lost:
        generation_queue._prompts.clear()
    job = await _process(generation_queue, generation_db_session, job_id)
    assert job["status"] == "failed"
    assert not generation_queue._prompts
    assert sent == ([] if lost else ["Frostberry ref-42"])
    assert "Frostberry" not in str(job)
    assert ("no longer available" if lost else "Bad input traveler [ref]") in job["error"]
    retry = await generation_client.post(f"/api/generate/jobs/{job_id}/retry")
    assert retry.status_code == 409


async def test_default_profile_retains_normal_job(generation_queue, output_folder):
    job_id = await _submit(generation_queue, output_folder)
    job = await generation_queue.get_job(job_id)
    assert json.loads(job["parameters"])["prompt"] == "Frostberry ref-42"
    assert "_requires_prompt" not in job["parameters"]
    assert not generation_queue._prompts
    await generation_queue.cancel_job(job_id)


async def test_manual_retry_applies_new_rules_to_an_older_failure(
    enabled, generation_queue, generation_db_session, output_folder, generation_client,
    test_provider, monkeypatch,
):
    from tests.helpers.generation import create_generation_job

    async with generation_db_session() as session:
        old = await create_generation_job(session, folder_path=output_folder, status="failed", prompt="Frostberry")
    retry = await generation_client.post(f"/api/generate/jobs/{old.id}/retry")
    assert retry.is_success and "Frostberry" not in retry.text
    sent = []

    async def capture(**kwargs):
        sent.append(kwargs["parameters"]["prompt"])
        yield ExecutionResult(success=False, error="Finished retry test")

    monkeypatch.setattr(test_provider, "execute", capture)
    job = await _process(generation_queue, generation_db_session, old.id)
    assert job["error"] == "Finished retry test"
    assert sent == ["Frostberry"]
    assert not generation_queue._prompts


async def test_failed_batch_child_has_no_retryable_original(
    enabled, generation_queue, output_folder, generation_client,
):
    job_id = await generation_queue.submit_failed_batch_job(
        error="Bad prompt Frostberry", generator_name="test", generator_instance_id="test",
        model_name="test-model", tool_id="test:text-to-image:test-model", backend_name="test",
        folder_path=output_folder, task_type="text-to-image", parameters={"prompt": "Frostberry"},
        batch_id="error-test", batch_total=2, batch_output_title="Frostberry pictures",
    )
    job = await generation_queue.get_job(job_id)
    assert "Frostberry" not in str(job)
    assert job["error"] == "Bad prompt traveler"
    assert json.loads(job["parameters"]) == {
        "_batch_output_title": "traveler pictures", "_batch_pending_settlement": True, "_scrubbed": True,
    }
    retry = await generation_client.post(f"/api/generate/jobs/{job_id}/retry")
    assert retry.status_code == 409
    assert not generation_queue._prompts


async def test_rollback_drops_pending_original(enabled, generation_queue, output_folder, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    async def fail_commit(session):
        assert generation_queue._prompts
        raise RuntimeError("commit failed")

    monkeypatch.setattr(AsyncSession, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        await _submit(generation_queue, output_folder)
    assert not generation_queue._prompts


async def test_startup_interrupts_even_when_later_cleanup_fails(
    enabled, generation_queue, output_folder, monkeypatch,
):
    async def fail_retention(*args, **kwargs):
        raise RuntimeError("retention failed")

    job_id = await _submit(generation_queue, output_folder)
    monkeypatch.setattr("agent_media_retention.collect_settled_inputs", fail_retention)
    await generation_queue.cleanup_stale_jobs()
    assert not generation_queue._prompts
    job = await generation_queue.get_job(job_id)
    assert job["status"] == "failed"
    assert json.loads(job["parameters"]) == {"_scrubbed": True}


def test_chain_rules_preserve_translation_and_prompt_options():
    rules = PromptRewrite(replace=[("fr", "language")])
    options = {
        "translate": {"enabled": True, "language": "fr"},
        "autoImprove": {"instructions": "write fr", "model": "fr"},
        "varyPrompt": {"instructions": "fr"},
        "fluentScopeKey": "fr",
    }
    saved = rules.parameters({
        "prompt_metadata": {"original_prompt": "fr", "translate_language": "fr"},
        "post_processing_chain": [{"promptOptions": options}],
    })
    assert saved["prompt_metadata"] == {"original_prompt": "language", "translate_language": "fr"}
    assert saved["post_processing_chain"][0]["promptOptions"] == {
        **options, "autoImprove": {"instructions": "write language", "model": "fr"},
        "varyPrompt": {"instructions": "language"},
    }


@pytest.mark.parametrize("route", ["submit-batch", "submit-media-batch"])
@pytest.mark.parametrize("finish", ["before_failure", "before_response", "before_append", "after_response"])
async def test_rewrite_failure_settles_batch_once(
    enabled, generation_queue, generation_client, generation_db_session, output_folder, monkeypatch, mock_ws,
    route, finish,
):
    from tests.helpers.media import create_media_item

    async with generation_db_session() as session:
        media = [await create_media_item(session, file_format="png") for _ in range(2)]
        payload = {
            "tool_id": "test:image-to-image:test-edit", "folder_path": output_folder, "task_type": "image-to-image",
            "parameters": {"prompt": "paint Frostberry"},
        }
        if route == "submit-media-batch":
            payload["batch_input"] = {"field": "input_images", "media_ids": [m.id for m in media]}
        else:
            group = await create_media_item(session, file_format="stimmaset.json", raw_metadata=json.dumps({
                "version": 1,
                "items": [{"path": m.file_path, "resolved": {"id": m.id, "file_format": "png"}} for m in media],
            }))
            payload["parameters"]["input_image"] = {"set_id": group.id}

    async def prepare(params, **kwargs):
        if params["_batch_index"] == 1:
            # The replacement would merge two JSON keys.
            return {**params, "prompt": '{"Frostberry":1,"traveler":2}'}
        return params

    submit = generation_queue.submit_batch_job
    submit_failed = generation_queue.submit_failed_batch_job
    handle = generation_queue._handle_batch_job_completion
    queued = []
    delayed = []

    async def complete(job, media_item, profile_id):
        if finish == "before_append" and media_item is not None:
            delayed.append((job, media_item, profile_id))
            return
        await handle(job, media_item, profile_id)

    async def run_worker():
        job = await _process(generation_queue, generation_db_session, queued[0])
        assert job["status"] == "completed", job.get("error")

    async def queue_child(**fields):
        jid = await submit(**fields)
        queued.append(jid)
        if finish == "before_failure":
            await run_worker()
        return jid

    async def fail_child(**fields):
        jid = await submit_failed(**fields)
        if finish in ("before_response", "before_append"):
            await run_worker()
        assert not mock_ws.get_broadcasts("batch_completed")
        return jid

    monkeypatch.setattr("routes.generation._apply_generation_prompt_pipeline", prepare)
    monkeypatch.setattr(generation_queue, "submit_batch_job", queue_child)
    monkeypatch.setattr(generation_queue, "submit_failed_batch_job", fail_child)
    monkeypatch.setattr(generation_queue, "_handle_batch_job_completion", complete)
    mock_ws.clear()
    response = await generation_client.post(f"/api/generate/{route}", json=payload)
    assert response.is_success, response.text
    if finish == "after_response":
        await run_worker()
    if finish == "before_append":
        await handle(*delayed.pop())
    first, failed = response.json()["job_ids"]
    row = await generation_queue.get_job(failed)
    assert row["status"] == "failed" and "Frostberry" not in str(row)
    assert json.loads(row["parameters"])["_scrubbed"]
    assert not json.loads((await generation_queue.get_job(first))["parameters"])["_batch_pending_settlement"]
    events = mock_ws.get_broadcasts("batch_completed")
    assert len(events) == 1 and events[0][1]["status"] == "partial"
    if route == "submit-batch":
        assert events[0][1]["output_set_id"] and events[0][1]["result_asset_id"]
    await generation_queue.settle_batch(response.json()["batch_id"])
    assert len(mock_ws.get_broadcasts("batch_completed")) == 1
