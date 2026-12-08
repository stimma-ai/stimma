"""Work across the app's surfaces: delegated tasks, flows, the library and a PIN profile."""
from __future__ import annotations

import copy
import re
import uuid

import httpx
import pytest

from rig import Reply, ToolCall, call, code, generate_code

GENERAL = "stimma-task"  # agent_runtime.delegation.GENERAL: Claude Code's subagent for Stimma's work


def tag(label: str) -> str:
    return f"{label}-{uuid.uuid4().hex[:8]}"


def requests_since(rig, before: int) -> list:
    return rig.model.main_requests()[before:]


def replies(rig, chat: int) -> list[str]:
    return [r["message_text"] for r in rig.visible(chat, "assistant_message") if r["message_text"]]


def no_input_left(rig, chat: int) -> None:
    left = [i for i in rig.inputs(chat) if i["state"] in ("queued", "sent") and not i.get("deleted_at")]
    assert not left, left


# -- 1. a delegated task -----------------------------------------------------------------------------------

def delegate(task: str):
    """Hand ``task`` on: the chat's ``delegate`` tool, or on Claude Code its own subagent (its Agent tool)."""

    def responder(request) -> Reply:
        names = request.tool_names()
        if not any(n == "delegate" or n.endswith("__delegate") for n in names) and "Agent" in names:
            return Reply(tool_calls=[ToolCall("Agent", {"description": "Check the system", "prompt": task,
                                                        "subagent_type": GENERAL})])
        return Reply(tool_calls=[call("delegate", task=task)])

    return responder


def shell_ran(rig, chat: int) -> list[dict]:
    """The task's shell step's results that show it ran (its output line)."""
    return [r for r in rig.visible(chat, "tool_result")
            if "delegated-step" in (r["tool_result"] or "").splitlines()]


@pytest.mark.parametrize("approve", [True, False], ids=["approve", "deny"])
def test_delegated_task_uses_tools_asks_and_reports_back_once(rig, driver, approve):
    chat = rig.new_chat(driver)
    report = tag("task-report")
    done = tag("all-done")
    before = len(rig.model.main_requests())
    rig.script(
        delegate("List the workspace, then run `uname -s` and report what it printed."),  # the chat's turn
        Reply(tool_calls=[call("glob", pattern="*")]),  # inside the task: a tool that needs no permission
        Reply(tool_calls=[call("bash", command="uname -s && echo delegated-step", purpose="check the system")]),
        Reply(text=f"{report}: listed the workspace; the shell step was handled."),  # the task's reply
        Reply(text=done),  # the chat, given the task's result
    )
    rig.send(chat, "hand a system check to a subagent")

    # The task's shell step puts the chat's own permission card up, and everything waits for it.
    card = rig.until(lambda: rig.visible(chat, "hitl_request"), 60, "the delegated task's permission card")[-1]
    assert rig.model.pending() == 2, "the run went on while the card was up"
    calls = [c["tool_name"] for c in rig.visible(chat, "tool_call")]
    assert "glob" in calls, calls  # the task's own tool call is the chat's call, recorded in it
    assert not shell_ran(rig, chat)

    rig.answer(chat, approved=approve, scope="once", request_item_id=card["id"])
    # A declined step ends the run on Stimma's own loop (as declining any of its calls does); the plans'
    # own agents wait on the card in place, so their task hears "denied" and carries on to report back.
    ends_run = not approve and driver.harness == "pydantic"
    rig.settled(chat, script_done=not ends_run)
    if ends_run:
        assert rig.model.pending() == 2
        rig.model.clear_script()
        assert len(requests_since(rig, before)) == 3
        assert not shell_ran(rig, chat)
        assert done not in replies(rig, chat)
        no_input_left(rig, chat)
        return

    requests = requests_since(rig, before)
    assert len(requests) == 5, [r.tool_names()[:3] for r in requests]
    assert rig.model.pending() == 0
    # The task's result reaches the chat's agent once, in its last request.
    assert requests[-1].raw.count(report) == 1, [str(m)[-300:] for m in requests[-1].messages()[1:]]
    assert sum(1 for r in requests if report in r.raw) == 1
    if approve:
        assert len(shell_ran(rig, chat)) == 1, rig.visible(chat, "tool_result")
        assert any("delegated-step" in str(t) for r in requests for t in r.tool_results())
    else:
        assert not shell_ran(rig, chat)
        assert not any("delegated-step" in str(t.get("text")) for r in requests for t in r.tool_results())
    # No runaway: the chat answered once, after the task.
    assert replies(rig, chat).count(done) == 1
    assert replies(rig, chat)[-1] == done
    assert len(rig.visible(chat, "hitl_request")) == 1
    assert not rig.errors(chat)
    no_input_left(rig, chat)


# -- 2. a flow chat that edits its flow and runs code ------------------------------------------------------

PROGRAM = '''\
from stimma.flow import flow, input, output, code, phase

@flow(name="echo", inputs={"word": input("str")}, outputs={"said": output("str")})
def echo(word):
    with phase("Say it"):
        return code("return (word or '') + '!'", inputs={"word": word})
'''


def test_flow_chat_edits_its_flow_and_runs_its_code(rig, driver):
    """A flow chat writes its program, names the flow and hands it an input; the flow's code step runs on it.

    A flow chat isn't offered run_code: the code it runs is the flow's own ``code()`` step.
    """
    flow = rig.api("POST", "/api/flows", json={"name": tag("Scenario flow")})
    chat = rig.new_chat(driver, flow_id=flow["id"])
    name = tag("Echo flow")
    word = tag("word")
    before_row = rig.api("GET", f"/api/flows/{flow['id']}")
    before = len(rig.model.main_requests())
    rig.script(
        Reply(tool_calls=[call("write_file", file_path="program.py", content=PROGRAM)]),
        Reply(tool_calls=[call("analyze_flow"),
                          ToolCall("flow_update", {"name": name, "description": "Says the word back, louder.",
                                                   "inputs": {"word": word}})]),
        Reply(text="The flow is set up and running."),
    )
    rig.send(chat, f"make this flow echo a word, and run it on {word}")
    rig.settled(chat)
    assert len(requests_since(rig, before)) == 3

    row = rig.api("GET", f"/api/flows/{flow['id']}")
    assert row["name"] == name and row["description"] == "Says the word back, louder."
    assert row["inputs"] == {"word": word}
    assert row["program_hash"] != before_row["program_hash"] and "word" in (row["input_schema"] or {})
    assert not row["has_load_error"]
    assert [p.read_text() for p in rig.data.rglob(f"flows/{flow['id']}/program.py")] == [PROGRAM]
    rig.until(lambda: rig.api("GET", f"/api/flows/{flow['id']}")["root_status_summary"] == {"completed": 1}, 30,
              "the flow's code step to run")

    # The agent reads the step back: it ran on the word it was given.
    rig.script(Reply(tool_calls=[ToolCall("analyze_flow", {"scope": "equation", "name": "echo/code$0"})]),
               Reply(text="It said the word back."))
    rig.send(chat, "what did it say?")
    rig.settled(chat)
    assert len(requests_since(rig, before)) == 5
    results = {r["tool_call_id"]: r["tool_result"] or "" for r in rig.visible(chat, "tool_result")}
    calls = [(c["tool_name"], c["tool_call_id"]) for c in rig.visible(chat, "tool_call")]
    assert [n for n, _ in calls] == ["write_file", "analyze_flow", "flow_update", "analyze_flow"], calls
    assert "Graph built successfully" in results[calls[0][1]], results[calls[0][1]]
    assert "updated (name, description, inputs)" in results[calls[2][1]], results[calls[2][1]]
    assert f"{word}!" in results[calls[3][1]], results[calls[3][1]]
    assert all(j["state"] == "done" for j in rig.jobs(chat)), [(j["tool_name"], j["state"]) for j in rig.jobs(chat)]
    assert replies(rig, chat) == ["The flow is set up and running.", "It said the word back."]
    assert not rig.errors(chat)
    no_input_left(rig, chat)


# -- 3. library work: a project, its assets, an element --------------------------------------------------

def media_ids_shown(rig) -> list[int]:
    """The ids the render printed, from the latest request that carried its output (a wire that keeps
    its conversation server-side, like Responses, sends each tool output only once)."""
    for request in reversed(rig.model.main_requests()):
        found = re.findall(r"rendered \[([\d, ]+)\]", request.raw)
        if found:
            return [int(x) for x in found[-1].split(",")]
    raise AssertionError("the render's output never reached the model")


def test_library_project_assets_and_an_element(rig, driver):
    chat = rig.new_chat(driver)
    project_name = tag("Scenario project")
    element_name = tag("Mira")
    slug = element_name.lower()
    projects_before = rig.query("select count(*) n from projects")[0]["n"]
    elements_before = rig.query("select count(*) n from assets where asset_type = 'element'")[0]["n"]
    before = len(rig.model.main_requests())

    def project_id() -> int:
        rows = rig.query("select id from projects where name = ? and deleted_at is null", project_name)
        assert len(rows) == 1, rows
        return rows[0]["id"]

    rig.script(
        Reply(tool_calls=[code(generate_code([f"a red fox {project_name}", f"a blue bird {project_name}"]))]),
        Reply(tool_calls=[call("library", action="project", operation="create", project_name=project_name)]),
        lambda request: Reply(tool_calls=[
            call("library", action="project", operation="add", target_project_id=project_id(),
                 media_ids=media_ids_shown(rig)),
            call("library", action="project", operation="move_chat", target_project_id=project_id())]),
        Reply(text="Both pictures are in the new project, and so is this chat."),
    )
    rig.send(chat, "make a fox and a bird, start a project for them and move this chat there")
    rig.settled(chat)
    pid = project_id()
    assert rig.query("select project_id from chats where id = ?", chat)[0]["project_id"] == pid

    rig.script(
        Reply(tool_calls=[ToolCall("element", {"action": "init", "slug": slug, "name": element_name,
                                               "kind": "character", "description": "A scenario character."})]),
        Reply(tool_calls=[call("element", action="save", slug=slug, note="first version")]),
        Reply(tool_calls=[call("element", action="list", query=element_name)]),
        Reply(text="Saved the character."),
    )
    rig.send(chat, "start a character element called " + element_name)
    rig.settled(chat)

    assert len(requests_since(rig, before)) == 8
    # Exactly the effect asked for: one project, holding the two renders and the element.
    assert rig.query("select count(*) n from projects")[0]["n"] == projects_before + 1
    elements = rig.query("select * from assets where asset_type = 'element' and title = ?", element_name)
    assert len(elements) == 1, elements
    assert rig.query("select count(*) n from assets where asset_type = 'element'")[0]["n"] == elements_before + 1
    members = rig.query("select a.id, a.asset_type from project_assets pa join assets a on a.id = pa.asset_id "
                        "where pa.project_id = ? and pa.deleted_at is null order by a.id", pid)
    kinds = sorted(m["asset_type"] for m in members)
    assert len(members) == 3 and kinds.count("element") == 1, members
    assert {m["id"] for m in members if m["asset_type"] != "element"} == set(rendered_assets(rig))
    results = [r["tool_result"] or "" for r in rig.visible(chat, "tool_result")]
    assert not [r for r in results if r.startswith("Error")], results
    assert any(element_name in r for r in results[-1:]), results[-1:]
    assert replies(rig, chat)[-2:] == ["Both pictures are in the new project, and so is this chat.",
                                       "Saved the character."]
    assert not rig.errors(chat)
    no_input_left(rig, chat)


def rendered_assets(rig) -> list[int]:
    """The assets of the media the last render made, as its output told the model."""
    ids = media_ids_shown(rig)
    marks = ",".join("?" * len(ids))
    rows = rig.query(f"select distinct asset_id from asset_revisions where primary_media_id in ({marks})", *ids)
    return [r["asset_id"] for r in rows]


# -- 4. a PIN profile is a profile like any other --------------------------------------------------------

PIN = "4321"


def profile_rig(rig, profile_id: str, pin: str):
    """The rig, driving the backend as ``profile_id`` (with its PIN) and reading that profile's database."""
    view = copy.copy(rig)
    view.http = httpx.Client(base_url=rig.backend.url, timeout=60.0,
                             headers={"X-Profile-ID": profile_id, "X-Profile-PIN": pin})
    view._db = None
    view.data = rig.data / profile_id
    return view


def counts(rig) -> dict:
    return {t: rig.query(f"select count(*) n from {t}")[0]["n"]
            for t in ("chats", "chat_items", "generation_jobs", "runtime_jobs", "media_items")}


def test_pin_profile_works_like_any_other(rig, driver):
    created = rig.api("POST", "/api/settings/profiles", json={"name": tag("Kids")})
    profile = created["id"]
    # The new profile is in config.yaml; the backend picks the file up on its own.
    rig.until(lambda: any(p["id"] == profile for p in rig.api("GET", "/api/profiles")["profiles"]), 30,
              "the new profile")
    rig.api("PATCH", f"/api/profiles/{profile}/pin", json={"new_pin": PIN})
    default_before = counts(rig)
    default_db = rig.db_path()

    kid = profile_rig(rig, profile, PIN)
    try:
        # Without its PIN the profile stays shut.
        denied = httpx.post(f"{rig.backend.url}/api/chats", json={"name": "x"},
                            headers={"X-Profile-ID": profile}, timeout=30)
        assert denied.status_code == 403, denied.text

        chat = kid.new_chat(driver)
        before = len(rig.model.main_requests())
        rig.script(
            Reply(tool_calls=[call("glob", pattern="*")]),
            Reply(tool_calls=[code(generate_code([f"a green frog {profile}"]))]),
            Reply(text="Here is the frog."),
        )
        kid.send(chat, "look around, then make a frog")
        kid.settled(chat)

        assert kid.db_path() != default_db and profile in str(kid.db_path())
        assert len(requests_since(rig, before)) == 3
        jobs = kid.jobs(chat)
        assert [j["tool_name"] for j in jobs] == ["glob", "run_code"] and all(j["state"] == "done" for j in jobs)
        gens = kid.chat_generations(chat)
        assert len(gens) == 1 and gens[0]["status"] == "completed", gens
        assert kid.visible(chat, "media_display"), "the render was shown in the profile's chat"
        assert replies(kid, chat) == ["Here is the frog."]
        assert not kid.errors(chat)
        no_input_left(kid, chat)
        # Nothing of it landed in the default profile.
        assert counts(rig) == default_before
    finally:
        kid.http.close()
