"""A scripted fake model server for harness and driver tests.

It speaks four wire formats, streaming or not:

- Anthropic Messages: ``POST /v1/messages`` (SSE with ``tool_use`` blocks),
  ``POST /v1/messages/count_tokens``
- OpenAI Chat Completions: ``POST /v1/chat/completions`` (``tool_calls`` deltas)
- OpenAI Responses: ``POST /v1/responses`` (``function_call`` output items)
- Gemini: ``POST /v1beta/models/<model>:streamGenerateContent?alt=sse``
  (``functionCall`` parts, thought parts and thought signatures),
  ``:generateContent``, ``:countTokens``

plus ``GET /v1/models`` in either OpenAI vendor's shape and
``GET /v1beta/models[/<model>]`` in Google's. The same :class:`Reply` script
drives every dialect.

Each request records whether it carried the dummy key the test declared
(``FakeModelServer(key=...)``): ``auth_ok`` when it did, ``auth_foreign`` when
it carried any other credential (compared, never stored), which is the proof a
real client never used a real login.

A test scripts the model's turns as a queue of :class:`Reply` objects (or
callables that build one from the request), points a real client or vendor
binary at :attr:`FakeModelServer.base_url`, and asserts on what was recorded:
the tools each request offered, the tool results it carried back, and that
planted canaries never reached the model.

Replies can misbehave on purpose (``fault``): an empty turn, a tool call
written as plain text, arguments that aren't a JSON object, a reply cut off
at the output limit, an HTTP error, or a stream dropped halfway. A reply can
also wait (``delay`` or ``hold``) so a test can interrupt a request in flight;
the server notes when the client hung up on it.

The server runs on its own threads, so it answers while the test's event loop
is busy driving the client::

    with FakeModelServer() as fake:
        fake.script(Reply(tool_calls=[ToolCall("lookup", {"q": "x"})]),
                    Reply(text="done"))
        ...  # run the client against fake.base_url
        assert fake.main_requests()[0].tool_names() == ["lookup"]
"""
from __future__ import annotations

import base64
import itertools
import json
import select
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterator, Optional, Union

FAULTS = frozenset({"empty", "torn", "bad_args", "truncated", "error", "drop"})
_SECRET_HEADERS = {"authorization", "x-api-key", "x-goog-api-key", "cookie", "proxy-authorization"}
MODEL_APIS = ("anthropic", "chat", "responses", "gemini")
# A Google error's status name per HTTP status.
_GOOGLE_STATUS = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
                  429: "RESOURCE_EXHAUSTED", 500: "INTERNAL", 503: "UNAVAILABLE", 504: "DEADLINE_EXCEEDED"}


@dataclass
class ToolCall:
    """A tool call the fake model makes.

    ``arguments`` is a dict for a well-formed call; a string is sent verbatim,
    so a test can send arguments that aren't valid JSON. ``extra_content`` is
    sent with a Chat Completions call as is (what Gemini's OpenAI-compatible
    endpoint uses for thought signatures).
    """

    name: str
    arguments: Union[dict, str] = field(default_factory=dict)
    id: Optional[str] = None
    extra_content: Optional[dict] = None

    def raw_arguments(self) -> str:
        return self.arguments if isinstance(self.arguments, str) else json.dumps(self.arguments)


@dataclass
class Reply:
    """One scripted model response.

    fault:
      - ``empty``: no text and no tool call, a normal stop.
      - ``torn``: each tool call is written into the text as
        ``<tool_call>{"name": ..., "arguments": ...}</tool_call>`` instead of
        a native call (what some local servers return when their parser fails).
      - ``bad_args``: native tool calls whose arguments are a JSON-encoded
        string instead of an object.
      - ``truncated``: stops at the output limit; text and arguments are cut
        in half.
      - ``error``: an HTTP error (``status``, vendor-shaped ``error_message``).
      - ``drop``: the stream starts, then the connection closes without a stop
        (a request that isn't streamed gets no answer at all).

    ``retry_after`` (seconds) goes with an ``error``: a ``retry-after`` header,
    and on Gemini a ``RetryInfo`` detail.
    """

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    thinking: str = ""
    fault: Optional[str] = None
    status: int = 500
    error_type: str = "api_error"
    error_message: str = "The fake model failed on purpose."
    delay: float = 0.0
    hold: Optional[threading.Event] = None
    hold_timeout: float = 120.0
    chunk_delay: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    retry_after: Optional[float] = None
    headers: dict = field(default_factory=dict)  # extra response headers (a 429's reset time, say)

    def __post_init__(self) -> None:
        if self.fault is not None and self.fault not in FAULTS:
            raise ValueError(f"unknown fault {self.fault!r}; expected one of {sorted(FAULTS)}")


Responder = Callable[["RecordedRequest"], Reply]
ScriptItem = Union[Reply, Responder]


@dataclass
class RecordedRequest:
    """One request the fake received."""

    index: int
    method: str
    path: str
    api: str  # "anthropic", "chat", "responses", "gemini", "count_tokens", "models", "other"
    headers: dict[str, str]
    body: Any
    raw: str
    main: bool = False
    disconnected: bool = False
    reply: Optional[Reply] = None
    received_at: float = field(default_factory=time.monotonic)
    # Whether the request carried the declared dummy key (None: it carried no credential at all), and
    # whether it carried any other credential. Never the credential itself.
    auth_ok: Optional[bool] = None
    auth_foreign: bool = False

    @property
    def stream(self) -> bool:
        if self.api == "gemini":
            return ":streamGenerateContent" in self.path
        return isinstance(self.body, dict) and bool(self.body.get("stream"))

    @property
    def model(self) -> Optional[str]:
        if self.api == "gemini":
            name = self.path.split("?", 1)[0].rsplit("/", 1)[-1]
            return name.split(":", 1)[0] or None
        return self.body.get("model") if isinstance(self.body, dict) else None

    def tool_names(self) -> list[str]:
        """Names of the tools this request offered the model."""
        if not isinstance(self.body, dict):
            return []
        names = []
        for tool in self.body.get("tools") or []:
            if not isinstance(tool, dict):
                continue
            for declaration in tool.get("functionDeclarations") or tool.get("function_declarations") or []:
                if isinstance(declaration, dict) and declaration.get("name"):
                    names.append(declaration["name"])
            name = tool.get("name") or (tool.get("function") or {}).get("name")
            if name:
                names.append(name)
        return names

    def thinking(self) -> Optional[dict]:
        """Gemini's ``generationConfig.thinkingConfig`` as sent, if any."""
        if not isinstance(self.body, dict):
            return None
        config = self.body.get("generationConfig") or self.body.get("generation_config") or {}
        value = config.get("thinkingConfig") or config.get("thinking_config") if isinstance(config, dict) else None
        return value if isinstance(value, dict) else None

    def signatures(self) -> list[str]:
        """Every Gemini thought signature this request carried back in its history, oldest first."""
        out = []
        for content in self._gemini_contents():
            for part in content.get("parts") or []:
                if isinstance(part, dict):
                    signature = part.get("thoughtSignature") or part.get("thought_signature")
                    if signature:
                        out.append(signature)
        return out

    def _gemini_contents(self) -> list[dict]:
        if self.api != "gemini" or not isinstance(self.body, dict):
            return []
        return [c for c in self.body.get("contents") or [] if isinstance(c, dict)]

    def system_text(self) -> str:
        """The system prompt as text (Anthropic ``system``, a chat system message, or ``instructions``)."""
        if not isinstance(self.body, dict):
            return ""
        parts: list[str] = []
        system = self.body.get("system")
        if isinstance(system, str):
            parts.append(system)
        elif isinstance(system, list):
            parts += [b.get("text", "") for b in system if isinstance(b, dict)]
        if isinstance(self.body.get("instructions"), str):
            parts.append(self.body["instructions"])
        instruction = self.body.get("systemInstruction") or self.body.get("system_instruction")
        if isinstance(instruction, dict):
            parts += [p.get("text", "") for p in instruction.get("parts") or [] if isinstance(p, dict)]
        elif isinstance(instruction, str):
            parts.append(instruction)
        for message in self.body.get("messages") or []:
            if isinstance(message, dict) and message.get("role") in ("system", "developer"):
                parts.append(_content_text(message.get("content")))
        return "\n".join(parts)

    def messages(self) -> list[dict]:
        if not isinstance(self.body, dict):
            return []
        if self.api == "gemini":
            return self._gemini_contents()
        items = self.body.get("messages")
        if items is None and isinstance(self.body.get("input"), list):
            items = self.body["input"]
        return [m for m in items or [] if isinstance(m, dict)]

    def user_texts(self) -> list[str]:
        """The text of every user message, oldest first (tool results excluded)."""
        out = []
        for message in self.messages():
            if message.get("role") != "user":
                continue
            if self.api == "gemini":
                text = "\n".join(p["text"] for p in message.get("parts") or []
                                 if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought"))
                if text:
                    out.append(text)
                continue
            text = _content_text(message.get("content"), skip_tool_results=True)
            if text:
                out.append(text)
        return out

    def tool_results(self) -> list[dict]:
        """Every tool result carried in this request: ``{"id", "text", "images", "is_error"}``."""
        out = []
        for message in self.messages():
            for part in message.get("parts") or [] if self.api == "gemini" else []:
                result = part.get("functionResponse") or part.get("function_response") if isinstance(part, dict) else None
                if isinstance(result, dict):
                    response = result.get("response")
                    # Gemini's convention: {"output": ...} for a result, {"error": ...} for a failure.
                    inner = response.get("output", response.get("error")) if isinstance(response, dict) else None
                    if isinstance(response, dict) and len(response) == 1 and isinstance(inner, str):
                        text = inner
                    else:
                        text = response if isinstance(response, str) else json.dumps(response)
                    out.append({"id": result.get("id"), "name": result.get("name"), "text": text,
                                "images": len(result.get("parts") or []),
                                "is_error": isinstance(response, dict) and "error" in response})
            if message.get("role") == "tool":
                out.append({"id": message.get("tool_call_id"), "text": _content_text(message.get("content")),
                            "images": _count_images(message.get("content")), "is_error": False})
            if message.get("type") == "function_call_output":
                output = message.get("output")
                out.append({"id": message.get("call_id"), "text": _content_text(output),
                            "images": _count_images(output), "is_error": False})
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        out.append({"id": block.get("tool_use_id"), "text": _content_text(block.get("content")),
                                    "images": _count_images(block.get("content")),
                                    "is_error": bool(block.get("is_error"))})
        return out

    def contains(self, needle: str) -> bool:
        """True when ``needle`` appears anywhere in the request body."""
        return needle in self.raw


def _content_text(content: Any, *, skip_tool_results: bool = False) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    parts = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "tool_result":
            if not skip_tool_results:
                parts.append(_content_text(block.get("content")))
        elif kind in ("text", "input_text", "output_text"):
            parts.append(block.get("text", ""))
    return "\n".join(p for p in parts if p)


def _credentials(headers: Any, path: str) -> list[str]:
    """Every credential a request carries (bearer token, API key header, ``key=`` query, cookie)."""
    found = []
    for name in ("x-api-key", "x-goog-api-key"):
        if headers.get(name):
            found.append(headers[name])
    auth = headers.get("authorization") or ""
    if auth:
        found.append(auth.split(" ", 1)[1].strip() if " " in auth else auth)
    if headers.get("cookie"):
        found.append("cookie:" + headers["cookie"])
    query = path.split("?", 1)[1] if "?" in path else ""
    for pair in query.split("&"):
        if pair.startswith("key="):
            found.append(pair[4:])
    return found


def _redact_query(path: str) -> str:
    if "?" not in path:
        return path
    base, query = path.split("?", 1)
    kept = ["key=<redacted>" if p.startswith("key=") else p for p in query.split("&")]
    return base + "?" + "&".join(kept)


def _count_images(content: Any) -> int:
    if not isinstance(content, list):
        return 0
    return sum(1 for b in content if isinstance(b, dict) and b.get("type") in ("image", "image_url", "input_image"))


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class _Gone(Exception):
    """The client closed the connection."""


class FakeModelServer:
    """A scripted model on ``127.0.0.1`` and a free port.

    ``main_filter`` decides which requests consume the script; the others (a
    harness's side calls such as titles or quota probes) get ``side_reply``.
    By default every model request is a main request.
    """

    def __init__(
        self,
        *,
        main_filter: Optional[Callable[[RecordedRequest], bool]] = None,
        side_reply: ScriptItem = Reply(text="ok"),
        exhausted_reply: ScriptItem = Reply(text="The fake model has no more scripted turns."),
        models: tuple[str, ...] = ("fake-model",),
        key: Optional[str] = None,
        strict_signatures: bool = False,
    ) -> None:
        self.main_filter = main_filter
        self.key = key
        # Gemini: a model turn in the history with a function call but no thought signature is a 400, as the
        # real API answers for function calling with thinking.
        self.strict_signatures = strict_signatures
        self.signatures_issued: list[str] = []
        self.side_reply = side_reply
        self.exhausted_reply = exhausted_reply
        self.models = models
        self.requests: list[RecordedRequest] = []
        self.exhausted = 0
        self._script: list[ScriptItem] = []
        self._cond = threading.Condition()
        self._ids = itertools.count(1)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle ---------------------------------------------------------

    def start(self, port: int = 0) -> "FakeModelServer":
        """Listen (on ``port``: start again where a stopped server was, to drop connections for a while)."""
        fake = self

        class Handler(_Handler):
            server_ref = fake

        self._httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="fake-model", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def __enter__(self) -> "FakeModelServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    @property
    def port(self) -> int:
        assert self._httpd is not None, "server not started"
        return self._httpd.server_address[1]

    @property
    def base_url(self) -> str:
        """Root URL (Anthropic clients append ``/v1/messages``)."""
        return f"http://127.0.0.1:{self.port}"

    @property
    def openai_base_url(self) -> str:
        """Base URL for OpenAI-style clients, which append ``/chat/completions`` or ``/responses``."""
        return f"{self.base_url}/v1"

    # -- scripting ---------------------------------------------------------

    def script(self, *items: ScriptItem) -> None:
        """Queue model turns for main requests, in order."""
        with self._cond:
            self._script.extend(items)

    def pending(self) -> int:
        with self._cond:
            return len(self._script)

    def clear_script(self) -> None:
        """Drop model turns still queued (a test that ended early leaves some)."""
        with self._cond:
            self._script.clear()

    def _next_reply(self, request: RecordedRequest) -> Reply:
        with self._cond:
            if request.main:
                if self._script:
                    item: ScriptItem = self._script.pop(0)
                else:
                    self.exhausted += 1
                    item = self.exhausted_reply
            else:
                item = self.side_reply
        return item(request) if callable(item) else item

    # -- recording ---------------------------------------------------------

    def _record(self, request: RecordedRequest) -> None:
        with self._cond:
            self.requests.append(request)
            self._cond.notify_all()

    def _changed(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def main_requests(self) -> list[RecordedRequest]:
        with self._cond:
            return [r for r in self.requests if r.main]

    def model_requests(self) -> list[RecordedRequest]:
        """Every model call (main and side), excluding token counts and model lists."""
        with self._cond:
            return [r for r in self.requests if r.api in MODEL_APIS]

    def foreign(self) -> list[RecordedRequest]:
        """Requests that carried a credential other than the declared key (a real login)."""
        with self._cond:
            return [r for r in self.requests if r.auth_foreign]

    def unknown(self) -> list[RecordedRequest]:
        """Requests to a path the fake doesn't serve."""
        with self._cond:
            return [r for r in self.requests if r.api == "other"]

    def wait_for(self, predicate: Callable[["FakeModelServer"], bool], timeout: float = 30.0) -> bool:
        """Block until ``predicate(self)`` holds (re-checked on every request or hang-up)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while not predicate(self):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(min(remaining, 0.5))
            return True

    def wait_for_main(self, count: int, timeout: float = 30.0) -> bool:
        return self.wait_for(lambda f: sum(1 for r in f.requests if r.main) >= count, timeout)

    def find(self, needle: str) -> list[RecordedRequest]:
        """Requests whose body contains ``needle`` (for canary checks)."""
        with self._cond:
            return [r for r in self.requests if needle in r.raw]

    def classify(self, request: RecordedRequest) -> bool:
        if request.api not in MODEL_APIS:
            return False
        return self.main_filter(request) if self.main_filter else True

    def next_id(self) -> int:
        return next(self._ids)


def has_tools(request: RecordedRequest) -> bool:
    """A ``main_filter`` for harnesses whose side calls offer no tools."""
    return bool(request.tool_names())


def offers_tools(*bare: str, server: str = "stimma") -> Callable[[RecordedRequest], bool]:
    """A ``main_filter`` for clients that offer their own tools on every request (real agy).

    Main when the request offers at least one of ``bare`` under any name a
    client gives an MCP tool (``x``, ``mcp__stimma__x``, ``mcp_stimma_x``,
    ``stimma__x``); every other request is a side call.
    """
    wanted = set(bare)

    def matches(request: RecordedRequest) -> bool:
        for name in request.tool_names():
            if name in wanted:
                return True
            for prefix in (f"mcp__{server}__", f"mcp_{server}_", f"{server}__", f"{server}_"):
                if name.startswith(prefix) and name[len(prefix):] in wanted:
                    return True
        return False

    return matches


# ---------------------------------------------------------------------------
# HTTP handling
# ---------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    server_ref: FakeModelServer
    protocol_version = "HTTP/1.0"

    def log_message(self, *args: Any) -> None:  # quiet
        pass

    # -- entry points --

    def do_GET(self) -> None:
        request = self._read(None)
        path = request.path.split("?", 1)[0].rstrip("/")
        google = (path.startswith(("/v1beta/", "/v1/models/")) or "x-goog-api-key" in self.headers
                  or "key=" in request.path.split("?", 1)[-1])
        if google and "/models" in path:
            request.api = "models"
            self.server_ref._record(request)
            models = [self._google_model(m) for m in self.server_ref.models]
            if path.endswith("/models"):
                self._json(200, {"models": models})
                return
            name = path.rsplit("/", 1)[-1]
            found = next((m for m in models if m["name"] == f"models/{name}"), None)
            if found:
                self._json(200, found)
            else:
                self._json(404, self._google_error(404, f"models/{name} is not found"))
            return
        if path.endswith("/models"):
            request.api = "models"
            self.server_ref._record(request)
            self._json(200, self._models_body())
            return
        self.server_ref._record(request)
        self._json(404, {"error": {"type": "not_found", "message": f"no route for GET {request.path}"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        request = self._read(raw)
        fake = self.server_ref
        path = request.path.split("?", 1)[0].rstrip("/")
        if path.endswith("/messages/count_tokens"):
            request.api = "count_tokens"
            fake._record(request)
            self._json(200, {"input_tokens": _approx_tokens(raw)})
            return
        if "/models/" in path and path.endswith(":countTokens"):
            request.api = "count_tokens"
            fake._record(request)
            self._json(200, {"totalTokens": _approx_tokens(raw)})
            return
        if "/models/" in path and (path.endswith(":streamGenerateContent") or path.endswith(":generateContent")):
            request.api = "gemini"
        elif path.endswith("/messages"):
            request.api = "anthropic"
        elif path.endswith("/chat/completions"):
            request.api = "chat"
        elif path.endswith("/responses"):
            request.api = "responses"
        else:
            fake._record(request)
            self._json(404, {"error": {"type": "not_found", "message": f"no route for POST {request.path}"}})
            return
        request.main = fake.classify(request)
        fake._record(request)
        reply = fake._next_reply(request)
        request.reply = reply
        try:
            self._wait(reply, request)
            if reply.fault == "error":
                self._error(request.api, reply)
                return
            if reply.fault == "drop" and not request.stream:
                # Nothing to start: the connection closes with no answer at all.
                self._drop()
                return
            if request.api == "gemini" and fake.strict_signatures and not self._signatures_kept(request):
                self._json(400, self._google_error(
                    400, "Function call is missing a thought_signature in functionCall parts."))
                return
            writer = {"anthropic": self._anthropic, "chat": self._chat, "responses": self._responses,
                      "gemini": self._gemini}[request.api]
            writer(request, reply)
        except (_Gone, BrokenPipeError, ConnectionResetError):
            request.disconnected = True
            fake._changed()

    # -- plumbing --

    def _read(self, raw: Optional[str]) -> RecordedRequest:
        plain = {k.lower(): v for k, v in self.headers.items()}
        headers = {k: ("<redacted>" if k in _SECRET_HEADERS else v) for k, v in plain.items()}
        body: Any = None
        if raw:
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = None
        credentials = _credentials(plain, self.path)
        key = self.server_ref.key
        auth_ok = None
        foreign = False
        if credentials:
            if key is None:
                auth_ok = True
            else:
                auth_ok = all(c == key for c in credentials)
                foreign = not auth_ok
        return RecordedRequest(index=len(self.server_ref.requests), method=self.command,
                               path=_redact_query(self.path), api="other", headers=headers, body=body,
                               raw=raw or "", auth_ok=auth_ok, auth_foreign=foreign)

    def _client_gone(self) -> bool:
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def _wait(self, reply: Reply, request: RecordedRequest) -> None:
        deadline = time.monotonic() + reply.delay
        while time.monotonic() < deadline:
            if self._client_gone():
                raise _Gone()
            time.sleep(0.05)
        if reply.hold is not None:
            hold_deadline = time.monotonic() + reply.hold_timeout
            while not reply.hold.wait(0.05):
                if self._client_gone():
                    raise _Gone()
                if time.monotonic() > hold_deadline:
                    break

    def _json(self, status: int, payload: Any, headers: Optional[dict] = None) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, str(value))
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _start_stream(self) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.end_headers()

    def _sse(self, payload: Any, event: Optional[str] = None, reply: Optional[Reply] = None) -> None:
        if reply is not None and reply.chunk_delay:
            time.sleep(reply.chunk_delay)
        chunk = (f"event: {event}\n" if event else "") + "data: " + (
            payload if isinstance(payload, str) else json.dumps(payload)) + "\n\n"
        self.wfile.write(chunk.encode())
        self.wfile.flush()

    def _drop(self) -> None:
        self.wfile.flush()
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.close_connection = True

    def _models_body(self) -> dict:
        models = self.server_ref.models
        if "anthropic-version" in self.headers:
            data = [{"type": "model", "id": m, "display_name": m, "created_at": "2026-01-01T00:00:00Z"} for m in models]
            return {"data": data, "has_more": False, "first_id": models[0] if models else None,
                    "last_id": models[-1] if models else None}
        return {"object": "list", "data": [{"id": m, "object": "model", "created": 0, "owned_by": "fake"} for m in models]}

    def _error(self, api: str, reply: Reply) -> None:
        headers = {}
        if reply.retry_after is not None:
            headers["retry-after"] = f"{reply.retry_after:g}"
        if api == "anthropic":
            payload = {"type": "error", "error": {"type": reply.error_type, "message": reply.error_message}}
        elif api == "gemini":
            payload = self._google_error(reply.status, reply.error_message, reply.retry_after)
        else:
            payload = {"error": {"message": reply.error_message, "type": reply.error_type, "code": reply.error_type}}
        self._json(reply.status, payload, {**reply.headers, **headers})

    @staticmethod
    def _google_error(status: int, message: str, retry_after: Optional[float] = None) -> dict:
        details: list[dict] = []
        if retry_after is not None:
            details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": f"{retry_after:g}s"})
        return {"error": {"code": status, "message": message, "status": _GOOGLE_STATUS.get(status, "UNKNOWN"),
                          **({"details": details} if details else {})}}

    @staticmethod
    def _google_model(model: str) -> dict:
        return {"name": f"models/{model}", "baseModelId": model, "version": "001", "displayName": model,
                "inputTokenLimit": 1_048_576, "outputTokenLimit": 65_536, "thinking": True,
                "supportedGenerationMethods": ["generateContent", "countTokens"]}

    def _signatures_kept(self, request: RecordedRequest) -> bool:
        """Each model step with function calls echoes the signature the fake gave its first call, on that call."""
        issued = set(self.server_ref.signatures_issued)
        for content in request.messages():
            if content.get("role") != "model":
                continue
            calls = [p for p in content.get("parts") or [] if isinstance(p, dict) and "functionCall" in p]
            if calls and calls[0].get("thoughtSignature") not in issued:
                return False
        return True
    # -- shaping the reply --

    @staticmethod
    def _plan(reply: Reply) -> tuple[str, list[ToolCall], bool]:
        """Text, native tool calls and whether it hit the output limit, after the fault."""
        text = reply.text
        calls = list(reply.tool_calls)
        truncated = reply.fault == "truncated"
        if reply.fault == "empty":
            return "", [], False
        if reply.fault == "torn":
            torn = "".join(
                "<tool_call>" + json.dumps({"name": c.name, "arguments": c.arguments}) + "</tool_call>" for c in calls)
            return (text + ("\n" if text and torn else "") + torn), [], False
        if reply.fault == "bad_args":
            calls = [ToolCall(c.name, json.dumps(c.raw_arguments()), c.id, c.extra_content) for c in calls]
        if truncated:
            text = text[: max(1, len(text) // 2)] if text else text
            calls = [ToolCall(c.name, c.raw_arguments()[: max(1, len(c.raw_arguments()) // 2)], c.id, c.extra_content)
                     for c in calls]
        return text, calls, truncated

    def _usage(self, request: RecordedRequest, reply: Reply, text: str) -> tuple[int, int]:
        return (reply.input_tokens or _approx_tokens(request.raw),
                reply.output_tokens or _approx_tokens(text or "x"))

    # -- Anthropic Messages --

    def _anthropic(self, request: RecordedRequest, reply: Reply) -> None:
        fake = self.server_ref
        text, calls, truncated = self._plan(reply)
        model = request.model or "fake-model"
        stop = "max_tokens" if truncated else ("tool_use" if calls else "end_turn")
        in_tok, out_tok = self._usage(request, reply, text + "".join(c.raw_arguments() for c in calls))
        msg_id = f"msg_fake_{fake.next_id()}"
        ids = [c.id or f"toolu_fake_{fake.next_id()}" for c in calls]
        if not request.stream:
            content: list[dict] = []
            if reply.thinking:
                content.append({"type": "thinking", "thinking": reply.thinking, "signature": "fake-signature"})
            if text:
                content.append({"type": "text", "text": text})
            for call, call_id in zip(calls, ids):
                try:
                    arguments = json.loads(call.raw_arguments())
                except json.JSONDecodeError:
                    arguments = call.raw_arguments()
                content.append({"type": "tool_use", "id": call_id, "name": call.name, "input": arguments})
            self._json(200, {"id": msg_id, "type": "message", "role": "assistant", "model": model,
                             "content": content, "stop_reason": stop, "stop_sequence": None,
                             "usage": {"input_tokens": in_tok, "output_tokens": out_tok,
                                       "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}})
            return
        self._start_stream()
        self._sse({"type": "message_start", "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": in_tok, "output_tokens": 1,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}, "message_start", reply)
        index = 0
        if reply.thinking:
            self._sse({"type": "content_block_start", "index": index,
                       "content_block": {"type": "thinking", "thinking": "", "signature": ""}}, "content_block_start")
            for piece in _pieces(reply.thinking):
                self._sse({"type": "content_block_delta", "index": index,
                           "delta": {"type": "thinking_delta", "thinking": piece}}, "content_block_delta", reply)
            self._sse({"type": "content_block_delta", "index": index,
                       "delta": {"type": "signature_delta", "signature": "fake-signature"}}, "content_block_delta")
            self._sse({"type": "content_block_stop", "index": index}, "content_block_stop")
            index += 1
        if text:
            self._sse({"type": "content_block_start", "index": index,
                       "content_block": {"type": "text", "text": ""}}, "content_block_start")
            for n, piece in enumerate(_pieces(text)):
                self._sse({"type": "content_block_delta", "index": index,
                           "delta": {"type": "text_delta", "text": piece}}, "content_block_delta", reply)
                if reply.fault == "drop" and n == 0:
                    self._drop()
                    return
            self._sse({"type": "content_block_stop", "index": index}, "content_block_stop")
            index += 1
        elif reply.fault == "drop":
            self._drop()
            return
        for call, call_id in zip(calls, ids):
            self._sse({"type": "content_block_start", "index": index,
                       "content_block": {"type": "tool_use", "id": call_id, "name": call.name, "input": {}}},
                      "content_block_start")
            for piece in _pieces(call.raw_arguments()):
                self._sse({"type": "content_block_delta", "index": index,
                           "delta": {"type": "input_json_delta", "partial_json": piece}}, "content_block_delta", reply)
            self._sse({"type": "content_block_stop", "index": index}, "content_block_stop")
            index += 1
        self._sse({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                   "usage": {"output_tokens": out_tok}}, "message_delta")
        self._sse({"type": "message_stop"}, "message_stop")

    # -- OpenAI Chat Completions --

    def _chat(self, request: RecordedRequest, reply: Reply) -> None:
        fake = self.server_ref
        text, calls, truncated = self._plan(reply)
        model = request.model or "fake-model"
        finish = "length" if truncated else ("tool_calls" if calls else "stop")
        in_tok, out_tok = self._usage(request, reply, text + "".join(c.raw_arguments() for c in calls))
        usage = {"prompt_tokens": in_tok, "completion_tokens": out_tok, "total_tokens": in_tok + out_tok}
        completion_id = f"chatcmpl-fake-{fake.next_id()}"
        ids = [c.id or f"call_fake_{fake.next_id()}" for c in calls]
        created = int(time.time())
        if not request.stream:
            message: dict[str, Any] = {"role": "assistant", "content": text or None}
            if reply.thinking:
                message["reasoning_content"] = reply.thinking
            if calls:
                message["tool_calls"] = [{"id": i, "type": "function",
                                          "function": {"name": c.name, "arguments": c.raw_arguments()},
                                          **({"extra_content": c.extra_content} if c.extra_content else {})}
                                         for c, i in zip(calls, ids)]
            self._json(200, {"id": completion_id, "object": "chat.completion", "created": created, "model": model,
                             "choices": [{"index": 0, "message": message, "finish_reason": finish}], "usage": usage})
            return

        def chunk(delta: dict, finish_reason: Optional[str] = None) -> dict:
            return {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}

        self._start_stream()
        self._sse(chunk({"role": "assistant", "content": ""}), reply=reply)
        for piece in _pieces(reply.thinking):
            self._sse(chunk({"reasoning_content": piece}), reply=reply)
        for n, piece in enumerate(_pieces(text)):
            self._sse(chunk({"content": piece}), reply=reply)
            if reply.fault == "drop" and n == 0:
                self._drop()
                return
        if reply.fault == "drop":
            self._drop()
            return
        for position, (call, call_id) in enumerate(zip(calls, ids)):
            first = {"index": position, "id": call_id, "type": "function", "function": {"name": call.name, "arguments": ""}}
            if call.extra_content:
                first["extra_content"] = call.extra_content
            self._sse(chunk({"tool_calls": [first]}), reply=reply)
            for piece in _pieces(call.raw_arguments()):
                self._sse(chunk({"tool_calls": [{"index": position, "function": {"arguments": piece}}]}), reply=reply)
        self._sse(chunk({}, finish))
        options = request.body.get("stream_options") if isinstance(request.body, dict) else None
        if isinstance(options, dict) and options.get("include_usage"):
            self._sse({"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [], "usage": usage})
        self._sse("[DONE]")

    # -- OpenAI Responses --

    def _responses(self, request: RecordedRequest, reply: Reply) -> None:
        fake = self.server_ref
        text, calls, truncated = self._plan(reply)
        model = request.model or "fake-model"
        in_tok, out_tok = self._usage(request, reply, text + "".join(c.raw_arguments() for c in calls))
        response_id = f"resp_fake_{fake.next_id()}"
        created = int(time.time())
        output: list[dict] = []
        if reply.thinking:
            output.append({"type": "reasoning", "id": f"rs_fake_{fake.next_id()}",
                           "summary": [{"type": "summary_text", "text": reply.thinking}]})
        if text:
            output.append({"type": "message", "id": f"msg_fake_{fake.next_id()}", "role": "assistant",
                           "status": "incomplete" if truncated else "completed",
                           "content": [{"type": "output_text", "text": text, "annotations": []}]})
        for call in calls:
            output.append({"type": "function_call", "id": f"fc_fake_{fake.next_id()}",
                           "call_id": call.id or f"call_fake_{fake.next_id()}", "name": call.name,
                           "arguments": call.raw_arguments(), "status": "completed"})
        status = "incomplete" if truncated else "completed"
        usage = {"input_tokens": in_tok, "output_tokens": out_tok, "total_tokens": in_tok + out_tok,
                 "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}
        final = {"id": response_id, "object": "response", "created_at": created, "status": status, "model": model,
                 "output": output, "usage": usage,
                 "incomplete_details": {"reason": "max_output_tokens"} if truncated else None}
        if not request.stream:
            self._json(200, final)
            return
        seq = itertools.count()

        def event(kind: str, **payload: Any) -> None:
            self._sse({"type": kind, "sequence_number": next(seq), **payload}, kind, reply)

        self._start_stream()
        started = {**final, "status": "in_progress", "output": [], "usage": None, "incomplete_details": None}
        event("response.created", response=started)
        event("response.in_progress", response=started)
        for position, item in enumerate(output):
            if item["type"] == "reasoning":
                event("response.output_item.added", output_index=position, item={**item, "summary": []})
                summary = item["summary"][0]["text"]
                for piece in _pieces(summary):
                    event("response.reasoning_summary_text.delta", item_id=item["id"], output_index=position,
                          summary_index=0, delta=piece)
                event("response.reasoning_summary_text.done", item_id=item["id"], output_index=position,
                      summary_index=0, text=summary)
                event("response.output_item.done", output_index=position, item=item)
            elif item["type"] == "message":
                event("response.output_item.added", output_index=position,
                      item={**item, "status": "in_progress", "content": []})
                event("response.content_part.added", item_id=item["id"], output_index=position, content_index=0,
                      part={"type": "output_text", "text": "", "annotations": []})
                for n, piece in enumerate(_pieces(text)):
                    event("response.output_text.delta", item_id=item["id"], output_index=position,
                          content_index=0, delta=piece)
                    if reply.fault == "drop" and n == 0:
                        self._drop()
                        return
                event("response.output_text.done", item_id=item["id"], output_index=position,
                      content_index=0, text=text)
                event("response.content_part.done", item_id=item["id"], output_index=position, content_index=0,
                      part=item["content"][0])
                event("response.output_item.done", output_index=position, item=item)
            else:
                event("response.output_item.added", output_index=position,
                      item={**item, "arguments": "", "status": "in_progress"})
                for piece in _pieces(item["arguments"]):
                    event("response.function_call_arguments.delta", item_id=item["id"], output_index=position,
                          delta=piece)
                event("response.function_call_arguments.done", item_id=item["id"], output_index=position,
                      arguments=item["arguments"])
                event("response.output_item.done", output_index=position, item=item)
        if reply.fault == "drop":
            self._drop()
            return
        event("response.incomplete" if truncated else "response.completed", response=final)


    # -- Gemini generateContent / streamGenerateContent --

    def _gemini(self, request: RecordedRequest, reply: Reply) -> None:
        """Gemini's shape: whole ``functionCall`` parts (never argument fragments), thought parts and signatures.

        The first part of the turn and the first function call carry a
        ``thoughtSignature``, as current Gemini models send them; the client
        has to echo the call's back on that call (``strict_signatures`` turns
        a missing or changed one into the API's 400). Thought text is sent only when the request asked for
        it (``thinkingConfig.includeThoughts``).
        """
        fake = self.server_ref
        text, calls, truncated = self._plan(reply)
        model = request.model or "fake-model"
        in_tok, out_tok = self._usage(request, reply, text + "".join(c.raw_arguments() for c in calls))
        thinking = request.thinking() or {}
        include_thoughts = bool(thinking.get("includeThoughts") or thinking.get("include_thoughts"))
        thought_tokens = _approx_tokens(reply.thinking) if reply.thinking else 0
        response_id = f"fake-{fake.next_id()}"

        def signature() -> str:
            value = base64.b64encode(f"fake-sig-{fake.next_id()}".encode()).decode()
            with fake._cond:
                fake.signatures_issued.append(value)
            return value

        def call_part(call: ToolCall, call_id: str) -> dict:
            raw = call.raw_arguments()
            if reply.fault == "bad_args":
                arguments: Any = json.loads(raw) if raw.startswith('"') else raw  # a JSON string, not an object
            else:
                try:
                    arguments = json.loads(raw)
                except json.JSONDecodeError:
                    arguments = raw
            return {"functionCall": {"name": call.name, "args": arguments, "id": call_id}}

        ids = [c.id or f"call_fake_{fake.next_id()}" for c in calls]
        finish = "MAX_TOKENS" if truncated else "STOP"
        usage = {"promptTokenCount": in_tok, "candidatesTokenCount": out_tok,
                 "totalTokenCount": in_tok + out_tok + thought_tokens}
        if thought_tokens:
            usage["thoughtsTokenCount"] = thought_tokens

        def envelope(parts: list[dict], finish_reason: Optional[str] = None, with_usage: bool = False) -> dict:
            candidate: dict[str, Any] = {"content": {"role": "model", "parts": parts}, "index": 0}
            if finish_reason:
                candidate["finishReason"] = finish_reason
            out: dict[str, Any] = {"candidates": [candidate], "modelVersion": model, "responseId": response_id}
            if with_usage:
                out["usageMetadata"] = usage
            return out

        thought_parts = [{"text": reply.thinking, "thought": True}] if reply.thinking and include_thoughts else []
        text_parts = [{"text": text}] if text else []
        call_parts = [call_part(c, i) for c, i in zip(calls, ids)]
        if call_parts:
            # Gemini 3: the first function call of a step carries the signature (parallel calls share it).
            call_parts[0]["thoughtSignature"] = signature()
        if not request.stream:
            parts = thought_parts + text_parts + call_parts
            if parts and "thoughtSignature" not in parts[0]:
                parts[0]["thoughtSignature"] = signature()
            if not parts:
                parts = [{"text": ""}]
            self._json(200, envelope(parts, finish, with_usage=True))
            return
        self._start_stream()
        first = True

        def send(parts: list[dict], finish_reason: Optional[str] = None, with_usage: bool = False) -> None:
            nonlocal first
            if first and parts and "thoughtSignature" not in parts[0]:
                parts[0]["thoughtSignature"] = signature()
            first = first and not parts
            self._sse(envelope(parts, finish_reason, with_usage), reply=reply)

        for piece in _pieces(reply.thinking if include_thoughts else ""):
            send([{"text": piece, "thought": True}])
        for n, piece in enumerate(_pieces(text)):
            send([{"text": piece}])
            if reply.fault == "drop" and n == 0:
                self._drop()
                return
        if reply.fault == "drop":
            self._drop()
            return
        if call_parts:
            send(call_parts)
        # The last chunk carries the finish reason and the usage (with an empty text part, as Gemini sends).
        send([{"text": ""}], finish, with_usage=True)


def _pieces(text: str, size: int = 12) -> Iterator[str]:
    for start in range(0, len(text), size):
        yield text[start:start + size]


def new_canary(label: str = "canary") -> str:
    """A unique marker to plant in files a harness must never send to the model."""
    return f"{label.upper()}-{uuid.uuid4().hex[:12]}"
