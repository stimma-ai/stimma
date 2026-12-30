"""What a second Python call can use after the first has left the prompt."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent.v2.conversation import _compress_stale_items
from agent.v2.tools.notepad import format_notepad_for_prompt
from agent.v2.tools.run_code import run_code
from agent.v2.tools.run_file import run_file
from agent.v2.working_state import MAX_BYTES, WorkingState, recall
from agent_runtime.ledger import Receipt, ledger
from database import Chat, ChatItem


async def test_state_survives_fresh_scopes_and_partial_runs(session, test_chat, tmp_path):
    args = dict(session=session, chat_id=test_chat.id, workspace_dir=tmp_path)
    out = await run_code(code="""
rows = [{"clip": 4, "decision": "omit this shot"}]
stimma.state['shots'] = rows
raise ValueError('failed after first clip')
""", **args)
    assert "failed after first clip" in out
    reminder = format_notepad_for_prompt(tmp_path)
    assert "stimma.state" in reminder and "'shots'" in reminder
    assert "omit this shot" not in reminder
    (tmp_path / "assemble.py").write_text("""
rows = stimma.state['shots']
print(rows[0]['decision'])
rows.append({'clip': 7})
stimma.state['shots'] = rows
""")
    assert await run_file(file_path="assemble.py", **args) == "omit this shot"
    assert await run_code(code="print(stimma.state['shots'][-1]['clip'])", **args) == "7"
    assert await run_code(code="del stimma.state['shots']\nprint(list(stimma.state))", **args) == "[]"
    assert "stimma.state" not in format_notepad_for_prompt(tmp_path)


def test_isolated_atomic_snapshots(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda i: WorkingState(a).__setitem__(str(i), [i]), range(10)))
    saved = WorkingState(a)
    assert saved["0"] == [0] and len(saved) == 10 and not WorkingState(b)
    for value in [object(), float("nan"), "x" * MAX_BYTES, [{1: "first", "1": "other"}]]:
        with pytest.raises((TypeError, ValueError), match="stimma.state"):
            saved["0"] = value
        assert saved["0"] == [0]
    (b / "_state.json").symlink_to(a / "_state.json")
    with pytest.raises(ValueError, match="regular"):
        WorkingState(b)["0"] = "changed"
    assert "could not read" in format_notepad_for_prompt(b)
    assert saved["0"] == [0]


async def test_recall_recovers_original_run_after_compression_and_respects_chat(session, test_chat, tmp_path):
    other = Chat(name="Other")
    session.add(other)
    await session.flush()
    original = "facts " * 500

    async def record(chat, label, *, tool="run_code"):
        job = ledger.new_row(chat.id, 0, label, tool, {}, state="done")
        job.receipt = Receipt([{"type": "text", "text": original},
                               {"type": "text", "text": "Unrelated background update"}]).to_json()
        session.add(job)
        await session.flush()
        call = ChatItem(chat_id=chat.id, item_type="tool_call", tool_name=tool, tool_call_id=label,
                        tool_args=json.dumps({"label": label, "code": "print(1)"}),
                        item_metadata=json.dumps({"runtime_job": job.id}))
        result = ChatItem(chat_id=chat.id, item_type="tool_result", tool_call_id=label, tool_result=original)
        session.add_all([call, result])
        await session.flush()
        return job, call, result

    old, before, _ = await record(test_chat, "Before reset")
    test_chat.scope_state = json.dumps({"floor": before.id})
    job, call, result = await record(test_chat, "Finding the beat")
    items = [call, result] + [ChatItem(chat_id=test_chat.id, item_type="user_message") for _ in range(4)]
    session.add_all(items)
    await _compress_stale_items(items, session)
    assert f"await stimma.recall({job.id})" in result.tool_result and original not in result.tool_result
    foreign, _, _ = await record(other, "Finding the beat")
    unrelated, _, _ = await record(test_chat, "Another tool", tool="bash")
    removed, orphan, _ = await record(test_chat, "Rewound")
    await session.delete(orphan)
    await session.commit()

    async def find(match=None):
        return await recall(session, test_chat.id, match, limit=10, offset=0)

    assert await find() == [{"id": job.id, "label": "Finding the beat", "chars": len(original)}]
    assert await find("%") == []
    for invisible in (old, foreign, unrelated, removed):
        with pytest.raises(ValueError, match="No saved Python output"):
            await find(invisible.id)
    assert await run_code(code="""
matches = await stimma.recall("Beat")
print((await stimma.recall(matches[0]["id"]))[:11])
""", session=session, chat_id=test_chat.id, workspace_dir=tmp_path) == "facts facts"
    assert await find(job.id) == original

    def notification(chat, text):
        return ChatItem(chat_id=chat.id, item_type="user_message", message_text=text,
                        item_metadata=json.dumps({"background_task": {"id": "bg-1", "state": "completed"}}))

    session.add(notification(test_chat, "earlier run with the same task id"))
    background, _, _ = await record(test_chat, "Rendering shots", tool="run_file")
    background.state, background.bg_id = "detached", "bg-1"
    session.add(notification(other, "different chat with the same task id"))
    await session.commit()
    assert await find("bg-1") == []
    with pytest.raises(ValueError, match="No saved Python output"):
        await find(background.id)
    session.add(notification(test_chat, "rendered 8 clips"))
    await session.commit()
    assert await find(background.id) == "rendered 8 clips"
    assert (await find("bg-1"))[0]["task_id"] == "bg-1"
    background.state = "done"  # after a restart the same report remains available
    await session.commit()
    assert await find(background.id) == "rendered 8 clips"
