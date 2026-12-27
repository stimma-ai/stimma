"""Backend restarts and crashes mid-turn: the chat recovers by the runtime's rules and carries on.

A clean quit (SIGTERM, what the app's quit does) and a crash (SIGKILL) land
while the model is answering (a held reply) or while a tool runs. After the
backend starts again on the same data the chat must settle: the user's
message is answered at most once, a call that was running is settled
(``interrupted``), nothing stays queued, and the next message works. Then
the same with generations in flight: intents reconcile against the queue,
nothing is resubmitted on its own, and the model is told once.
"""
import threading
import time

import pytest

from rig import Reply, call, code, generate_code

RESTARTS = [pytest.param(False, id="sigterm"), pytest.param(True, id="sigkill")]
LONG_CALL = "import asyncio\nawait asyncio.sleep(60)\nprint('slept')"


def open_inputs(rig, chat):
    return [i for i in rig.inputs(chat) if i["state"] in ("queued", "sent") and not i.get("deleted_at")]


def user_items(rig, chat, text):
    return [r for r in rig.visible(chat, "user_message") if (r["message_text"] or "") == text]


def assistant_texts(rig, chat):
    return [r["message_text"] for r in rig.visible(chat, "assistant_message") if r["message_text"]]


def next_message_works(rig, chat, text="are you there?"):
    """The chat answers a new message, once, with no extra model requests."""
    before = len(rig.model.main_requests())
    rig.script(Reply(text="still here"))
    rig.send(chat, text)
    rig.settled(chat)
    assert len(rig.model.main_requests()) == before + 1, "one model request for the new message"
    assert assistant_texts(rig, chat)[-1] == "still here"
    assert len(user_items(rig, chat, text)) == 1
    assert not open_inputs(rig, chat)


def quiet_for(rig, seconds=1.5):
    """No model request arrives for a while: nothing runs on its own (no runaway)."""
    before = len(rig.model.main_requests())
    time.sleep(seconds)
    assert len(rig.model.main_requests()) == before, "the chat kept asking the model without new input"


@pytest.mark.parametrize("kill", RESTARTS)
def test_restart_while_model_answers(rig, driver, kill):
    chat = rig.new_chat(driver)
    hold = threading.Event()
    before = len(rig.model.main_requests())
    rig.script(Reply(text="never delivered", hold=hold))
    rig.send(chat, "hello there")
    rig.until(lambda: len(rig.model.main_requests()) > before, what="the model request")
    # The turn after the restart (the message requeued) gets an answer; scripted but optional.
    rig.script(Reply(text="answered after restart"))
    try:
        rig.restart(kill=kill)
    finally:
        hold.set()
    rig.settled(chat, script_done=False)
    quiet_for(rig)
    answers = assistant_texts(rig, chat)
    assert "never delivered" not in answers
    assert answers.count("answered after restart") <= 1, answers
    # Answered after the restart, or an error card says the turn was lost: never silence.
    assert answers or rig.errors(chat), "the message sits unanswered with no word why"
    assert answers.count("answered after restart") + len(rig.errors(chat)) == 1
    assert len(user_items(rig, chat, "hello there")) == 1
    assert not open_inputs(rig, chat)
    assert all(j["state"] not in ("admitted", "running") for j in rig.jobs(chat))
    rig.model.clear_script()
    next_message_works(rig, chat)


@pytest.mark.parametrize("kill", RESTARTS)
def test_restart_while_tool_runs(rig, driver, kill):
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[code(LONG_CALL)]), Reply(text="never delivered"))
    rig.send(chat, "run the long thing")
    rig.job_state(chat, "run_code", "running")
    rig.restart(kill=kill)
    rig.settled(chat, script_done=False)
    quiet_for(rig)
    job = next(j for j in rig.jobs(chat) if j["tool_name"] == "run_code")
    assert job["state"] in ("interrupted", "cancelled"), job["state"]
    assert len(user_items(rig, chat, "run the long thing")) == 1
    # The turn is gone and the chat says so, once (Claude's own "stopped" card on a clean quit counts).
    assert len(rig.errors(chat)) == 1, [e["meta"].get("error_type") for e in rig.errors(chat)]
    assert not open_inputs(rig, chat)
    rig.model.clear_script()
    next_message_works(rig, chat)


UNKNOWN_NOTE = "were running when Stimma restarted"


def requests_since(rig, index):
    return rig.model.main_requests()[index:]


@pytest.mark.parametrize("background", [pytest.param(False, id="foreground"), pytest.param(True, id="background")])
def test_restart_mid_generation(rig, driver, background):
    chat = rig.new_chat(driver)
    prompts = ["a quick cat", "a held fox simhold-rs1"]
    rig.script(Reply(tool_calls=[code(generate_code(prompts), background=background)]),
               Reply(text="Started."))
    rig.send(chat, "render two pictures")
    gens = rig.until(lambda: len(rig.chat_generations(chat)) == 2 and rig.chat_generations(chat),
                     what="both renders in the queue")
    rig.until(lambda: any(g["status"] == "completed" for g in rig.chat_generations(chat)), what="the quick render")
    known = {g["id"] for g in rig.generation_jobs()}
    if background:
        rig.settled(chat)
        assert rig.jobs(chat)[-1]["state"] == "detached"
    rig.restart(kill=True)
    rig.settled(chat, script_done=False)
    quiet_for(rig)

    # Intents reconcile against the queue; nothing goes back in it on its own.
    states = sorted(i["state"] for i in rig.intents(chat))
    assert states == ["done", "outcome_unknown"], states
    assert {g["id"] for g in rig.generation_jobs()} <= known, "a render was resubmitted"
    assert all(g["status"] != "queued" for g in rig.chat_generations(chat))
    job = next(j for j in rig.jobs(chat) if j["tool_name"] == "run_code")
    assert job["state"] in ("interrupted", "cancelled"), job["state"]
    notes = [r for r in rig.visible(chat, "user_message") if UNKNOWN_NOTE in (r["message_text"] or "")]
    assert len(notes) == 1, "the restart's notice is in the chat once"
    # Marked as Stimma's, so the chat shows a short line and never the text as the user's.
    assert notes[0]["meta"]["background_task"]["generations"] == 1
    if background:
        assert job["bg_id"] in notes[0]["message_text"]
    rig.release("rs1")

    # The model hears about the unknown render once, then the chat goes on.
    mark = len(rig.model.main_requests())
    rig.model.clear_script()
    next_message_works(rig, chat, "what happened?")
    first = requests_since(rig, mark)
    assert any(UNKNOWN_NOTE in t for r in first for t in r.user_texts()), "the model wasn't told"
    mark = len(rig.model.main_requests())
    next_message_works(rig, chat, "and now?")
    later = requests_since(rig, mark)
    # Later requests may carry the notice as history (a resumed or re-seeded transcript), never as news again.
    assert all(r.raw.count(UNKNOWN_NOTE) <= 1 for r in later), "told again"
    assert {g["id"] for g in rig.generation_jobs()} <= known, "a render was resubmitted"


def test_restart_after_background_work_finished(rig, driver):
    """A background run that finished and reported before the restart isn't reported lost after it."""
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[code(generate_code(["a done owl simhold-rs2"]), background=True)]),
               Reply(text="Started."))
    rig.send(chat, "render in the background")
    rig.settled(chat)
    assert rig.jobs(chat)[-1]["state"] == "detached"
    rig.script(Reply(text="It finished."))
    rig.release("rs2")
    rig.until(lambda: any(i["kind"] == "notification" for i in rig.inputs(chat)), what="the run's notification")
    rig.settled(chat)
    job = next(j for j in rig.jobs(chat) if j["tool_name"] == "run_code")
    assert job["bg_id"]
    items_before = len(rig.visible(chat))
    rig.restart(kill=True)
    rig.settled(chat, script_done=False)
    quiet_for(rig)
    job = next(j for j in rig.jobs(chat) if j["tool_name"] == "run_code")
    assert job["state"] == "done", job["state"]
    assert len(rig.visible(chat)) == items_before, "nothing new in the chat: nothing was lost"
    assert not rig.errors(chat)
    next_message_works(rig, chat)
