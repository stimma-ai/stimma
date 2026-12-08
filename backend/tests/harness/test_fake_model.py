"""The scripted fake model server speaks each wire format, misbehaves on cue and records requests."""
from __future__ import annotations

import json
import socket
import threading
import time

import httpx
import pytest

from agent_runtime.testing.fake_model import FakeModelServer, Reply, ToolCall, has_tools, new_canary

ANTHROPIC_HEADERS = {"x-api-key": "fake", "anthropic-version": "2023-06-01"}
TOOL = {"name": "lookup", "description": "Look something up.",
        "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}}}
CHAT_TOOL = {"type": "function", "function": {"name": "lookup", "parameters": TOOL["input_schema"]}}
RESPONSES_TOOL = {"type": "function", "name": "lookup", "parameters": TOOL["input_schema"]}


@pytest.fixture
def fake():
    with FakeModelServer() as server:
        yield server


def sse_events(response: httpx.Response) -> list[tuple[str | None, object]]:
    events, event = [], None
    for line in response.iter_lines():
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            data = line[6:]
            events.append((event, data if data == "[DONE]" else json.loads(data)))
            event = None
    return events


def anthropic(fake, *, stream: bool, **body):
    payload = {"model": "claude-test", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}],
               "tools": [TOOL], "stream": stream, **body}
    return httpx.post(f"{fake.base_url}/v1/messages?beta=true", json=payload, headers=ANTHROPIC_HEADERS, timeout=10)


def assemble_anthropic(events) -> dict:
    blocks: dict[int, dict] = {}
    stop = None
    for _, data in events:
        kind = data["type"]
        if kind == "content_block_start":
            blocks[data["index"]] = {**data["content_block"], "_json": ""}
        elif kind == "content_block_delta":
            delta = data["delta"]
            block = blocks[data["index"]]
            if delta["type"] == "text_delta":
                block["text"] += delta["text"]
            elif delta["type"] == "thinking_delta":
                block["thinking"] += delta["thinking"]
            elif delta["type"] == "input_json_delta":
                block["_json"] += delta["partial_json"]
        elif kind == "message_delta":
            stop = data["delta"]["stop_reason"]
    return {"blocks": [blocks[i] for i in sorted(blocks)], "stop": stop,
            "ended": events[-1][1]["type"] == "message_stop" if events else False}


# -- Anthropic Messages -------------------------------------------------------


def test_anthropic_stream_text_thinking_and_tool_use(fake):
    fake.script(Reply(text="Let me look.", thinking="planning", tool_calls=[ToolCall("lookup", {"q": "cats"})]))
    with httpx.stream("POST", f"{fake.base_url}/v1/messages", headers=ANTHROPIC_HEADERS, timeout=10,
                      json={"model": "claude-test", "max_tokens": 50, "stream": True, "tools": [TOOL],
                            "messages": [{"role": "user", "content": "hi"}]}) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        events = sse_events(response)
    assert [e for e, _ in events][:1] == ["message_start"]
    message = assemble_anthropic(events)
    assert message["ended"] and message["stop"] == "tool_use"
    kinds = [b["type"] for b in message["blocks"]]
    assert kinds == ["thinking", "text", "tool_use"]
    assert message["blocks"][0]["thinking"] == "planning"
    assert message["blocks"][1]["text"] == "Let me look."
    assert json.loads(message["blocks"][2]["_json"]) == {"q": "cats"}
    assert message["blocks"][2]["id"].startswith("toolu_")


def test_anthropic_non_stream_and_count_tokens(fake):
    fake.script(Reply(text="hello"))
    body = anthropic(fake, stream=False).json()
    assert body["stop_reason"] == "end_turn" and body["content"] == [{"type": "text", "text": "hello"}]
    assert body["usage"]["input_tokens"] > 0
    counted = httpx.post(f"{fake.base_url}/v1/messages/count_tokens", headers=ANTHROPIC_HEADERS,
                         json={"model": "m", "messages": [{"role": "user", "content": "hi"}]}).json()
    assert counted["input_tokens"] > 0
    assert [r.api for r in fake.requests] == ["anthropic", "count_tokens"]
    assert not fake.requests[1].main


def test_anthropic_faults(fake):
    fake.script(
        Reply(text="ignored", fault="empty"),
        Reply(text="calling", tool_calls=[ToolCall("lookup", {"q": "x"})], fault="torn"),
        Reply(text="a long sentence that gets cut", tool_calls=[ToolCall("lookup", {"q": "y"})], fault="truncated"),
        Reply(fault="error", status=429, error_type="rate_limit_error", error_message="slow down"),
    )
    with httpx.stream("POST", f"{fake.base_url}/v1/messages", headers=ANTHROPIC_HEADERS, timeout=10,
                      json={"model": "m", "max_tokens": 5, "stream": True, "messages": []}) as response:
        empty = assemble_anthropic(sse_events(response))
    assert empty["blocks"] == [] and empty["stop"] == "end_turn"

    torn = anthropic(fake, stream=False).json()
    assert [b["type"] for b in torn["content"]] == ["text"]
    assert '<tool_call>{"name": "lookup", "arguments": {"q": "x"}}</tool_call>' in torn["content"][0]["text"]
    assert torn["stop_reason"] == "end_turn"

    with httpx.stream("POST", f"{fake.base_url}/v1/messages", headers=ANTHROPIC_HEADERS, timeout=10,
                      json={"model": "m", "max_tokens": 5, "stream": True, "messages": []}) as response:
        cut = assemble_anthropic(sse_events(response))
    assert cut["stop"] == "max_tokens"
    assert cut["blocks"][0]["text"] == "a long sentence that gets cut"[:14]
    with pytest.raises(json.JSONDecodeError):
        json.loads(cut["blocks"][1]["_json"])

    error = anthropic(fake, stream=False)
    assert error.status_code == 429
    assert error.json() == {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}


def test_anthropic_drop_ends_the_stream_without_a_stop(fake):
    fake.script(Reply(text="this reply is long enough to drop", fault="drop"))
    with httpx.stream("POST", f"{fake.base_url}/v1/messages", headers=ANTHROPIC_HEADERS, timeout=10,
                      json={"model": "m", "max_tokens": 5, "stream": True, "messages": []}) as response:
        try:
            events = sse_events(response)
        except httpx.HTTPError:
            events = []
    assert all(data.get("type") not in ("message_delta", "message_stop") for _, data in events)


# -- OpenAI Chat Completions --------------------------------------------------


def chat(fake, *, stream: bool, **body):
    payload = {"model": "local-model", "messages": [{"role": "user", "content": "hi"}], "tools": [CHAT_TOOL],
               "stream": stream, **body}
    return payload


def test_chat_stream_tool_calls_reasoning_and_usage(fake):
    fake.script(Reply(text="ok", thinking="hmm", tool_calls=[ToolCall("lookup", {"q": "a"}), ToolCall("lookup", {"q": "b"})]))
    payload = chat(fake, stream=True, stream_options={"include_usage": True})
    with httpx.stream("POST", f"{fake.openai_base_url}/chat/completions", json=payload, timeout=10) as response:
        events = [data for _, data in sse_events(response)]
    assert events[-1] == "[DONE]"
    chunks = events[:-1]
    content = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])
    reasoning = "".join(c["choices"][0]["delta"].get("reasoning_content") or "" for c in chunks if c["choices"])
    calls: dict[int, dict] = {}
    for c in chunks:
        for tc in (c["choices"][0]["delta"].get("tool_calls") or []) if c["choices"] else []:
            entry = calls.setdefault(tc["index"], {"id": None, "name": None, "arguments": ""})
            entry["id"] = tc.get("id") or entry["id"]
            entry["name"] = (tc.get("function") or {}).get("name") or entry["name"]
            entry["arguments"] += (tc.get("function") or {}).get("arguments") or ""
    assert content == "ok" and reasoning == "hmm"
    assert [json.loads(calls[i]["arguments"]) for i in sorted(calls)] == [{"q": "a"}, {"q": "b"}]
    assert all(calls[i]["id"].startswith("call_") for i in calls)
    finishes = [c["choices"][0]["finish_reason"] for c in chunks if c["choices"] and c["choices"][0]["finish_reason"]]
    assert finishes == ["tool_calls"]
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"]["total_tokens"] > 0


def test_chat_bad_args_and_truncation(fake):
    fake.script(Reply(tool_calls=[ToolCall("lookup", {"q": "a"})], fault="bad_args"),
                Reply(text="cut me off here", fault="truncated"))
    first = httpx.post(f"{fake.openai_base_url}/chat/completions", json=chat(fake, stream=False)).json()
    arguments = first["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    assert isinstance(json.loads(arguments), str), "arguments arrive as a JSON-encoded string"
    assert json.loads(json.loads(arguments)) == {"q": "a"}
    second = httpx.post(f"{fake.openai_base_url}/chat/completions", json=chat(fake, stream=False)).json()
    assert second["choices"][0]["finish_reason"] == "length"
    assert second["choices"][0]["message"]["content"] == "cut me off here"[:7]


# -- OpenAI Responses ---------------------------------------------------------


def test_responses_stream_function_call(fake):
    fake.script(Reply(text="calling", thinking="why", tool_calls=[ToolCall("lookup", {"q": "z"}, id="call_1")]))
    payload = {"model": "gpt-test", "input": [{"role": "user", "content": "hi"}], "tools": [RESPONSES_TOOL],
               "stream": True}
    with httpx.stream("POST", f"{fake.openai_base_url}/responses", json=payload, timeout=10) as response:
        events = sse_events(response)
    names = [e for e, _ in events]
    assert names[0] == "response.created" and names[-1] == "response.completed"
    assert [d["sequence_number"] for _, d in events] == list(range(len(events)))
    text = "".join(d["delta"] for e, d in events if e == "response.output_text.delta")
    arguments = "".join(d["delta"] for e, d in events if e == "response.function_call_arguments.delta")
    assert text == "calling" and json.loads(arguments) == {"q": "z"}
    final = events[-1][1]["response"]
    assert [o["type"] for o in final["output"]] == ["reasoning", "message", "function_call"]
    assert final["output"][2]["call_id"] == "call_1"


def test_responses_truncated_is_incomplete(fake):
    fake.script(Reply(text="half of this", fault="truncated"))
    body = httpx.post(f"{fake.openai_base_url}/responses",
                      json={"model": "gpt", "input": "hi", "stream": False}).json()
    assert body["status"] == "incomplete"
    assert body["incomplete_details"] == {"reason": "max_output_tokens"}


# -- Scripting, recording, waiting --------------------------------------------


def test_records_requests_tools_results_and_redacts_keys(fake):
    canary = new_canary()
    fake.script(lambda request: Reply(text=f"saw {len(request.tool_results())} results"))
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "lookup", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "text", "text": "found"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}]},
            {"type": "text", "text": f"and {canary}"}]},
    ]
    body = anthropic(fake, stream=False, messages=messages, system=[{"type": "text", "text": "be brief"}]).json()
    assert body["content"][0]["text"] == "saw 1 results"
    request = fake.requests[0]
    assert request.tool_names() == ["lookup"]
    assert request.tool_results() == [{"id": "t1", "text": "found", "images": 1, "is_error": False}]
    assert request.user_texts() == ["first", f"and {canary}"]
    assert request.system_text() == "be brief"
    assert request.headers["x-api-key"] == "<redacted>"
    assert fake.find(canary) == [request]


def test_main_filter_routes_side_calls_and_exhaustion_is_counted():
    with FakeModelServer(main_filter=has_tools, side_reply=Reply(text="side")) as fake:
        fake.script(Reply(text="main"))
        side = httpx.post(f"{fake.base_url}/v1/messages", headers=ANTHROPIC_HEADERS,
                          json={"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "title?"}]}).json()
        main = anthropic(fake, stream=False).json()
        extra = anthropic(fake, stream=False).json()
        assert side["content"][0]["text"] == "side"
        assert main["content"][0]["text"] == "main"
        assert "no more scripted turns" in extra["content"][0]["text"]
        assert fake.exhausted == 1
        assert [r.main for r in fake.requests] == [False, True, True]


def test_models_in_either_shape(fake):
    anthropic_models = httpx.get(f"{fake.base_url}/v1/models", headers=ANTHROPIC_HEADERS).json()
    openai_models = httpx.get(f"{fake.openai_base_url}/models").json()
    assert anthropic_models["data"][0] == {"type": "model", "id": "fake-model", "display_name": "fake-model",
                                           "created_at": "2026-01-01T00:00:00Z"}
    assert openai_models["object"] == "list" and openai_models["data"][0]["id"] == "fake-model"


def test_hold_waits_and_notices_a_client_that_hangs_up(fake):
    hold = threading.Event()
    fake.script(Reply(text="late", hold=hold))
    sock = socket.create_connection(("127.0.0.1", fake.port))
    body = json.dumps({"model": "m", "max_tokens": 5, "stream": True, "messages": []}).encode()
    sock.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                 + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
    assert fake.wait_for_main(1, timeout=5)
    time.sleep(0.2)
    sock.close()
    assert fake.wait_for(lambda f: f.requests[0].disconnected, timeout=5)

    fake.script(Reply(text="released", hold=hold, delay=0.1))
    timer = threading.Timer(0.3, hold.set)
    timer.start()
    started = time.monotonic()
    body = anthropic(fake, stream=False).json()
    assert body["content"][0]["text"] == "released" and time.monotonic() - started >= 0.25


def test_unknown_fault_is_rejected():
    with pytest.raises(ValueError):
        Reply(fault="melt")


# -- Stimma's own clients against the fake ------------------------------------


async def test_backend_clients_parse_the_fake(fake):
    import llm_http

    fake.script(
        Reply(text="anthropic says hi", tool_calls=[ToolCall("lookup", {"q": "1"})]),
        Reply(text="chat says hi", tool_calls=[ToolCall("lookup", {"q": "2"})]),
        Reply(text="responses says hi", tool_calls=[ToolCall("lookup", {"q": "3"})]),
    )
    messages = [{"role": "user", "content": "hi"}]
    tools = [CHAT_TOOL]
    a = await llm_http._acompletion_anthropic(model="claude-test", messages=messages, api_key="fake",
                                              api_base=fake.openai_base_url, tools=tools, max_tokens=100)
    c = await llm_http._acompletion_once(model="local-model", messages=messages, api_key="fake",
                                         api_base=fake.openai_base_url, tools=tools, max_tokens=100)
    r = await llm_http._acompletion_openai_responses(model="gpt-test", messages=messages, api_key="fake",
                                                     api_base=fake.openai_base_url, tools=tools, max_tokens=100)
    for response, text, q in ((a, "anthropic says hi", "1"), (c, "chat says hi", "2"), (r, "responses says hi", "3")):
        message = response.choices[0].message
        assert message.content == text
        assert message.tool_calls[0].function.name == "lookup"
        assert json.loads(message.tool_calls[0].function.arguments) == {"q": q}
    assert [req.api for req in fake.requests] == ["anthropic", "chat", "responses"]
    assert all(req.tool_names() == ["lookup"] for req in fake.requests)


# -- Gemini generateContent ----------------------------------------------------

GEMINI_TOOL = {"functionDeclarations": [{"name": "lookup", "description": "Look something up.",
                                         "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}]}


def gemini(fake, *, stream: bool = True, key: str = "fake", thoughts: bool = True, **body):
    method = "streamGenerateContent?alt=sse" if stream else "generateContent"
    payload = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}],
               "systemInstruction": {"parts": [{"text": "be brief"}]}, "tools": [GEMINI_TOOL],
               "generationConfig": {"thinkingConfig": {"includeThoughts": thoughts}}, **body}
    return httpx.post(f"{fake.base_url}/v1beta/models/gemini-test:{method}", json=payload,
                      headers={"x-goog-api-key": key}, timeout=10)


def gemini_chunks(response: httpx.Response) -> list[dict]:
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def gemini_parts(chunks: list[dict]) -> list[dict]:
    return [p for c in chunks for p in c["candidates"][0]["content"]["parts"]]


def test_gemini_stream_text_thoughts_and_function_calls(fake):
    fake.script(Reply(text="Let me look it up.", thinking="planning",
                      tool_calls=[ToolCall("lookup", {"q": "cats"}), ToolCall("lookup", {"q": "dogs"})]))
    response = gemini(fake)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    chunks = gemini_chunks(response)
    parts = gemini_parts(chunks)
    assert "".join(p["text"] for p in parts if p.get("thought")) == "planning"
    assert "".join(p.get("text", "") for p in parts if not p.get("thought")) == "Let me look it up."
    calls = [p for p in parts if "functionCall" in p]
    # Whole calls, both in one chunk, each with a signature; the turn's first part has one too.
    assert [c["functionCall"]["args"] for c in calls] == [{"q": "cats"}, {"q": "dogs"}]
    # Gemini 3's parallel calls: the first call of the step carries the signature, the next doesn't.
    assert calls[0]["thoughtSignature"] and "thoughtSignature" not in calls[1] and parts[0]["thoughtSignature"]
    assert sum(1 for c in chunks if any("functionCall" in p for p in c["candidates"][0]["content"]["parts"])) == 1
    assert chunks[-1]["candidates"][0]["finishReason"] == "STOP"
    assert chunks[-1]["usageMetadata"]["thoughtsTokenCount"] > 0
    request = fake.requests[-1]
    assert request.api == "gemini" and request.main and request.stream and request.model == "gemini-test"
    assert request.tool_names() == ["lookup"] and request.system_text() == "be brief"
    assert request.user_texts() == ["hi"] and request.thinking() == {"includeThoughts": True}
    assert set(fake.signatures_issued) == {p["thoughtSignature"] for p in parts if "thoughtSignature" in p}


def test_gemini_thought_text_only_when_asked_and_not_streamed(fake):
    fake.script(Reply(text="done", thinking="secret plan"))
    body = gemini(fake, stream=False, thoughts=False).json()
    parts = body["candidates"][0]["content"]["parts"]
    assert [p["text"] for p in parts] == ["done"] and not any(p.get("thought") for p in parts)
    assert body["usageMetadata"]["thoughtsTokenCount"] > 0 and fake.requests[-1].stream is False


def test_gemini_history_function_results_and_signatures(fake):
    fake.script(Reply(text="ok"))
    history = [{"role": "user", "parts": [{"text": "find cats"}]},
               {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {"q": "c"}, "id": "c1"},
                                            "thoughtSignature": "c2ln"}]},
               {"role": "user", "parts": [{"functionResponse": {"name": "lookup", "id": "c1",
                                                                "response": {"output": "3 cats"}}}]}]
    gemini(fake, contents=history)
    request = fake.requests[-1]
    assert request.user_texts() == ["find cats"]
    assert request.tool_results() == [{"id": "c1", "name": "lookup", "text": "3 cats", "images": 0,
                                       "is_error": False}]
    assert request.signatures() == ["c2ln"]


def test_gemini_strict_signatures_need_the_calls_own_signature_back_on_it():
    with FakeModelServer(strict_signatures=True) as fake:
        fake.script(Reply(text="Looking.", tool_calls=[ToolCall("lookup", {"q": "x"})]), Reply(text="kept"))
        parts = gemini_parts(gemini_chunks(gemini(fake)))
        call = next(p for p in parts if "functionCall" in p)
        text_signature = parts[0]["thoughtSignature"]
        assert call["thoughtSignature"] != text_signature

        def history(model_parts):
            return [{"role": "user", "parts": [{"text": "x"}]}, {"role": "model", "parts": model_parts},
                    {"role": "user", "parts": [{"functionResponse": {"name": "lookup", "response": {}}}]}]

        bare_call = {"functionCall": call["functionCall"]}
        for dropped in ([bare_call], [{"text": "Looking.", "thoughtSignature": text_signature}, bare_call]):
            response = gemini(fake, contents=history(dropped))
            assert response.status_code == 400 and response.json()["error"]["status"] == "INVALID_ARGUMENT"
        assert gemini(fake, contents=history([{"text": "Looking."}, call])).status_code == 200


@pytest.mark.parametrize("fault,check", [
    ("truncated", lambda chunks: chunks[-1]["candidates"][0]["finishReason"] == "MAX_TOKENS"),
    ("bad_args", lambda chunks: isinstance(next(p for p in gemini_parts(chunks)
                                                if "functionCall" in p)["functionCall"]["args"], str)),
    ("torn", lambda chunks: "<tool_call>" in "".join(p.get("text", "") for p in gemini_parts(chunks))),
    ("empty", lambda chunks: not "".join(p.get("text", "") for p in gemini_parts(chunks))),
])
def test_gemini_faults(fake, fault, check):
    fake.script(Reply(text="some words here to cut", tool_calls=[ToolCall("lookup", {"q": "x"})], fault=fault))
    chunks = gemini_chunks(gemini(fake))
    assert check(chunks), chunks


def test_gemini_error_with_retry_info_and_a_dropped_stream(fake):
    fake.script(Reply(fault="error", status=429, error_message="quota", retry_after=2),
                Reply(text="a long reply that is cut off", fault="drop"))
    response = gemini(fake)
    assert response.status_code == 429 and response.headers["retry-after"] == "2"
    error = response.json()["error"]
    assert error["status"] == "RESOURCE_EXHAUSTED"
    assert error["details"] == [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "2s"}]
    chunks = gemini_chunks(gemini(fake))
    assert len(chunks) == 1 and "finishReason" not in chunks[0]["candidates"][0]


def test_gemini_models_and_count_tokens(fake):
    listed = httpx.get(f"{fake.base_url}/v1beta/models", headers={"x-goog-api-key": "k"}).json()
    assert listed["models"][0]["name"] == "models/fake-model"
    one = httpx.get(f"{fake.base_url}/v1beta/models/fake-model?key=k")
    assert one.status_code == 200 and one.json()["baseModelId"] == "fake-model"
    counted = httpx.post(f"{fake.base_url}/v1beta/models/fake-model:countTokens", json={"contents": []})
    assert counted.json()["totalTokens"] >= 1 and not fake.model_requests()


def test_auth_evidence_never_keeps_the_credential():
    with FakeModelServer(key="dummy") as fake:
        fake.script(Reply(text="a"), Reply(text="b"), Reply(text="c"))
        gemini(fake, key="dummy")
        httpx.post(f"{fake.base_url}/v1beta/models/m:generateContent?key=real-looking-key", json={"contents": []})
        anthropic(fake, stream=False)  # x-api-key "fake": not the declared key
        ok, by_query, other = fake.requests
        assert ok.auth_ok is True and not ok.auth_foreign and ok.headers["x-goog-api-key"] == "<redacted>"
        assert by_query.auth_foreign and "real-looking-key" not in by_query.path
        assert other.auth_foreign and fake.foreign() == [by_query, other]
        assert all("real-looking-key" not in r.path + json.dumps(r.headers) for r in fake.requests)


def test_offers_tools_finds_mcp_tools_under_any_client_name():
    from agent_runtime.testing.fake_model import offers_tools

    with FakeModelServer(main_filter=offers_tools("run_code")) as fake:
        fake.script(Reply(text="main"))
        own = {"functionDeclarations": [{"name": "run_command"}, {"name": "view_file"}]}
        gemini(fake, tools=[own])  # agy's own tools only: a side call
        gemini(fake, tools=[own, {"functionDeclarations": [{"name": "mcp_stimma_run_code"}]}])
        assert [r.main for r in fake.requests] == [False, True]
