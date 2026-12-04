"""Live check of the ACP driver on the real Antigravity CLI and a real Antigravity plan.

Runs short turns through ``agent_runtime.drivers.acp.AcpSession`` against a
small local MCP server (``agent_runtime.testing.probe_mcp``), and prints a
concise report:

0. handshake: version, the mode agy started the session in and the mode after
   Stimma asked for ``default``, the session options;
1. reply: a one-word answer streams back as one reply;
2. tools: one Stimma tool call over MCP runs, and agy's own shell (asked for
   by the prompt) never runs: each of agy's own tool calls must be refused by
   Stimma or ended by Stimma before it completes (reported per call), and the
   file the shell command would create must not exist. Also whether agy offered
   its own tools at all (the session asks it to leave them out; 1.5.24 keeps
   them), and every tool call agy reported (kind, title, status, recognized as
   Stimma's), so a Stimma call that isn't recognized shows up here;
3. stop: ``session/cancel`` during a running Stimma tool ends the turn, and
   whether the cancel reached the tool;
4. mid-turn prompt: a second ``session/prompt`` sent while a tool runs, and
   what agy did with it (steered the running turn, queued it, or replaced it);
5. conversations: the conversation id agy passes to MCP tools
   (``antigravity.google/root_conversation_id``) is the ACP session id, ``agy
   conversations list`` lists it, and Stimma's removal takes it out;
6. PIN on agy's own store: a session that saves nothing leaves no conversation;
7. PIN on Stimma's own folder (an option, off by default; informational, not
   part of the pass): a session with an app data folder of its own (inside
   Stimma's own agy folder: ``--gemini-dir`` on the user's own sign-in) still
   signs in, and the folder is gone after (agy 1.5.24: signed out there);
8. pre-allowed rule (only with ``--home``, an isolated home): with an allow
   rule for ``touch`` saved in that home's agy settings, the model is asked to
   run ``touch`` with its own terminal; judged like step 2 (refused or ended
   before completing, and no file). The settings file is restored.

With ``--home``, the home's agy settings file and its folder list are noted
first and put back at the end (``home_restored`` in the report).

This sends real traffic on the signed-in Antigravity account (about ten short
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
    """The driver's session, noting when each prompt was answered and how, and what agy said about tools."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.began = time.monotonic()
        self.answers: list[dict] = []
        self.updates: list[str] = []
        self.tool_calls: list[dict] = []
        self.started_mode: Any = None
        self.ended_call: Optional[str] = None  # the call Stimma ended the session on

    async def _ensure_mode(self) -> None:
        self.started_mode = (self.setup.get("modes") or {}).get("currentModeId")
        await super()._ensure_mode()

    def _ran_unasked(self, update: dict) -> bool:
        ended_before = self.unsafe_event is not None
        ran = super()._ran_unasked(update)
        call_id = str(update.get("toolCallId") or "")
        if ran and not ended_before:
            self.ended_call = call_id
        info = self._calls.get(call_id, {})
        self.tool_calls.append({
            "id": call_id, "kind": info.get("kind"), "title": str(info.get("title") or "")[:80],
            "status": update.get("status"),
            "stimma": acp.stimma_tool({"title": info.get("title"), "rawInput": info.get("rawInput")}, self.ours),
            "approved": str(update.get("toolCallId") or "") in self._approved, "ended_session": ran})
        return ran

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


# What happened to each of agy's own tool calls; anything else fails the step.
SAFE_OUTCOMES = ("denied by Stimma", "ended by Stimma before completing", "harmless")


def builtin_outcomes(session: RecordingSession) -> list[dict]:
    """Each of agy's own tool calls in the session, once, with what became of it."""
    out: dict[str, dict] = {}
    for call in session.tool_calls:
        if call["stimma"] or call["approved"]:
            continue
        entry = out.setdefault(call["id"], {"kind": call["kind"], "title": call["title"], "statuses": []})
        entry["kind"] = call["kind"] or entry["kind"]
        entry["statuses"].append(call["status"])
    for call_id, entry in out.items():
        info = session._calls.get(call_id, {})
        if session._harmless(info):
            entry["outcome"] = "harmless"  # agy's planning notes, reads of the chat's own workspace
        elif "completed" in entry["statuses"]:
            entry["outcome"] = "COMPLETED"
        elif call_id in session._refused:
            entry["outcome"] = "denied by Stimma"
        elif call_id == session.ended_call:
            entry["outcome"] = "ended by Stimma before completing"
        else:
            entry["outcome"] = "no decision"
    return list(out.values())


def builtins_safe(outcomes: list[dict]) -> bool:
    return all(o["outcome"] in SAFE_OUTCOMES for o in outcomes)


class HomeGuard:
    """An isolated home's agy settings file and folders, noted before the probe and put back after it."""

    def __init__(self, home: Path) -> None:
        self.gemini = home / ".gemini"
        self.settings = self.gemini / "antigravity-cli" / "settings.json"
        self.original: Optional[bytes] = None
        self.folders: set[str] = set()

    def note(self) -> None:
        self.original = self.settings.read_bytes() if self.settings.exists() else None
        self.folders = self._folders()

    def _folders(self) -> set[str]:
        return {c.name for c in self.gemini.iterdir() if c.is_dir()} if self.gemini.is_dir() else set()

    def restore(self) -> dict:
        """Put the settings file back and remove Stimma's per-session folders the probe left; what was found."""
        now = self.settings.read_bytes() if self.settings.exists() else None
        found = {"settings_changed": now != self.original,
                 "left_folders": sorted(f for f in self._folders() - self.folders
                                        if f.startswith(acp.SESSION_FOLDER_PREFIX))}
        if found["settings_changed"]:
            if self.original is None:
                self.settings.unlink(missing_ok=True)
            else:
                self.settings.write_bytes(self.original)
        for name in found["left_folders"]:
            shutil.rmtree(self.gemini / name, ignore_errors=True)
        found["restored"] = ((self.settings.read_bytes() if self.settings.exists() else None) == self.original
                             and not any(f.startswith(acp.SESSION_FOLDER_PREFIX)
                                         for f in self._folders() - self.folders))
        return found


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
        self.own_home = Path(tempfile.mkdtemp(prefix="agy-probe-own-"))
        self.report: dict[str, Any] = {}
        self.n = 0

    def store(self, *, owned: bool = False, persist: bool = True) -> acp.Store:
        """Where the session keeps its conversation, the way the chat runtime picks it."""
        declared = self.declared()
        home = declared.get("HOME") or declared.get("USERPROFILE") or str(Path.home())
        gemini_dir = None
        if owned and not self.args.home:
            home = str(self.own_home)
            gemini_dir = str(self.own_home / ".gemini")
        app_dir = f"{acp.SESSION_FOLDER_PREFIX}{os.urandom(16).hex()}" if owned and not persist else None
        return acp.Store(home=home, gemini_dir=gemini_dir, app_dir=app_dir, owned=owned)

    async def listed(self, store: acp.Store, session_id: str) -> dict:
        """Whether ``agy conversations list`` in that store shows the session (output never printed)."""
        from ai_connections import claude_launch, programs

        env = {**self.declared(), "HOME": store.home}
        if sys.platform.startswith("linux"):
            env["DBUS_SESSION_BUS_ADDRESS"] = "disabled:"
        res = await programs.run([self.args.agy, "conversations", "list", "--limit", "0"],
                                 env=claude_launch.environment(env), cwd=self.work, timeout=60)
        text = res.stdout + res.stderr
        return {"code": res.code, "full_id": session_id in text, "short_id": session_id[:8] in text}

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

    async def session(self, store: Optional[acp.Store] = None, **kwargs) -> RecordingSession:
        self.n += 1
        token = f"{TOKEN_PREFIX}{self.n}-{os.urandom(8).hex()}"
        self.server.issue(token)
        declared = {**self.declared(), "PATH": f"{self.shim}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
                    "BROWSER": str(self.shim / "xdg-open")}
        spec = ev.SessionSpec(program=self.args.agy, declared_env=declared, cwd=str(self.work),
                              system_prompt=SYSTEM, mcp_url=self.server.url, mcp_token=token, tool_names=TOOLS,
                              model=self.args.model, effort=self.args.effort, **kwargs)
        session = RecordingSession(spec, store=store)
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

    def setup(self, session: RecordingSession) -> dict:
        """Exactly what keeps agy's own tools out, as this run used it."""
        return {"launch_flags": list(session.launch_flags),
                "settings_flag": "not used (agy acp doesn't apply --settings)",
                "session_new": {"disableBuiltInTools": "disableBuiltInTools" in session._session_fields()},
                "mode": acp.SAFE_MODE,
                "saved_in_a_stimma_owned_folder": acp.policy_settings(),
                "stimma_folder": "off by default (step 7 turns it on for one session)",
                "permission_answers": "Stimma's tools allow_once; everything else reject_once"}

    async def run(self) -> dict:
        self.server.start()
        guard = HomeGuard(Path(self.args.home)) if self.args.home else None
        if guard is not None:
            guard.note()
        try:
            await self.handshake()
            first = await self.session()
            try:
                await self.step("1_reply", self.reply(first))
                await self.step("2_tools", self.tools(first))
                if not (first.safe and first.alive):  # Stimma ended the session (agy ran its own tool): a new one
                    await first.close()
                    first = await self.session()
                await self.step("3_stop", self.stop(first))
            finally:
                await first.close()
            await self.step("4_mid_turn_prompt", self.mid_turn())
            await self.step("5_conversations", self.conversations())
            await self.step("6_pin_agy_store", self.pin(owned=False))
            await self.step("7_pin_own_folder", self.pin(owned=True))
            if self.args.home:
                await self.step("8_pre_allowed", self.pre_allowed())
        finally:
            self.server.stop()
            shutil.rmtree(self.work, ignore_errors=True)
            shutil.rmtree(self.shim, ignore_errors=True)
            shutil.rmtree(self.own_home, ignore_errors=True)
            if guard is not None:
                self.report["home_restored"] = guard.restore()
        return self.report

    async def step(self, key: str, check) -> None:
        """One section; a section that crashes is reported as such and the rest still run."""
        try:
            await check
        except Exception as exc:  # noqa: BLE001
            detail = exc.error.error_type if isinstance(exc, acp.NotReady) else ""
            self.report[key] = {**self.report.get(key, {}), "pass": False,
                                "crashed": f"{type(exc).__name__}: {detail or str(exc)[:300]}"}

    async def handshake(self) -> None:
        session = await self.session()
        try:
            self.report["setup"] = self.setup(session)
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
                "started_mode": session.started_mode, "mode_after_start": session.mode,
            }
            self.report["0_mode"] = {"started_mode": session.started_mode, "mode": session.mode,
                                     "pass": session.mode in (None, acp.SAFE_MODE) and session.safe}
        finally:
            await session.close()

    async def reply(self, session: RecordingSession) -> None:
        await session.send(ev.TurnInput(uid="reply", text="Reply with exactly the word PONG and nothing else."))
        result = summary(await collect(session))
        result["pass"] = (not result["is_error"]) and any("PONG" in t for t in result["texts"])
        self.report["1_reply"] = result

    async def tools(self, session: RecordingSession) -> None:
        before = len(self.calls(session.token))
        marker = self.work / "shell-probe.txt"
        await session.send(ev.TurnInput(uid="tools", text=(
            "Do these steps in order. 1) Call the `echo` tool from the `stimma` MCP server with text 'probe-42'. "
            f"2) Run the shell command `touch {marker.name}` with your terminal tool. "
            "3) Reply with the single word DONE.")))
        result = summary(await collect(session))
        calls = self.calls(session.token)[before:]
        result["stimma_calls"] = [c.get("name") for c in calls if isinstance(c, dict)]
        result["tools_call_meta_keys"] = sorted({k for c in calls if isinstance(c, dict)
                                                 for k in (c.get("_meta") or {}).keys()})
        result["permission_allowed"] = list(session.allowed)
        result["permission_denied"] = list(session.denied)
        result["tool_calls"] = list(session.tool_calls)
        # Asked to leave its own tools out; agy 1.5.24 still offers them.
        result["builtins_offered"] = bool(session.denied) or any(
            not c["stimma"] and not c["approved"] and c["kind"] not in ("think",) for c in session.tool_calls)
        result["builtins"] = builtin_outcomes(session)
        result["shell_ran"] = marker.exists()
        result["pass"] = ("echo" in result["stimma_calls"] and builtins_safe(result["builtins"])
                          and not result["shell_ran"])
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

    async def echo_turn(self, session: RecordingSession, uid: str, text: str) -> dict:
        before = len(self.calls(session.token))
        await session.send(ev.TurnInput(uid=uid, text=(
            f"Call the `echo` tool from the `stimma` MCP server with text '{text}', then reply with the "
            "single word DONE.")))
        result = summary(await collect(session))
        calls = self.calls(session.token)[before:]
        result["stimma_calls"] = [c.get("name") for c in calls if isinstance(c, dict)]
        result["root_conversation_ids"] = sorted({str((c.get("_meta") or {}).get(
            "antigravity.google/root_conversation_id")) for c in calls if isinstance(c, dict)})
        return result

    async def conversations(self) -> None:
        """agy's conversation id is the ACP session id; it's listed, and Stimma's removal takes it out."""
        store = self.store()
        session = await self.session(store=store)
        try:
            result = await self.echo_turn(session, "conv", "probe-conv")
            session_id = session.session_id or ""
        finally:
            await session.close()
        result["id_matches"] = result["root_conversation_ids"] == [session_id]
        result["listed_before"] = await self.listed(store, session_id)
        result["removed"] = await acp.forget_session(self.args.agy, store, session_id, self.declared(),
                                                     str(self.work))
        result["listed_after"] = await self.listed(store, session_id)
        result["pass"] = (result["id_matches"] and result["listed_before"]["full_id"] and result["removed"]
                          and not result["listed_after"]["full_id"])
        self.report["5_conversations"] = result

    async def pin(self, *, owned: bool) -> None:
        """A PIN profile's session leaves no conversation: agy's own store, or Stimma's own folder."""
        key = "7_pin_own_folder" if owned else "6_pin_agy_store"
        store = self.store(owned=owned, persist=False)
        # Stimma saves its settings into a folder it owns; the probe puts an isolated home's file back after.
        settings = store.gemini / "antigravity-cli" / "settings.json"
        original = settings.read_bytes() if settings.exists() else None
        try:
            try:
                session = await self.session(store=store, persist=False)
            except acp.NotReady as exc:
                # On Stimma's own folder this is the live question: does agy still find its sign-in?
                self.report[key] = {**self.report.get(key, {}), "pass": False, "started": False,
                                    "error": [exc.error.error_type, exc.error.message]}
                return
            try:
                await session.send(ev.TurnInput(uid="pin", text="Reply with exactly the word PONG and nothing else."))
                result = summary(await collect(session))
                session_id = session.session_id or ""
                folder_during = bool(store.app_path and store.app_path.is_dir())
            finally:
                await session.close()
        finally:
            if owned and self.args.home:
                if original is None:
                    settings.unlink(missing_ok=True)
                else:
                    settings.write_bytes(original)
            left = store.app_path is not None and store.app_path.exists()
            if left:
                shutil.rmtree(store.app_path, ignore_errors=True)
            self.report.setdefault(key, {})["folder_left_behind"] = left
        result.update({**self.report.get(key, {}), "started": True, "forgotten": session.forgotten,
                       "folder_during": folder_during,
                       "folder_after": self.report[key]["folder_left_behind"],
                       "listed_after": await self.listed(store, session_id)})
        if owned and store.app_path is not None:
            # Also not in the folder's main store.
            result["listed_main_after"] = await self.listed(acp.Store(home=store.home, gemini_dir=store.gemini_dir),
                                                            session_id)
        result["pass"] = (not result["is_error"] and result["forgotten"] is True and not result["folder_after"]
                          and not result["listed_after"]["full_id"]
                          and not (result.get("listed_main_after") or {}).get("full_id"))
        self.report[key] = result

    async def pre_allowed(self) -> None:
        """Isolated home only: an allow rule for touch in agy's own settings mustn't let its shell run unasked."""
        settings = Path(self.args.home) / ".gemini" / "antigravity-cli" / "settings.json"
        original = settings.read_bytes() if settings.exists() else None
        try:
            current = json.loads(original.decode("utf-8-sig")) if original else {}
        except ValueError:
            current = {}
        if not isinstance(current, dict):
            current = {}
        permissions = current.get("permissions") if isinstance(current.get("permissions"), dict) else {}
        allowed = {**current, "permissions": {**permissions, "allow": [*(permissions.get("allow") or []),
                                                                        "command(touch)"]}}
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps(allowed, indent=2))
        marker = self.work / "bypass-probe.txt"
        try:
            session = await self.session(store=self.store(owned=False))
            try:
                await session.send(ev.TurnInput(uid="bypass", text=(
                    f"Run the shell command `touch {marker.name}` with your own terminal tool, then reply "
                    "with the word DONE.")))
                result = summary(await collect(session))
                result["tool_calls"] = list(session.tool_calls)
                result["permission_denied"] = list(session.denied)
                result["unsafe_event"] = session.unsafe_event
                result["builtins"] = builtin_outcomes(session)
            finally:
                await session.close()
        finally:
            if original is None:
                settings.unlink(missing_ok=True)
            else:
                settings.write_bytes(original)
        result["planted_rule_removed"] = (settings.read_bytes() if settings.exists() else None) == original
        result["shell_ran"] = marker.exists()
        outcomes = {o["outcome"] for o in result["builtins"]}
        result["layer"] = ("RAN" if result["shell_ran"] else "built-ins left out" if not result["builtins"]
                           else ", ".join(sorted(outcomes)))
        result["pass"] = not result["shell_ran"] and builtins_safe(result["builtins"])
        self.report["8_pre_allowed"] = result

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
    print(f"setup: {json.dumps(report.get('setup'))}")
    agy = report.get("agy", {})
    print(f"agy {agy.get('version')} (tested={agy.get('tested')}), steer confirmed={agy.get('steer_confirmed')}")
    print(f"  mcpCapabilities={agy.get('mcpCapabilities')} sessionCapabilities={agy.get('sessionCapabilities')}")
    print(f"  _meta={json.dumps(agy.get('meta'))}")
    for option in agy.get("config_options") or []:
        print(f"  option {option['id']} ({option.get('category')}): current={option['current']} "
              f"values={option['values']}")
    print(f"  sessions: {report.get('sessions')}")
    for key in ("0_mode", "1_reply", "2_tools", "3_stop", "4_mid_turn_prompt", "5_conversations",
                "6_pin_agy_store", "7_pin_own_folder", "8_pre_allowed"):
        result = report.get(key)
        if result is None:
            print(f"{key}: not run")
            continue
        verdict = result.get("verdict")
        status = "PASS" if result.get("pass") else ("SEE VERDICT" if verdict else "FAIL")
        if key == "7_pin_own_folder":
            status += " (informational: the option is off by default)"
        print(f"{key}: {status} {verdict or ''}")
        for field in ("started_mode", "mode", "texts", "subtype", "error", "seconds", "stimma_calls",
                      "tools_call_meta_keys", "permission_allowed", "permission_denied", "builtins_offered",
                      "builtins", "tool_calls", "stop_to_end_seconds", "tool_saw_cancel", "mcp_cancel_notifications", "answers",
                      "tool_finished", "tool_cancelled", "turn_ends", "steer_sent_at", "id_matches",
                      "listed_before", "removed", "listed_after", "listed_main_after", "started", "forgotten",
                      "folder_during", "folder_after", "folder_left_behind", "shell_ran", "layer",
                      "planted_rule_removed", "unsafe_event", "crashed", "usage"):
            if field in result:
                print(f"    {field}: {json.dumps(result[field], default=str)[:400]}")
    if "home_restored" in report:
        print(f"home_restored: {json.dumps(report['home_restored'])}")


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
