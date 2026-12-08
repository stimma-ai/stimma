from rig import Reply, call

# The wire each driver's requests reach the model on: a chat that quietly ran on another connection
# (the catalog replacing a model id, a fallback) would show here.
WIRE = {"local": "chat", "openai": "responses", "anthropic": "anthropic", "claude": "anthropic", "agy": "chat", "agy-real": "gemini"}


def test_plain_reply_and_a_tool(rig, driver):
    chat = rig.new_chat(driver)
    before = len(rig.model.main_requests())
    rig.script(Reply(tool_calls=[call("glob", pattern="*")]), Reply(text="all done"))
    rig.send(chat, "hello")
    rig.settled(chat)
    rows = rig.visible(chat)
    kinds = [r["item_type"] for r in rows]
    assert "tool_call" in kinds and "tool_result" in kinds, kinds
    assert any(r["item_type"] == "assistant_message" and r["message_text"] == "all done" for r in rows), kinds
    sent = rig.model.main_requests()[before:]
    assert len(sent) == 2 and {r.api for r in sent} == {WIRE[driver.name]}, [r.api for r in sent]
    assert {r.model for r in sent} == {driver.model_id}, [r.model for r in sent]
