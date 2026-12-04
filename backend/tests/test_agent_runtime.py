"""Chat runtime pieces that need no harness: generation intents, the detach boundary, grants."""
import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from database import Chat, ChatItem, GenerationJob, RuntimeIntent, RuntimeJob


async def _chat(db_session, name="Runtime unit") -> int:
    async with db_session() as session:
        chat = Chat(name=name)
        session.add(chat)
        await session.commit()
        return chat.id


def _job(status: str, intent_id: str, error=None) -> GenerationJob:
    return GenerationJob(status=status, task_type="text-to-image", generator_type="fake", generator_name="fake",
                         model_name="fake", parameters=json.dumps({"prompt": "x", "_runtime_intent": intent_id}),
                         folder_path="/tmp", error=error)


async def test_intents_are_written_before_submission_and_tag_the_job(db_session):
    from agent_runtime import intents

    chat_id = await _chat(db_session)
    params = {"prompt": "a fox"}
    assert await intents.before_submit(params) is None and "_runtime_intent" not in params, "outside the runtime"
    async with db_session() as session:
        job = RuntimeJob(chat_id=chat_id, tool_name="run_code", args_hash="h", intent_id="intent-outer", state="running")
        session.add(job)
        await session.commit()
        job_id = job.id
    token = intents.current_job.set(intents.JobContext("default", chat_id, job_id))
    try:
        intent_id = await intents.before_submit(params)
        async with db_session() as session:
            row = (await session.execute(select(RuntimeIntent).where(RuntimeIntent.intent_id == intent_id))).scalar_one()
            assert row.state == "submitting" and row.job_id == job_id
        assert params["_runtime_intent"] == intent_id
        await intents.after_submit(intent_id, 4242)
        async with db_session() as session:
            row = (await session.execute(select(RuntimeIntent).where(RuntimeIntent.intent_id == intent_id))).scalar_one()
            assert (row.state, row.generation_job_id) == ("submitted", 4242)
    finally:
        intents.current_job.reset(token)


async def test_reconcile_settles_intents_and_never_resubmits(db_session):
    from agent_runtime import intents

    chat_id = await _chat(db_session)
    async with db_session() as session:
        jobs = {
            "done": _job("completed", "gen-done"),
            "failed": _job("failed", "gen-failed", error="Out of memory"),
            "unknown": _job("failed", "gen-unknown", error="Interrupted by server restart"),
            "queued": _job("queued", "gen-queued"),
        }
        session.add_all(jobs.values())
        await session.flush()
        session.add_all([
            # Crashed after the intent, before the job row: the job carries the
            # intent id in the same commit, so no job means nothing was submitted.
            RuntimeIntent(chat_id=chat_id, intent_id="gen-never", state="submitting"),
            # Crashed after the job row committed but before the intent learned its id.
            RuntimeIntent(chat_id=chat_id, intent_id="gen-done", state="submitting"),
            RuntimeIntent(chat_id=chat_id, intent_id="gen-failed", generation_job_id=jobs["failed"].id, state="submitted"),
            RuntimeIntent(chat_id=chat_id, intent_id="gen-unknown", generation_job_id=jobs["unknown"].id,
                          state="submitted"),
            RuntimeIntent(chat_id=chat_id, intent_id="gen-queued", generation_job_id=jobs["queued"].id,
                          state="submitted"),
            # Submitted, then its job row was purged: it may have run.
            RuntimeIntent(chat_id=chat_id, intent_id="gen-purged", generation_job_id=999999, state="submitted"),
        ])
        await session.commit()
        before = (await session.execute(select(GenerationJob))).scalars().all()
        unknown = await intents.reconcile(session, chat_id)
        states = {r.intent_id: r.state for r in (await session.execute(
            select(RuntimeIntent).where(RuntimeIntent.chat_id == chat_id))).scalars()}
        after = (await session.execute(select(GenerationJob))).scalars().all()
    assert states == {"gen-never": "not_submitted", "gen-done": "done", "gen-failed": "failed",
                      "gen-unknown": "outcome_unknown", "gen-queued": "submitted", "gen-purged": "outcome_unknown"}
    assert sorted(i.intent_id for i in unknown) == ["gen-purged", "gen-unknown"]
    assert len(after) == len(before), "reconciling never submits anything"
    assert "ask before retrying" in intents.describe_unknown(unknown)


async def test_a_long_run_code_detaches_at_the_boundary(db_session, monkeypatch, tmp_path):
    from agent_runtime import dispatch, ledger
    from agent_runtime.mcp.grants import grants
    from agent.v2.workspace import get_workspace_dir

    monkeypatch.setattr(ledger, "DETACH_AFTER_SECONDS", 1.0)
    chat_id = await _chat(db_session)
    workspace = Path(get_workspace_dir(chat_id, None))
    workspace.mkdir(parents=True, exist_ok=True)
    _, grant = grants.issue_chat(profile_id="default", chat_id=chat_id, workspace_dir=str(workspace),
                                 tool_scope="agent")
    try:
        receipt = await asyncio.wait_for(dispatch.call(
            grant, "toolu_long", "run_code",
            {"code": "import asyncio\nawait asyncio.sleep(4)\nprint('finished late')"}), 20)
        text = receipt.summary(2000)
        assert "in the background as task bg-" in text, text
        async with db_session() as session:
            job = (await session.execute(select(RuntimeJob).where(RuntimeJob.tool_use_id == "toolu_long"))).scalar_one()
            assert job.state == "detached" and job.bg_id and job.bg_id.startswith("bg-")
            results = (await session.execute(select(ChatItem).where(
                ChatItem.chat_id == chat_id, ChatItem.tool_call_id == "toolu_long",
                ChatItem.item_type == "tool_result"))).scalars().all()
            assert len(results) == 1
    finally:
        grants.revoke_chat("default", chat_id)


async def test_admission_refuses_calls_while_a_pause_is_open(db_session):
    from agent_runtime import dispatch
    from agent_runtime.mcp.grants import grants
    from agent.v2.workspace import get_workspace_dir

    chat_id = await _chat(db_session)
    workspace = Path(get_workspace_dir(chat_id, None))
    workspace.mkdir(parents=True, exist_ok=True)
    _, grant = grants.issue_chat(profile_id="default", chat_id=chat_id, workspace_dir=str(workspace),
                                 tool_scope="agent")
    try:
        asked = await dispatch.call(grant, "toolu_ask", "ask_user", {"question": "Which one?"})
        assert not asked.is_error and "end your turn" in asked.summary()
        refused = await dispatch.call(grant, "toolu_write", "write_file", {"file_path": "x.txt", "content": "x"})
        assert refused.is_error and "waiting for the user" in refused.summary()
        assert not (workspace / "x.txt").exists()
        again = await dispatch.call(grant, "toolu_ask", "ask_user", {"question": "Which one?"})
        assert again.content == asked.content, "a retried pause call gets its receipt"
    finally:
        grants.revoke_chat("default", chat_id)


def test_grants_are_per_chat_and_reissue_revokes():
    from agent_runtime.mcp.grants import GrantStore

    store = GrantStore()
    first, grant = store.issue_chat(profile_id="p", chat_id=1, workspace_dir="/w", tool_scope="agent")
    other, _ = store.issue_chat(profile_id="p", chat_id=2, workspace_dir="/w", tool_scope="agent")
    assert store.lookup(first) == grant
    second, _ = store.issue_chat(profile_id="p", chat_id=1, workspace_dir="/w", tool_scope="agent")
    assert store.lookup(first) is None and store.lookup(second) is not None
    assert store.lookup(other).chat_id == 2
