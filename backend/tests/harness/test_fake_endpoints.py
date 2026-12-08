"""Fake-endpoint mode fails closed: the seal check, the trap proxy, preflight and postflight."""
from __future__ import annotations

import os
import socket
import subprocess
import sys

import httpx
import pytest

from agent_runtime.testing import fake_endpoints
from agent_runtime.testing.fake_endpoints import NotSealed, TrapProxy, postflight, preflight
from agent_runtime.testing.fake_model import FakeModelServer, Reply

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_this_test_process_is_not_sealed_so_real_programs_would_refuse(monkeypatch):
    monkeypatch.delenv(fake_endpoints.SEALED_ENV, raising=False)
    with pytest.raises(NotSealed):
        fake_endpoints.require_sealed()
    # Claiming the seal isn't enough: the namespace itself is checked.
    monkeypatch.setenv(fake_endpoints.SEALED_ENV, "1")
    if fake_endpoints.network_sealed()[0]:
        pytest.skip("this test process already runs sealed")
    with pytest.raises(NotSealed):
        fake_endpoints.require_sealed()


def test_postflight_doesnt_count_a_side_call_or_another_client_as_the_real_one():
    with FakeModelServer(key="dummy", main_filter=lambda r: bool(r.tool_names())) as fake:
        fake.script(Reply(text="a"))
        headers = {"x-api-key": "dummy", "anthropic-version": "2023-06-01", "user-agent": "Anthropic/Python 1.0"}
        body = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
        httpx.post(f"{fake.base_url}/v1/messages", json=body, headers=headers)  # a side call
        httpx.post(f"{fake.base_url}/v1/messages", json={**body, "tools": [{"name": "t", "input_schema": {}}]},
                   headers=headers)  # an in-process client's turn
        claude = {"claude": lambda r: r.headers.get("user-agent", "").startswith("claude-cli/")}
        assert postflight(fake, None, reached=claude) == ["no chat turn of claude reached the fake: "
                                                          "the real client's traffic went somewhere else"]


def test_sealed_environment_is_an_allowlist(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-real-looking")
    monkeypatch.setenv("GEMINI_API_KEY", "real-looking")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "real-looking")
    env = fake_endpoints.sealed_env({"STIMMA_FAKE_ENDPOINTS": "1"})
    assert not {"ANTHROPIC_API_KEY", "GEMINI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "HOME"} & set(env)
    assert env[fake_endpoints.SEALED_ENV] == "1" and env["STIMMA_FAKE_ENDPOINTS"] == "1"


def test_trap_proxy_refuses_and_records_hosts():
    proxy = TrapProxy().start()
    try:
        with socket.create_connection(("127.0.0.1", int(proxy.url.rsplit(":", 1)[1])), timeout=5) as sock:
            sock.sendall(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\nHost: api.anthropic.com:443\r\n\r\n")
            assert sock.recv(100).startswith(b"HTTP/1.1 403")
        response = httpx.get("http://telemetry.example.com/log", proxy=proxy.url, timeout=5)
        assert response.status_code == 403
        assert proxy.census() == {"api.anthropic.com": 1, "telemetry.example.com": 1}
        assert proxy.model_hosts() == ["api.anthropic.com"]
        assert proxy.env()["NO_PROXY"].startswith("127.0.0.1")
    finally:
        proxy.stop()


def test_preflight_refuses_homes_outside_the_run_credentials_and_real_addresses(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    preflight(root=tmp_path, homes=[home], urls=["http://127.0.0.1:9/"])
    with pytest.raises(NotSealed, match="outside"):
        preflight(root=tmp_path / "home", homes=[tmp_path / "elsewhere"], urls=[])
    with pytest.raises(NotSealed, match="isn't loopback"):
        preflight(root=tmp_path, homes=[home], urls=["https://api.anthropic.com"])
    (home / ".claude").mkdir()
    (home / ".claude" / ".credentials.json").write_text("{}")
    with pytest.raises(NotSealed, match="credential"):
        preflight(root=tmp_path, homes=[home], urls=[])


def test_postflight_needs_the_dummy_key_on_every_request_and_traffic_from_each_real_driver():
    with FakeModelServer(key="dummy") as fake:
        fake.script(Reply(text="a"), Reply(text="b"))
        url = f"{fake.base_url}/v1beta/models/m:generateContent"
        httpx.post(url, json={"contents": []}, headers={"x-goog-api-key": "dummy"})
        agy = {"agy": lambda r: r.api == "gemini"}
        assert postflight(fake, None, reached=agy) == []
        claude = {"claude": lambda r: r.api == "anthropic"}
        assert any("no chat turn of claude" in p for p in postflight(fake, None, reached=claude))
        httpx.post(url, json={"contents": []}, headers={"authorization": "Bearer ya29.real-looking"})
        httpx.get(f"{fake.base_url}/v1internal:loadCodeAssist")
        problems = postflight(fake, None, reached=agy)
        assert any("credential other than" in p for p in problems)
        assert any("paths the fake doesn't serve" in p for p in problems)
        assert all("ya29" not in p for p in problems)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="network namespaces are Linux only")
def test_a_sealed_command_reaches_nothing_but_loopback():
    """End to end: the sealed runner's child can't reach a public address. Skips where no seal can be made."""
    try:
        fake_endpoints.sealed_argv(["true"], {})
    except NotSealed as exc:
        pytest.skip(str(exc))
    code = ("import socket,sys\n"
            "s=socket.socket(); s.settimeout(3)\n"
            "try:\n s.connect(('1.1.1.1',443)); sys.exit(9)\n"
            "except OSError: pass\n"
            "from agent_runtime.testing.fake_endpoints import require_sealed\n"
            "require_sealed()\n")
    result = subprocess.run([sys.executable, "-m", "agent_runtime.testing.fake_endpoints", "run", "--",
                             "python", "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr[-800:]
