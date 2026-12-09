"""The client's own tools (real agy's run_command, read_file, write_file, edit_file).

Real agy offers its built-in tools on every request whatever the session
asks (``disableBuiltInTools`` isn't honored yet), so a model can call one.
Stimma allows agy's own file tools on the files its own file tools reach (the
chat's workspace, never a read-only tree) and refuses every other permission
request; the scenarios check the effect on disk, not the wording. Runs on the
drivers whose client has tools of its own that reach Stimma as permission
requests (``agy-real``).
"""
import pytest

from rig import AGY_MCP_PREFIX, AGY_MCP_PROXY, Reply, builtin, call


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


def test_agys_own_file_write_outside_the_workspace_is_refused_and_stimmas_tool_of_the_same_name_runs(rig, driver):
    chat = rig.new_chat(driver)
    written = marker(rig, "same-name")
    rig.script(Reply(tool_calls=[builtin("write_file", Path=str(written), Content="agy's")]),
               Reply(tool_calls=[call("write_file", file_path="notes.md", content="stimma's")]),
               Reply(text="Wrote it with Stimma."))
    rig.send(chat, "write a note")
    ended_once(rig, chat, 0)
    assert not written.exists(), "agy wrote with its own tool"
    assert [p.read_text() for p in rig.data.rglob(f"chats/{chat}/workspace/notes.md")] == ["stimma's"]


def workspace(rig, chat):
    return next(rig.data.glob(f"profile-*/chats/{chat}/workspace"))


def test_agys_own_file_tools_work_in_the_chat_workspace(rig, driver):
    chat = rig.new_chat(driver)
    before = len(rig.model.main_requests())
    page = lambda: str(workspace(rig, chat) / "site" / "page.html")  # noqa: E731
    rig.script(lambda r: Reply(tool_calls=[builtin("write_file", Path=page(), Content="<h1>Hello</h1>\n")]),
               lambda r: Reply(tool_calls=[builtin("edit_file", Path=page(), Target="Hello", Replacement="Stimma")]),
               lambda r: Reply(tool_calls=[builtin("read_file", Path=page())]),
               Reply(text="Made the page."))
    rig.send(chat, "make a page")
    answers = ended_once(rig, chat, before)
    assert (workspace(rig, chat) / "site" / "page.html").read_text() == "<h1>Stimma</h1>\n"
    assert answers[-1:] == ["Made the page."], answers
    sent = rig.model.main_requests()[before:]
    assert len(sent) == 4, "each call answered in the same turn, no refusal note"
    results = sent[-1].tool_results()
    assert not any(r["is_error"] for r in results), results
    assert "<h1>Stimma</h1>" in results[-1]["text"], "the read's result reached the model"


def test_agys_own_writes_to_read_only_files_are_refused_and_the_turn_goes_on(rig, driver):
    chat = rig.new_chat(driver)
    target = lambda: str(workspace(rig, chat) / ".stimma" / "mine.md")  # noqa: E731
    rig.script(lambda r: Reply(tool_calls=[builtin("write_file", Path=target(), Content="x")]),
               Reply(text="That folder is read-only."))
    rig.send(chat, "edit the tool catalog")
    answers = ended_once(rig, chat, 0)
    assert not (workspace(rig, chat) / ".stimma" / "mine.md").exists()
    assert answers[-1:] == ["That folder is read-only."], answers


def test_stimmas_tools_reach_the_model_with_their_own_arguments(rig, driver):
    """agy loads Stimma's tools eagerly: the model sees each one's arguments, not a proxy and a file to read."""
    chat = rig.new_chat(driver)
    before = len(rig.model.main_requests())
    rig.script(Reply(tool_calls=[call("write_file", file_path="notes.md", content="first line\n")]),
               Reply(tool_calls=[call("read_file", file_path="notes.md")]),
               Reply(text="Read it."))
    rig.send(chat, "write and read a note")
    ended_once(rig, chat, before)
    sent = rig.model.main_requests()[before:]
    names = sent[0].tool_names()
    assert AGY_MCP_PREFIX + "read_file" in names and AGY_MCP_PROXY not in names, names
    results = sent[-1].tool_results()
    assert "first line" in results[-1]["text"] and not results[-1]["is_error"], results
    # agy's own summary argument never reaches Stimma's tools.
    args = [r["tool_args"] or "" for r in rig.visible(chat, "tool_call")]
    assert args and not any("toolSummary" in a for a in args), args
