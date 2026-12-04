"""Claude plan connection, through the unmodified Claude Code program.

Stimma runs Claude Code's own commands: ``claude auth login`` to sign in,
``claude auth status --json`` for the account, ``claude auth logout`` to sign
out (only for Stimma's own sign-in home), and the stream-json ``initialize``
request for the live model list. Stimma never reads Claude Code's
credentials and never calls Anthropic with them.

Downloads follow Anthropic's native installer: the version file for a release
channel, ``<version>/manifest.json`` with a SHA-256 per platform, and the
binary at ``<version>/<platform>/claude``.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Optional

from core.logging import get_logger

from . import model_series, programs, sessions
from .base import Model, ProgramSource
from .connection import Account, Located, ModelList, ProgramConnection, wait_for_sign_in
from .programs import ConnectionError_, ManagedProgram, Release
from .terminal import Terminal

log = get_logger(__name__)

DOWNLOAD_BASE = "https://downloads.claude.ai/claude-code-releases"
# The stable channel trails latest by about a week and skips releases with
# known regressions.
CHANNEL = "stable"

PLAN_NAMES = {
    "pro": "Pro",
    "max": "Max",
    "ultra": "Ultra",
    "team": "Team",
    "enterprise": "Enterprise",
}
AUTH_URL_HINTS = ("oauth", "authorize")
# Variables the Agent SDK sets or removes itself when it starts Claude Code.
SDK_SETS = {"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_AGENT_SDK_VERSION"}
# How long to wait for Claude Code to hand the browser its address before
# using the one it printed.
PRINTED_URL_GRACE = 5.0
URL_WATCH_SECONDS = 0.25


def client_app() -> str:
    try:
        from user_agent import get_app_version

        version = get_app_version().partition("+")[0]
        if re.fullmatch(r"[0-9A-Za-z.!+_-]+", version):
            return f"stimma/{version}"
    except Exception:
        pass
    return "stimma"


def _scrubbed(key: str, isolated: bool) -> bool:
    """Variables that would point Claude Code at another account or another app's session."""
    keep = {"CLAUDE_CODE_GIT_BASH_PATH"}
    if not isolated:
        keep |= {"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"}
    if key in keep:
        return False
    return key.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE"))


def parse_model_id(model_id: str) -> tuple[Optional[str], tuple[int, ...]]:
    """("opus", (5, 5)) from "claude-opus-5-5"; also handles "claude-3-5-sonnet-20241022"."""
    found = model_series.parse_claude(model_id)
    return (found.series, found.version) if found else (None, ())


def _model_id(item: dict) -> str:
    return str(item.get("resolvedModel") or item.get("value") or "")


def reduce_models(raw: list[dict]) -> list[Model]:
    """The newest model in each series, with Stimma's defaults marked."""
    items = [i for i in raw if isinstance(i, dict) and i.get("value") and i.get("value") != "default"]
    models = []
    for item, found in model_series.newest("claude", items, _model_id):
        efforts = [str(e) for e in item.get("supportedEffortLevels") or []] if item.get("supportsEffort", True) else []
        models.append(Model(id=_model_id(item), name=_display_name(item, found.series, found.version),
                            series=found.series, efforts=efforts))
    model_series.mark_defaults("claude", models)
    return models


def _display_name(item: dict, series: str, version: tuple[int, ...]) -> str:
    description = str(item.get("description") or "")
    first = description.split("·")[0].strip()
    if first.lower().startswith(series) and re.search(r"\d", first):
        return first
    shown = str(item.get("displayName") or "").strip()
    if not version and shown.lower().startswith(series):
        return shown
    label = series.capitalize()
    return f"{label} {'.'.join(str(v) for v in version)}" if version else label


class ClaudeConnection(ProgramConnection):
    kind = "claude"
    program_name = "Claude Code"
    service_name = "Claude"

    def __init__(self) -> None:
        self.managed = ManagedProgram("claude-code", "claude")
        self.download_base = DOWNLOAD_BASE
        self.channel = CHANNEL
        super().__init__()

    # -- finding the program -------------------------------------------------

    def own_candidates(self) -> list[tuple[Path, ProgramSource]]:
        home = Path.home()
        found: list[tuple[Path, ProgramSource]] = []
        on_path = programs.which("claude")
        candidates = [on_path] if on_path else []
        if sys.platform == "win32":
            candidates += [home / ".local" / "bin" / "claude.exe"]
            candidates = [c for c in candidates if c.suffix.lower() == ".exe"]
        else:
            candidates += [
                home / ".local" / "bin" / "claude",
                home / ".claude" / "local" / "claude",
                Path("/opt/homebrew/bin/claude"),
                Path("/usr/local/bin/claude"),
            ]
        for path in programs.user_paths(*candidates):
            found.append((path, "own"))
        if sys.platform == "darwin":
            desktop = self._desktop_copy(home)
            if desktop:
                found.append((desktop, "desktop"))
        return found

    @staticmethod
    def _desktop_copy(home: Path) -> Optional[Path]:
        """Claude Desktop's own Claude Code, under claude-code/<version>/.../claude.app."""
        root = home / "Library" / "Application Support" / "Claude" / "claude-code"
        if not root.is_dir():
            return None
        versions = [p for p in root.iterdir() if p.is_dir() and programs.VERSION_RE.match(p.name)]
        for vdir in sorted(versions, key=lambda p: programs.version_key(p.name), reverse=True):
            hits = programs.user_paths(*vdir.glob("**/claude.app/Contents/MacOS/claude"), vdir / "claude")
            if hits:
                return hits[0]
        return None

    async def latest_release(self) -> Release:
        version = (await programs.fetch_text(f"{self.download_base}/{self.channel}")).strip()
        if not programs.VERSION_RE.match(version):
            raise ConnectionError_("download_failed", "Couldn't reach the Claude Code download. Try again later.")
        manifest = json.loads(await programs.fetch_text(f"{self.download_base}/{version}/manifest.json"))
        platform_key = self.platform_key()
        entry = (manifest.get("platforms") or {}).get(platform_key)
        if not entry or not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("checksum", ""))):
            raise ConnectionError_("unsupported_platform", "Claude Code isn't available for this computer.")
        binary = entry.get("binary") or ("claude.exe" if platform_key.startswith("win32") else "claude")
        if binary not in ("claude", "claude.exe"):
            raise ConnectionError_("install_failed", "The Claude Code download didn't look right. Try again later.")
        return Release(
            version=version,
            url=f"{self.download_base}/{version}/{platform_key}/{binary}",
            checksum=entry["checksum"],
            size=int(entry["size"]) if str(entry.get("size", "")).isdigit() else None,
        )

    @staticmethod
    def platform_key() -> str:
        os_name, arch = programs.os_arch()
        if os_name == "linux" and programs.is_musl():
            return f"linux-{arch}-musl"
        return f"{os_name}-{arch}"

    # -- running it ------------------------------------------------------------

    def env(self, located: Located) -> dict:
        isolated = programs.isolated()
        env = {k: v for k, v in os.environ.items() if not _scrubbed(k, isolated)}
        if isolated:
            env["CLAUDE_CONFIG_DIR"] = str(self.managed.home)
        if located.source == "managed":
            # Stimma updates its own copy; Claude Code must not install itself elsewhere.
            env["DISABLE_AUTOUPDATER"] = "1"
            env["DISABLE_UPDATES"] = "1"
        env["CLAUDE_AGENT_SDK_CLIENT_APP"] = client_app()
        return env

    def workdir(self) -> Path:
        path = programs.programs_root() / "claude-code" / "work"
        path.mkdir(parents=True, exist_ok=True)
        return path

    async def read_account(self, located: Located) -> Account:
        res = await programs.run([str(located.path), "auth", "status", "--json"],
                                 env=self.env(located), cwd=self.workdir(), timeout=30)
        data = _json_object(res.stdout)
        if data is None:
            log.warning("claude auth status gave no JSON", code=res.code, stderr=res.stderr[-300:])
            raise RuntimeError("unreadable auth status")
        if not data.get("loggedIn"):
            return Account(signed_in=False)
        sub = str(data.get("subscriptionType") or "").lower()
        plan = PLAN_NAMES.get(sub) or (sub.replace("_", " ").title() if sub else None)
        return Account(signed_in=True, account=data.get("email") or data.get("orgName"), plan=plan)

    async def sign_in(self, entry: sessions.Entry, located: Located, headless: bool) -> None:
        session = entry.session
        url_file = self.managed.dir / f".sign-in-{secrets.token_hex(6)}.url"
        url_file.parent.mkdir(parents=True, exist_ok=True)
        url_file.unlink(missing_ok=True)
        # Claude Code opens the sign-in page through $BROWSER; the stand-in only
        # records it, and the app opens it where the person is.
        env = programs.without_browser(self.env(located), url_file)
        argv = [str(located.path), "auth", "login", "--claudeai"]
        output = bytearray()
        started = time.monotonic()

        def printed_url() -> Optional[str]:
            return programs.find_url(output.decode("utf-8", "replace"), AUTH_URL_HINTS)

        def take_output(chunk: bytes) -> None:
            output.extend(chunk)
            if headless and not session.auth_url:
                # The printed address ends on a page with a code to paste into
                # the terminal, which works from any device.
                session.auth_url = printed_url()

        async def watch_shim_url() -> None:
            # The address handed to the browser returns to Claude Code directly; prefer it.
            while not session.auth_url:
                url = programs.recorded_url(url_file, AUTH_URL_HINTS)
                if url is None and time.monotonic() - started > PRINTED_URL_GRACE:
                    url = printed_url()
                if url:
                    session.auth_url = url
                    return
                await asyncio.sleep(URL_WATCH_SECONDS)

        try:
            if headless:
                env.setdefault("TERM", "xterm-256color")
                terminal = await Terminal.spawn(argv, env=env, cwd=self.workdir())
                entry.terminal = terminal
                entry.state["process"] = terminal.proc
                terminal.on_output(take_output)
                session.terminal = True
                session.message = "Finish signing in to Claude below."
                proc = terminal.proc
            else:
                proc = await asyncio.create_subprocess_exec(
                    *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT, env=env, cwd=str(self.workdir()),
                    **programs.new_group_kwargs(),
                )
                entry.state["process"] = proc
                entry.state["stdin"] = proc.stdin
                session.message = "Complete sign-in in your browser."
                entry.state["reader"] = asyncio.create_task(_pump(proc.stdout, take_output))
                entry.state["url_watch"] = asyncio.create_task(watch_shim_url())
            await wait_for_sign_in(self, located, proc)
        finally:
            for key in ("reader", "url_watch"):
                task = entry.state.pop(key, None)
                if task:
                    task.cancel()
            url_file.unlink(missing_ok=True)

    async def program_sign_out(self, located: Located) -> None:
        await programs.run([str(located.path), "auth", "logout"], env=self.env(located),
                           cwd=self.workdir(), timeout=30)

    async def fetch_models(self, located: Located) -> list[Model]:
        """Claude Code's own model list; the last one seen, or a built-in one, when it can't give it."""
        await model_series.refresh()
        raw = await self.initialize_models(located)
        if raw:
            model_series.save_last_seen(self.kind, raw)
            return reduce_models(raw)
        saved = model_series.last_seen(self.kind)
        if saved is None:
            saved = [{"value": m["id"], "displayName": m.get("name") or m["id"]}
                     for m in model_series.fallback(self.kind)]
        return ModelList(reduce_models(saved), live=False)

    def sdk_env(self, located: Located) -> dict:
        """``env()`` for the Agent SDK, which starts Claude Code from this process's environment
        plus these: the variables Stimma keeps from Claude Code are blanked."""
        env = self.env(located)
        for key in os.environ:
            if key not in env and key not in SDK_SETS:
                env[key] = ""
        return env

    async def initialize_models(self, located: Located, timeout: float = 45.0) -> Optional[list[dict]]:
        """Claude Code's model list, from the Agent SDK's ``initialize`` response.

        No prompt is sent, so nothing runs a model. None when Claude Code can't
        answer (for example, before it is signed in).
        """
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

        options = ClaudeAgentOptions(
            cli_path=str(located.path),
            cwd=str(self.workdir()),
            env=self.sdk_env(located),
            setting_sources=[],
            system_prompt="",
            tools=[],
            extra_args={"no-session-persistence": None},
            client_app=client_app(),
        )
        client = ClaudeSDKClient(options)
        try:
            await asyncio.wait_for(client.connect(), timeout)
            info = await client.get_server_info() or {}
        except asyncio.TimeoutError:
            log.warning("claude model list timed out")
            return None
        except Exception as exc:
            log.warning("claude model list unavailable", reason=type(exc).__name__)
            return None
        finally:
            with suppress(Exception):
                await asyncio.wait_for(client.disconnect(), 10)
        models = info.get("models")
        return models if isinstance(models, list) and models else None


async def _pump(stream, sink) -> None:
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            return
        sink(chunk)


def _json_object(text: str) -> Optional[dict]:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


provider = ClaudeConnection()
