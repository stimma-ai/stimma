"""agy's own file tools in a Stimma chat: allowed on the files Stimma's file tools reach, refused elsewhere."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from agent.v2.tools import _workspace_files
from agent_runtime.drivers import acp
from agent_runtime.drivers import agy_files
from agent_runtime.drivers import base as ev
from agent_runtime.tool_calls import normalize_tool_args, normalize_tool_arguments

ALLOW = [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "deny", "kind": "reject_once"}]


@pytest.fixture
def folders(tmp_path, monkeypatch):
    work = tmp_path / "work"
    (work / ".stimma").mkdir(parents=True)
    (work / "memory").mkdir()
    (work / "notes.md").write_text("hi")
    packs = tmp_path / "stimpacks"
    (packs / "mine").mkdir(parents=True)
    (packs / "mine" / "SKILL.md").write_text("skill")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    home = tmp_path / "home"
    schema = home / ".gemini" / "antigravity-cli" / "mcp" / "stimma"
    schema.mkdir(parents=True)
    (schema / "skill.json").write_text("{}")
    # The profile's folders, without touching a real data folder.
    monkeypatch.setattr(_workspace_files, "skills_mount_target", lambda: packs.resolve())
    monkeypatch.setattr(_workspace_files, "skill_resource_roots", lambda: {})
    import agent.v2.stimpacks as stimpacks
    monkeypatch.setattr(stimpacks, "marketplace_pack_dir_names", lambda: set())
    return {"work": work, "packs": packs, "outside": outside, "home": home, "schema": schema, "root": tmp_path}


def session_in(folders) -> acp.AcpSession:
    spec = ev.SessionSpec(program="agy", declared_env={"HOME": str(folders["home"])}, cwd=str(folders["work"]),
                          system_prompt="", mcp_url="", mcp_token="",
                          tool_names=["read_file", "write_file", "glob"])
    session = acp.AcpSession(spec, store=acp.Store(home=str(folders["home"])))
    session.session_id = "s1"
    session._turn_open = True
    return session


def call(name: str, path: str, kind: str | None = None, **extra) -> dict:
    kind = kind or ("read" if name == "read_file" else "edit")
    return {"toolCallId": f"c-{name}-{abs(hash(path))}", "name": name, "kind": kind, "title": f"File {path}",
            "locations": [{"path": path}], "rawInput": {"Path": path, **extra}}


def answer(session: acp.AcpSession, tool_call: dict) -> str:
    reply = session._permission({"sessionId": "s1", "options": ALLOW, "toolCall": tool_call})
    return reply["outcome"]["optionId"]


def test_agys_file_tools_work_on_the_chat_workspace(folders):
    session = session_in(folders)
    work = folders["work"]
    assert answer(session, call("read_file", str(work / "notes.md"))) == "allow"
    assert answer(session, call("write_file", str(work / "new" / "page.html"), Content="<p>")) == "allow"
    assert answer(session, call("edit_file", str(work / "notes.md"), Target="hi", Replacement="yo")) == "allow"
    assert [a["name"] for a in session.native_allowed] == ["read_file", "write_file", "edit_file"]
    assert session.denied == [] and session.unsafe_event is None


def test_agys_file_tools_are_refused_outside_what_stimmas_file_tools_reach(folders):
    session = session_in(folders)
    work = folders["work"]
    refused = [
        call("read_file", str(folders["outside"])),
        call("read_file", str(work / ".." / "outside.txt")),
        call("read_file", "/etc/hostname"),
        call("write_file", str(work / ".stimma" / "tools.md"), Content="x"),  # generated, read-only
        call("write_file", str(work / "program.py"), Content="x"),  # a flow's program: Stimma's tool rebuilds it
        call("edit_file", str(work / "memory" / "chat.md"), Target="a", Replacement="b"),  # the chat's settings
        call("write_file", str(work / "memory" / "Chat.md"), Content="x"),  # the same file on a case-blind disk
        call("write_file", str(folders["schema"] / "skill.json"), Content="{}"),  # descriptions are read-only
        call("write_file", str(work)),  # the workspace folder itself
        {**call("read_file", str(work / "notes.md")), "locations": [{"path": str(folders["outside"])}]},
        call("read_file", str(work / "notes.md"), kind="execute"),
        {**call("read_file", str(work / "notes.md")), "rawInput": {"Path": str(work / "notes.md"),
                                                                    "CommandLine": "cat /etc/passwd"}},
        call("run_command", str(work / "notes.md"), kind="execute"),
        {**call("read_file", str(work / "notes.md")), "locations": [], "rawInput": {}},  # no path at all
        {**call("read_file", str(work / "notes.md")), "rawInput": {}},  # no path agy runs it with
    ]
    for tool_call in refused:
        assert answer(session, tool_call) == "deny", tool_call
    assert session.native_allowed == [] and len(session.denied) == len(refused)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need a privilege on Windows")
def test_links_count_where_they_lead(folders):
    session = session_in(folders)
    work = folders["work"]
    (work / "escape").symlink_to(folders["outside"])
    (work / "program.py").write_text("")
    (work / "alias.py").symlink_to(work / "program.py")
    (work / "skills").symlink_to(folders["packs"], target_is_directory=True)
    assert answer(session, call("read_file", str(work / "escape"))) == "deny"
    # Another name for a file Stimma's own tool must write is still that file.
    assert answer(session, call("write_file", str(work / "alias.py"), Content="x")) == "deny"
    (work / "dangling.md").symlink_to(work / "memory" / "Chat.md")  # would create the chat's settings
    assert answer(session, call("write_file", str(work / "dangling.md"), Content="x")) == "deny"
    os.link(work / "program.py", work / "hard.py")
    assert answer(session, call("write_file", str(work / "hard.py"), Content="x")) == "deny"
    # The skills mount is the profile's stimpacks folder, as for Stimma's own file tools.
    assert answer(session, call("read_file", str(work / "skills" / "mine" / "SKILL.md"))) == "allow"


def test_without_the_skills_link_agy_reads_skills_through_stimmas_tool(folders):
    # Windows without the symlink privilege: skills/ is only a path Stimma's own tools map.
    session = session_in(folders)
    assert answer(session, call("read_file", str(folders["work"] / "skills" / "mine" / "SKILL.md"))) == "deny"


def test_agys_saved_descriptions_of_stimmas_tools_can_be_read(folders):
    # agy 1.5.27 on Windows read one without asking; elsewhere agy asks first.
    session = session_in(folders)
    schema = folders["schema"] / "skill.json"
    assert answer(session, call("read_file", str(schema))) == "allow"
    unasked = {"kind": "read", "name": "read_file", "title": f"File {schema}",
               "locations": [{"path": str(schema)}], "rawInput": {"Path": str(schema)}}
    assert session._harmless(unasked)
    assert not session._harmless({**unasked, "locations": [{"path": str(folders["outside"])}],
                                  "rawInput": {"Path": str(folders["outside"])}})
    other = folders["home"] / ".gemini" / "antigravity-cli" / "settings.json"
    other.write_text("{}")
    assert answer(session, call("read_file", str(other))) == "deny"


def test_paths_as_agy_writes_them_on_windows(monkeypatch):
    monkeypatch.setattr(agy_files.os, "name", "nt")
    assert agy_files.native_path("/C:/Users/me/work/a.txt") == "C:/Users/me/work/a.txt"
    assert agy_files.native_path("file:///C:/Users/me/a.txt") == "C:/Users/me/a.txt"
    monkeypatch.setattr(agy_files.os, "name", "posix")
    # Elsewhere it's an absolute path at the root, never one inside the workspace.
    assert agy_files.native_path("/C:/x") == "/C:/x"
    assert agy_files.native_path(" a.txt") == " a.txt"
    assert agy_files.native_path("file:///tmp/a.txt") == "/tmp/a.txt"
    assert agy_files.native_path("") is None and agy_files.native_path(3) is None
    assert agy_files.native_path("a\x00b") is None


def test_relative_paths_are_inside_the_workspace(folders):
    scope = agy_files.FileScope(str(folders["work"]), None)
    assert scope.allows_path("notes.md", write=False)
    assert not scope.allows_path("../outside.txt", write=False)


def test_the_session_asks_agy_for_stimmas_tools_eagerly(folders):
    session = session_in(folders)
    session.spec.mcp_url = "http://127.0.0.1:9/agent-mcp/"
    assert session._session_fields()["_meta"]["antigravity"]["eagerMcpServers"] == ["stimma"]
    session.spec.mcp_url = ""
    assert "eagerMcpServers" not in session._session_fields()["_meta"]["antigravity"]


def test_a_path_given_under_another_common_name_reaches_the_tool():
    # Seen on agy: the model called read_file with "path" and got "file_path is required".
    assert normalize_tool_args("read_file", {"path": "a.txt", "offset": 3}) == {"file_path": "a.txt", "offset": 3}
    assert normalize_tool_args("view_image", {"file_path": "a.png"}) == {"path": "a.png"}
    assert normalize_tool_args("create_svg", {"path": "a.svg", "svg": "<svg/>"}) == {"file": "a.svg", "svg": "<svg/>"}
    assert normalize_tool_args("glob", {"pattern": "*.md", "Path": "docs"}) == {"pattern": "*.md", "path": "docs"}
    # The tool's own name wins, two guesses stay as sent, and other tools are untouched.
    assert normalize_tool_args("read_file", {"file_path": "a", "path": "b"}) == {"file_path": "a", "path": "b"}
    assert normalize_tool_args("read_file", {"path": "a", "file": "b"}) == {"path": "a", "file": "b"}
    assert normalize_tool_args("read_file", {"path": 3}) == {"path": 3}
    assert normalize_tool_args("run_code", {"path": "x"}) == {"path": "x"}
    assert normalize_tool_args("no_such_tool", {"path": "x"}) == {"path": "x"}
    assert normalize_tool_arguments("read_file", '{"path": "a.txt"}') == '{"file_path": "a.txt"}'
    assert normalize_tool_arguments("read_file", "not json") == "not json"


def test_agys_file_tools_need_stimmas_own_and_an_open_turn(folders):
    work = folders["work"]
    session = session_in(folders)
    session.ours.discard("write_file")
    session.files.tools.discard("write_file")
    assert answer(session, call("read_file", str(work / "notes.md"))) == "allow"
    assert answer(session, call("write_file", str(work / "a.txt"), Content="x")) == "deny"
    session = session_in(folders)
    session._turn_open = False  # agy going on by itself between turns
    assert answer(session, call("read_file", str(work / "notes.md"))) == "deny"
    session = session_in(folders)
    session._cancel_requested = True
    assert answer(session, call("read_file", str(work / "notes.md"))) == "deny"
    session = session_in(folders)
    session._closed = True
    assert answer(session, call("read_file", str(work / "notes.md"))) == "deny"
    # A chat without Stimma's read_file still reads agy's saved descriptions of the tools it has.
    session = session_in(folders)
    session.files.tools.clear()
    assert answer(session, call("read_file", str(folders["schema"] / "skill.json"))) == "allow"
    assert answer(session, call("read_file", str(work / "notes.md"))) == "deny"
