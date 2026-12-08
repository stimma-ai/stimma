"""Faults on every driver: the harness dies, the network misbehaves, limits hit, the model writes nonsense.

Each scenario ends the same way: the chat settles with an answer, a repair
or one clear error card (never silence), nothing stays queued, the model
isn't asked again without new input (or beyond the runtime's own bounded
backoff), and the next message works. "A bad model reply must degrade,
never stop the run."

This module runs its own backend with a short turn watchdog
(``STIMMA_SILENT_TURN_SECONDS``) so a stalled model is caught in seconds.
A backend crash mid-generation is covered in ``test_restart.py``.
"""
import os
import shutil
import signal
import threading
import time

import psutil
import pytest

from rig import Reply, call, code

WATCHDOG_SECONDS = 4
RESET_SECONDS = 3 * 3600
LIMIT_HEADERS = {
    # Claude's plan headers (Claude Code reads a plan's reset time from them) and the plain retry hints.
    "anthropic-ratelimit-unified-status": "rejected",
    "anthropic-ratelimit-unified-reset": str(int(time.time()) + RESET_SECONDS),
    "anthropic-ratelimit-unified-representative-claim": "five_hour",
    "retry-after": str(RESET_SECONDS),
    "x-should-retry": "false",
}
# agy reads its reset time from the error's text (its RESOURCE_EXHAUSTED notice).
LIMIT_MESSAGE = f"You have hit your usage limit. quotaResetDelay: {RESET_SECONDS}s"
LIMIT_TYPES = {"plan_limit", "provider_rate_limited", "chatgpt_rate_limited", "quota_exceeded"}
UNREACHABLE_TYPES = {"provider_connection_failed", "harness_error", "harness_stalled"}


@pytest.fixture(scope="module")
def rig():
    from rig import make_rig

    built, model, root = make_rig()
    built.backend.env["STIMMA_SILENT_TURN_SECONDS"] = str(WATCHDOG_SECONDS)
    built.start()
    try:
        yield built
    finally:
        built.close()
        model.stop()
        if not os.environ.get("STIMMA_SCENARIOS_KEEP"):
            shutil.rmtree(root, ignore_errors=True)
        else:
            print(f"\nscenario data kept in {root}")


# -- helpers ---------------------------------------------------------------------------------------------------

def open_inputs(rig, chat):
    return [i for i in rig.inputs(chat) if i["state"] in ("queued", "sent") and not i.get("deleted_at")]


def answers(rig, chat):
    return [r["message_text"] for r in rig.visible(chat, "assistant_message") if r["message_text"]]


def error_types(rig, chat):
    return [e["meta"].get("error_type") for e in rig.errors(chat)]


def requests_since(rig, start):
    return len(rig.model.main_requests()) - start


def quiet_for(rig, seconds=1.5):
    """No model request arrives for a while: nothing runs on its own (no runaway)."""
    before = len(rig.model.main_requests())
    time.sleep(seconds)
    assert len(rig.model.main_requests()) == before, "the chat kept asking the model without new input"


def next_message_works(rig, chat, text="are you there?"):
    """The chat answers a new message (with whatever a failure held back), once, with one model request."""
    rig.model.clear_script()
    before = len(rig.model.main_requests())
    rig.script(Reply(text="still here"))
    rig.send(chat, text)
    rig.settled(chat)
    assert len(rig.model.main_requests()) == before + 1, "one model request for the new message"
    assert answers(rig, chat)[-1] == "still here"
    assert not open_inputs(rig, chat)
    assert not [i for i in rig.inputs(chat) if i["state"] == "held"], "held inputs went out with the message"


def settles_once(rig, chat, *, card_types=None):
    """An answer, or exactly one error card (of ``card_types``): never silence, never a stack of cards."""
    cards = error_types(rig, chat)
    assert answers(rig, chat) or cards, "the turn ended with no answer and no card"
    assert len(cards) <= 1, cards
    if cards and card_types is not None:
        assert cards[0] in card_types, cards


def harness_pid(rig, chat) -> int:
    """The chat's harness process (Claude Code, or the stand-in agy): found by its working folder,
    never by its command line."""
    backend = psutil.Process(rig.backend.proc.pid)
    workspace = f"/chats/{chat}/workspace"
    found = []
    for proc in backend.children(recursive=True):
        try:
            if proc.cwd().endswith(workspace):
                found.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    pids = {p.pid for p in found}
    top = [p for p in found if p.ppid() not in pids]  # the outermost one
    assert top, "no harness process for the chat"
    return top[0].pid


# -- 3. the harness process dies -------------------------------------------------------------------------------

@pytest.mark.parametrize("phase", ["reply", "tool"])
def test_harness_killed_mid_turn(rig, driver, phase):
    if driver.harness == "pydantic":
        pytest.skip("the model runs inside the backend's own process: there's no harness process to kill")
    chat = rig.new_chat(driver)
    hold = threading.Event()
    start = len(rig.model.main_requests())
    if phase == "reply":
        rig.script(Reply(text="never delivered", hold=hold))
    else:
        rig.script(Reply(tool_calls=[code("import asyncio\nawait asyncio.sleep(2)\nprint('slept')")]),
                   Reply(text="result noted"))
    rig.send(chat, "do the thing")
    if phase == "reply":
        rig.until(lambda: requests_since(rig, start) > 0, what="the model request")
    else:
        rig.job_state(chat, "run_code", "running")
    os.kill(harness_pid(rig, chat), signal.SIGKILL)
    hold.set()
    rig.until(lambda: rig.errors(chat), what="the error card")
    assert error_types(rig, chat) == ["harness_error"]
    if phase == "tool":
        # The call outlives its harness in the background (its result is told once, by a notification),
        # or is stopped with it; either way it settles.
        def settled_call():
            job = next(j for j in rig.jobs(chat) if j["tool_name"] == "run_code")
            if job["state"] == "detached":
                return any(i["kind"] == "notification" for i in rig.inputs(chat))
            return job["state"] in ("done", "failed", "cancelled", "interrupted")

        rig.until(settled_call, what="the call to settle")
        rig.settled(chat, script_done=False)
        assert len([i for i in rig.inputs(chat) if i["kind"] == "notification"]) <= 1
        assert requests_since(rig, start) <= 2
    rig.until(lambda: not rig.running(chat), what="the turn to end")
    assert "never delivered" not in answers(rig, chat)
    next_message_works(rig, chat)
    assert error_types(rig, chat) == ["harness_error"], "one card for the failure"
    quiet_for(rig)


# -- 4. the network ----------------------------------------------------------------------------------------------

def test_stream_dropped(rig, driver):
    chat = rig.new_chat(driver)
    start = len(rig.model.main_requests())
    rig.script(Reply(text="this reply is cut off halfway through", fault="drop"), Reply(text="second try"))
    rig.send(chat, "say something")
    rig.settled(chat, script_done=False)
    quiet_for(rig)
    # A client may try once more on its own; the cut-off reply never shows as if it were whole.
    assert requests_since(rig, start) <= 2
    assert "this reply is cut off halfway through" not in answers(rig, chat)
    settles_once(rig, chat, card_types=UNREACHABLE_TYPES)
    next_message_works(rig, chat)


def test_model_stalls_past_watchdog(rig, driver):
    chat = rig.new_chat(driver)
    hold = threading.Event()
    start = len(rig.model.main_requests())
    rig.script(Reply(text="too late", hold=hold, hold_timeout=60), Reply(text="after the stall"))
    rig.send(chat, "say something")
    try:
        rig.until(lambda: rig.errors(chat), timeout=WATCHDOG_SECONDS + 30, what="the watchdog's card")
    finally:
        hold.set()
    assert error_types(rig, chat) == ["harness_stalled"]
    # The stalled turn did nothing, so it's retaken whole once, on the runtime's backoff.
    rig.until(lambda: "after the stall" in answers(rig, chat), timeout=30, what="the retried turn")
    rig.settled(chat)
    assert requests_since(rig, start) == 2
    assert "too late" not in answers(rig, chat)
    assert error_types(rig, chat) == ["harness_stalled"]
    quiet_for(rig)
    next_message_works(rig, chat)


def test_connection_refused(rig, driver):
    chat = rig.new_chat(driver)
    port = rig.model.port
    rig.model.stop()
    try:
        rig.script(Reply(text="back again"))
        rig.send(chat, "say something")
        # Long enough for a client to give up (or, Claude Code, to keep retrying until the model is back).
        time.sleep(2)
    finally:
        rig.model.start(port)
    rig.settled(chat, script_done=False, timeout=60)
    quiet_for(rig)
    settles_once(rig, chat, card_types=UNREACHABLE_TYPES)
    next_message_works(rig, chat)


# -- 5. limits ---------------------------------------------------------------------------------------------------

def test_rate_limited_with_a_reset_time(rig, driver):
    chat = rig.new_chat(driver)
    start = len(rig.model.main_requests())
    limit = Reply(fault="error", status=429, error_type="rate_limit_error", error_message=LIMIT_MESSAGE,
                  headers=LIMIT_HEADERS)
    rig.script(*[limit] * 6)
    rig.send(chat, "say something")
    rig.settled(chat, script_done=False, timeout=90)
    quiet_for(rig, 3)
    assert requests_since(rig, start) == 1, "a limit is not retried"
    cards = rig.errors(chat)
    assert len(cards) == 1 and cards[0]["meta"].get("error_type") in LIMIT_TYPES, error_types(rig, chat)
    assert not answers(rig, chat), "the limit's text shows as the card, not as a reply"
    if driver.harness == "acp":
        # agy states when its quota resets; the card carries it.
        assert cards[0]["meta"].get("resets_at"), cards[0]["meta"]
    next_message_works(rig, chat)


# -- 6. malformed model output -----------------------------------------------------------------------------------

@pytest.mark.parametrize("fault", ["torn", "bad_args", "truncated", "empty"])
def test_malformed_output(rig, driver, fault):
    chat = rig.new_chat(driver)
    start = len(rig.model.main_requests())
    bad = Reply(text="Let me look around first.", tool_calls=[call("glob", pattern="*")], fault=fault)
    if fault == "empty":
        bad = Reply(fault="empty")
    rig.script(bad, Reply(text="Done looking."), Reply(text="spare"))
    rig.send(chat, "look around")
    rig.settled(chat, script_done=False)
    quiet_for(rig)
    # Repaired, nudged once, shown as it came, or one clear card: never a hang, never a loop.
    assert requests_since(rig, start) <= 2
    settles_once(rig, chat, card_types={"empty_reply"})
    next_message_works(rig, chat)
