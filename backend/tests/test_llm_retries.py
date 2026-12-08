"""Transient request failures retry over real local HTTP connections."""
import asyncio
import json
from contextlib import asynccontextmanager
from email.utils import formatdate
from time import time

import httpx
import pytest

import llm_http


@asynccontextmanager
async def provider(replies):
    requests = []
    tasks = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            length = next(int(line.split(b':')[1]) for line in head.split(b'\r\n') if line.lower().startswith(b'content-length:'))
            requests.append(json.loads(await reader.readexactly(length)))
            reply = replies[min(len(requests) - 1, len(replies) - 1)]
            if callable(reply):
                reply = reply(head)
            if reply == 'disconnect':
                return
            if reply == 'timeout':
                await asyncio.sleep(1)
                return
            status, body, headers = reply
            data = json.dumps(body).encode()
            headers = {**headers, 'Content-Length': str(len(data)), 'Connection': 'close'}
            wire_headers = ''.join(f'{k}: {v}\r\n' for k, v in headers.items())
            writer.write(f'HTTP/1.1 {status} Reply\r\n{wire_headers}\r\n'.encode() + data)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            tasks.discard(task)

    server = await asyncio.start_server(handle, '127.0.0.1', 0)
    try:
        port = server.sockets[0].getsockname()[1]
        yield f'http://127.0.0.1:{port}/v1', requests
    finally:
        server.close()
        await server.wait_closed()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


SUCCESS = (200, {'choices': [{'message': {'content': 'Done'}, 'finish_reason': 'stop'}]}, {})


async def complete(url, **kwargs):
    import chatgpt_auth

    pinned = chatgpt_auth.RESPONSES_URL
    if kwargs.get('provider_kind') == 'chatgpt':
        # The plan's address is fixed to OpenAI's API; the stand-in takes its place here.
        chatgpt_auth.RESPONSES_URL = f"{url.rstrip('/')}/responses"
    try:
        return await llm_http.acompletion(model='test', api_key='dummy', api_base=url,
                                         messages=[{'role': 'user', 'content': 'Hello'}], **kwargs)
    finally:
        chatgpt_auth.RESPONSES_URL = pinned


@pytest.fixture
def delays(monkeypatch):
    waits = []
    sleep = asyncio.sleep

    async def fast_sleep(delay):
        waits.append(delay)
        await sleep(0)

    monkeypatch.setattr(asyncio, 'sleep', fast_sleep)
    return waits


@pytest.mark.parametrize('status', [408, 429, 500, 502, 503, 504, 529])
async def test_transient_http_retries_identical_request(status, delays):
    async with provider([(status, {'error': {'type': 'overloaded_error'}}, {}), SUCCESS]) as (url, requests):
        response = await complete(url)
    assert response.choices[0].message.content == 'Done'
    assert len(requests) == 2 and requests[0] == requests[1]
    assert 0.5 <= delays[0] <= 1


@pytest.mark.parametrize('kind', [None, 'openai', 'anthropic', 'chatgpt'])
async def test_retry_limit_across_transports(kind, delays):
    async with provider([(503, {'error': 'overloaded'}, {})]) as (url, requests):
        with pytest.raises(httpx.HTTPStatusError):
            await complete(url, provider_kind=kind)
    assert len(requests) == 3
    assert len(delays) == 2
    assert 0.5 <= delays[0] <= 1 and 1 <= delays[1] <= 2


@pytest.mark.parametrize('status,body', [
    (400, {'error': 'invalid request'}), (401, {}), (403, {}), (404, {}),
    (429, {'error': {'type': 'quota_exceeded'}}),
    (429, {'error': {'code': 'insufficient_quota'}}),
    (503, {'error': {'type': 'upstream_error', 'upstream_status': 400}}),
    (503, {'error': {'type': 'upstream_error', 'upstream_message': 'credit balance too low'}}),
    (503, {'error': {'upstream_metadata': {'code': 'content_filter'}}}),
    (503, {'error': {'type': 'insufficient_balance'}}),
    (503, {'error': {'type': 'subscription_error'}}),
])
async def test_permanent_errors_never_retry(status, body, delays):
    async with provider([(status, body, {})]) as (url, requests):
        with pytest.raises((httpx.HTTPStatusError, llm_http.QuotaExceededError, llm_http.EntitlementError)):
            await complete(url)
    assert len(requests) == 1 and not delays


@pytest.mark.parametrize('value,minimum,maximum', [('12', 12, 12), ('45', 45, 45), ('60', 60, 60), ('date', 38, 41)])
async def test_retry_after_seconds_and_date_wait_full_value(value, minimum, maximum, delays):
    if value == 'date':
        value = formatdate(time() + 40, usegmt=True)
    async with provider([(503, {}, {'Retry-After': value}), SUCCESS]) as (url, _):
        await complete(url)
    assert minimum <= delays[0] <= maximum


async def test_transport_disconnect_retries(monkeypatch):
    client = httpx.AsyncClient
    monkeypatch.setattr(llm_http.httpx, 'AsyncClient', lambda **kw: client(timeout=0.05))
    async with provider(['disconnect', SUCCESS]) as (url, requests):
        assert (await complete(url)).choices[0].message.content == 'Done'
    assert len(requests) == 2


async def test_cancel_during_backoff_is_immediate(monkeypatch):
    waiting = asyncio.Event()
    sleep = asyncio.sleep

    async def backoff(delay):
        waiting.set()
        await sleep(30)

    monkeypatch.setattr(asyncio, 'sleep', backoff)
    async with provider([(503, {}, {})]) as (url, requests):
        task = asyncio.create_task(complete(url))
        await asyncio.wait_for(waiting.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 0.2)
        assert len(requests) == 1


async def test_cloud_refresh_is_kept_across_transient_retries(monkeypatch, delays):
    from unittest.mock import AsyncMock
    monkeypatch.setattr('privacy_lockdown.is_stimma_service_url', lambda url: True)
    monkeypatch.setattr('privacy_lockdown.raise_if_enabled', lambda *args: None)
    refresh = AsyncMock(return_value='fresh-token')
    monkeypatch.setattr('firebase_auth.force_refresh_id_token', refresh)
    fresh_attempts = 0

    def reply(head):
        nonlocal fresh_attempts
        if b'Bearer fresh-token' not in head:
            return (401, {}, {})
        fresh_attempts += 1
        return (503, {}, {}) if fresh_attempts == 1 else SUCCESS

    async with provider([reply]) as (url, requests):
        assert (await complete(url)).choices[0].message.content == 'Done'
    refresh.assert_awaited_once()
    assert len(requests) == 3
    assert fresh_attempts == 2


@pytest.mark.parametrize('value', ['300', 'date'])
async def test_long_retry_after_surfaces_failure_without_retry(value, delays):
    if value == 'date':
        value = formatdate(time() + 300, usegmt=True)
    async with provider([(429, {}, {'Retry-After': value}), SUCCESS]) as (url, requests):
        with pytest.raises(httpx.HTTPStatusError):
            await complete(url)
    assert len(requests) == 1 and not delays


@pytest.mark.parametrize('kind', [None, 'openai', 'anthropic', 'chatgpt'])
async def test_read_timeout_is_not_retried_and_has_a_longer_deadline(kind, monkeypatch, delays):
    requests = []
    def respond(request):
        requests.append(request)
        raise httpx.ReadTimeout('Generation took too long.', request=request)
    client = httpx.AsyncClient
    monkeypatch.setattr(llm_http.httpx, 'AsyncClient', lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    with pytest.raises((httpx.ReadTimeout, llm_http.LLMConnectionError)):
        await complete('https://model.example/v1', provider_kind=kind)
    assert len(requests) == 1 and not delays
    assert requests[0].extensions['timeout']['read'] == 600
    assert requests[0].extensions['timeout']['connect'] == 10


@pytest.mark.parametrize('kind', [None, 'openai', 'anthropic', 'chatgpt'])
@pytest.mark.parametrize('error_type', [httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError])
async def test_connect_failures_and_disconnects_retry_across_transports(kind, error_type, monkeypatch, delays):
    requests = []
    def respond(request):
        requests.append(request)
        raise error_type('Connection failed.', request=request)
    client = httpx.AsyncClient
    monkeypatch.setattr(llm_http.httpx, 'AsyncClient', lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    with pytest.raises((error_type, llm_http.LLMConnectionError)):
        await complete('https://model.example/v1', provider_kind=kind)
    assert len(requests) == 3 and len(delays) == 2


async def test_a_chatgpt_plan_limit_is_not_asked_again(delays):
    async with provider([(429, {}, {}), SUCCESS]) as (url, requests):
        with pytest.raises(httpx.HTTPStatusError):
            await complete(url, provider_kind='chatgpt')
    assert len(requests) == 1 and not delays


@asynccontextmanager
async def sse_provider(handlers):
    requests = []
    tasks = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            length = next(
                (int(line.split(b':')[1]) for line in head.split(b'\r\n') if line.lower().startswith(b'content-length:')),
                0,
            )
            body = await reader.readexactly(length) if length else b'{}'
            requests.append(json.loads(body))
            fn = handlers[min(len(requests) - 1, len(handlers) - 1)]
            writer.write(
                b'HTTP/1.1 200 OK\r\n'
                b'Content-Type: text/event-stream\r\n'
                b'Transfer-Encoding: chunked\r\n'
                b'Connection: close\r\n\r\n'
            )
            await writer.drain()

            async def send(text: str) -> None:
                raw = text.encode('utf-8')
                writer.write(f'{len(raw):x}\r\n'.encode('ascii') + raw + b'\r\n')
                await writer.drain()

            await fn(send)
            writer.write(b'0\r\n\r\n')
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            tasks.discard(task)

    server = await asyncio.start_server(handle, '127.0.0.1', 0)
    try:
        port = server.sockets[0].getsockname()[1]
        yield f'http://127.0.0.1:{port}/v1', requests
    finally:
        server.close()
        await server.wait_closed()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _sse_completed(text: str = 'Done') -> str:
    payload = {
        'type': 'response.completed',
        'response': {
            'id': 'resp_1',
            'status': 'completed',
            'output': [
                {'type': 'message', 'content': [{'type': 'output_text', 'text': text}]},
            ],
            'usage': {'input_tokens': 10, 'output_tokens': 5},
        },
    }
    return f'data: {json.dumps(payload)}\n\n'


_REAL_SLEEP = asyncio.sleep


async def test_chatgpt_sse_keepalives_do_not_mask_idle_stall_and_retries_cleanly(monkeypatch, delays):
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_IDLE_TIMEOUT', 0.12)
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_TOTAL_TIMEOUT', 2.0)

    async def stall_with_keepalives(send):
        for _ in range(30):
            await send(': keepalive\n\n')
            await _REAL_SLEEP(0.02)

    async def ok_stream(send):
        await send(_sse_completed('Recovered'))

    async with sse_provider([stall_with_keepalives, ok_stream]) as (url, requests):
        resp = await complete(url, provider_kind='chatgpt')

    assert resp.choices[0].message.content == 'Recovered'
    assert len(requests) == 2
    assert len(delays) == 1


async def test_chatgpt_sse_partial_output_stall_is_not_retried(monkeypatch, delays):
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_IDLE_TIMEOUT', 0.12)
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_TOTAL_TIMEOUT', 2.0)

    async def partial_then_stall(send):
        await send(f'data: {json.dumps({"type": "response.output_text.delta", "delta": "hi"})}\n\n')
        for _ in range(30):
            await send(': keepalive\n\n')
            await _REAL_SLEEP(0.02)

    async with sse_provider([partial_then_stall]) as (url, requests):
        with pytest.raises(llm_http.LLMStreamError, match='stalled'):
            await complete(url, provider_kind='chatgpt')

    assert len(requests) == 1 and not delays


async def test_chatgpt_sse_returns_immediately_on_response_completed_when_socket_stays_open(monkeypatch):
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_IDLE_TIMEOUT', 5.0)
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_TOTAL_TIMEOUT', 10.0)

    async def completed_then_hang(send):
        await send(_sse_completed('Immediate'))
        await _REAL_SLEEP(10.0)

    async with sse_provider([completed_then_hang]) as (url, requests):
        resp = await asyncio.wait_for(complete(url, provider_kind='chatgpt'), timeout=1.5)

    assert resp.choices[0].message.content == 'Immediate'
    assert len(requests) == 1


async def test_chatgpt_sse_total_stream_deadline_caps_retries_across_attempts(monkeypatch):
    # Multiple keepalive-only attempts + real backoff must never outlive the single ChatGPT completion deadline.
    # The idle clock starts only once headers arrive, so per-attempt setup (a process's first httpx client
    # builds its SSL context in ~0.1s) eats into the window for a second attempt. Leave it ample room: a retry
    # is allowed while setup + idle + backoff < total, i.e. setup < 0.45s here.
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_IDLE_TIMEOUT', 0.5)
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_TOTAL_TIMEOUT', 1.0)
    monkeypatch.setattr(llm_http, '_retry_delay', lambda attempt, response: 0.05)

    async def stall_with_keepalives(send):
        for _ in range(150):
            await send(': keepalive\n\n')
            await _REAL_SLEEP(0.02)

    started = asyncio.get_running_loop().time()
    async with sse_provider([stall_with_keepalives]) as (url, requests):
        with pytest.raises(llm_http.LLMStreamError, match='stalled'):
            await complete(url, provider_kind='chatgpt')
    elapsed = asyncio.get_running_loop().time() - started

    assert 0.9 <= elapsed < 1.5
    assert len(requests) == 2


async def test_chatgpt_stalled_before_headers_respects_deadline(monkeypatch):
    # Same window as the keepalive test above: room for cold per-attempt setup before a second attempt.
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_IDLE_TIMEOUT', 0.5)
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_TOTAL_TIMEOUT', 1.0)
    monkeypatch.setattr(llm_http, '_retry_delay', lambda attempt, response: 0.05)

    requests = []
    tasks = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            length = next(
                int(line.split(b':')[1])
                for line in head.split(b'\r\n')
                if line.lower().startswith(b'content-length:')
            )
            requests.append(json.loads(await reader.readexactly(length)))
            await _REAL_SLEEP(5.0)
        except asyncio.CancelledError:
            raise
        finally:
            writer.close()
            await writer.wait_closed()
            tasks.discard(task)

    server = await asyncio.start_server(handle, '127.0.0.1', 0)
    try:
        port = server.sockets[0].getsockname()[1]
        url = f'http://127.0.0.1:{port}/v1'
        started = asyncio.get_running_loop().time()
        with pytest.raises(llm_http.LLMStreamError, match='stalled'):
            await complete(url, provider_kind='chatgpt')
        elapsed = asyncio.get_running_loop().time() - started
    finally:
        server.close()
        await server.wait_closed()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert 0.9 <= elapsed < 1.5
    assert len(requests) == 2


async def test_chatgpt_deadline_does_not_affect_other_providers(monkeypatch, delays):
    # A tiny ChatGPT deadline must never cap retries on default/non-ChatGPT transports.
    # 0.4s is below the shortest first backoff (0.5s), so it always blocks the ChatGPT retry, yet leaves the
    # request itself room for a cold client's setup.
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_TOTAL_TIMEOUT', 0.4)

    async with provider([(503, {'error': 'overloaded'}, {}), SUCCESS]) as (url, requests):
        resp = await complete(url)

    assert resp.choices[0].message.content == 'Done'
    assert len(requests) == 2 and len(delays) == 1

    async with provider([(503, {'error': 'overloaded'}, {})]) as (url, requests):
        with pytest.raises(httpx.HTTPStatusError):
            await complete(url, provider_kind='chatgpt')

    assert len(requests) == 1


async def test_chatgpt_sse_untyped_json_frames_do_not_reset_idle_timer(monkeypatch):
    # Same window as the keepalive test above: room for cold per-attempt setup before a second attempt.
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_IDLE_TIMEOUT', 0.5)
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_TOTAL_TIMEOUT', 1.0)
    monkeypatch.setattr(llm_http, '_retry_delay', lambda attempt, response: 0.05)

    async def stall_with_empty_json(send):
        for _ in range(150):
            await send('data: {}\n\n')
            await _REAL_SLEEP(0.02)

    started = asyncio.get_running_loop().time()
    async with sse_provider([stall_with_empty_json]) as (url, requests):
        with pytest.raises(llm_http.LLMStreamError, match='stalled'):
            await complete(url, provider_kind='chatgpt')
    elapsed = asyncio.get_running_loop().time() - started

    assert 0.9 <= elapsed < 1.5
    assert len(requests) == 2


async def test_chatgpt_stream_cleanup_respects_total_deadline(monkeypatch):
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_IDLE_TIMEOUT', 0.05)
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_TOTAL_TIMEOUT', 0.05)
    client_closed = False

    class _SlowCloseResponse:
        status_code = 200

        async def aiter_lines(self):
            yield 'data: ' + json.dumps({
                'type': 'response.completed',
                'response': {
                    'id': 'resp_cleanup',
                    'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'hi'}]}],
                    'usage': {},
                },
            })

    class _SlowCloseStreamCM:
        async def __aenter__(self):
            return _SlowCloseResponse()

        async def __aexit__(self, exc_type, exc, tb):
            try:
                await _REAL_SLEEP(0.25)
            except asyncio.CancelledError:
                await _REAL_SLEEP(0.15)
                return False

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def stream(self, *args, **kwargs):
            return _SlowCloseStreamCM()

        async def aclose(self):
            nonlocal client_closed
            await _REAL_SLEEP(0.02)
            client_closed = True

    monkeypatch.setattr(httpx, 'AsyncClient', _FakeClient)

    started = asyncio.get_running_loop().time()
    with pytest.raises(llm_http.LLMStreamError, match='stalled'):
        await complete('http://127.0.0.1:9/v1', provider_kind='chatgpt')
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 0.12
    await _REAL_SLEEP(0.05)
    assert client_closed is True


async def test_chatgpt_client_close_handling_cancellation_respects_total_deadline(monkeypatch):
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_IDLE_TIMEOUT', 0.05)
    monkeypatch.setattr(llm_http, '_CHATGPT_STREAM_TOTAL_TIMEOUT', 0.05)

    class _FastResponse:
        status_code = 200

        async def aiter_lines(self):
            yield 'data: ' + json.dumps({
                'type': 'response.completed',
                'response': {
                    'id': 'resp_client_cleanup',
                    'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'hi'}]}],
                    'usage': {},
                },
            })

    class _FastStreamCM:
        async def __aenter__(self):
            return _FastResponse()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _StubbornClient:
        def __init__(self, *args, **kwargs):
            pass

        def stream(self, *args, **kwargs):
            return _FastStreamCM()

        async def aclose(self):
            try:
                await _REAL_SLEEP(0.25)
            except asyncio.CancelledError:
                await _REAL_SLEEP(0.15)
                return None

    monkeypatch.setattr(httpx, 'AsyncClient', _StubbornClient)

    started = asyncio.get_running_loop().time()
    with pytest.raises(llm_http.LLMStreamError, match='stalled'):
        await complete('http://127.0.0.1:9/v1', provider_kind='chatgpt')
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 0.12




