"""A new agy process never re-runs another chat's turn that is still in flight.

Every Stimma chat runs its own ``agy acp`` process, and all of them share one
agy folder. Before agy 1.5.28, each process that started resumed every
conversation in that folder that looked mid-turn, including one another live
process was still running: the turn went to the model twice. Runs on real agy
(``agy-real``) against the scripted model.
"""
import threading
import time
from pathlib import Path

import pytest

from rig import Reply

RESUME_LINE = "interrupted by server restart"


@pytest.fixture(autouse=True)
def only_real_agy(rig, driver):
    if driver.name != "agy-real" or rig.is_live:
        pytest.skip("real agy against the scripted model only")


def sent(rig, needle: str) -> int:
    return sum(any(needle in text for text in r.user_texts()) for r in rig.model.main_requests())


def resumes_logged(root: Path, since: float) -> list[str]:
    """agy's own logs written since ``since`` that announce a startup resume."""
    found = []
    for log in root.rglob("*.log"):
        try:
            if log.stat().st_mtime >= since and RESUME_LINE in log.read_text(errors="replace"):
                found.append(log.name)
        except OSError:
            continue
    return found


def test_a_new_chat_never_reruns_another_chats_turn(rig, driver):
    start = time.time()
    hold = threading.Event()
    first = rig.new_chat(driver)
    rig.script(Reply(text="One."))
    rig.send(first, "first canary-r1")
    rig.settled(first)
    rig.script(Reply(text="Two, slowly.", hold=hold, hold_timeout=90))
    rig.send(first, "second canary-r2")
    rig.until(lambda: sent(rig, "canary-r2"), 60, "the first chat's model request")
    try:
        # A second chat starts its own agy process on the same folder while the first chat's turn is held.
        second = rig.new_chat(driver)
        rig.script(Reply(text="Hello back."), Reply(text="spare"))
        rig.send(second, "hello canary-r3")
        rig.until(lambda: sent(rig, "canary-r3"), 60, "the second chat's model request")
        time.sleep(5)  # a resume by the new process would reach the model by now
        sent_while_held = sent(rig, "canary-r2")
    finally:
        hold.set()
    rig.settled(first, script_done=False)
    rig.settled(second, script_done=False)
    assert sent_while_held == 1, f"the first chat's turn went to the model {sent_while_held} times"
    assert rig.model.pending() == 1, "an extra model request took the spare reply"
    assert not resumes_logged(rig.root, start)
    rig.model.clear_script()
    for chat in (first, second):
        rig.api("DELETE", f"/api/chats/{chat}")
