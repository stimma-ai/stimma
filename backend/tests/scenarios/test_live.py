"""Scenarios written for both modes: the scripted fake model on every driver, and live on one real model.

Each user message tells a real model exactly what to do (which tool, which
code), and the fake model's scripted replies do the same. The checks read
the runtime's records only, so they hold for any model that follows the
instructions; exact model-request counts are checked on the fake model only.
``live_turns`` is how many model turns a scenario takes live (the run's plan).
"""
from __future__ import annotations

import pytest

from rig import Reply, call, code

FOX = """from stimma.tools.text_to_image import text_to_image_test_model
r = await text_to_image_test_model(prompt="a red fox {marker}", width=512, height=512)
stimma.show(r, role="final")
print("rendered", r.media_id)"""

THREE = """import asyncio
from stimma.tools.text_to_image import text_to_image_test_model
prompts = ["a fox", "an owl", "a bee"]
rs = await asyncio.gather(*[text_to_image_test_model(prompt=p, width=512, height=512) for p in prompts])
for r in rs:
    stimma.show(r, role="final")
print("rendered", [r.media_id for r in rs])"""


def run_code_message(source: str, *, background: bool = False, then: str = "Then reply with one short sentence.") -> str:
    how = "with background set to true and " if background else "with "
    return (f"Call the run_code tool once, {how}exactly this code (don't change it, don't call other tools "
            f"first):\n```python\n{source}\n```\n{then}")


def requests(rig) -> int:
    return len(rig.model.main_requests())


def no_errors(rig, chat) -> None:
    errors = [(r["message_text"] or "")[:200] for r in rig.errors(chat)]
    assert not errors, errors


@pytest.mark.live_turns(1)
def test_reply_and_a_tool(rig, driver):
    chat = rig.new_chat(driver)
    before = requests(rig)
    rig.turn(chat, "Use the glob tool with the pattern * to list the files in your workspace, then reply with one "
                   "short sentence.",
             Reply(tool_calls=[call("glob", pattern="*")]), Reply(text="Listed them."))
    rig.settled(chat)
    calls = rig.visible(chat, "tool_call")
    assert [c["tool_name"].split("__")[-1] for c in calls][:1] == ["glob"]
    assert rig.visible(chat, "tool_result")
    assert [r for r in rig.visible(chat, "assistant_message") if r["message_text"]]
    no_errors(rig, chat)
    rig.quiet(chat)
    if not rig.is_live:
        assert requests(rig) - before == 2


@pytest.mark.live_turns(4)
def test_background_render_wakes_a_later_turn_then_a_follow_up_runs_once(rig, driver):
    chat = rig.new_chat(driver)
    before = requests(rig)
    rig.turn(chat, run_code_message(FOX.format(marker="simhold-livebg"), background=True),
             Reply(tool_calls=[code(FOX.format(marker="simhold-livebg"), background=True)]),
             Reply(text="Started it."))
    rig.settled(chat)
    run = rig.job_state(chat, "run_code", "detached")
    assert run["bg_id"]
    rig.until(lambda: rig.chat_generations(chat), what="the render to reach the queue")

    rig.turn(chat, "While that renders, use the glob tool with the pattern * once, then reply in one sentence.",
             Reply(tool_calls=[call("glob", pattern="*")]), Reply(text="Looked around."))
    rig.settled(chat)
    assert rig.chat_generations(chat)[0]["status"] != "completed"

    if not rig.is_live:
        rig.script(Reply(text="The fox is ready."))
    rig.release("livebg")
    notes = rig.until(lambda: [r for r in rig.visible(chat, "user_message")
                               if "<task-notification>" in (r["message_text"] or "")], 90, "the notification")
    rig.settled(chat, timeout=180)
    assert len(notes) == 1 and run["bg_id"] in notes[0]["message_text"]
    assert rig.chat_generations(chat)[0]["status"] == "completed"
    answered = [r for r in rig.visible(chat, "assistant_message") if r["message_text"] and r["id"] > notes[0]["id"]]
    assert answered, "the notification woke a turn that answered"
    rig.quiet(chat)

    last = rig.items(chat)[-1]["id"]
    rig.turn(chat, "Reply with one short sentence saying the fox is done. Don't call any tools.",
             Reply(text="The fox is done."))
    rig.settled(chat)
    later = [r for r in rig.visible(chat, "assistant_message") if r["id"] > last and r["message_text"]]
    assert len(later) == 1, [r["message_text"] for r in later]
    no_errors(rig, chat)
    rig.quiet(chat)
    if not rig.is_live:
        assert requests(rig) - before == 6


@pytest.mark.live_turns(1)
def test_three_renders_at_once(rig, driver):
    chat = rig.new_chat(driver)
    rig.turn(chat, run_code_message(THREE), Reply(tool_calls=[code(THREE)]), Reply(text="Three done."))
    rig.settled(chat, timeout=180)
    gens = rig.chat_generations(chat)
    assert len(gens) == 3 and all(g["status"] == "completed" for g in gens), [g["status"] for g in gens]
    assert len(rig.intents(chat)) == 3
    assert len([j for j in rig.jobs(chat) if j["tool_name"] == "run_code"]) == 1
    no_errors(rig, chat)
    rig.quiet(chat)


@pytest.mark.live_turns(1)
def test_stop_during_a_render_cancels_it_at_the_queue(rig, driver):
    chat = rig.new_chat(driver)
    rig.turn(chat, run_code_message(FOX.format(marker="simhold-livestop")),
             Reply(tool_calls=[code(FOX.format(marker="simhold-livestop"))]), Reply(text="unreachable"))
    rig.until(lambda: [g for g in rig.chat_generations(chat) if g["status"] in ("processing", "running", "assigned")],
              120, "the render to start")
    rig.stop(chat)
    rig.until(lambda: not rig.running(chat), 60, "the turn to stop")
    rig.until(lambda: rig.chat_generations(chat)[0]["status"] == "cancelled", 60, "the render to be canceled")
    rig.until(lambda: all(i["state"] == "cancelled" for i in rig.intents(chat)), 60, "the intent to be canceled")
    rig.release("livestop")
    rig.quiet(chat)
    assert rig.chat_generations(chat)[0]["status"] == "cancelled"
    assert not [r for r in rig.visible(chat, "assistant_message") if r["message_text"] == "unreachable"]


@pytest.mark.live_turns(2)  # a harness that queues the steer gives it a turn of its own
def test_a_steer_mid_turn_is_taken_in_once(rig, driver):
    chat = rig.new_chat(driver)
    rig.turn(chat, run_code_message(FOX.format(marker="simhold-livesteer"),
                                    then="Then reply with one short sentence, taking into account anything I add "
                                         "while it runs."),
             Reply(tool_calls=[code(FOX.format(marker="simhold-livesteer"))]), Reply(text="Done, and noted: blue."))
    rig.until(lambda: rig.chat_generations(chat), 120, "the render to reach the queue")
    answer = rig.steer(chat, "Also, mention the word blue in your reply.", steer_id="steer-live-1")
    assert answer is not None
    rig.release("livesteer")
    rig.settled(chat, timeout=180)
    steers = [r for r in rig.visible(chat, "user_message") if r["meta"].get("steer_id") == "steer-live-1"]
    assert len(steers) == 1, steers
    consumed = [i for i in rig.inputs(chat) if i["input_uid"] == "steer-live-1"]
    assert len(consumed) == 1 and consumed[0]["state"] == "consumed", consumed
    later = [r for r in rig.visible(chat, "assistant_message") if r["message_text"] and r["id"] > steers[0]["id"]]
    assert later, "the turn went on after the steer"
    no_errors(rig, chat)
    rig.quiet(chat)


@pytest.mark.live_turns(2)
def test_an_ask_user_card_answered(rig, driver):
    chat = rig.new_chat(driver)
    rig.turn(chat, "Use the ask_user tool to ask me which color I want, with exactly two options: red and blue. "
                   "When I answer, reply with just that color.",
             Reply(tool_calls=[call("ask_user", question="Which color?",
                                         options=[{"label": "red", "description": "Red"},
                                                  {"label": "blue", "description": "Blue"}])]))
    rig.until(lambda: [p for p in rig.pauses(chat) if p["state"] == "open"], 120, "the card")
    rig.until(lambda: not rig.running(chat), 60, "the turn to wait on the card")
    if not rig.is_live:
        rig.script(Reply(text="blue"))
    rig.answer(chat, answer="blue")
    rig.settled(chat, timeout=180)
    assert all(p["state"] != "open" for p in rig.pauses(chat)), rig.pauses(chat)
    replies = [r["message_text"] for r in rig.visible(chat, "assistant_message") if r["message_text"]]
    assert replies and "blue" in replies[-1].lower()
    no_errors(rig, chat)
    rig.quiet(chat)


@pytest.mark.live_turns(3)
def test_a_crash_mid_render_then_the_chat_goes_on(rig, driver):
    chat = rig.new_chat(driver)
    rig.turn(chat, run_code_message(FOX.format(marker="simhold-livecrash"), background=True),
             Reply(tool_calls=[code(FOX.format(marker="simhold-livecrash"), background=True)]),
             Reply(text="Started."))
    rig.settled(chat)
    rig.until(lambda: [g for g in rig.chat_generations(chat) if g["status"] in ("processing", "running", "assigned")],
              120, "the render to start")
    rig.restart(kill=True)
    # The render the crash interrupted is never resubmitted on its own, and its intent is settled.
    rig.until(lambda: all(i["state"] not in ("submitting", "submitted") for i in rig.intents(chat)), 60,
              "the intent to be reconciled")
    intents = rig.intents(chat)
    assert len(intents) == 1 and intents[0]["state"] == "outcome_unknown", intents
    job_ids = [i["generation_job_id"] for i in intents if i["generation_job_id"]]
    # The queue drops the job the crash interrupted at startup; nothing reruns it.
    assert not [g for g in rig.generation_jobs(job_ids) if g["status"] == "completed"]
    queue_before = len(rig.generation_jobs())
    if not rig.is_live:
        rig.script(Reply(text="Noted."), Reply(text="Noted."))
    rig.settled(chat, timeout=120, script_done=False)
    rig.turn(chat, "Was the fox finished? Answer in one short sentence without calling tools.",
             Reply(text="No, it was interrupted."))
    rig.settled(chat, timeout=120, script_done=False)
    replies = [r for r in rig.visible(chat, "assistant_message") if r["message_text"]]
    assert replies
    rig.quiet(chat)
    assert len(rig.generation_jobs()) == queue_before, "nothing was resubmitted"
    # The model heard about the unknown outcome (a notification or the context block), once.
    told = [r for r in rig.visible(chat, "user_message") if "<task-notification>" in (r["message_text"] or "")]
    assert len(told) <= 1


@pytest.mark.live_turns(2)
def test_deleting_a_chat_mid_turn_stops_everything(rig, driver):
    chat = rig.new_chat(driver)
    rig.turn(chat, run_code_message(FOX.format(marker="simhold-livedel")),
             Reply(tool_calls=[code(FOX.format(marker="simhold-livedel"))]), Reply(text="unreachable"))
    rig.until(lambda: rig.chat_generations(chat), 120, "the render to reach the queue")
    rig.api("DELETE", f"/api/chats/{chat}")
    rig.until(lambda: not rig.running(chat), 60, "the turn to stop")
    rig.until(lambda: rig.chat_generations(chat)[0]["status"] in ("cancelled", "failed"), 60,
              "the render to be canceled")
    rig.release("livedel")
    rig.quiet(chat, seconds=4)
    if not rig.is_live:
        rig.model.clear_script()  # the deleted chat's last reply was never asked for
    other = rig.new_chat(driver)
    rig.turn(other, "Reply with the single word ok.", Reply(text="ok"))
    rig.settled(other)
    assert [r for r in rig.visible(other, "assistant_message") if r["message_text"]]
