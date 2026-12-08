"""Chats over their lifetime: the tool screen's scoped chat, model switches, deletes mid-turn, restore and branch.

Each scenario is written once and runs on every driver (see ``rig.py``).
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Any, Optional

import psutil
import pytest
from websockets.sync.client import connect

from rig import DRIVERS, Driver, Reply, call, code, generate_code, selected_drivers

TOOL_SCREEN = "tool_screen"


# -- helpers -------------------------------------------------------------------------------------------------

def harness_processes(rig) -> dict[str, int]:
    """How many Claude Code and fake agy processes run under the backend (counts only; nothing is printed)."""
    counts = {"claude": 0, "agy": 0}
    proc = rig.backend.proc
    if proc is None or proc.poll() is not None:
        return counts
    try:
        children = psutil.Process(proc.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        return counts
    for child in children:
        try:
            if child.status() == psutil.STATUS_ZOMBIE:
                continue
            if child.name() == "claude" or _exe_name(child) == "claude":
                counts["claude"] += 1
            elif any("fake_acp_agent" in part for part in child.cmdline()):
                counts["agy"] += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return counts


def _exe_name(child: psutil.Process) -> str:
    try:
        return (child.exe() or "").rsplit("/", 1)[-1]
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return ""


def harness_of(driver: Driver) -> Optional[str]:
    return {"claude": "claude", "acp": "agy"}.get(driver.harness)


def no_harness_left(rig, timeout: float = 30.0) -> None:
    rig.until(lambda: harness_processes(rig) == {"claude": 0, "agy": 0}, timeout, "harness processes to exit")


def mentions(request, needle: str) -> int:
    """How many user messages of a model request carry ``needle`` (a seed or a replay shows up twice)."""
    return sum(needle in text for text in request.user_texts())


def runtime_sessions(rig, chat_id: int) -> list[dict]:
    return rig.query("select * from runtime_sessions where chat_id = ? order by id", chat_id)


def live_sessions(rig, chat_id: int) -> list[dict]:
    return [r for r in runtime_sessions(rig, chat_id) if r["state"] == "active" and not r.get("deleted_at")]


def no_open_inputs(rig, chat_id: int) -> None:
    left = [i["state"] for i in rig.inputs(chat_id) if i["state"] in ("queued", "sent") and not i.get("deleted_at")]
    assert not left, f"inputs left {left}"


def assistant_texts(rig, chat_id: int) -> list[str]:
    return [r["message_text"] for r in rig.visible(chat_id, "assistant_message") if r["message_text"]]


def tool_calls(rig, chat_id: int, name: Optional[str] = None) -> list[dict]:
    rows = rig.visible(chat_id, "tool_call")
    return [r for r in rows if name is None or (r["tool_name"] or "").endswith(name)]


def use_fast(rig, driver: Driver) -> None:
    """Puts the driver's model in the profile's Fast slot (where the tool screen's assistant runs)."""
    rig.api("PATCH", "/api/settings/agent", json={"models": {"fast": {"model": driver.slug}}})


@pytest.fixture(autouse=True)
def signed_in(rig):
    """The app reads each connection's sign-in when it opens; without it a plan never resumes a session."""
    rig.sign_ins()


# -- the tool screen: an open editor over the app's WebSocket ------------------------------------------------

class Screen:
    """An open tool screen: claims a tab's key over the real WebSocket, runs its tools, posts the results."""

    def __init__(self, rig) -> None:
        self.rig = rig
        self.profile = rig.http.headers["X-Profile-ID"]
        self.ws = connect(f"ws://127.0.0.1:{rig.backend.port}/ws?profile={self.profile}", open_timeout=20)
        self.events: list[tuple[str, dict]] = []
        self.calls: list[dict] = []
        self.hold: set[str] = set()
        self.lock = threading.Lock()
        self.closed = False
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while True:
            try:
                raw = self.ws.recv()
            except Exception:  # noqa: BLE001 - the socket closed
                return
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            event, data = message.get("event"), message.get("data") or {}
            with self.lock:
                self.events.append((event, data))
            if event == "client_tool_call":
                with self.lock:
                    self.calls.append(data)
                if data.get("name") not in self.hold:
                    threading.Thread(target=self._reply, args=(data,), daemon=True).start()

    def _reply(self, data: dict) -> None:
        name = data["name"]
        result = json.dumps({"prompt": "as edited"}) if name == "read_editor" else f"{name} done"
        self.rig.http.post(f"/api/chats/{data['chat_id']}/client-tool-result",
                           json={"tool_use_id": data["tool_use_id"], "result": result, "is_error": False})

    def of(self, event: str, chat_id: Optional[int] = None) -> list[dict]:
        with self.lock:
            return [d for e, d in self.events if e == event and (chat_id is None or d.get("chat_id") == chat_id)]

    def names(self) -> list[str]:
        with self.lock:
            return [c["name"] for c in self.calls]

    def _send(self, event: str, key: str) -> None:
        self.ws.send(json.dumps({"event": event, "data": {
            "kind": TOOL_SCREEN, "scope_key": key, "profile_id": self.profile}}))

    def claim(self, key: str) -> None:
        before = len(self.of("scoped_chat_claimed"))
        self._send("claim_scoped_chat", key)
        self.rig.until(lambda: len(self.of("scoped_chat_claimed")) > before or self.of("scoped_chat_error"),
                       20, "the claim to be answered")
        assert not self.of("scoped_chat_error"), self.of("scoped_chat_error")

    def release(self, key: str) -> None:
        before = len(self.of("scoped_chat_released"))
        self._send("release_scoped_chat", key)
        self.rig.until(lambda: len(self.of("scoped_chat_released")) > before, 20, "the release to be answered")

    def turn_ends(self, chat_id: int, count: int, timeout: float = 90.0) -> list[dict]:
        self.rig.until(lambda: len(self.of("scoped_turn_ended", chat_id)) >= count, timeout,
                       f"scoped turn {count} of chat {chat_id} to end")
        return self.of("scoped_turn_ended", chat_id)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.ws.close()
            self.thread.join(5)


@pytest.fixture
def screen(rig):
    opened = Screen(rig)
    yield opened
    opened.close()


def ask_assistant(rig, key: str, text: str, state: Optional[dict] = None, ok=(200,)) -> Any:
    response = rig.http.post("/api/prompt/assistant/messages", json={
        "scope_key": key, "text": text, "state_context": state or {"prompt": ""}, "screen_edits": []})
    assert response.status_code in ok, f"{response.status_code}: {response.text[:400]}"
    return response.json()


# -- 1. the tool screen's chat -------------------------------------------------------------------------------

def test_tool_screen_chat_resumes_and_needs_its_screen(rig, driver, screen):
    use_fast(rig, driver)
    key = f"tab-{driver.name}-{uuid.uuid4().hex[:8]}"

    # No editor has the tab open: refused before anything starts.
    refused = ask_assistant(rig, key, "hello?", ok=(409,))
    assert refused["detail"]["code"] == "no_owner"

    screen.claim(key)
    before = len(rig.model.main_requests())
    rig.script(Reply(tool_calls=[call("set_prompt", text="a red fox in snow"), call("set_seed", value=7),
                                 call("read_editor")]),
               Reply(text="Set it up."))
    chat = ask_assistant(rig, key, "a fox please canary-one", {"prompt": "", "canary": "state-one"})["chat_id"]
    ended = screen.turn_ends(chat, 1)
    assert ended[-1]["outcome"] == "completed", ended
    assert ended[-1]["tool_calls"] == 3
    assert screen.names() == ["set_prompt", "set_seed", "read_editor"]
    assert len(tool_calls(rig, chat)) == 3 and len(rig.visible(chat, "tool_result")) == 3
    first_turn = rig.model.main_requests()[before:]
    assert len(first_turn) == 2, [r.path for r in first_turn]
    results = {r["text"] for r in first_turn[-1].tool_results()}
    assert {"set_prompt done", "set_seed done"} <= results, results
    sessions_after_first = live_sessions(rig, chat)

    # The next message goes on in the same chat: the session resumes, nothing is replayed or re-run.
    before = len(rig.model.main_requests())
    rig.script(Reply(text="Made it blue."))
    assert ask_assistant(rig, key, "make it blue canary-two",
                         {"prompt": "a red fox in snow", "canary": "state-two"})["chat_id"] == chat
    ended = screen.turn_ends(chat, 2)
    assert ended[-1]["outcome"] == "completed", ended
    second = rig.model.main_requests()[before:]
    assert len(second) == 1
    assert mentions(second[0], "canary-one") == 1, second[0].user_texts()
    assert mentions(second[0], "canary-two") == 1
    assert "state-two" in second[0].raw
    assert len(screen.names()) == 3, "the screen's tools ran again"
    if harness_of(driver):
        assert [r["vendor_session_id"] for r in live_sessions(rig, chat)] == \
               [r["vendor_session_id"] for r in sessions_after_first], "the harness session didn't resume"
        assert harness_processes(rig)[harness_of(driver)] == 1
    no_open_inputs(rig, chat)

    # The editor lets go of the tab: the next message is refused cleanly and reaches no model.
    screen.release(key)
    before = len(rig.model.main_requests())
    refused = ask_assistant(rig, key, "still there?", ok=(409,))
    assert refused["detail"]["code"] == "no_owner"
    blocked = rig.http.post(f"/api/chats/{chat}/items", json={"item_type": "user_message", "message_text": "x"})
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "scoped_chat"
    time.sleep(0.5)
    assert len(rig.model.main_requests()) == before
    assert len(screen.of("scoped_turn_ended", chat)) == 2

    # The editor comes back: the same chat goes on.
    screen.claim(key)
    rig.script(Reply(text="Back again."))
    assert ask_assistant(rig, key, "and now?")["chat_id"] == chat
    assert screen.turn_ends(chat, 3)[-1]["outcome"] == "completed"
    assert rig.model.pending() == 0
    assert rig.api("POST", "/api/prompt/assistant/end", json={"scope_key": key}) == {"ended": True}
    no_harness_left(rig)


# -- 2. switching a chat's model between drivers -------------------------------------------------------------

def next_driver(name: str) -> Driver:
    """Each selected driver is switched from once and to once: local → claude → agy → openai → anthropic → local."""
    order = [n for n in ("local", "claude", "agy", "openai", "anthropic") if n in selected_drivers()]
    if len(order) < 2:
        pytest.skip("switching needs two drivers")
    return DRIVERS[order[(order.index(name) + 1) % len(order)]]


def test_switching_the_model_to_another_driver(rig, driver):
    target = next_driver(driver.name)
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[code("print('ran once canary-tool')")]), Reply(text="Noted on the first model."))
    rig.send(chat, "remember canary-alpha")
    rig.settled(chat)
    assert len(tool_calls(rig, chat, "run_code")) == 1
    jobs = len(rig.jobs(chat))

    rig.api("PATCH", f"/api/chats/{chat}", json={"model_slug": target.slug})
    before = len(rig.model.main_requests())
    rig.script(Reply(text="Here on the second model."))
    rig.send(chat, "and now canary-beta")
    rig.settled(chat)
    switched = rig.model.main_requests()[before:]
    assert len(switched) == 1, [r.path for r in switched]
    assert mentions(switched[0], "canary-alpha") == 1, switched[0].user_texts()  # seeded once
    assert mentions(switched[0], "canary-beta") == 1
    assert "canary-tool" in switched[0].raw, "the earlier tool's output reached the new model"
    old, new = harness_of(driver), harness_of(target)
    if old:
        rig.until(lambda: harness_processes(rig)[old] == 0, 30, f"the old {old} process to exit")
    if new:
        assert harness_processes(rig)[new] == 1

    before = len(rig.model.main_requests())
    rig.script(Reply(text="Still on the second model."))
    rig.send(chat, "once more canary-gamma")
    rig.settled(chat)
    later = rig.model.main_requests()[before:]
    assert len(later) == 1
    for needle in ("canary-alpha", "canary-beta", "canary-gamma"):
        assert mentions(later[0], needle) == 1, (needle, later[0].user_texts())
    assert len(tool_calls(rig, chat, "run_code")) == 1 and len(rig.jobs(chat)) == jobs, "a tool ran again"
    assert assistant_texts(rig, chat) == ["Noted on the first model.", "Here on the second model.",
                                          "Still on the second model."]

    # And back to where it started: the first driver's old session knows nothing of the later turns, so it
    # isn't resumed; the conversation is all there, once.
    rig.api("PATCH", f"/api/chats/{chat}", json={"model_slug": driver.slug})
    before = len(rig.model.main_requests())
    rig.script(Reply(text="Back on the first model."))
    rig.send(chat, "back again canary-delta")
    rig.settled(chat)
    back = rig.model.main_requests()[before:]
    assert len(back) == 1
    for needle in ("canary-alpha", "canary-beta", "canary-gamma", "canary-delta"):
        assert mentions(back[0], needle) == 1, (needle, back[0].user_texts())
    if new:
        rig.until(lambda: harness_processes(rig)[new] == 0, 30, f"the {new} process to exit")
    if old:
        assert harness_processes(rig)[old] == 1
    assert len(tool_calls(rig, chat, "run_code")) == 1 and len(rig.jobs(chat)) == jobs, "a tool ran again"
    no_open_inputs(rig, chat)
    rig.api("DELETE", f"/api/chats/{chat}")
    no_harness_left(rig)


# -- 3. deleting a chat mid-turn -----------------------------------------------------------------------------

def _gone_and_healthy(rig, driver: Driver, chat: int, requests_before: int) -> None:
    rig.until(lambda: not rig.running(chat), 30, "the turn to stop")
    no_harness_left(rig)
    time.sleep(0.5)
    assert len(rig.model.main_requests()) == requests_before, "the model was asked again after the delete"
    states = [j["state"] for j in rig.jobs(chat)]
    assert all(state in ("cancelled", "failed", "done", "interrupted") for state in states), states
    assert not rig.background(chat)
    no_open_inputs(rig, chat)
    assert chat not in rig.api("GET", "/api/chats/agent/running")["chat_ids"]
    rig.clear()

    fresh = rig.new_chat(driver)
    rig.script(Reply(text="A new chat works."))
    rig.send(fresh, "hello again")
    rig.settled(fresh)
    assert assistant_texts(rig, fresh) == ["A new chat works."]
    rig.api("DELETE", f"/api/chats/{fresh}")
    no_harness_left(rig)


def test_deleting_a_chat_while_a_tool_runs(rig, driver):
    gate = f"del-{driver.name}-{uuid.uuid4().hex[:6]}"
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[code(generate_code([f"a fox simhold-{gate}"]))]), Reply(text="should never be asked"))
    rig.send(chat, "make a fox")
    gens = rig.until(lambda: [g for g in rig.chat_generations(chat) if g["status"] in ("running", "processing")],
                     60, "the render to start")
    rig.job_state(chat, "run_code", "running")
    before = len(rig.model.main_requests())

    rig.api("DELETE", f"/api/chats/{chat}")
    rig.until(lambda: rig.generation_jobs([gens[0]["id"]])[0]["status"] in ("canceled", "cancelled"), 30,
              "the render to be canceled at the queue")
    rig.release(gate)
    _gone_and_healthy(rig, driver, chat, before)
    assert rig.generation_jobs([gens[0]["id"]])[0]["status"] in ("canceled", "cancelled")


def test_deleting_a_chat_while_the_model_answers(rig, driver):
    hold = threading.Event()
    chat = rig.new_chat(driver)
    before = len(rig.model.main_requests())
    rig.script(Reply(text="should never arrive", hold=hold, hold_timeout=60))
    rig.send(chat, "tell me a story")
    held = rig.until(lambda: rig.model.main_requests()[before:], 60, "the model to be asked")[0]
    try:
        rig.api("DELETE", f"/api/chats/{chat}")
        rig.until(lambda: held.disconnected, 30, "the model request to be hung up")
        _gone_and_healthy(rig, driver, chat, before + 1)
    finally:
        hold.set()
    assert not assistant_texts(rig, chat)


# -- 4. restore and branch -----------------------------------------------------------------------------------

def test_a_restored_chat_continues(rig, driver):
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[call("glob", pattern="*")]), Reply(text="Looked."))
    rig.send(chat, "look around canary-r1")
    rig.settled(chat)
    rig.api("DELETE", f"/api/chats/{chat}")
    no_harness_left(rig)
    rig.api("POST", f"/api/chats/{chat}/restore")

    for turn, needle in enumerate(("canary-r2", "canary-r3")):
        before = len(rig.model.main_requests())
        rig.script(Reply(text=f"Back {turn}."))
        rig.send(chat, f"still here {needle}")
        rig.settled(chat)
        asked = rig.model.main_requests()[before:]
        assert len(asked) == 1
        assert mentions(asked[0], "canary-r1") == 1, asked[0].user_texts()
        assert mentions(asked[0], needle) == 1
    assert len(tool_calls(rig, chat, "glob")) == 1
    assert assistant_texts(rig, chat) == ["Looked.", "Back 0.", "Back 1."]
    no_open_inputs(rig, chat)
    rig.api("DELETE", f"/api/chats/{chat}")
    no_harness_left(rig)


def _turn(rig, chat: int, text: str, reply: str) -> Any:
    before = len(rig.model.main_requests())
    rig.script(Reply(text=reply))
    rig.send(chat, text)
    rig.settled(chat)
    asked = rig.model.main_requests()[before:]
    assert len(asked) == 1, [r.path for r in asked]
    return asked[0]


def test_branched_and_forked_chats_continue(rig, driver):
    source = rig.new_chat(driver)
    _turn(rig, source, "first canary-b1", "One.")
    _turn(rig, source, "second canary-b2", "Two.")
    first_reply = next(r for r in rig.visible(source, "assistant_message") if r["message_text"] == "One.")

    # Branched mid-chat: sees the first exchange, not the second.
    branch = rig.api("POST", f"/api/chats/{source}/branch", params={"from_chatitem_id": first_reply["id"]})["id"]
    asked = _turn(rig, branch, "branch canary-b3", "Three.")
    assert mentions(asked, "canary-b1") == 1 and mentions(asked, "canary-b2") == 0, asked.user_texts()
    assert mentions(asked, "canary-b3") == 1
    asked = _turn(rig, branch, "branch again canary-b6", "Three again.")
    assert mentions(asked, "canary-b1") == 1 and mentions(asked, "canary-b3") == 1 and mentions(asked, "canary-b6") == 1 and \
        mentions(asked, "canary-b2") == 0, asked.user_texts()

    # Forked at the head: sees everything so far, not the branch.
    fork = rig.api("POST", f"/api/chats/{source}/fork")["id"]
    asked = _turn(rig, fork, "fork canary-b4", "Four.")
    for needle in ("canary-b1", "canary-b2", "canary-b4"):
        assert mentions(asked, needle) == 1, (needle, asked.user_texts())
    assert mentions(asked, "canary-b3") == 0

    # The source goes on as it was.
    asked = _turn(rig, source, "source canary-b5", "Five.")
    for needle in ("canary-b1", "canary-b2", "canary-b5"):
        assert mentions(asked, needle) == 1, (needle, asked.user_texts())
    assert mentions(asked, "canary-b3") == 0 and mentions(asked, "canary-b4") == 0

    assert assistant_texts(rig, branch) == ["One.", "Three.", "Three again."]
    assert assistant_texts(rig, fork) == ["One.", "Two.", "Four."]
    assert assistant_texts(rig, source) == ["One.", "Two.", "Five."]
    for chat in (source, branch, fork):
        no_open_inputs(rig, chat)
        rig.api("DELETE", f"/api/chats/{chat}")
    no_harness_left(rig)


def test_a_chat_deleted_mid_tool_then_restored_continues(rig, driver):
    """Undo after deleting a chat whose tool was running: the stopped call is history, the chat goes on."""
    gate = f"undo-{driver.name}-{uuid.uuid4().hex[:6]}"
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[code(generate_code([f"a fox simhold-{gate}"]))]), Reply(text="should never be asked"))
    rig.send(chat, "make a fox canary-u1")
    rig.job_state(chat, "run_code", "running")
    rig.until(lambda: rig.chat_generations(chat), 60, "the render to reach the queue")
    rig.api("DELETE", f"/api/chats/{chat}")
    rig.until(lambda: not rig.running(chat), 30, "the turn to stop")
    no_harness_left(rig)
    rig.release(gate)
    rig.clear()
    rig.api("POST", f"/api/chats/{chat}/restore")

    for needle in ("canary-u2", "canary-u3"):
        before = len(rig.model.main_requests())
        rig.script(Reply(text=f"Here {needle}."))
        rig.send(chat, f"are you there {needle}")
        rig.settled(chat)
        asked = rig.model.main_requests()[before:]
        assert len(asked) == 1, [r.path for r in asked]
        assert mentions(asked[0], "canary-u1") == 1, asked[0].user_texts()
        assert mentions(asked[0], needle) == 1
    assert not rig.errors(chat), [e["message_text"] for e in rig.errors(chat)]
    assert len(tool_calls(rig, chat, "run_code")) == 1
    assert [j["state"] for j in rig.jobs(chat)] != [] and all(
        j["state"] in ("cancelled", "failed", "done", "interrupted") for j in rig.jobs(chat))
    assert all(g["status"] in ("canceled", "cancelled") for g in rig.chat_generations(chat))
    no_open_inputs(rig, chat)
    rig.api("DELETE", f"/api/chats/{chat}")
    no_harness_left(rig)


def test_branching_a_chat_while_its_turn_runs(rig, driver):
    hold = threading.Event()
    source = rig.new_chat(driver)
    _turn(rig, source, "first canary-w1", "One.")
    before = len(rig.model.main_requests())
    rig.script(Reply(text="Two, slowly.", hold=hold, hold_timeout=60))
    rig.send(source, "second canary-w2")
    rig.until(lambda: rig.model.main_requests()[before:], 60, "the source's model to be asked")
    try:
        fork = rig.api("POST", f"/api/chats/{source}/fork")["id"]
        branch_before = len(rig.model.main_requests())
        rig.script(Reply(text="Fork answer."))
        rig.send(fork, "in the fork canary-w3")
        rig.until(lambda: len(rig.model.main_requests()) > branch_before, 60, "the fork's model to be asked")
        asked = rig.model.main_requests()[branch_before]
        assert mentions(asked, "canary-w1") == 1, asked.user_texts()
        assert mentions(asked, "canary-w3") == 1
    finally:
        hold.set()
    rig.settled(fork)
    rig.settled(source)
    assert assistant_texts(rig, source) == ["One.", "Two, slowly."]
    assert assistant_texts(rig, fork)[-1] == "Fork answer."
    asked = _turn(rig, source, "source again canary-w4", "Four.")
    assert mentions(asked, "canary-w3") == 0 and mentions(asked, "canary-w1") == 1 and mentions(asked, "canary-w2") == 1
    for chat in (source, fork):
        no_open_inputs(rig, chat)
        rig.api("DELETE", f"/api/chats/{chat}")
    no_harness_left(rig)


def test_tool_screen_closing_mid_call_ends_the_turn(rig, driver):
    use_fast(rig, driver)
    key = f"tab-{driver.name}-{uuid.uuid4().hex[:8]}"
    screen = Screen(rig)
    try:
        screen.claim(key)
        screen.hold.add("set_prompt")
        rig.script(Reply(tool_calls=[call("set_prompt", text="x")]), Reply(text="should never be asked"))
        chat = ask_assistant(rig, key, "change it canary-s1")["chat_id"]
        rig.until(lambda: screen.calls, 60, "the screen to be asked to run a tool")
        before = len(rig.model.main_requests())
    finally:
        screen.close()  # the app's window closes mid-call

    later = Screen(rig)
    try:
        rig.until(lambda: not rig.api("GET", "/api/prompt/assistant/chat", params={"scope_key": key})["running"],
                  30, "the turn to end")
        results = rig.visible(chat, "tool_result")
        assert results and "The editor was closed" in (results[-1]["tool_result"] or ""), results
        time.sleep(0.5)
        assert len(rig.model.main_requests()) == before, "the model was asked after the editor closed"
        no_open_inputs(rig, chat)
        rig.clear()

        # The editor opens again: the same chat goes on, with what happened so far.
        later.claim(key)
        rig.script(Reply(text="Here again."))
        seen = len(later.of("scoped_turn_ended", chat))
        assert ask_assistant(rig, key, "try again canary-s2")["chat_id"] == chat
        ended = later.turn_ends(chat, seen + 1)
        assert ended[-1]["outcome"] == "completed", ended
        asked = rig.model.main_requests()[before:]
        assert len(asked) == 1
        assert mentions(asked[0], "canary-s1") == 1 and mentions(asked[0], "canary-s2") == 1, asked[0].user_texts()
        assert rig.api("POST", "/api/prompt/assistant/end", json={"scope_key": key}) == {"ended": True}
    finally:
        later.close()
    no_harness_left(rig)
