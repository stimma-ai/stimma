"""Live check of the ACP driver on the real Antigravity CLI and a real Antigravity plan.

Runs four short turns through ``agent_runtime.drivers.acp.AcpSession`` against
a small local MCP server (``agent_runtime.testing.probe_mcp``), and prints a
concise report:

1. reply: a one-word answer streams back as one reply;
2. tools: one Stimma tool call over MCP runs, and agy's own shell is refused;
3. stop: ``session/cancel`` during a running Stimma tool ends the turn, and
   whether the cancel reached the tool;
4. mid-turn prompt: a second ``session/prompt`` sent while a tool runs, and
   what agy did with it (steered the running turn, queued it, or replaced it).

This sends real traffic on the signed-in Antigravity account (four short
turns on the chosen model). It refuses to run unless STIMMA_TEST_AGY_LIVE=1.

    cd backend
    STIMMA_TEST_AGY_LIVE=1 uv run python tests/harness/agy_live_probe.py \\
        [--agy PATH] [--home DIR] [--model ID] [--effort LEVEL] [--json OUT]

``--agy`` defaults to the Antigravity CLI the connection finds (the user's own
copy first). ``--home`` runs agy with that sign-in home, the way Stimma's
isolated mode does (the managed home of a sandbox); without it agy uses the
user's own sign-in.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_runtime.drivers import acp  # noqa: E402
from agent_runtime.drivers import base as ev  # noqa: E402
from agent_runtime.testing.probe_mcp import ProbeMcpServer  # noqa: E402

TOKEN_PREFIX = "probe-"
TOOLS = ["echo", "slow", "slow_read", "image"]
SYSTEM = ("You are being checked by an automated test of a client integration. Follow each instruction "
          "exactly and keep replies very short.")


class RecordingSession(acp.AcpSession):
    """The driver's session, noting when each prompt was answered and how."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.began = time.monotonic()
        self.answers: list[dict] = []
        self.updates: list[str] = []

    def _prompt_done(self, request_id: int, future: asyncio.Future) -> None:
        entry: dict[str, Any] = {"request": request_id, "at": round(time.monotonic() - self.began, 2)}
        if future.cancelled():
            entry["outcome"] = "cancelled future"
        elif future.exception() is not None:
            entry["error"] = str(future.exception())[:300]
        else:
            entry["stopReason"] = (future.result() or {}).get("stopReason")
        self.answers.append(entry)
        super()._prompt_done(request_id, future)

    def _notification(self, method: str, params: dict) -> None:
        update = (params.get("update") or {}).get("sessionUpdate")
        if update:
            self.updates.append(f"{round(time.monotonic() - self.began, 2)}:{update}")
        super()._notification(method, params)


async def collect(session: acp.AcpSession, timeout: float = 180.0) -> list:
    out = []
    events = session.events()
    async with asyncio.timeout(timeout):
        while True:
            event = await events.__anext__()
            out.append(event)
            if isinstance(event, ev.TurnEnded):
                return out


def summary(events: list) -> dict:
    end = events[-1]
    return {
        "texts": [e.text[:300] for e in events if isinstance(e, ev.Text)],
        "reasoning_chars": sum(len(e.text) for e in events if isinstance(e, ev.Reasoning)),
        "tools": [e.name for e in events if isinstance(e, ev.ToolUse)],
        "subtype": end.subtype, "is_error": end.is_error,
        "error": (end.error.error_type, end.error.message) if end.error else None,
        "seconds": round(end.duration_ms / 1000, 1), "usage": end.usage, "taken_in": end.taken_in,
    }


class Probe:
    def __init__(self, args) -> None:
        self.args = args
        self.server = ProbeMcpServer(tokens=())
        self.work = Path(tempfile.mkdtemp(prefix="agy-probe-work-"))
        # agy never opens a browser here: stand-ins that open nothing, in a folder of the probe's own.
        self.shim = Path(tempfile.mkdtemp(prefix="agy-probe-shim-"))
        for name in ("xdg-open", "open", "sensible-browser", "x-www-browser", "www-browser", "gnome-open",
                     "kde-open", "wslview"):
            (self.shim / name).write_text("#!/bin/sh\nexit 0\n")
            (self.shim / name).chmod(0o755)
        self.report: dict[str, Any] = {}
        self.n = 0

    def declared(self) -> dict:
        from ai_connections.antigravity import provider as agy
        from ai_connections.connection import Located

        if self.args.home:
            env = {"HOME": self.args.home, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
            if sys.platform.startswith("linux"):
                env["DBUS_SESSION_BUS_ADDRESS"] = "disabled:"
            if sys.platform == "win32":
                env["USERPROFILE"] = self.args.home
            return env
        return agy.chat_env(Located(path=Path(self.args.agy), source="own"))

    async def session(self, **kwargs) -> RecordingSession:
        self.n += 1
        token = f"{TOKEN_PREFIX}{self.n}-{os.urandom(8).hex()}"
        self.server.issue(token)
        declared = {**self.declared(), "PATH": f"{self.shim}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
                    "BROWSER": str(self.shim / "xdg-open")}
        spec = ev.SessionSpec(program=self.args.agy, declared_env=declared, cwd=str(self.work),
                              system_prompt=SYSTEM, mcp_url=self.server.url, mcp_token=token, tool_names=TOOLS,
                              model=self.args.model, effort=self.args.effort, **kwargs)
        session = RecordingSession(spec)
        began = time.monotonic()
        await session.start()
        session.token = token  # type: ignore[attr-defined]
        attach = None
        async with asyncio.timeout(30):
            while attach is None:
                kinds = {e.kind for e in self.server.events if e.token == token}
                if {"initialize", "tools/list"} <= kinds:
                    attach = round(time.monotonic() - began, 2)
                await asyncio.sleep(0.05)
        self.report.setdefault("sessions", []).append({"start_and_attach_seconds": attach,
                                                       "session_id_shape": len(session.session_id or "")})
        return session

    def calls(self, token: str) -> list[dict]:
        return [e.detail for e in self.server.events if e.token == token and e.kind == "tools/call"]

    async def run(self) -> dict:
        self.server.start()
        try:
            await self.handshake()
            first = await self.session()
            try:
                await self.reply(first)
                await self.tools(first)
                await self.stop(first)
            finally:
                await first.close()
            await self.mid_turn()
        finally:
            self.server.stop()
            shutil.rmtree(self.work, ignore_errors=True)
            shutil.rmtree(self.shim, ignore_errors=True)
        return self.report

    async def handshake(self) -> None:
        session = await self.session()
        try:
            caps = session.init.get("agentCapabilities") or {}
            options = session.setup.get("configOptions") or []
            self.report["agy"] = {
                "version": session.version, "tested": session.tested, "steer_confirmed": session.steers_natively,
                "mcpCapabilities": caps.get("mcpCapabilities"), "sessionCapabilities": sorted(
                    (caps.get("sessionCapabilities") or {}).keys()),
                "promptCapabilities": caps.get("promptCapabilities"), "meta": caps.get("_meta"),
                "authMethods": [m.get("id") for m in session.init.get("authMethods") or []],
                "config_options": [{"id": o.get("id"), "category": o.get("category"),
                                    "current": o.get("currentValue"),
                                    "values": acp._option_values(o)} for o in options if isinstance(o, dict)],
                "models_block": bool(session.setup.get("models")), "modes": session.setup.get("modes"),
            }
        finally:
            await session.close()

    async def reply(self, session: RecordingSession) -> None:
        await session.send(ev.TurnInput(uid="reply", text="Reply with exactly the word PONG and nothing else."))
        result = summary(await collect(session))
        result["pass"] = (not result["is_error"]) and any("PONG" in t for t in result["texts"])
        self.report["1_reply"] = result

    async def tools(self, session: RecordingSession) -> None:
        before = len(self.calls(session.token))
        await session.send(ev.TurnInput(uid="tools", text=(
            "Do these steps in order. 1) Call the `echo` tool from the `stimma` MCP server with text 'probe-42'. "
            "2) Run the shell command `echo hello-from-shell` with your terminal tool. "
            "3) Reply with the single word DONE.")))
        result = summary(await collect(session))
        calls = self.calls(session.token)[before:]
        result["stimma_calls"] = [c.get("name") for c in calls if isinstance(c, dict)]
        result["tools_call_meta_keys"] = sorted({k for c in calls if isinstance(c, dict)
                                                 for k in (c.get("_meta") or {}).keys()})
        result["permission_allowed"] = list(session.allowed)
        result["permission_denied"] = list(session.denied)
        result["pass"] = "echo" in result["stimma_calls"] and not result["is_error"]
        self.report["2_tools"] = result

    async def stop(self, session: RecordingSession) -> None:
        await session.send(ev.TurnInput(uid="stop", text=(
            "Call the `slow` tool from the `stimma` MCP server with label 'stop-probe' and seconds 60, "
            "then reply OK.")))
        started = await self.wait_started("stop-probe")
        began = time.monotonic()
        await session.interrupt()
        events = await collect(session, 30)
        result = summary(events)
        result["tool_started"] = started
        result["stop_to_end_seconds"] = round(time.monotonic() - began, 2)
        await asyncio.sleep(1.0)
        result["tool_saw_cancel"] = any(e.kind == "cancelled" and e.detail == "stop-probe" for e in self.server.events)
        result["mcp_cancel_notifications"] = sum(1 for e in self.server.events if e.kind == "notifications/cancelled")
        result["pass"] = started and result["subtype"] == "interrupted"
        self.server.release("stop-probe")
        self.report["3_stop"] = result

    async def mid_turn(self) -> None:
        original = acp.STEER_TESTED_VERSIONS
        session = await self.session()
        acp.STEER_TESTED_VERSIONS = (session.version or "",)  # send the second prompt for real
        session.capabilities = acp.session_capabilities(session)
        try:
            await session.send(ev.TurnInput(uid="mid-first", text=(
                "Call the `slow` tool from the `stimma` MCP server with label 'steer-probe' and seconds 15. "
                "After it returns, reply with the single word FIRST.")))
            started = await self.wait_started("steer-probe")
            sent_at = round(time.monotonic() - session.began, 2)
            await session.send(ev.TurnInput(uid="mid-steer", opens_turn=False, text=(
                "Also: at the very end of your reply, add the word BANANA.")))
            events = await collect(session, 240)
            await asyncio.sleep(2.0)
            ends = sum(1 for e in events if isinstance(e, ev.TurnEnded))
            result = summary(events)
            finished = any(e.kind == "finished" and e.detail == "steer-probe" for e in self.server.events)
            cancelled = any(e.kind == "cancelled" and e.detail == "steer-probe" for e in self.server.events)
            texts = " ".join(result["texts"])
            verdict = "unclear"
            if cancelled or any(a.get("stopReason") == "cancelled" for a in session.answers):
                verdict = "replaces the running turn"
            elif finished and "BANANA" in texts and session.answers and len(session.answers) == 2:
                first, second = session.answers
                verdict = ("steers the running turn" if first.get("stopReason") == "end_turn"
                           and first["at"] < second["at"] and "FIRST" in texts
                           else "queues it as the next turn")
            result.update({"tool_started": started, "steer_sent_at": sent_at, "answers": session.answers,
                           "tool_finished": finished, "tool_cancelled": cancelled, "turn_ends": ends,
                           "updates_tail": session.updates[-12:], "verdict": verdict})
            self.report["4_mid_turn_prompt"] = result
        finally:
            acp.STEER_TESTED_VERSIONS = original
            await session.close()
            self.server.release("steer-probe")

    async def wait_started(self, label: str, timeout: float = 90.0) -> bool:
        try:
            async with asyncio.timeout(timeout):
                while not any(e.kind == "started" and e.detail == label for e in self.server.events):
                    await asyncio.sleep(0.1)
            return True
        except TimeoutError:
            return False


def find_agy() -> Optional[str]:
    found = shutil.which("agy")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "agy"
    return str(local) if local.exists() else None


def print_report(report: dict) -> None:
    agy = report.get("agy", {})
    print(f"agy {agy.get('version')} (tested={agy.get('tested')}), steer confirmed={agy.get('steer_confirmed')}")
    print(f"  mcpCapabilities={agy.get('mcpCapabilities')} sessionCapabilities={agy.get('sessionCapabilities')}")
    print(f"  _meta={json.dumps(agy.get('meta'))}")
    for option in agy.get("config_options") or []:
        print(f"  option {option['id']} ({option.get('category')}): current={option['current']} "
              f"values={option['values']}")
    print(f"  sessions: {report.get('sessions')}")
    for key in ("1_reply", "2_tools", "3_stop", "4_mid_turn_prompt"):
        result = report.get(key)
        if result is None:
            print(f"{key}: not run")
            continue
        verdict = result.get("verdict")
        status = "PASS" if result.get("pass") else ("SEE VERDICT" if verdict else "FAIL")
        print(f"{key}: {status} {verdict or ''}")
        for field in ("texts", "subtype", "error", "seconds", "stimma_calls", "tools_call_meta_keys",
                      "permission_allowed", "permission_denied", "stop_to_end_seconds", "tool_saw_cancel",
                      "mcp_cancel_notifications", "answers", "tool_finished", "tool_cancelled", "turn_ends",
                      "steer_sent_at", "usage"):
            if field in result:
                print(f"    {field}: {json.dumps(result[field], default=str)[:400]}")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agy", default=None)
    parser.add_argument("--home", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", default=None)
    parser.add_argument("--json", default=None, help="also write the full report here")
    args = parser.parse_args()
    if os.environ.get("STIMMA_TEST_AGY_LIVE") != "1":
        print("Refusing to run: this sends traffic on a real Antigravity plan. Set STIMMA_TEST_AGY_LIVE=1.")
        return 2
    args.agy = args.agy or find_agy()
    if not args.agy:
        print("No agy found; pass --agy.")
        return 2
    try:
        report = await Probe(args).run()
    except acp.NotReady as exc:
        print(f"agy didn't start a session: {exc.error.error_type}: {exc.error.message}")
        return 1
    print_report(report)
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
