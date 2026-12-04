"""The ACP driver on the real Antigravity CLI.

- ``STIMMA_TEST_AGY_CLI=<agy>``: the handshake on an empty sign-in home. agy
  starts over ACP, reports a version Stimma can run and the system prompt
  extension, and a missing sign-in ends as the signed-out card without opening
  a browser. No account is involved, so nothing reaches a plan.
- ``STIMMA_TEST_AGY_LIVE=1`` (with the user's own sign-in, or ``--home`` style
  via ``STIMMA_TEST_AGY_HOME``; ``STIMMA_TEST_AGY_FOLDER`` for ``--folder``):
  the live probe's turns on the real plan, every session in Stimma's own agy
  folder. Run on demand only.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_runtime.drivers import acp
from agent_runtime.drivers import base as ev


AGY = os.environ.get("STIMMA_TEST_AGY_CLI")
LIVE = os.environ.get("STIMMA_TEST_AGY_LIVE") == "1"
OPENERS = ("xdg-open", "open", "sensible-browser", "x-www-browser", "www-browser", "gnome-open", "kde-open")


@pytest.mark.skipif(not AGY, reason="set STIMMA_TEST_AGY_CLI to an agy binary")
async def test_real_agy_handshake_and_a_missing_sign_in_is_the_signed_out_card():
    root = Path(tempfile.mkdtemp(prefix="agy-empty-"))
    (root / "home").mkdir()
    (root / "work").mkdir()
    shim = root / "shim"
    shim.mkdir()
    opened = root / "opened.log"
    for name in OPENERS:
        path = shim / name
        path.write_text(f"#!/bin/sh\necho \"$@\" >> '{opened}'\nexit 0\n")
        path.chmod(0o755)
    declared = {"HOME": str(root / "home"), "PATH": f"{shim}{os.pathsep}{os.defpath}",
                "BROWSER": str(shim / "xdg-open"), "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    if sys.platform.startswith("linux"):
        declared["DBUS_SESSION_BUS_ADDRESS"] = "disabled:"
    spec = ev.SessionSpec(program=AGY, declared_env=declared, cwd=str(root / "work"), system_prompt="x",
                          mcp_url="http://127.0.0.1:9/agent-mcp/", mcp_token="unused", tool_names=["echo"],
                          model="gemini-4-neon")
    session = acp.AcpSession(spec)
    with pytest.raises(acp.NotReady) as raised:
        await session.start()
    assert raised.value.error.error_type == "signed_out", raised.value.error
    assert acp.parse_version(session.version) >= acp.MIN_VERSION
    assert acp.appends_system_prompt(session.init)
    assert {m["id"] for m in session.init.get("authMethods") or []} >= {"oauth-personal"}
    assert not opened.exists(), "agy tried to open a browser"
    assert not session.alive


@pytest.mark.skipif(not LIVE, reason="live Antigravity plan check: set STIMMA_TEST_AGY_LIVE=1 (coordinator only)")
async def test_live_probe_on_the_real_plan():
    from agy_live_probe import Probe, find_agy, print_report

    args = SimpleNamespace(agy=AGY or find_agy(), home=os.environ.get("STIMMA_TEST_AGY_HOME"),
                           folder=os.environ.get("STIMMA_TEST_AGY_FOLDER"), compare_user_folder=False,
                           model=os.environ.get("STIMMA_TEST_AGY_MODEL"), effort=None)
    report = await Probe(args).run()
    print_report(report)
    for key in ("0_mode", "1_reply", "2_tools", "3_stop", "5_conversations", "6_user_rules", "7_status"):
        assert report[key]["pass"], (key, report[key])
    if "8_pre_allowed" in report:
        assert report["8_pre_allowed"]["pass"], report["8_pre_allowed"]
    if "home_restored" in report:
        assert report["home_restored"]["restored"], report["home_restored"]
