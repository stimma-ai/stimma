"""Run before every test directory's own conftest (tests/ and agent/tests/).

Before any app module is imported: a test run never reads or writes the
person's real data or cache directory. Code that reaches app_dirs without a
fixture of its own (token refreshes saving cloud_auth.json, install ids saved
to config.yaml, memory files) lands in a throwaway directory instead. A test
that needs a particular directory still sets its own.
"""

import os
import tempfile

for _var, _prefix in (("STIMMA_DATA_DIR", "stimma-test-data-"),
                      ("STIMMA_CACHE_DIR", "stimma-test-cache-")):
    if not os.environ.get(_var):
        os.environ[_var] = tempfile.mkdtemp(prefix=_prefix)


# ---------------------------------------------------------------------------
# No test reaches OpenAI. A test that talks to ChatGPT or the OpenAI API fakes
# it (``httpx.MockTransport``, ``tests/helpers/chatgpt_fake.py``, a stubbed
# client). The real network transports refuse OpenAI's hosts, as does name
# lookup for any other client, and a test that tried fails even when the code
# under test swallowed the error.
# ---------------------------------------------------------------------------

import socket

import httpx
import pytest

OPENAI_DOMAINS = ("openai.com", "chatgpt.com")  # api.openai.com, auth.openai.com, chatgpt.com, ...


class RealOpenAIRequest(AssertionError):
    """A test tried to reach one of OpenAI's real hosts."""


_openai_attempts: list[str] = []


def _is_openai(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    host = str(host or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in OPENAI_DOMAINS)


def _refuse(host) -> None:
    _openai_attempts.append(str(host))
    raise RealOpenAIRequest(f"a test tried to reach {host}; fake it (httpx.MockTransport or a stub) instead")


_real_handle = httpx.HTTPTransport.handle_request
_real_handle_async = httpx.AsyncHTTPTransport.handle_async_request
_real_getaddrinfo = socket.getaddrinfo


def _guarded_handle(self, request):
    if _is_openai(request.url.host):
        _refuse(request.url.host)
    return _real_handle(self, request)


async def _guarded_handle_async(self, request):
    if _is_openai(request.url.host):
        _refuse(request.url.host)
    return await _real_handle_async(self, request)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if _is_openai(host):
        _refuse(host)
    return _real_getaddrinfo(host, *args, **kwargs)


httpx.HTTPTransport.handle_request = _guarded_handle
httpx.AsyncHTTPTransport.handle_async_request = _guarded_handle_async
socket.getaddrinfo = _guarded_getaddrinfo


@pytest.fixture(autouse=True)
def no_real_openai_requests():
    """Fail the test that tried to reach OpenAI, whether or not the error surfaced."""
    _openai_attempts.clear()
    yield
    if _openai_attempts:
        hosts = sorted(set(_openai_attempts))
        _openai_attempts.clear()
        pytest.fail(f"this test tried to reach OpenAI ({', '.join(hosts)}); fake it instead", pytrace=False)
