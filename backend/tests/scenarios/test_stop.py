"""Stop while the model is still answering: the client hangs up on the model, the turn ends, nothing runs later.

Every driver: the model's reply is held mid-request, Stop is pressed, and
the scenario checks that the request was hung up (the cancel reached the
model stream, not only the harness), the turn ended with no reply and no
card, nothing asked the model again on its own (real agy resumes a
conversation it was stopped in mid-turn unless it was cancelled first), and
the next message is answered with one request.
"""
import threading
import time

from rig import Reply


def answers(rig, chat):
    return [r["message_text"] for r in rig.visible(chat, "assistant_message") if r["message_text"]]


def test_stop_while_the_model_answers_hangs_up_and_stays_quiet(rig, driver):
    chat = rig.new_chat(driver)
    hold = threading.Event()
    before = len(rig.model.main_requests())
    rig.script(Reply(text="never delivered", hold=hold, hold_timeout=60))
    rig.send(chat, "write me something long")
    rig.until(lambda: len(rig.model.main_requests()) > before, 60, "the model request")
    held = rig.model.main_requests()[before]
    try:
        rig.stop(chat)
        rig.until(lambda: not rig.running(chat), 30, "the turn to end")
        rig.until(lambda: held.disconnected, 15, "the client to hang up on the model")
    finally:
        hold.set()
    rig.settled(chat, script_done=False)
    assert "never delivered" not in answers(rig, chat)
    assert not rig.errors(chat), [e["meta"].get("error_type") for e in rig.errors(chat)]

    # Nothing asks the model on its own afterwards, even when another session of the same client starts.
    rig.model.clear_script()
    quiet_from = len(rig.model.main_requests())
    other = rig.new_chat(driver)
    rig.script(Reply(text="hello from the other chat"))
    rig.send(other, "hi")
    rig.settled(other)
    time.sleep(2)
    assert len(rig.model.main_requests()) == quiet_from + 1, "the stopped turn ran again on its own"

    rig.script(Reply(text="here now"))
    rig.send(chat, "are you there?")
    rig.settled(chat)
    assert answers(rig, chat)[-1] == "here now"
    assert len(rig.model.main_requests()) == quiet_from + 2
