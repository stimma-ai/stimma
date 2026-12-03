"""Antigravity plan connection, through the unmodified Antigravity CLI (``agy``).

Stimma runs agy's own commands: ``agy acp --login`` to sign in with Google
(the user pastes the code Google shows), ``agy usage --json`` to learn whether
the user is signed in and whether a plan limit is hit, ``agy models`` for the
live model list, and the ACP ``logout`` request to sign out of Stimma's own
sign-in home. Stimma identifies itself as Stimma and never reads agy's tokens.

Downloads follow Google's installer: a per-platform manifest with the version,
the download address and a SHA-512.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Optional

from core.logging import get_logger

from . import programs, sessions
from .base import Limit, Model, ProgramSource, SessionInput
from .connection import Account, Located, ProgramConnection, wait_for_sign_in
from .programs import ConnectionError_, ManagedProgram, Release

log = get_logger(__name__)

MANIFEST_BASE = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
DOWNLOAD_PREFIX = "https://storage.googleapis.com/antigravity-public/antigravity-cli/"
EFFORT_ORDER = ("minimal", "low", "medium", "high", "xhigh", "max")
DEFAULT_SERIES = {"agent": "neon", "fast": "hydrogen"}
SIGN_IN_URL_HINTS = ("accounts.google.com",)
CODE_PROMPT = "Paste the code from the Google sign-in page."
WINDOWS = {"weekly": "weekly", "5h": "5-hour"}

# Variables that would sign agy in some other way than the user's Google account.
SCRUBBED = {
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_GENAI_USE_VERTEXAI",
    "GCLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT", "AGY_ADC_AUTH", "AGY_ACP_CCPA_PROJECT",
    "AGY_ACP_ENABLE_OAUTH", "GOOGLE_GEMINI_BASE_URL",
}


def parse_models_text(text: str) -> list[tuple[str, str]]:
    """``agy models`` prints one ``<id>\\t<name>`` line per model."""
    rows = []
    for line in programs.strip_ansi(text).splitlines():
        parts = [p.strip() for p in re.split(r"\t+|\s{2,}", line.strip(), maxsplit=1)]
        if len(parts) == 2 and re.fullmatch(r"[a-z0-9][a-z0-9._-]*", parts[0]):
            rows.append((parts[0], parts[1]))
    return rows


def split_model_id(model_id: str) -> tuple[str, Optional[str], Optional[str], tuple[int, ...]]:
    """("gemini-4-neon", "high", "neon", (4,)) from "gemini-4-neon-high"."""
    tokens = model_id.lower().split("-")
    effort = tokens[-1] if tokens and tokens[-1] in EFFORT_ORDER else None
    base_tokens = tokens[:-1] if effort else tokens
    words = [t for t in base_tokens if t.isalpha() and t != "gemini"]
    series = words[-1] if words else None
    version = tuple(int(t) for t in base_tokens if t.isdigit())
    return "-".join(base_tokens), effort, series, version


def reduce_models(rows: list[tuple[str, str]]) -> list[Model]:
    """Gemini models only, newest per series, efforts folded into one entry.

    The ``id`` is the model without its effort suffix; agy's own ids append
    ``-<effort>`` (e.g. ``gemini-4-neon-high``).
    """
    groups: dict[str, dict] = {}
    order: list[str] = []
    for model_id, name in rows:
        if not model_id.startswith("gemini-") or "orchestrator" in model_id:
            continue
        base, effort, series, version = split_model_id(model_id)
        if not series:
            continue
        group = groups.get(series)
        if group is None or version > group["version"]:
            if group is None:
                order.append(series)
            group = {"version": version, "base": base, "name": re.sub(r"\s*\([^)]*\)\s*$", "", name).strip(),
                     "efforts": set()}
            groups[series] = group
        if base == group["base"] and effort:
            group["efforts"].add(effort)
    models = []
    for series in order:
        g = groups[series]
        efforts = [e for e in EFFORT_ORDER if e in g["efforts"]]
        model = Model(id=g["base"], name=g["name"] or series.capitalize(), series=series, efforts=efforts)
        for role, wanted in DEFAULT_SERIES.items():
            if series == wanted:
                model.default_for.append(role)  # type: ignore[arg-type]
        models.append(model)
    return models


def parse_usage(stdout: str, stderr: str) -> Optional[Account]:
    """Read ``agy usage --json``. None when the output says nothing either way."""
    text = stdout.strip()
    data = None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
    if isinstance(data, dict) and str(data.get("status", "")).upper() == "SUCCESS":
        return Account(signed_in=True, limit=_gemini_limit(data))
    if re.search(r"sign in|signed in|log ?in|not logged", stderr + stdout, re.I):
        return Account(signed_in=False)
    return None


def _gemini_limit(data: dict) -> Optional[Limit]:
    groups = (((data.get("command") or {}).get("data") or {}).get("groups")) or []
    for group in groups:
        if not str(group.get("name", "")).lower().startswith("gemini"):
            continue
        for bucket in group.get("buckets") or []:
            try:
                remaining = float(bucket.get("remaining_fraction", 1))
            except (TypeError, ValueError):
                continue
            if remaining <= 0:
                window = str(bucket.get("window") or "")
                return Limit(resets_at=bucket.get("reset_time"), window=WINDOWS.get(window, window or None))
    return None


class AntigravityConnection(ProgramConnection):
    kind = "antigravity"
    program_name = "Antigravity CLI"
    service_name = "Antigravity"
    status_ttl = 30.0

    def __init__(self) -> None:
        self.managed = ManagedProgram("antigravity-cli", "agy")
        self.manifest_base = MANIFEST_BASE
        self.download_prefix = DOWNLOAD_PREFIX
        super().__init__()

    # -- finding the program -------------------------------------------------

    def own_candidates(self) -> list[tuple[Path, ProgramSource]]:
        home = Path.home()
        on_path = programs.which("agy")
        candidates = [on_path] if on_path else []
        if sys.platform == "win32":
            local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
            candidates.append(local / "agy" / "bin" / "agy.exe")
            candidates = [c for c in candidates if c.suffix.lower() == ".exe"]
        else:
            candidates.append(home / ".local" / "bin" / "agy")
        return [(p, "own") for p in programs.user_paths(*candidates)]

    @staticmethod
    def platform_key() -> str:
        os_name, arch = programs.os_arch()
        name = {"darwin": "darwin", "linux": "linux", "win32": "windows"}[os_name]
        cpu = {"x64": "amd64", "arm64": "arm64"}[arch]
        musl = "_musl" if os_name == "linux" and programs.is_musl() else ""
        return f"{name}_{cpu}{musl}"

    async def latest_release(self) -> Release:
        manifest = json.loads(await programs.fetch_text(f"{self.manifest_base}/{self.platform_key()}.json"))
        version = str(manifest.get("version", ""))
        url = str(manifest.get("url", ""))
        sha512 = str(manifest.get("sha512", "")).lower()
        if (not re.fullmatch(r"\d+\.\d+\.\d+", version) or not url.startswith(self.download_prefix)
                or not re.fullmatch(r"[0-9a-f]{128}", sha512)):
            raise ConnectionError_("install_failed", "The Antigravity CLI download didn't look right. Try again later.")
        if url.endswith(".tar.gz"):
            member = "antigravity"
        elif url.endswith(".exe"):
            member = None
        else:
            raise ConnectionError_("unsupported_platform", "The Antigravity CLI isn't available for this computer.")
        return Release(version=version, url=url, checksum=sha512, algorithm="sha512", archive_member=member)

    # -- running it ------------------------------------------------------------

    def home(self) -> Path:
        """Where agy keeps its settings and sign-in: Stimma's own home when isolated."""
        return self.managed.home if programs.isolated() else Path.home()

    def env(self, located: Located) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in SCRUBBED}
        if programs.isolated():
            home = str(self.managed.home)
            env["HOME"] = home
            if sys.platform == "win32":
                env["USERPROFILE"] = home
            elif sys.platform.startswith("linux"):
                # Keep the sign-in in agy's file storage in Stimma's home rather than
                # the desktop keyring, which every agy home on this computer shares.
                env["DBUS_SESSION_BUS_ADDRESS"] = "disabled:"
        if located.source == "managed":
            env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        return env

    def workdir(self) -> Path:
        path = programs.programs_root() / "antigravity-cli" / "work"
        path.mkdir(parents=True, exist_ok=True)
        return path

    async def read_account(self, located: Located) -> Account:
        res = await programs.run([str(located.path), "usage", "--json"], env=self.env(located),
                                 cwd=self.workdir(), timeout=45)
        acct = parse_usage(res.stdout, res.stderr)
        if acct is None:
            log.warning("agy usage gave no answer", code=res.code, stderr=res.stderr[-300:])
            raise RuntimeError("unreadable usage")
        if acct.signed_in:
            acct.account = self._account_from_logs()
        return acct

    def _account_from_logs(self) -> Optional[str]:
        """The signed-in Google account, as agy's newest log records it."""
        log_dir = self.home() / ".gemini" / "antigravity-cli" / "log"
        try:
            logs = sorted(log_dir.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
        except OSError:
            return None
        for path in logs:
            try:
                text = path.read_text(errors="replace")[-2_000_000:]
            except OSError:
                continue
            found = re.findall(r"applyAuthResult: email=([^,\s]+@[^,\s]+)", text)
            if found:
                return found[-1]
        return None

    async def sign_in(self, entry: sessions.Entry, located: Located, headless: bool) -> None:
        session = entry.session
        url_file = self.managed.dir / f".sign-in-{secrets.token_hex(6)}.url"
        url_file.parent.mkdir(parents=True, exist_ok=True)
        url_file.unlink(missing_ok=True)
        # agy opens Google's page with xdg-open (open on macOS); the stand-ins on
        # its PATH only record it, and the app opens it where the person is.
        env = programs.without_browser(self.env(located), url_file)
        proc = await asyncio.create_subprocess_exec(
            str(located.path), "acp", "--login",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=env, cwd=str(self.workdir()), **programs.new_group_kwargs(),
        )
        entry.state["process"] = proc
        entry.state["stdin"] = proc.stdin
        entry.state["since_input"] = bytearray()
        session.message = "Opening Google sign-in…"
        output = bytearray()

        def take_output(chunk: bytes) -> None:
            output.extend(chunk)
            since = entry.state["since_input"]
            since.extend(chunk)
            if not session.auth_url:
                session.auth_url = (programs.find_url(output.decode("utf-8", "replace"), SIGN_IN_URL_HINTS)
                                    or programs.recorded_url(url_file, SIGN_IN_URL_HINTS))
            if session.auth_url and re.search(rb"paste", bytes(since), re.I):
                since.clear()
                session.phase = "waiting_for_input"
                session.input = SessionInput(kind="code", prompt=CODE_PROMPT)
                session.message = ("Sign in with Google, then paste the code here." if headless
                                   else "Sign in with Google in your browser, then paste the code here.")

        reader = asyncio.create_task(_pump(proc.stdout, take_output))
        try:
            await proc.wait()
            await asyncio.wait_for(reader, 5)
            await wait_for_sign_in(self, located, proc)
        finally:
            reader.cancel()
            url_file.unlink(missing_ok=True)

    async def deliver_input(self, entry: sessions.Entry, text: str) -> None:
        code = text.strip()
        if not code or len(code) > 4096 or "\n" in code:
            return
        session = entry.session
        session.phase = "signing_in"
        session.input = None
        session.message = "Checking the code…"
        entry.state.get("since_input", bytearray()).clear()
        await super().deliver_input(entry, code)

    async def program_sign_out(self, located: Located) -> None:
        """Sign out through agy's ACP server, which clears its own saved sign-in."""
        proc = await asyncio.create_subprocess_exec(
            str(located.path), "acp", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=self.env(located), cwd=str(self.workdir()),
            limit=16 * 1024 * 1024, **programs.new_group_kwargs(),
        )
        try:
            await asyncio.wait_for(_acp_logout(proc), 30)
        finally:
            programs.kill_tree(proc)
            await proc.wait()

    async def fetch_models(self, located: Located) -> list[Model]:
        try:
            res = await programs.run([str(located.path), "models"], env=self.env(located),
                                     cwd=self.workdir(), timeout=45)
        except asyncio.TimeoutError:
            log.warning("agy models timed out")
            return []
        return reduce_models(parse_models_text(res.stdout))


async def _acp_logout(proc) -> None:
    from user_agent import get_app_version

    async def call(request_id: int, method: str, params: dict) -> dict:
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method,
                                      "params": params}) + "\n").encode())
        await proc.stdin.drain()
        while True:
            line = await proc.stdout.readline()
            if not line:
                raise RuntimeError("agy closed the connection")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == request_id:
                if msg.get("error"):
                    raise RuntimeError(str(msg["error"].get("message", "error")))
                return msg.get("result") or {}

    init = await call(1, "initialize", {
        "protocolVersion": 1,
        "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
        "clientInfo": {"name": "stimma", "title": "Stimma", "version": get_app_version()},
    })
    if "logout" not in (((init.get("agentCapabilities") or {}).get("auth")) or {}):
        raise RuntimeError("this agy can't sign out over ACP")
    await call(2, "logout", {})


async def _pump(stream, sink) -> None:
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            return
        sink(chunk)


provider = AntigravityConnection()
