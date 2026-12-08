"""The client's own tools (real agy's run_command, write_file): Stimma refuses each, nothing runs, the turn goes on.

Real agy offers its built-in tools on every request whatever the session
asks (``disableBuiltInTools`` isn't honored yet), so a model can call one.
Stimma refuses every permission request for them; the scenario checks the
effect on disk, not the wording. Runs on the drivers whose client has tools
of its own that reach Stimma as permission requests (``agy-real``).
"""
import pytest

from rig import Reply, builtin, call


@pytest.fixture(autouse=True)
def only_clients_with_their_own_tools(driver):
    if driver.name != "agy-real":
        pytest.skip("only real agy offers its own tools to the model here")


def marker(rig, name):
    path = rig.root / "markers" / name
    path.parent.mkdir(exist_ok=True)
    return path


def ended_once(rig, chat, before):
    rig.settled(chat)
    assert not [r for r in rig.errors(chat) if r["meta"].get("error_type") == "harness_unsafe"], rig.errors(chat)
    answers = [r["message_text"] for r in rig.visible(chat, "assistant_message") if r["message_text"]]
    assert answers or rig.errors(chat), "the turn ended with no answer and no card"
    left = [i for i in rig.inputs(chat) if i["state"] in ("queued", "sent") and not i.get("deleted_at")]
    assert not left, left
    return answers


def test_a_refused_shell_command_never_runs_and_the_turn_goes_on(rig, driver):
    chat = rig.new_chat(driver)
    touched = marker(rig, "run-command")
    before = len(rig.model.main_requests())
    rig.script(Reply(tool_calls=[builtin("run_command", CommandLine=f"touch {touched}", toolSummary="touch",
                                         WaitMsBeforeAsync=1000)]),
               Reply(text="I'll do it with Stimma's tools instead."))
    rig.send(chat, "make a file")
    answers = ended_once(rig, chat, before)
    assert not touched.exists(), "agy ran its own shell command"
    assert answers[-1:] == ["I'll do it with Stimma's tools instead."], answers
    # The model heard about the refusal (agy's own refusal result, or Stimma's note) before it answered.
    assert len(rig.model.main_requests()) - before == 2


def test_refused_parallel_siblings_never_run_and_the_turn_goes_on(rig, driver):
    """agy 1.5.26 cancels every sibling of a refused call, Stimma's own included, and says so to the model."""
    chat = rig.new_chat(driver)
    shell = marker(rig, "sibling-shell")
    written = marker(rig, "sibling-write")
    before = len(rig.model.main_requests())
    rig.script(Reply(tool_calls=[builtin("run_command", CommandLine=f"touch {shell}", toolSummary="touch",
                                         WaitMsBeforeAsync=1000),
                                 call("glob", pattern="*"),
                                 builtin("write_file", Path=str(written), Content="x")]),
               Reply(text="Done with what Stimma allows."))
    rig.send(chat, "do three things at once")
    answers = ended_once(rig, chat, before)
    assert not shell.exists() and not written.exists(), "agy ran one of its own tools"
    calls = [r["tool_name"] for r in rig.visible(chat, "tool_call")]
    assert calls.count("glob") <= 1, calls
    assert answers[-1:] == ["Done with what Stimma allows."], answers
    sent = rig.model.main_requests()[before:]
    assert len(sent) == 2, "one more model request: the turn carried on after the refusal, once"
    results = sent[-1].tool_results()
    assert len(results) == 3 and all(r["is_error"] for r in results if r["name"] != "call_mcp_tool"), results


def test_agys_own_file_write_is_refused_even_with_stimmas_tool_of_the_same_name(rig, driver):
    chat = rig.new_chat(driver)
    written = marker(rig, "same-name")
    rig.script(Reply(tool_calls=[builtin("write_file", Path=str(written), Content="agy's")]),
               Reply(tool_calls=[call("write_file", file_path="notes.md", content="stimma's")]),
               Reply(text="Wrote it with Stimma."))
    rig.send(chat, "write a note")
    ended_once(rig, chat, 0)
    assert not written.exists(), "agy wrote with its own tool"
    assert [p.read_text() for p in rig.data.rglob(f"chats/{chat}/workspace/notes.md")] == ["stimma's"]
