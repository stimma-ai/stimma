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
from pathlib import Path
from typing import Optional

from core.logging import get_logger

from . import programs, sessions
from .base import Model, ProgramSource
from .connection import Account, Located, ProgramConnection, wait_for_sign_in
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
DEFAULT_SERIES = {"agent": "opus", "fast": "haiku"}
AUTH_URL_HINTS = ("oauth", "authorize")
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
    base = re.sub(r"\[.*?\]$", "", model_id.strip().lower())
    tokens = [t for t in re.split(r"[-_.]", base) if t]
    if tokens and tokens[0] == "claude":
        tokens = tokens[1:]
    series = next((t for t in tokens if t.isalpha()), None)
    version = tuple(int(t) for t in tokens if t.isdigit() and len(t) <= 3)
    return series, version


def reduce_models(raw: list[dict]) -> list[Model]:
    """The newest model in each series, with Stimma's defaults marked."""
    best: dict[str, tuple[tuple[int, ...], Model]] = {}
    order: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        value = str(item.get("value") or "")
        if not value or value == "default":
            continue
        model_id = str(item.get("resolvedModel") or value)
        series, version = parse_model_id(model_id)
        if not series:
            series, version = parse_model_id(value)
        if not series:
            continue
        efforts = [str(e) for e in item.get("supportedEffortLevels") or []] if item.get("supportsEffort", True) else []
        model = Model(id=model_id, name=_display_name(item, series, version), series=series, efforts=efforts)
        if series not in best:
            order.append(series)
            best[series] = (version, model)
        elif version > best[series][0]:
            best[series] = (version, model)
    models = [best[s][1] for s in order]
    for role, series in DEFAULT_SERIES.items():
        for model in models:
            if model.series == series:
                model.default_for.append(role)  # type: ignore[arg-type]
    return models


def _display_name(item: dict, series: str, version: tuple[int, ...]) -> str:
    description = str(item.get("description") or "")
    first = description.split("·")[0].strip()
    if first.lower().startswith(series) and re.search(r"\d", first):
        return first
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
        raw = await self.initialize_models(located)
        return reduce_models(raw)

    async def initialize_models(self, located: Located, timeout: float = 45.0) -> list[dict]:
        """Ask Claude Code for its model list with the stream-json ``initialize`` request.

        No prompt is sent, so nothing runs a model.
        """
        argv = [
            str(located.path), "--output-format", "stream-json", "--verbose",
            "--input-format", "stream-json", "--setting-sources=", "--no-session-persistence",
            "--system-prompt", "",
        ]
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=self.env(located), cwd=str(self.workdir()),
            limit=16 * 1024 * 1024, **programs.new_group_kwargs(),
        )
        request_id = f"stimma_{secrets.token_hex(4)}"
        request = {"type": "control_request", "request_id": request_id,
                   "request": {"subtype": "initialize", "hooks": None}}
        try:
            assert proc.stdin and proc.stdout
            proc.stdin.write((json.dumps(request) + "\n").encode())
            await proc.stdin.drain()

            async def read_response() -> list[dict]:
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        return []
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if msg.get("type") != "control_response":
                        continue
                    resp = msg.get("response") or {}
                    if resp.get("request_id") not in (None, request_id):
                        continue
                    body = resp.get("response") or {}
                    models = body.get("models")
                    return models if isinstance(models, list) else []

            return await asyncio.wait_for(read_response(), timeout)
        except asyncio.TimeoutError:
            log.warning("claude model list timed out")
            return []
        finally:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                programs.kill_tree(proc)
                await proc.wait()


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
