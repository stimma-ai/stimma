"""Generations through the real queue: background work, then a later turn reacts to it."""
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
