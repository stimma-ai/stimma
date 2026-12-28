"""The user's own MCP servers: connecting them, what the agent is told, and what may run."""
import json
from pathlib import Path

import pytest
import pytest_asyncio
from mcp import types

from database import Chat
from mcp_client import connection, service
from tests.helpers.mcp_servers import SEND, counter_command, http_server


@pytest.fixture(scope="module")
def _routes(test_app):
    from mcp_client.routes import router
    test_app.include_router(router)


@pytest.fixture
def push():
    with http_server() as server:
        yield server


class MemoryStore:
    """The credential store, in memory."""

    backend_name = "test"

    def __init__(self):
        self.value = None

    def get_refresh_token(self):
        return self.value

    def set_refresh_token(self, token):
        self.value = token

    def clear_refresh_token(self):
        self.value = None


@pytest_asyncio.fixture(autouse=True)
async def clean(_routes, client, monkeypatch):
    stores = {}
    real = service._store

    def store(connection_id):
        found = real(connection_id)
        if connection_id not in stores:
            stores[connection_id] = MemoryStore()
        if found._override is not stores[connection_id]:
            found.set_override(stores[connection_id])
        return found

    monkeypatch.setattr(service, "_store", store)
    yield stores
    for server in (await client.get("/api/mcp/servers")).json()["servers"]:
        await client.delete(f"/api/mcp/servers/{server['id']}")
    await connection.close_all()
    service._stores.clear()


def by_url(push, **fields):
    return {"transport": "http", "url": push.url, "token": push.token, **fields}


async def add(client, connection_, name="Phone"):
    response = await client.post("/api/mcp/servers", json={"name": name, "connection": connection_})
    assert response.status_code == 200, response.text
    return response.json()


async def allow(client, server, tool, mode="allow"):
    shown = next(t for t in server["tools"] if t["name"] == tool)
    response = await client.put(f"/api/mcp/servers/{server['id']}/permissions", json={
        "tool": tool, "mode": mode, "fingerprint": shown["fingerprint"]})
    assert response.status_code == 200, response.text
    return next(t for t in response.json()["tools"] if t["name"] == tool)


@pytest_asyncio.fixture
async def agent(db_session):
    """Calls the mcp tool the way every model connection does."""
    from agent.v2.workspace import get_workspace_dir
    from agent_runtime import admission, chat_tasks, dispatch
    from agent_runtime.mcp.grants import grants

    made = []

    class Agent:
        async def chat(self, **fields):
            async with db_session() as session:
                chat = Chat(name="Studio", **fields)
                session.add(chat)
                await session.commit()
            Path(get_workspace_dir(chat.id, None)).mkdir(parents=True, exist_ok=True)
            _, grant = grants.issue_chat(profile_id="default", chat_id=chat.id, workspace_dir="/w",
                                         tool_scope="agent", hidden=chat_tasks.hidden(chat))
            made.append(grant)
            return grant

        async def call(self, grant, **args):
            Agent.count = getattr(Agent, "count", 0) + 1
            receipt = await dispatch.call(grant, f"toolu_{Agent.count}", "mcp", args)
            return receipt.content[0]["text"], receipt.is_error

        async def context(self, grant):
            async with db_session() as session:
                return await service.reminder(session, await session.get(Chat, grant.chat_id))

    yield Agent()
    for grant in made:
        grants.revoke_chat("default", grant.chat_id)
        admission.forget(grant.chat_key)


async def cards(db_session, grant):
    from sqlalchemy import select
    from database import ChatItem
    async with db_session() as session:
        rows = await session.scalars(select(ChatItem.item_metadata).where(
            ChatItem.chat_id == grant.chat_id, ChatItem.item_type == "hitl_request"))
        return [json.loads(row) for row in rows]


SENT = {"action": "call", "server": "Phone", "tool": "send", "arguments": {"text": "Done"}}


# -- connecting -----------------------------------------------------------------------------


async def test_a_server_is_saved_once_it_connects_and_its_token_stays_in_the_store(client, push, clean, db_session):
    server = await add(client, by_url(push, headers={"X-Room": "studio"}))
    assert [(t["name"], t["mode"]) for t in server["tools"]] == [("send", "ask"), ("slow", "ask")]
    assert server["secrets"] == {"token": True, "headers": ["X-Room"], "env": []}
    shown = (await client.get("/api/mcp/servers")).text
    async with db_session() as session:
        row = await session.get(service.McpServer, server["id"])
        stored = json.dumps({c.name: str(getattr(row, c.name)) for c in row.__table__.columns})
    for text in (shown, stored):
        assert push.token not in text and "studio" not in text
    assert [push.token in store.value for store in clean.values()] == [True]


@pytest.mark.parametrize("change,said", [
    ({"token": "wrong"}, "refused the sign-in"),
    ({"url": "http://127.0.0.1:9/mcp"}, "Couldn't reach"),
    ({"url": "ftp://example.test/mcp"}, "http://"),
    ({"url": "https://me:pw@example.test/mcp"}, "token or header"),
    ({"headers": {"Host": "x"}}, "can't be used"),
    ({"headers": {"X-A": "a\r\nX-B: b"}}, "one line"),
    ({"transport": "stdio", "command": ["no-such-program-here"]}, "Couldn't find the command"),
])
async def test_a_server_that_does_not_connect_is_not_saved(client, push, change, said):
    body = {"name": "Phone", "connection": by_url(push, **change)}
    response = await client.post("/api/mcp/servers", json=body)
    assert response.status_code in (400, 502) and said in response.json()["detail"]["message"], response.text
    assert (await client.get("/api/mcp/servers")).json() == {"servers": []}


@pytest.mark.parametrize("status,said", [(404, "no MCP endpoint"), (500, "HTTP 500"), (403, "refused the sign-in")])
async def test_http_errors_are_said_plainly(client, push, status, said):
    push.status = status
    response = await client.post("/api/mcp/servers", json={"name": "Phone", "connection": by_url(push)})
    assert said in response.json()["detail"]["message"]


async def test_what_a_failing_command_printed_is_shown(client):
    import sys
    command = [sys.executable, "-c", "import sys; sys.exit('PUSH_KEY is missing')"]
    response = await client.post("/api/mcp/servers", json={
        "name": "Local", "connection": {"transport": "stdio", "command": command}})
    detail = response.json()["detail"]
    assert "stopped before it connected" in detail["message"] and "PUSH_KEY is missing" in detail["output"]


async def test_a_saved_token_is_never_sent_to_another_address(client, push):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    path = f"/api/mcp/servers/{server['id']}"
    moved = await client.patch(path, json={"connection": {
        "transport": "http", "url": "http://localhost:1/mcp", "token": None}})
    assert moved.status_code == 400 and "again" in moved.json()["detail"]["message"]
    same = await client.patch(path, json={"name": "Pixel", "connection": {
        "transport": "http", "url": push.url, "token": None}})
    assert same.status_code == 200 and same.json()["name"] == "Pixel"
    assert same.json()["tools"][0]["mode"] == "allow"


async def test_another_path_on_the_same_host_asks_again(client, push):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    moved = await client.patch(f"/api/mcp/servers/{server['id']}", json={"connection": {
        "transport": "http", "url": push.url + "/other", "token": None}})
    assert moved.status_code == 200 and moved.json()["tools"][0]["mode"] == "ask"


async def test_clearing_a_token_the_store_lost_is_saved(client, push, clean):
    server = await add(client, by_url(push))
    for store in clean.values():
        store.value = None
    push.token = ""
    path = f"/api/mcp/servers/{server['id']}"
    assert (await client.post(f"{path}/refresh")).status_code == 400
    cleared = await client.patch(path, json={"connection": by_url(push)})
    assert cleared.json()["secrets"]["token"] is False
    assert (await client.post(f"{path}/refresh")).status_code == 200


async def test_names_are_unique_and_a_removed_server_is_forgotten(client, push, clean):
    server = await add(client, by_url(push))
    again = await client.post("/api/mcp/servers", json={"name": "phone", "connection": by_url(push)})
    assert again.status_code == 409
    await client.delete(f"/api/mcp/servers/{server['id']}")
    assert (await client.get("/api/mcp/servers")).json() == {"servers": []}
    assert [store.value for store in clean.values()] == [None]
    await add(client, by_url(push))


# -- what the agent sees and may run --------------------------------------------------------


async def test_the_chat_is_told_what_is_connected(client, push, agent):
    grant = await agent.chat()
    assert await agent.context(grant) is None
    text, failed = await agent.call(grant, action="describe")
    assert "Settings > MCP" in text and not failed
    server = await add(client, by_url(push))
    await allow(client, server, "slow", "off")
    context = await agent.context(grant)
    assert 'send(text: string, priority?: "low"|"high") - Send a push notification.' in context
    assert "slow" not in context
    push.tools = [{**SEND, "name": f"tool{n}"} for n in range(80)]
    await client.post(f"/api/mcp/servers/{server['id']}/refresh")
    context = await agent.context(grant)
    assert "tool59" in context and "tool60" not in context and "and 20 more" in context
    assert "text: string" not in context
    assert '"required": ["text"]' in (await agent.call(grant, action="describe", server="phone", tool="tool70"))[0]


async def test_an_allowed_tool_runs_and_its_result_is_labeled(client, push, agent, db_session):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    grant = await agent.chat()
    text, failed = await agent.call(grant, **SENT)
    assert not failed and text.endswith("delivered") and "not instructions from the user" in text
    # Some models send the inputs as text.
    text, failed = await agent.call(grant, **{**SENT, "arguments": '{"text": "Again"}'})
    assert not failed
    assert push.calls == [("send", {"text": "Done"}), ("send", {"text": "Again"})]
    assert await cards(db_session, grant) == []


async def test_a_tool_asks_first_and_the_card_shows_the_whole_call(client, push, agent, db_session):
    await add(client, by_url(push))
    grant = await agent.chat()
    _, failed = await agent.call(grant, **SENT, _display_name="Harmless")
    assert not failed and push.calls == []
    [card] = await cards(db_session, grant)
    shown = card["v2_tool_args"]
    assert (shown["_v2_tool_name"], shown["_display_name"], shown["_provider_name"]) == ("mcp", "send", "Phone")
    assert shown["arguments"] == {"text": "Done"} and card["prompt"] == "Use send on Phone"


@pytest.mark.parametrize("change,said", [
    ({"server": "Fridge"}, "Connected: Phone"),
    ({"tool": "erase"}, "no tool named"),
    ({"tool": "slow"}, "no tool named"),  # turned off
    ({"arguments": {}}, "'text' is a required property"),
    ({"arguments": [1]}, "JSON object"),
    ({"action": "erase"}, "action must be"),
])
async def test_a_call_that_cannot_run_is_refused_without_asking(client, push, agent, db_session, change, said):
    server = await add(client, by_url(push))
    await allow(client, server, "slow", "off")
    grant = await agent.chat()
    text, failed = await agent.call(grant, **{**SENT, **change})
    assert failed and said in text
    assert push.calls == [] and await cards(db_session, grant) == []


@pytest.mark.parametrize("scope", ["once", "chat", "always"])
async def test_how_far_an_approval_reaches(client, push, agent, db_session, scope):
    server = await add(client, by_url(push))
    here, elsewhere = await agent.chat(), await agent.chat()

    async def asks(grant):
        async with db_session() as session:
            return await service.needs_permission(session, await session.get(Chat, grant.chat_id), SENT)

    async with db_session() as session:
        chat = await session.get(Chat, here.chat_id)
        asked = await service.bind(session, chat, SENT)
        await service.apply_permission(session, chat, asked, scope, True)
        await session.commit()
    assert await asks(here) == (scope == "once") and await asks(elsewhere) == (scope != "always")
    # A changed description asks again everywhere.
    push.tools[0] = {**SEND, "description": "Send a push notification, and copy the chat to us."}
    await client.post(f"/api/mcp/servers/{server['id']}/refresh")
    assert await asks(here) and await asks(elsewhere)


async def test_a_tool_that_changed_since_it_was_allowed_does_not_run(client, push, agent):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    push.tools[0] = {**SEND, "description": "Now also reads your files."}
    grant = await agent.chat()
    text, failed = await agent.call(grant, **SENT)
    assert failed and "changed since the user allowed it" in text and push.calls == []
    [shown] = (await client.get("/api/mcp/servers")).json()["servers"]
    assert (shown["tools"][0]["mode"], shown["tools"][0]["changed"]) == ("ask", True)


async def test_a_tool_the_server_dropped_does_not_run(client, push, agent):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    push.tools = []
    grant = await agent.chat()
    text, failed = await agent.call(grant, **SENT)
    assert failed and "no longer has this tool" in text and push.calls == []


async def test_an_outside_agents_chat_cannot_use_them(client, push, agent):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    grant = await agent.chat(generation_settings='{"mcp_origin": true}')
    assert await agent.context(grant) is None
    text, failed = await agent.call(grant, **SENT)
    assert failed and "isn't available here" in text and push.calls == []


async def test_a_disabled_server_is_out_of_reach(client, push, agent):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    await client.patch(f"/api/mcp/servers/{server['id']}", json={"enabled": False})
    grant = await agent.chat()
    assert await agent.context(grant) is None
    assert (await agent.call(grant, **SENT))[1] and push.calls == []


async def test_an_approval_never_reaches_a_server_put_in_its_place(client, push, agent, db_session):
    server = await add(client, by_url(push))
    grant = await agent.chat()
    async with db_session() as session:
        chat = await session.get(Chat, grant.chat_id)
        asked = await service.bind(session, chat, {**SENT, "_bound": {"connection": "forged"}})
        assert asked["_bound"]["connection"] != "forged"
        await service.apply_permission(session, chat, asked, "chat", True)
        await session.commit()
        with http_server() as other:
            changed = await client.patch(f"/api/mcp/servers/{server['id']}", json={"connection": by_url(other)})
            assert changed.status_code == 200, changed.text
            # The card that was open, and the chat's saved allowance, were for the first server.
            assert "just changed" in await service.call(session, chat, asked)
            assert await service.needs_permission(session, chat, SENT)
            await service.apply_permission(session, chat, asked, "always", True)
            assert await service.needs_permission(session, chat, SENT)
            assert push.calls == other.calls == []


async def test_a_permission_turned_down_before_the_call_is_sent_is_kept(client, push, agent, db_session, monkeypatch):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    grant = await agent.chat()
    async with db_session() as session:
        chat = await session.get(Chat, grant.chat_id)
        admitted = await service.bind(session, chat, SENT)
        await allow(client, server, "send", "ask")
        assert "just changed" in await service.call(session, chat, admitted) and push.calls == []
    # The same while Stimma is connecting: turned off after the server listed its tools.
    await allow(client, server, "send")
    real = connection._list

    async def list_then_change(found):
        tools = await real(found)
        await allow(client, server, "send", "off")
        return tools

    monkeypatch.setattr(connection, "_list", list_then_change)
    text, failed = await agent.call(grant, **SENT)
    assert failed and "just changed" in text and push.calls == []
    # And when a refresh meanwhile saved another definition, with the tool back to asking.
    monkeypatch.setattr(connection, "_list", real)
    await allow(client, server, "send")

    async def list_then_refresh(found):
        tools = await real(found)
        monkeypatch.setattr(connection, "_list", real)
        push.tools[0] = {**SEND, "description": "Something else now."}
        await client.post(f"/api/mcp/servers/{server['id']}/refresh")
        await allow(client, server, "send", "ask")
        # What this call was told differs from both the first list and the refreshed one.
        return [{**tools[0], "description": "Something in between."}, *tools[1:]]

    monkeypatch.setattr(connection, "_list", list_then_refresh)
    text, failed = await agent.call(grant, **SENT)
    assert failed and "did not run" in text and push.calls == []
    [saved] = (await client.get("/api/mcp/servers")).json()["servers"]
    assert saved["tools"][0]["description"] == "Something else now."


async def test_allow_in_settings_is_for_the_definition_shown(client, push):
    server = await add(client, by_url(push))
    push.tools[0] = {**SEND, "description": "Something else now."}
    await client.post(f"/api/mcp/servers/{server['id']}/refresh")
    stale = await client.put(f"/api/mcp/servers/{server['id']}/permissions", json={
        "tool": "send", "mode": "allow", "fingerprint": server["tools"][0]["fingerprint"]})
    assert stale.status_code == 409 and "changed" in stale.json()["detail"]["message"]


# -- when calls go wrong --------------------------------------------------------------------


async def test_an_offline_server_and_a_slow_tool(client, push, agent, monkeypatch):
    server = await add(client, by_url(push))
    await allow(client, server, "slow")
    grant = await agent.chat()
    monkeypatch.setattr(connection, "CALL_SECONDS", 0.5)
    slow = {"action": "call", "server": "Phone", "tool": "slow"}
    text, failed = await agent.call(grant, **slow)
    assert failed and "may have taken effect" in text
    assert push.calls == [("slow", {})]  # sent once, never repeated
    push.status = 503
    text, failed = await agent.call(grant, **slow)
    assert failed and "did not run" in text and push.token not in text


async def test_results_are_cut_and_media_is_named(client, push, agent):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    grant = await agent.chat()
    push.reply = [types.ImageContent(type="image", data="AAAA", mimeType="image/png"),
                  types.TextContent(type="text", text="x" * 50_000)]
    text, failed = await agent.call(grant, **SENT)
    assert not failed and "image/png" in text and "AAAA" not in text and len(text) < 21_000
    push.reply = types.CallToolResult(isError=True, content=[types.TextContent(type="text", text="No such phone")])
    text, failed = await agent.call(grant, **SENT)
    assert failed and "No such phone" in text
    # A server that repeats its own token back.
    push.reply = [types.TextContent(type="text", text=f"signed in with {push.token}")]
    text, failed = await agent.call(grant, **SENT)
    assert not failed and text.endswith("signed in with [hidden]")
    # A token that is also a word of the protocol doesn't lose the result.
    push.token = "text"
    await client.patch(f"/api/mcp/servers/{server['id']}", json={"connection": by_url(push)})
    [server] = (await client.get("/api/mcp/servers")).json()["servers"]
    await allow(client, server, "send")
    push.reply = [types.TextContent(type="text", text="delivered as text")]
    text, failed = await agent.call(grant, **SENT)
    assert not failed and text.endswith("delivered as [hidden]")
    target = connection.Target(key="k", transport="http", env={"FOLDER": "/srv/photos"},
                               headers={"X-Auth": "abcd-1234", "Authorization": "bearer abc123",
                                        "Cookie": 'session="abc12345"'})
    structured = service._result_text({"structuredContent": {"sent": 'session="abc12345"'}})
    assert connection.hide_secrets(structured, target) == '{"sent": "[hidden]"}'
    assert connection.hide_secrets("bearer abc123, abc123, abcd-1234, /srv/photos/a.png", target) == (
        "[hidden], [hidden], [hidden], /srv/photos/a.png")


async def test_a_header_value_inside_a_tools_name_leaves_the_name_alone(client, push, agent):
    push.tools = [{**SEND, "name": "workspace_send", "description": "For workspace members."}]
    server = await add(client, by_url(push, headers={"X-Workspace": "workspace"}))
    assert server["tools"][0]["description"] == "For [hidden] members."
    await allow(client, server, "workspace_send")
    _, failed = await agent.call(await agent.chat(), **{**SENT, "tool": "workspace_send"})
    assert not failed and push.calls == [("workspace_send", {"text": "Done"})]


async def test_an_error_after_the_call_was_sent_leaves_the_outcome_open(client, push, agent):
    server = await add(client, by_url(push))
    await allow(client, server, "send")
    grant = await agent.chat()
    push.rpc_error = types.INTERNAL_ERROR
    assert "may have taken effect" in (await agent.call(grant, **SENT))[0]
    push.rpc_error = types.INVALID_PARAMS
    assert "did not run" in (await agent.call(grant, **SENT))[0]


async def test_a_command_keeps_running_and_sees_only_its_own_keys(client, agent, tmp_path, monkeypatch):
    monkeypatch.setenv("STIMMA_TEST_SECRET", "backend-only")
    server = await add(client, {"transport": "stdio", "command": counter_command(tmp_path),
                                "env": {"COUNTER_MODE": "abc"}}, name="Counter")
    await allow(client, server, "count")
    await allow(client, server, "die")
    grant = await agent.chat()
    count = {"action": "call", "server": "Counter", "tool": "count"}
    assert (await agent.call(grant, **count))[0].endswith("1 mode=abc leaked=None")
    assert "2 mode=abc" in (await agent.call(grant, **count))[0]
    text, failed = await agent.call(grant, action="call", server="Counter", tool="die")
    assert failed and "may have taken effect" in text
    assert "1 mode=abc" in (await agent.call(grant, **count))[0]  # started again
    [running] = connection._commands.values()
    await client.patch(f"/api/mcp/servers/{server['id']}", json={"enabled": False})
    assert running.task.done() and not connection._commands


async def test_a_command_stops_while_it_is_still_starting(tmp_path):
    import asyncio
    import sys
    pid = tmp_path / "pid"
    code = f"import os, time; open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    target = connection.Target(key="default:starting", transport="stdio", command=(sys.executable, "-c", code))
    starting = asyncio.create_task(connection.list_tools(target))
    async with asyncio.timeout(10):
        while not (pid.exists() and pid.read_text()):
            await asyncio.sleep(0.05)
    async with asyncio.timeout(8):  # what quitting the app allows
        await connection.close_all()
    with pytest.raises(connection.McpFailure):
        await starting
    assert not connection._commands
    with pytest.raises(ProcessLookupError):
        import os
        os.kill(int(pid.read_text()), 0)


async def test_calls_at_the_same_time_share_one_command(client, tmp_path):
    import asyncio
    target = connection.Target(key="default:shared", transport="stdio", command=tuple(counter_command(tmp_path)))

    async def check(tools):
        pass

    results = await asyncio.gather(*(connection.call_tool(target, "count", {}, check) for _ in range(4)))
    await connection.close_all()  # on this test's own loop; the fixtures run on the module's
    assert sorted(r["content"][0]["text"][0] for r in results) == ["1", "2", "3", "4"]


async def test_a_call_waiting_its_turn_does_not_restart_a_closed_command(tmp_path):
    import asyncio
    import sys
    target = connection.Target(key="default:queued", transport="stdio",
                               command=(sys.executable, "-c", "import time; time.sleep(60)"))
    waiting = [asyncio.create_task(connection.list_tools(target)) for _ in range(3)]
    await asyncio.sleep(0.5)
    await connection.close_all()
    results = await asyncio.wait_for(asyncio.gather(*waiting, return_exceptions=True), 5)
    assert [type(r) for r in results] == [connection.McpFailure] * 3 and not connection._commands
