"""A turn's middle: steering, questions, permission cards and compaction, on every driver."""
from __future__ import annotations

import threading

import pytest

from agent_runtime.testing.fake_model import new_canary
from rig import Reply, call, code, generate_code

CONTEXT = "<stimma-context"


# -- helpers -------------------------------------------------------------------------------------------------

_base = {"main": 0}


@pytest.fixture(autouse=True)
def baseline(rig):
    """The model server outlives a scenario: count only this scenario's requests."""
    _base["main"] = len(rig.model.main_requests())
    connect_agy(rig)
    yield


def connect_agy(rig) -> None:
    """Connect agy as the app's connections screen does: without a sign-in it has read, a chat never resumes
    agy's session (every turn would start a new one, seeded from the transcript)."""
    from rig import FAKE_ENDPOINTS
    if FAKE_ENDPOINTS:
        return  # the real agy runs on the declared API key: there is no sign-in to connect

    def connected() -> bool:
        return rig.api("GET", "/api/ai/connections")["connections"]["antigravity"]["state"] == "connected"

    if not connected():
        started = rig.api("POST", "/api/ai/connections/antigravity/connect", json={})
        rig.until(lambda: rig.api("GET", f"/api/ai/connections/sessions/{started['id']}")["phase"] == "done", 30,
                  "agy to connect")
        # Connecting forgets the sign-in it read as it finishes; the screen reads it again.
        assert connected()


def mains(rig) -> list:
    return rig.model.main_requests()[_base["main"]:]


def carrying(rig, needle: str) -> list:
    return [r for r in mains(rig) if r.contains(needle)]


def leftover(rig, chat: int) -> list[dict]:
    """Inputs still waiting to go out (or out and never taken in)."""
    return [i for i in rig.inputs(chat) if i["state"] in ("queued", "sent", "held") and not i.get("deleted_at")]


def users_with(rig, chat: int, needle: str) -> list[dict]:
    return [u for u in rig.visible(chat, "user_message") if needle in (u["message_text"] or "")]


def replies(rig, chat: int) -> list[str]:
    return [r["message_text"] for r in rig.visible(chat, "assistant_message") if r["message_text"]]


def held_render(name: str) -> str:
    """run_code that waits at the ``simhold-<name>`` gate until the scenario releases it."""
    return generate_code([f"a lighthouse simhold-{name}"], show=False)


def last_user_text(request) -> str:
    texts = request.user_texts()
    return texts[-1] if texts else ""


# -- 1. steering ---------------------------------------------------------------------------------------------

def test_steer_while_a_tool_runs_is_taken_in_once(rig, driver):
    chat = rig.new_chat(driver)
    steer = new_canary("steer")
    native = rig.steers_natively(driver)
    rig.script(Reply(tool_calls=[code(held_render("steer1"))]), Reply(text="Done, and noted."),
               *([] if native else [Reply(text="Noted.")]))
    rig.send(chat, "render a lighthouse")
    rig.job_state(chat, "run_code", "running")
    assert rig.steer(chat, steer, steer_id="steer-1") == {"accepted": True}
    # The client retries the same steer: still one message.
    assert rig.steer(chat, steer, steer_id="steer-1") == {"accepted": True}
    rig.release("steer1")
    rig.settled(chat)

    steered = users_with(rig, chat, steer)
    assert len(steered) == 1, [u["message_text"] for u in rig.visible(chat, "user_message")]
    assert steered[0]["meta"].get("steer_id") == "steer-1"
    rows = [i for i in rig.inputs(chat) if i["kind"] == "steer"]
    assert len(rows) == 1 and rows[0]["state"] == "consumed", rows
    seen = carrying(rig, steer)
    assert len(seen) == 1, f"the steer reached {len(seen)} requests"
    assert seen[0].raw.count(steer) == 1, "the steer went out twice in one request"
    # The turn went on: the tool finished, the model answered after the steer, nothing else. Where the
    # steer can't reach the running turn, it goes out once as the next turn.
    assert len(mains(rig)) == (2 if native else 3)
    assert seen[0] is mains(rig)[-1]
    run = next(j for j in rig.jobs(chat) if j["tool_name"] == "run_code")
    assert run["state"] == "done", run
    assert replies(rig, chat) == (["Done, and noted."] if native else ["Done, and noted.", "Noted."])
    assert rig.visible(chat, "assistant_message")[-1]["id"] > steered[0]["id"]
    assert not leftover(rig, chat) and not rig.errors(chat)


def test_two_steers_in_a_row_each_arrive_once_in_order(rig, driver):
    chat = rig.new_chat(driver)
    first, second = new_canary("first"), new_canary("second")
    native = rig.steers_natively(driver)
    rig.script(Reply(tool_calls=[code(held_render("steer2"))]), *([] if native else [Reply(text="Done.")]),
               Reply(text="Got both."))
    rig.send(chat, "render a lighthouse")
    rig.job_state(chat, "run_code", "running")
    assert rig.steer(chat, first, steer_id="s-a") == {"accepted": True}
    assert rig.steer(chat, second, steer_id="s-b") == {"accepted": True}
    rig.release("steer2")
    rig.settled(chat)

    a, b = users_with(rig, chat, first), users_with(rig, chat, second)
    assert len(a) == 1 and len(b) == 1
    assert a[0]["id"] < b[0]["id"]
    assert [a[0]["meta"].get("steer_id"), b[0]["meta"].get("steer_id")] == ["s-a", "s-b"]
    rows = [i for i in rig.inputs(chat) if i["kind"] == "steer"]
    assert [r["state"] for r in rows] == ["consumed", "consumed"], rows
    requests = mains(rig)
    assert len(requests) == (2 if native else 3), f"{len(requests)} model requests"
    assert len(carrying(rig, first)) == 1 and len(carrying(rig, second)) == 1
    last = requests[-1].raw
    assert last.count(first) == 1 and last.count(second) == 1
    assert last.index(first) < last.index(second)
    assert replies(rig, chat) == (["Got both."] if native else ["Done.", "Got both."])
    assert not leftover(rig, chat) and not rig.errors(chat)


def test_steer_as_the_turn_finishes(rig, driver):
    chat = rig.new_chat(driver)
    late = new_canary("late")
    hold = threading.Event()
    # The steer lands while the model is writing its last reply: it is taken in, once.
    rig.script(Reply(text="Here you go.", hold=hold), Reply(text="Saw your note."))
    rig.send(chat, "say something")
    rig.until(lambda: len(mains(rig)) >= 1, what="the model's reply to start")
    assert rig.steer(chat, late, steer_id="late-1") == {"accepted": True}
    hold.set()
    rig.settled(chat)
    assert len(users_with(rig, chat, late)) == 1
    seen = carrying(rig, late)
    assert len(seen) == 1 and seen[0].raw.count(late) == 1, f"the steer reached {len(seen)} requests"
    assert [i["state"] for i in rig.inputs(chat) if i["kind"] == "steer"] == ["consumed"]
    # (ACP's message chunks carry no boundary: agy's two answers with no call between them read as one reply.)
    assert "".join(replies(rig, chat)) == "Here you go.Saw your note."
    assert len(mains(rig)) == 2

    # Once the turn is over the steer is refused, and the client sends it as an ordinary message.
    after = new_canary("after")
    response = rig.http.post(f"/api/chats/{chat}/steer", json={"steer_id": "late-2", "message_text": after})
    assert response.status_code == 409
    rig.script(Reply(text="Answered the message."))
    rig.send(chat, after)
    rig.settled(chat)
    assert len(users_with(rig, chat, after)) == 1
    assert len(carrying(rig, after)) == 1
    assert replies(rig, chat)[-1] == "Answered the message."
    assert len(mains(rig)) == 3
    assert not leftover(rig, chat) and not rig.errors(chat)


# -- 2. ask_user ---------------------------------------------------------------------------------------------

def ask(question: str = "Which color?") -> Reply:
    return Reply(tool_calls=[call("ask_user", question=question,
                                  options=[{"label": "Red", "description": "warm"},
                                           {"label": "Blue", "description": "cool"}])])


def paused(rig, chat: int, kind: str) -> dict:
    return rig.until(lambda: next((p for p in rig.pauses(chat) if p["kind"] == kind and p["state"] == "open"), None),
                     what=f"an open {kind} pause")


def card(rig, chat: int) -> dict:
    return rig.visible(chat, "hitl_request")[-1]


def test_ask_user_answered(rig, driver):
    chat = rig.new_chat(driver)
    answer = new_canary("answer")
    rig.script(ask())
    rig.send(chat, "pick a color with me")
    pause = paused(rig, chat, "ask_user")
    rig.settled(chat)
    asked = len(mains(rig))
    assert asked == 1, f"{asked} model requests before the answer"
    assert not replies(rig, chat)

    rig.script(Reply(text="Going with it."))
    rig.answer(chat, answer=answer, request_item_id=card(rig, chat)["id"])
    rig.settled(chat)
    resolved = next(p for p in rig.pauses(chat) if p["id"] == pause["id"])
    assert resolved["state"] == "resolved", resolved
    responses = rig.visible(chat, "hitl_response")
    assert len(responses) == 1 and responses[0]["meta"].get("answer") == answer
    seen = carrying(rig, answer)
    assert len(seen) == 1, f"the answer reached {len(seen)} requests"
    assert len(mains(rig)) == 2
    assert [i["state"] for i in rig.inputs(chat) if i["kind"] == "answer"] == ["consumed"]
    assert replies(rig, chat) == ["Going with it."]
    assert not leftover(rig, chat) and not rig.errors(chat)


def test_ask_user_dismissed_by_a_new_message(rig, driver):
    chat = rig.new_chat(driver)
    rig.script(ask())
    rig.send(chat, "pick a color with me")
    pause = paused(rig, chat, "ask_user")
    rig.settled(chat)

    # The user ignores the card and writes something else: the card closes unanswered, the new message runs.
    other = new_canary("other")
    rig.script(Reply(text="Sure, something else."))
    rig.send(chat, other)
    rig.settled(chat)
    closed = next(p for p in rig.pauses(chat) if p["id"] == pause["id"])
    assert closed["state"] != "open", closed
    assert not rig.visible(chat, "hitl_response") or all(
        not r["meta"].get("answer") for r in rig.visible(chat, "hitl_response"))
    assert len(mains(rig)) == 2
    assert len(carrying(rig, other)) == 1
    assert replies(rig, chat) == ["Sure, something else."]
    assert not leftover(rig, chat) and not rig.errors(chat)


def test_ask_user_stopped_while_waiting(rig, driver):
    chat = rig.new_chat(driver)
    rig.script(ask())
    rig.send(chat, "pick a color with me")
    pause = paused(rig, chat, "ask_user")
    rig.settled(chat)

    rig.stop(chat)
    rig.settled(chat)
    closed = next(p for p in rig.pauses(chat) if p["id"] == pause["id"])
    assert closed["state"] != "open", closed
    assert len(mains(rig)) == 1, "Stop started a turn"
    assert not leftover(rig, chat) and not rig.errors(chat)

    # The chat goes on normally afterwards.
    rig.script(Reply(text="Still here."))
    rig.send(chat, "hello again")
    rig.settled(chat)
    assert replies(rig, chat) == ["Still here."]
    assert not leftover(rig, chat)


# -- 3. permission cards -------------------------------------------------------------------------------------

def shell(marker: str) -> Reply:
    # ``uname`` isn't a workspace command, so the shell asks first.
    return Reply(tool_calls=[call("bash", command=f"echo {marker} >> ran.txt && uname -s")])


def ran_count(rig, marker: str) -> int:
    total = 0
    for path in rig.data.rglob("ran.txt"):
        total += path.read_text().count(marker)
    return total


def test_permission_approved_runs_the_call_once(rig, driver):
    chat = rig.new_chat(driver)
    marker = new_canary("ran")
    rig.script(shell(marker))
    rig.send(chat, "check the system")
    pause = paused(rig, chat, "permission")
    rig.settled(chat)
    assert ran_count(rig, marker) == 0, "the call ran before it was approved"
    assert len(mains(rig)) == 1

    rig.script(Reply(text="It's Linux."))
    rig.answer(chat, approved=True, scope="once", request_item_id=card(rig, chat)["id"])
    rig.settled(chat)
    claimed = next(p for p in rig.pauses(chat) if p["id"] == pause["id"])
    # Claimed by the approval, resolved once the call it claimed has run.
    assert claimed["state"] == "resolved" and claimed["claimed_at"] and claimed["job_id"], claimed
    approved = [j for j in rig.jobs(chat) if j["id"] == claimed["job_id"]]
    assert len(approved) == 1 and approved[0]["state"] == "done", approved
    assert approved[0]["args_hash"] == pause["args_hash"]
    assert len([j for j in rig.jobs(chat) if j["tool_name"] == "bash" and j["state"] == "done"]) == 1
    assert ran_count(rig, marker) == 1
    assert len(mains(rig)) == 2
    assert [i["state"] for i in rig.inputs(chat) if i["kind"] == "answer"] == ["consumed"]
    assert replies(rig, chat) == ["It's Linux."]
    assert not leftover(rig, chat) and not rig.errors(chat)


def test_permission_denied_runs_nothing(rig, driver):
    chat = rig.new_chat(driver)
    marker = new_canary("ran")
    rig.script(shell(marker))
    rig.send(chat, "check the system")
    pause = paused(rig, chat, "permission")
    rig.settled(chat)

    rig.answer(chat, approved=False, scope="once", request_item_id=card(rig, chat)["id"])
    rig.settled(chat)
    resolved = next(p for p in rig.pauses(chat) if p["id"] == pause["id"])
    assert resolved["state"] == "resolved" and not resolved["job_id"], resolved
    denial = rig.visible(chat, "hitl_response")
    assert len(denial) == 1 and denial[0]["meta"].get("approved") is False
    assert ran_count(rig, marker) == 0
    assert not [j for j in rig.jobs(chat) if j["tool_name"] == "bash" and j["state"] in ("running", "done")]
    assert len(mains(rig)) == 1, "declining started a turn"
    assert not leftover(rig, chat) and not rig.errors(chat)

    # The next message runs normally; the call doesn't come back on its own.
    rig.script(Reply(text="Okay, skipped it."))
    rig.send(chat, "never mind")
    rig.settled(chat)
    assert ran_count(rig, marker) == 0
    assert replies(rig, chat) == ["Okay, skipped it."]
    assert not leftover(rig, chat)


# -- 4. compaction -------------------------------------------------------------------------------------------

def dividers(rig, chat: int) -> list[dict]:
    return [d["meta"].get("compaction") for d in rig.visible(chat, "context_compaction")]


ENFORCED_TOKENS = 60_000


def within_window(rig, reply: Reply, rejected: list):
    """A reply, or the server's context-length refusal when the request is past ``ENFORCED_TOKENS``
    (measured the fake's way, a token per four characters, with some slack); the retry gets the reply."""
    from rig import bind

    def respond(request):
        if len(request.raw) // 4 > ENFORCED_TOKENS * 1.2 and not rejected:
            rejected.append(request.index)
            with rig.model._cond:
                rig.model._script.insert(0, bind(reply))
            return Reply(fault="error", status=400, error_type="invalid_request_error",
                         error_message=f"This model's maximum context length is {ENFORCED_TOKENS} tokens. "
                                       "Please reduce the length of the messages.")
        return reply

    return respond


def test_compaction_resends_the_context_and_goes_on(rig, driver):
    chat = rig.new_chat(driver)
    if driver.harness == "pydantic":
        # Stimma's own loop: the server turns away a request past the window it enforces; the loop learns
        # that window, leaves old turns out to fit it (saying so once) and asks again.
        bulk = "word " * 12_000
        rejected = []
        for i in range(8):
            rig.script(within_window(rig, Reply(text=f"noted {i}"), rejected))
            rig.send(chat, f"note {i}: {bulk}")
            rig.settled(chat)
            if dividers(rig, chat):
                break
        # (A connection whose own setting is within the window trims before the server has to say so.)
        assert len(rejected) <= 1, f"{len(rejected)} requests turned away"
        assert dividers(rig, chat) == [{"state": "trimmed"}]
        assert replies(rig, chat)[-1] == f"noted {i}"
    elif driver.harness == "claude":
        # Usage reported near the window: Claude Code summarizes at the next turn's start.
        rig.script(Reply(text="big", input_tokens=990_000))
        rig.send(chat, "first")
        rig.settled(chat)
        rig.script(Reply(text="second answer"))
        rig.send(chat, "second")
        rig.settled(chat)
        found = dividers(rig, chat)
        assert len(found) == 1 and found[0]["state"] == "done" and found[0]["trigger"] == "auto", found
    else:
        # agy says nothing when it compacts: its context count falling is the sign.
        rig.script(Reply(text="one", input_tokens=150_000))
        rig.send(chat, "first")
        rig.settled(chat)
        rig.script(Reply(text="two", input_tokens=5_000))
        rig.send(chat, "second")
        rig.settled(chat)
        found = dividers(rig, chat)
        assert len(found) == 1 and found[0]["state"] == "done", found

    # The next turn carries Stimma's context block again, and the conversation goes on.
    after = new_canary("after")
    rig.script(Reply(text="still going"))
    rig.send(chat, after)
    rig.settled(chat)
    request = carrying(rig, after)[-1]
    assert CONTEXT in last_user_text(request), "the context block wasn't sent again after compaction"
    assert replies(rig, chat)[-1] == "still going"
    assert not leftover(rig, chat) and not rig.errors(chat)
