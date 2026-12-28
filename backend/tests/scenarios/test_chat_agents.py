"""Run actual chat actors and drivers against the scripted model endpoint."""
import threading

from rig import DRIVERS, Reply, call


def test_delegated_chat_keeps_context_and_wakes_requester(rig, driver):
    parent = rig.new_chat(driver)
    route = DRIVERS["anthropic" if driver.name == "local" else "local"]
    secret = "canary-parent-only"
    child_marker = "canary-work-brief"
    start = len(rig.model.main_requests())

    def one_round(tool, report, acknowledgement):
        hold = threading.Event()

        def respond(req):
            if req.model == route.model_id:
                return Reply(text=report, hold=hold, hold_timeout=45)
            return Reply(text="Handed off.")

        rig.script(Reply(tool_calls=[tool]), respond, respond, Reply(text=acknowledgement))
        try:
            rig.send(parent, secret)
            rig.until(lambda: rig.model.pending() <= 1 or rig.errors(parent), 30, "the child and parent to run")
            rig.settled(parent, script_done=False)
            assert not rig.errors(parent)
            agents = rig.api("GET", f"/api/chats/{parent}/agents")["agents"]
            assert len(agents) == 1 and agents[0]["status"] == "working", agents
        finally:
            hold.set()
        rig.settled(parent, timeout=30)
        assert rig.visible(parent, "assistant_message")[-1]["message_text"] == acknowledgement
        assert report in rig.model.main_requests()[-1].raw
        agent = rig.api("GET", f"/api/chats/{parent}/agents")["agents"][0]
        assert agent["status"] == "completed" and agent["summary"] == report
        return agent

    first = one_round(call("delegate_task", task=child_marker, model=route.slug), "First result.", "First done.")
    second = one_round(call("chat_send", target_chat_id=first["child_chat_id"], message="canary-revise"),
                       "Second result.", "All done.")
    assert first["child_chat_id"] == second["child_chat_id"] and first["task_id"] != second["task_id"]
    child = [r for r in rig.model.main_requests()[start:] if r.model == route.model_id]
    assert len(child) == 2 and all(secret not in r.raw for r in child)
    assert child_marker in child[0].raw and "First result." in child[1].raw and "canary-revise" in child[1].raw
    notices = [i for i in rig.inputs(parent) if i["input_uid"].startswith("assignment-")]
    assert len(notices) == 2 and all(i["state"] == "consumed" for i in notices)
    rig.api("DELETE", f"/api/chats/{first['child_chat_id']}")
    rig.api("DELETE", f"/api/chats/{parent}")


def test_two_providers_in_flight_and_stop_one(rig):
    parent = rig.new_chat("local")
    choices = [DRIVERS["openai"], DRIVERS["anthropic"]]
    hold = threading.Event()

    def respond(req):
        if req.model == DRIVERS["local"].model_id:
            return Reply(text="Both are working.")
        return Reply(text=f"Result from {req.model}.", hold=hold, hold_timeout=30)

    rig.script(Reply(tool_calls=[call("delegate_task", task=f"Study {d.name}", model=d.slug)
                                 for d in choices]), respond, respond, respond)
    try:
        rig.send(parent, "Compare the two treatments.")
        rig.until(lambda: rig.model.pending() == 0, 15, "both children to reach the model")
        rig.settled(parent)
        agents = rig.api("GET", f"/api/chats/{parent}/agents")["agents"]
        assert {a["model"] for a in agents} == {d.slug for d in choices}
        assert all(a["status"] == "working" and rig.running(a["child_chat_id"]) for a in agents)
        stopped, kept = agents
        path = f"/api/chats/{parent}/agents/{stopped['task_id']}/stop"
        assert rig.api("POST", path)["status"] == "cancelled"
        assert rig.running(kept["child_chat_id"])
        rig.script(Reply(text="Received the one I kept."))
    finally:
        hold.set()
    rig.settled(parent, timeout=15)
    assert rig.visible(parent, "assistant_message")[-1]["message_text"] == "Received the one I kept."
    assert [r["input_uid"] for r in rig.inputs(parent) if r["kind"] == "notification"] == [
        f"assignment-{kept['task_id']}"]
    for agent in agents:
        rig.api("DELETE", f"/api/chats/{agent['child_chat_id']}")
    rig.api("DELETE", f"/api/chats/{parent}")


def test_question_wait_then_human_approval_and_direct_child_followup(rig):
    parent = rig.new_chat("local")
    other = DRIVERS["anthropic"]

    def latest():
        return rig.api("GET", f"/api/chats/{parent}/agents")["agents"][0]

    rig.script(Reply(tool_calls=[call("delegate_task", task="Pick a palette", model=other.slug, mode="wait")]),
               Reply(tool_calls=[call("ask_user", question="Warm or cool?")]), Reply(text="I have a question."))
    rig.send(parent, "Delegate the study.")
    rig.settled(parent, timeout=15)
    ask = latest()
    child = ask["child_chat_id"]
    assert ask["question"]["question"] == "Warm or cool?"
    # The wait got the question, so no redundant turn.
    assert [i["state"] for i in rig.inputs(parent) if i["kind"] == "notification"] == ["dropped"]
    hold = threading.Event()

    def next_turn(req):
        if req.model == other.model_id:
            return Reply(tool_calls=[call("bash", command="uname -s")], hold=hold, hold_timeout=30)
        return Reply(text="I told the agent.")

    rig.script(Reply(tool_calls=[call("chat_send", target_chat_id=child, message="Warm", answer_to=ask["answer_to"])]),
               next_turn, next_turn)
    try:
        rig.send(parent, "Tell them warm.")
        rig.settled(parent, timeout=15)
        rig.script(Reply(text="Please review the permission."))
    finally:
        hold.set()
    rig.settled(parent, timeout=15)
    assert latest()["needs_approval"]
    assert [j["state"] for j in rig.jobs(child) if j["tool_name"] == "bash"] == ["paused"]
    assert rig.visible(child, "hitl_response")[-1]["meta"]["agent_from"] == parent
    rig.script(Reply(text="Warm it is."), Reply(text="The study is ready."))
    rig.answer(child, approved=True, scope="once", request_item_id=rig.visible(child, "hitl_request")[-1]["id"])
    rig.settled(parent, timeout=15)
    assert latest()["summary"] == "Warm it is." and latest()["task_id"] == ask["task_id"]
    assert len([j for j in rig.jobs(child) if j["tool_name"] == "bash" and j["state"] == "done"]) == 1
    rig.script(Reply(text="A warmer version."), Reply(text="Updated."))
    rig.send(child, "Direct revision.")
    rig.settled(parent, timeout=15)
    assert latest()["task_id"] != ask["task_id"] and latest()["summary"] == "A warmer version."
    assert not rig.errors(parent) and not rig.errors(child)
    rig.api("DELETE", f"/api/chats/{child}")
    rig.api("DELETE", f"/api/chats/{parent}")


def test_independent_peer_steer_queue_wait_and_restart(rig):
    parent = rig.new_chat("local")
    other = DRIVERS["anthropic"]
    hold = threading.Event()

    def respond(req):
        if req.model == other.model_id:
            return Reply(text="First draft.", hold=hold, hold_timeout=30)
        return Reply(text="Started.")

    rig.script(Reply(tool_calls=[call("agent_capabilities", search=other.slug)]),
               Reply(tool_calls=[call("chat_launch", task="A poster.", title="Poster study", model=other.slug)]),
               respond, respond)
    try:
        rig.send(parent, "Start a separate study.")
        rig.settled(parent, timeout=15)
        assert other.slug in rig.model.main_requests()[-3].raw
        peer = next(c["id"] for c in rig.api("GET", "/api/chats")["items"] if c["name"] == "Poster study")
        assert rig.running(peer) and not rig.api("GET", f"/api/chats/{parent}/agents")["agents"]
        rig.script(Reply(tool_calls=[
            call("chat_send", target_chat_id=peer, mode="queue", message="Next draft."),
            call("chat_send", target_chat_id=peer, mode="steer", message="More color.")]),
            Reply(text="Sent both."))
        rig.send(parent, "Adjust the first, then do another.")
        rig.settled(parent, timeout=15)
        assert {"steer", "followup"} <= {r["kind"] for r in rig.inputs(peer)}
        rig.script(Reply(text="More colorful."), Reply(text="Second draft."))
    finally:
        hold.set()
    rig.settled(peer, timeout=15)
    assert [i["message_text"] for i in rig.visible(peer, "user_message")] == [
        "A poster.", "More color.", "Next draft."]
    assert all(i["meta"]["agent_from"] == parent for i in rig.visible(peer, "user_message"))
    assert not [r for r in rig.inputs(parent) if r["kind"] == "notification"]

    hold = threading.Event()
    rig.script(Reply(text="Discarded.", hold=hold, hold_timeout=30))
    try:
        rig.send(peer, "Discard this.")
        rig.until(lambda: not rig.model.pending(), 10, "peer to start the discarded turn")
        rig.script(Reply(tool_calls=[call("chat_send", target_chat_id=peer, mode="restart", message="Start over."),
                                     call("chat_wait", target_chat_id=peer)]),
                   Reply(text="Fresh draft."), Reply(text="Delivered."))
        rig.send(parent, "Restart it and wait.")
        rig.settled(parent, timeout=15)
    finally:
        hold.set()
    assert "Fresh draft." in rig.model.main_requests()[-1].raw
    assert rig.visible(peer, "assistant_message")[-1]["message_text"] == "Fresh draft."
    assert not rig.errors(peer) and not rig.errors(parent)
    rig.api("DELETE", f"/api/chats/{peer}")
    rig.api("DELETE", f"/api/chats/{parent}")
