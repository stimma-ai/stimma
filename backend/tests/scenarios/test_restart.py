"""Backend restarts and crashes mid-work: the chat picks its work up again on its own.

A clean quit (SIGTERM, what the app's quit and a container restart do) and a
crash (SIGKILL) land while the model is answering (a held reply), while a
tool runs, while generations are in flight, and again while the turn that
picks the work up is itself running. After the backend starts again on the
same data, a chat that was working gets one ``<restart>`` notice and a turn
of its own: the model hears what stopped and what finished, and carries on.
No "try again" card, nothing resubmitted by Stimma, nothing left queued, and
the chat is quiet once the work is picked up.

What isn't picked up: a chat the user stopped, one waiting on the user's
answer, and one that keeps restarting the server mid-turn (after
``MAX_RESUMES`` restarts in a row it gets the old card and waits). Timers the
agent set keep the work going after a restart.
"""
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from rig import Reply, call, code, generate_code

RESTARTS = [pytest.param(False, id="sigterm"), pytest.param(True, id="sigkill")]
LONG_CALL = "import asyncio\nawait asyncio.sleep(60)\nprint('slept')"
RESTART = "<restart>"
MAX_RESUMES = 3  # agent_runtime.resume.MAX_RESUMES


def open_inputs(rig, chat):
    return [i for i in rig.inputs(chat) if i["state"] in ("queued", "sent") and not i.get("deleted_at")]


def user_items(rig, chat, text):
    return [r for r in rig.visible(chat, "user_message") if (r["message_text"] or "") == text]


def assistant_texts(rig, chat):
    return [r["message_text"] for r in rig.visible(chat, "assistant_message") if r["message_text"]]


def restart_notices(rig, chat):
    return [r for r in rig.visible(chat, "user_message")
            if ((r["meta"] or {}).get("background_task") or {}).get("resumed")]


def resume_requests(rig, since):
    return [r for r in rig.model.main_requests()[since:] if any(RESTART in t for t in r.user_texts())]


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


def picked_up(rig, chat, since, reply="Picking it back up."):
    """After the restart the chat took a turn on its own, told about the restart, and answered once."""
    rig.until(lambda: reply in assistant_texts(rig, chat), 90, "the chat to pick its work up")
    rig.settled(chat, script_done=False)
    quiet_for(rig)
    asked = resume_requests(rig, since)
    assert asked, "the model was never told about the restart"
    assert assistant_texts(rig, chat).count(reply) == 1
    assert len(restart_notices(rig, chat)) >= 1, "the chat shows the restart's line"
    assert not rig.errors(chat), [e["meta"].get("error_type") for e in rig.errors(chat)]
    assert not open_inputs(rig, chat)
    assert all(j["state"] not in ("admitted", "running") for j in rig.jobs(chat))
    return asked


@pytest.mark.parametrize("kill", RESTARTS)
def test_restart_while_model_answers_picks_the_turn_up(rig, driver, kill):
    chat = rig.new_chat(driver)
    hold = threading.Event()
    before = len(rig.model.main_requests())
    rig.script(Reply(text="never delivered", hold=hold))
    rig.send(chat, "hello there")
    rig.until(lambda: len(rig.model.main_requests()) > before, what="the model request")
    rig.model.clear_script()
    rig.script(Reply(text="Picking it back up."))
    mark = len(rig.model.main_requests())
    try:
        rig.restart(kill=kill)
    finally:
        hold.set()
    asked = picked_up(rig, chat, mark)
    assert "never delivered" not in assistant_texts(rig, chat)
    assert "middle of a turn" in asked[0].raw
    assert "hello there" in asked[0].raw, "the user's message is still the model's to answer"
    assert len(user_items(rig, chat, "hello there")) == 1
    next_message_works(rig, chat)


@pytest.mark.parametrize("kill", RESTARTS)
def test_restart_while_tool_runs_picks_the_turn_up(rig, driver, kill):
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[code(LONG_CALL)]), Reply(text="never delivered"))
    rig.send(chat, "run the long thing")
    job = rig.job_state(chat, "run_code", "running")
    rig.model.clear_script()
    rig.script(Reply(text="Picking it back up."))
    mark = len(rig.model.main_requests())
    rig.restart(kill=kill)
    asked = picked_up(rig, chat, mark)
    job = next(j for j in rig.jobs(chat) if j["id"] == job["id"])
    assert job["state"] in ("interrupted", "cancelled"), job["state"]
    raw = asked[0].raw
    assert "run_code call" in raw and "no result" in raw, "the model is told which call was lost"
    assert len(user_items(rig, chat, "run the long thing")) == 1
    next_message_works(rig, chat)


@pytest.mark.parametrize("background", [pytest.param(False, id="foreground"), pytest.param(True, id="background")])
def test_restart_mid_generation_tells_what_finished_and_resubmits_nothing(rig, driver, background):
    chat = rig.new_chat(driver)
    prompts = ["a quick cat", "a held fox simhold-rs1"]
    rig.script(Reply(tool_calls=[code(generate_code(prompts), background=background)]),
               Reply(text="Started."))
    rig.send(chat, "render two pictures")
    rig.until(lambda: len(rig.chat_generations(chat)) == 2 and rig.chat_generations(chat),
              what="both renders in the queue")
    done = rig.until(lambda: next((g for g in rig.chat_generations(chat) if g["status"] == "completed"), None),
                     what="the quick render")
    known = {g["id"] for g in rig.generation_jobs()}
    if background:
        rig.settled(chat)
        assert rig.jobs(chat)[-1]["state"] == "detached"
    rig.model.clear_script()
    rig.script(Reply(text="Picking it back up."))
    mark = len(rig.model.main_requests())
    rig.restart(kill=True)
    asked = picked_up(rig, chat, mark)

    # Intents reconcile against the queue; Stimma puts nothing back in it on its own.
    states = sorted(i["state"] for i in rig.intents(chat))
    assert states == ["done", "outcome_unknown"], states
    assert {g["id"] for g in rig.generation_jobs()} <= known, "a render was resubmitted"
    job = next(j for j in rig.jobs(chat) if j["tool_name"] == "run_code")
    assert job["state"] in ("interrupted", "cancelled"), job["state"]
    raw = asked[0].raw
    assert f"media_id {done['result_media_id']}" in raw, "the model hears which render finished"
    unknown = next(i for i in rig.intents(chat) if i["state"] == "outcome_unknown")
    assert f"generation jobs {unknown['generation_job_id']}" in raw and "run again only what's missing" in raw
    if background:
        assert job["bg_id"] in raw
    rig.release("rs1")
    assert len(restart_notices(rig, chat)) == 1, "the restart's notice is in the chat once"

    # Told once: later requests may carry it as history, never as news again.
    mark = len(rig.model.main_requests())
    next_message_works(rig, chat, "and now?")
    assert all(r.raw.count("generation jobs") <= 1 for r in rig.model.main_requests()[mark:]), "told again"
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


FILLER = "(not the restart's turn)"


def answers_the_restart(reply, notices, spares=6):
    """Replies that answer only a turn that has heard ``notices`` restart notices.

    Real agy takes an interrupted conversation up again on its own when it's
    resumed (Stimma cancels that and waits for it to go quiet): its requests
    carry one notice fewer, and get a filler instead of the scripted reply.
    """
    def answer(request):
        return reply if " ".join(request.user_texts()).count(RESTART) == notices else Reply(text=FILLER)
    return [answer] * spares


def test_restarts_one_after_another_keep_picking_the_work_up(rig, driver):
    """Restarted again while the picked-up turn runs, and again: each time the work goes on, then finishes."""
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[code(LONG_CALL)]), Reply(text="never delivered"))
    rig.send(chat, "keep going all night")
    rig.job_state(chat, "run_code", "running")
    for round_ in range(2):
        rig.model.clear_script()
        rig.script(*answers_the_restart(Reply(tool_calls=[code(LONG_CALL)]), round_ + 1))
        mark = len(rig.model.main_requests())
        rig.restart(kill=round_ % 2 == 1)
        rig.until(lambda: resume_requests(rig, mark), 90, "the picked-up turn")
        rig.until(lambda: sum(j["state"] == "running" for j in rig.jobs(chat)) == 1, 60, "its call to run")
    rig.model.clear_script()
    rig.script(*answers_the_restart(Reply(text="All done now."), 3))
    rig.restart(kill=False)
    rig.until(lambda: "All done now." in assistant_texts(rig, chat), 90, "the work to finish")
    rig.settled(chat, script_done=False)
    rig.model.clear_script()
    quiet_for(rig)
    assert len(restart_notices(rig, chat)) == 3, "one notice per restart"
    last_notice = restart_notices(rig, chat)[-1]["id"]
    late = [r["message_text"] for r in rig.visible(chat, "assistant_message") if r["id"] > last_notice]
    assert late == ["All done now."], f"only the picked-up turn speaks after the restart: {late}"
    assert not rig.errors(chat), [e["meta"].get("error_type") for e in rig.errors(chat)]
    assert len(user_items(rig, chat, "keep going all night")) == 1
    next_message_works(rig, chat)


def test_a_chat_that_keeps_restarting_mid_turn_stops_being_picked_up(rig, driver):
    """A turn cut off by every restart (a crash loop) is picked up MAX_RESUMES times, then waits with a card."""
    chat = rig.new_chat(driver)
    hold = threading.Event()
    try:
        before = len(rig.model.main_requests())
        rig.script(Reply(text="never delivered", hold=hold, hold_timeout=600))
        rig.send(chat, "hello there")
        rig.until(lambda: len(rig.model.main_requests()) > before, what="the model request")
        for _ in range(MAX_RESUMES):
            rig.model.clear_script()
            rig.script(Reply(text="never delivered", hold=hold, hold_timeout=600))
            mark = len(rig.model.main_requests())
            rig.restart(kill=True)
            rig.until(lambda: resume_requests(rig, mark), 90, "the picked-up turn")
        rig.model.clear_script()
        mark = len(rig.model.main_requests())
        rig.restart(kill=True)
        rig.settled(chat, script_done=False)
        quiet_for(rig, 3)
        assert not resume_requests(rig, mark), "picked up again after MAX_RESUMES restarts in a row"
        assert [e["meta"].get("error_type") for e in rig.errors(chat)] == ["restart_interrupted"]
    finally:
        hold.set()
    rig.model.clear_script()
    next_message_works(rig, chat)


def test_a_stopped_chat_stays_stopped_across_a_restart(rig, driver):
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[code(LONG_CALL)]), Reply(text="never delivered"))
    rig.send(chat, "run the long thing")
    rig.job_state(chat, "run_code", "running")
    rig.stop(chat)
    rig.until(lambda: not rig.running(chat), 30, "the turn to end")
    rig.model.clear_script()
    mark = len(rig.model.main_requests())
    rig.restart(kill=False)
    rig.settled(chat, script_done=False)
    quiet_for(rig, 3)
    assert not resume_requests(rig, mark), "a stopped chat was picked up"
    assert not restart_notices(rig, chat)
    next_message_works(rig, chat)


def test_a_question_waits_for_its_answer_across_a_restart(rig, driver):
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[call("ask_user", question="Warm or cool?")]), Reply(text="never asked"))
    rig.send(chat, "make a palette")
    rig.until(lambda: rig.visible(chat, "hitl_request"), 60, "the question card")
    rig.until(lambda: not rig.running(chat), 30, "the turn to pause")
    rig.model.clear_script()
    mark = len(rig.model.main_requests())
    rig.restart(kill=True)
    rig.settled(chat, script_done=False)
    quiet_for(rig, 3)
    assert not resume_requests(rig, mark), "picked up while the question waits"
    request = rig.visible(chat, "hitl_request")[-1]
    rig.script(Reply(text="Warm it is."))
    rig.answer(chat, answer="warm", request_item_id=request["id"])
    rig.until(lambda: "Warm it is." in assistant_texts(rig, chat), 60, "the answer's turn")
    rig.settled(chat)


def _fire_timers_now(rig, chat):
    """Bring the chat's timers due (a test can't wait out the 1-minute minimum)."""
    with closing(sqlite3.connect(rig.db_path(), timeout=10)) as conn:
        conn.execute("update agent_timers set fire_at = ? where chat_id = ? and ended_at is null",
                     ((datetime.utcnow() - timedelta(seconds=1)).isoformat(sep=" "), chat))
        conn.commit()


TIMER_CODE = ("await stimma.timers.set(15, 'Keep rendering until 6 AM, then report.', repeat=True)\n"
              "import asyncio\nawait asyncio.sleep(60)\nprint('slept')")


def test_an_overnight_run_keeps_going_after_a_restart(rig, driver):
    """The night that lost its work: a repeating timer, a restart mid-call, and then the timer's firings
    each start a turn again (they used to pile up in the chat, unheard)."""
    chat = rig.new_chat(driver)
    rig.script(Reply(tool_calls=[code(TIMER_CODE)]), Reply(text="never delivered"))
    rig.send(chat, "render all night, until 6 AM")
    rig.job_state(chat, "run_code", "running")
    rig.until(lambda: rig.query("select id from agent_timers where chat_id = ? and ended_at is null", chat),
              30, "the timer")
    rig.model.clear_script()
    rig.script(Reply(text="Picking it back up."))
    mark = len(rig.model.main_requests())
    rig.restart(kill=False)
    asked = picked_up(rig, chat, mark)
    assert "timer-" in asked[0].raw and "still set" in asked[0].raw, "the model hears its timer is still set"
    for n in range(2):
        rig.script(Reply(text=f"Timer round {n}."))
        _fire_timers_now(rig, chat)
        rig.until(lambda: f"Timer round {n}." in assistant_texts(rig, chat), 60, f"timer firing {n} to start a turn")
        rig.settled(chat, script_done=False)
    assert any("<timer>" in t for r in rig.model.main_requests()[mark:] for t in r.user_texts())
    rig.stop(chat)  # Stop ends the chat's timers
    assert not rig.query("select id from agent_timers where chat_id = ? and ended_at is null", chat)
