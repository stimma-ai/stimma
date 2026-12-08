"""Generations through the real queue: background work, parallel renders, Stop."""
import time

from rig import Reply, call, code, generate_code


def test_background_generation_then_react_later(rig, driver):
    chat = rig.new_chat(driver)
    rig.script(
        Reply(tool_calls=[code(generate_code(["a red fox simhold-bg1"]), background=True)]),
        Reply(text="Started it in the background."),
    )
    rig.send(chat, "make a fox in the background")
    rig.settled(chat)
    started = rig.jobs(chat)[-1]
    assert started["tool_name"] == "run_code" and started["state"] == "detached" and started["bg_id"]
    gens = rig.until(lambda: rig.chat_generations(chat), what="the render to reach the queue")
    assert len(gens) == 1 and gens[0]["status"] in ("queued", "running", "processing", "pending")

    # Other work while it renders: the turn ends without waiting for the render.
    rig.script(Reply(tool_calls=[call("glob", pattern="*")]), Reply(text="Looked around."))
    rig.send(chat, "meanwhile, look around the workspace")
    rig.settled(chat)
    assert rig.chat_generations(chat)[0]["status"] != "completed"

    # The finished render wakes the agent in a new turn, with its receipt.
    rig.release("bg1")
    rig.script(Reply(text="The fox is ready."))
    rig.until(lambda: rig.model.pending() == 0, 90, "the wake-up turn")
    rig.settled(chat)
    assert rig.chat_generations(chat)[0]["status"] == "completed"
    notes = [r for r in rig.visible(chat, "user_message") if "<task-notification>" in (r["message_text"] or "")]
    assert len(notes) == 1 and started["bg_id"] in notes[0]["message_text"]
    shown = rig.visible(chat, "media_display")
    assert shown, "the render was shown in the chat"
    replies = [r for r in rig.visible(chat, "assistant_message") if r["message_text"]]
    assert replies[-1]["id"] > notes[0]["id"], "the agent answered after the notification"


# -- helpers -------------------------------------------------------------------------------------------------

ACTIVE = ("queued", "assigned", "processing", "pending", "running")


def tool_results(rig, chat, since=0):
    return [r for r in rig.visible(chat, "tool_result") if r["id"] > since]


def notifications(rig, chat):
    return [r for r in rig.visible(chat, "user_message") if "<task-notification>" in (r["message_text"] or "")]


def shown_media(rig, chat):
    """Media ids the chat displayed (a batch display holds several rows)."""
    ids = []
    for row in rig.visible(chat, "media_display"):
        data = row["meta"].get("display_data") or {}
        ids += [r["output"]["media_id"] for r in data.get("rows", []) if (r.get("output") or {}).get("media_id")]
        if row.get("media_id") and not data.get("rows"):
            ids.append(row["media_id"])
    return ids


def last_item_id(rig, chat):
    rows = rig.items(chat)
    return rows[-1]["id"] if rows else 0


def no_runaway(rig, chat, main_before, expected, exhausted_before):
    """The model was asked exactly what the script implies, and nothing is left waiting to run."""
    time.sleep(1.5)  # a runaway re-runs within a second; give it the chance to show
    assert len(rig.model.main_requests()) - main_before == expected, \
        f"expected {expected} main requests, saw {len(rig.model.main_requests()) - main_before}"
    assert rig.model.exhausted == exhausted_before, "the model was asked past the end of the script"
    left = [i for i in rig.inputs(chat) if i["state"] in ("queued", "sent") and not i.get("deleted_at")]
    assert not left, f"inputs left waiting: {left}"


def held_code(prompts, *, sleep=0.0):
    source = generate_code(prompts)
    if sleep:
        source = f"await asyncio.sleep({sleep})\n" + source
        source = "import asyncio\n" + source
    return source


# -- 1. several generations at once --------------------------------------------------------------------------

def _parallel(rig, driver, video):
    chat = rig.new_chat(driver)
    prompts = [f"a {animal} portrait" for animal in ("fox", "owl", "cat", "bee")]
    main0, ex0 = len(rig.model.main_requests()), rig.model.exhausted
    rig.script(Reply(tool_calls=[code(generate_code(prompts, video=video))]), Reply(text="Four done."))
    rig.send(chat, "make four")
    rig.settled(chat)
    expected = 8 if video else 4
    gens = rig.chat_generations(chat)
    assert len(gens) == expected and all(g["status"] == "completed" for g in gens), \
        [(g["id"], g["status"]) for g in gens]
    intents = rig.intents(chat)
    assert len(intents) == expected and all(i["state"] == "done" for i in intents), [i["state"] for i in intents]
    assert len(set(shown_media(rig, chat))) == expected, "every result was shown"
    assert len(tool_results(rig, chat)) == 1
    runs = [j for j in rig.jobs(chat) if j["tool_name"] == "run_code"]
    assert len(runs) == 1 and runs[0]["state"] in ("done", "completed", "succeeded"), runs
    no_runaway(rig, chat, main0, 2, ex0)


def test_four_renders_in_parallel(rig, driver):
    _parallel(rig, driver, video=False)


def test_four_renders_then_four_videos_in_parallel(rig, driver):
    _parallel(rig, driver, video=True)


def test_two_background_tasks_from_two_turns(rig, driver):
    chat = rig.new_chat(driver)
    main0, ex0 = len(rig.model.main_requests()), rig.model.exhausted
    rig.script(Reply(tool_calls=[code(generate_code(["a fox simhold-two1"]), background=True)]), Reply(text="One."))
    rig.send(chat, "first in the background")
    rig.settled(chat)
    rig.script(Reply(tool_calls=[code(generate_code(["an owl simhold-two2"]), background=True)]), Reply(text="Two."))
    rig.send(chat, "second in the background")
    rig.settled(chat)
    detached = [j for j in rig.jobs(chat) if j["tool_name"] == "run_code" and j["state"] == "detached"]
    assert len(detached) == 2 and all(j["bg_id"] for j in detached), detached
    gens = rig.until(lambda: (g := rig.chat_generations(chat)) and len(g) == 2 and g, what="both renders queued")
    assert all(g["status"] in ACTIVE for g in gens), "both run at the same time"

    for n, (gate, job) in enumerate(zip(("two1", "two2"), detached), start=1):
        rig.script(Reply(text=f"Task {n} is ready."))
        rig.release(gate)
        rig.until(lambda: len(notifications(rig, chat)) == n, 60, f"notification {n}")
        rig.settled(chat)
    notes = notifications(rig, chat)
    for job in detached:
        assert sum(job["bg_id"] in n["message_text"] for n in notes) == 1, f"{job['bg_id']} notified once"
    assert all(g["status"] == "completed" for g in rig.chat_generations(chat))
    no_runaway(rig, chat, main0, 6, ex0)


# -- 2. Stop during a paid generation -----------------------------------------------------------------------

def _stop_settles(rig, chat):
    rig.until(lambda: not rig.running(chat), 30, "the turn to end after Stop")
    rig.settled(chat, script_done=False)


def test_stop_cancels_a_running_render(rig, driver):
    chat = rig.new_chat(driver)
    main0 = len(rig.model.main_requests())
    rig.script(Reply(tool_calls=[code(generate_code(["a fox simhold-stop1"]))]), Reply(text="never said"))
    rig.send(chat, "make a fox")
    rig.until(lambda: [g for g in rig.chat_generations(chat) if g["status"] == "processing"], what="render running")
    rig.stop(chat)
    _stop_settles(rig, chat)
    rig.until(lambda: all(g["status"] == "cancelled" for g in rig.chat_generations(chat)), 20, "queue job canceled")
    assert [i["state"] for i in rig.intents(chat)] == ["cancelled"]
    run = [j for j in rig.jobs(chat) if j["tool_name"] == "run_code"][0]
    assert run["state"] == "cancelled", run
    total = len(rig.generation_jobs())
    rig.release("stop1")
    time.sleep(1.5)
    assert len(rig.generation_jobs()) == total, "nothing new reached the queue"
    assert len(rig.chat_generations(chat)) == 1 and rig.chat_generations(chat)[0]["status"] == "cancelled"
    assert not shown_media(rig, chat)
    assert len(rig.model.main_requests()) - main0 == 1, "the model was not asked again after Stop"


def test_stop_cancels_a_render_still_queued(rig, driver):
    chat = rig.new_chat(driver)
    # The fake backend runs four at once: the fifth waits in the queue behind them.
    prompts = [f"render {n} simhold-stop2" for n in range(5)]
    rig.script(Reply(tool_calls=[code(generate_code(prompts))]), Reply(text="never said"))
    rig.send(chat, "make five")

    def split():
        gens = rig.chat_generations(chat)
        return len(gens) == 5 and sum(g["status"] == "processing" for g in gens) == 4 \
            and sum(g["status"] == "queued" for g in gens) == 1

    rig.until(split, what="four running and one queued")
    rig.stop(chat)
    _stop_settles(rig, chat)
    rig.until(lambda: all(g["status"] == "cancelled" for g in rig.chat_generations(chat)), 20, "all canceled")
    assert [i["state"] for i in rig.intents(chat)] == ["cancelled"] * 5
    total = len(rig.generation_jobs())
    rig.release("stop2")
    time.sleep(1.5)
    assert len(rig.generation_jobs()) == total
    assert all(g["status"] == "cancelled" for g in rig.chat_generations(chat))


def test_stop_before_the_render_is_submitted(rig, driver):
    chat = rig.new_chat(driver)
    total = len(rig.generation_jobs())
    rig.script(Reply(tool_calls=[code(held_code(["a fox"], sleep=2.5))]), Reply(text="never said"))
    rig.send(chat, "make a fox after a pause")
    rig.job_state(chat, "run_code", ("running",))
    time.sleep(0.3)
    rig.stop(chat)
    _stop_settles(rig, chat)
    time.sleep(3.5)  # past the code's sleep: had it survived, it would submit now
    assert len(rig.generation_jobs()) == total, "no queue job was ever created"
    assert all(i["state"] in ("cancelled", "not_submitted") for i in rig.intents(chat)), rig.intents(chat)
    assert not shown_media(rig, chat)


def test_stop_keep_generating_moves_it_to_the_background(rig, driver):
    chat = rig.new_chat(driver)
    main0, ex0 = len(rig.model.main_requests()), rig.model.exhausted
    rig.script(Reply(tool_calls=[code(generate_code(["a fox simhold-stop4"]))]))
    rig.send(chat, "make a fox")
    rig.until(lambda: [g for g in rig.chat_generations(chat) if g["status"] == "processing"], what="render running")
    rig.stop(chat, keep_generating=True)
    job = rig.job_state(chat, "run_code", "detached", 20)
    assert job["bg_id"]
    _stop_settles(rig, chat)
    assert rig.chat_generations(chat)[0]["status"] == "processing", "the render kept going"

    # Keep generating means the person kept the work: its finish wakes the chat like any background task.
    rig.script(Reply(text="The fox is ready."))
    rig.release("stop4")
    rig.until(lambda: rig.chat_generations(chat)[0]["status"] == "completed", 30, "the render to finish")
    rig.until(lambda: [i["state"] for i in rig.intents(chat)] == ["done"], 10, "the intent to settle")
    note = rig.until(lambda: [i for i in rig.inputs(chat) if i["kind"] == "notification"], 30, "the notification")
    assert len(note) == 1 and job["bg_id"] in note[0]["payload"]
    rig.settled(chat)
    notes = notifications(rig, chat)
    assert len(notes) == 1 and job["bg_id"] in notes[0]["message_text"]
    woke = [r for r in rig.visible(chat, "assistant_message") if r["message_text"] == "The fox is ready."]
    assert len(woke) == 1 and woke[0]["id"] > notes[0]["id"], "the notification woke the stopped chat"

    # The next message is an ordinary turn; the notification isn't sent again.
    rig.script(Reply(text="All good."))
    rig.send(chat, "how did it go?")
    rig.settled(chat)
    assert len([i for i in rig.inputs(chat) if i["kind"] == "notification"]) == 1
    no_runaway(rig, chat, main0, 3, ex0)


# -- 3. after a notification turn, a follow-up gets exactly one turn ----------------------------------------

def test_follow_up_after_a_notification_runs_once(rig, driver):
    chat = rig.new_chat(driver)
    main0, ex0 = len(rig.model.main_requests()), rig.model.exhausted
    rig.script(Reply(tool_calls=[code(generate_code(["a fox simhold-note1"]), background=True)]), Reply(text="Started."))
    rig.send(chat, "make a fox in the background")
    rig.settled(chat)
    rig.until(lambda: rig.chat_generations(chat), what="the render to reach the queue")

    rig.script(Reply(text="The fox is ready."))
    rig.release("note1")
    rig.until(lambda: notifications(rig, chat), 60, "the notification")
    rig.settled(chat)
    no_runaway(rig, chat, main0, 3, ex0)

    rig.script(Reply(tool_calls=[call("glob", pattern="*")]), Reply(text="Looked."))
    before = last_item_id(rig, chat)
    rig.send(chat, "now look around")
    rig.settled(chat)
    assert len(tool_results(rig, chat, before)) == 1
    replies = [r for r in rig.visible(chat, "assistant_message") if r["id"] > before and r["message_text"]]
    assert [r["message_text"] for r in replies] == ["Looked."]
    no_runaway(rig, chat, main0, 5, ex0)
    assert all(i["state"] not in ("queued", "sent") for i in rig.inputs(chat))


# -- 4. a failed render and a dropped provider ---------------------------------------------------------------

def test_failed_and_disconnected_renders_are_reported(rig, driver):
    chat = rig.new_chat(driver)
    main0, ex0 = len(rig.model.main_requests()), rig.model.exhausted
    source = "\n".join([
        "import asyncio",
        "from stimma.tools.text_to_image import text_to_image_test_model",
        "results = await asyncio.gather(",
        "    text_to_image_test_model(prompt='a cat simfail', width=512, height=512),",
        "    text_to_image_test_model(prompt='a dog simdisconnect', width=512, height=512),",
        "    return_exceptions=True)",
        "for r in results:",
        "    print('outcome', type(r).__name__, getattr(r, 'media_id', None) or r)",
    ])
    rig.script(Reply(tool_calls=[code(source)]), Reply(text="One failed, one made it."))
    rig.send(chat, "make a cat and a dog")
    rig.settled(chat, 60)
    gens = sorted(rig.chat_generations(chat), key=lambda g: g["id"])
    assert len(gens) == 2, gens
    by_prompt = {("simfail" if "simfail" in (g["parameters"] or "") else "simdisconnect"): g for g in gens}
    assert by_prompt["simfail"]["status"] == "failed"
    assert by_prompt["simdisconnect"]["status"] == "completed", "the queue requeued the dropped job and it finished"
    states = sorted(i["state"] for i in rig.intents(chat))
    assert states == ["done", "failed"], states
    results = tool_results(rig, chat)
    assert len(results) == 1
    receipt = results[0]["tool_result"] or ""
    assert "simfail" in receipt.lower() or "fail" in receipt.lower(), receipt[:800]
    replies = [r for r in rig.visible(chat, "assistant_message") if r["message_text"]]
    assert replies and replies[-1]["id"] > results[0]["id"], "the turn carried on"
    no_runaway(rig, chat, main0, 2, ex0)
