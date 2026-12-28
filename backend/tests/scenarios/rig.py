"""The scenario rig: a real Stimma backend in its own process, every chat driver aimed at one scripted model.

A scenario is written once and run against every driver. The rig starts the
backend the way the app does (``main.py``) in a throwaway data folder, with
the fake generation backend switched on (``STIMMA_TEST_PROVIDER``), and
declares one connection per driver, all pointed at the same
:class:`~agent_runtime.testing.fake_model.FakeModelServer`:

- ``local``: Pydantic AI in process, OpenAI Chat Completions (a local server)
- ``openai``: Pydantic AI in process, OpenAI Responses (an API key; the
  ChatGPT plan speaks the same wire to a pinned address)
- ``anthropic``: Pydantic AI in process, Anthropic Messages (an API key)
- ``claude``: the unmodified Claude Code binary through the Agent SDK, its
  model address declared the way an enterprise gateway declares it
- ``agy``: the ACP driver against the stand-in ``agy acp``
  (``fake_acp_agent``) in model mode, which runs its own small agent loop on
  the fake model's Chat Completions wire
- ``agy-real``: the unmodified ``agy`` on a Gemini API key, its model address
  declared on the connection (``GOOGLE_GEMINI_BASE_URL``), speaking the fake
  model's Gemini wire. Fake-endpoint mode only (below).

Fake-endpoint mode (``STIMMA_FAKE_ENDPOINTS=1``, started through
``tools/stimma test scenarios --real``) runs the real Claude Code and agy
sealed off from the network (``agent_runtime.testing.fake_endpoints``): a
loopback-only namespace, a trap proxy, Stimma isolated (its own managed
copies of both programs, seeded from the prepared binary cache, in homes
under the rig's folder), the dummy key checked on every model request, and
a postflight check that fails the run if anything else was used. The
stand-in agy isn't available there (isolated, Stimma runs its managed agy).

So one script of model turns (:class:`Reply` with :class:`ToolCall`) drives
any of them. Tool names are written bare (``run_code``); the rig renames a
call to the name the request offered (Claude's ``mcp__stimma__run_code``).

Scenarios check the runtime's records, never the model's wording: chat
items, the job ledger (``runtime_jobs``), generation intents
(``runtime_intents``), pauses, inputs and the generation queue
(``generation_jobs``), read straight from the profile's database. Because the
backend is a real process it can be stopped, killed and started again on the
same data, which is how restarts and crashes are exercised.

The fake generation backend is the test provider: renders finish in well
under a second with fixed outputs; prompt markers make a job fail
(``simfail``), lose its provider once (``simdisconnect``), run slowly
(``simslow``) or wait at a gate the scenario opens (``simhold-<name>``, see
:meth:`Rig.release`).
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import httpx

from agent_runtime.testing import fake_endpoints
from agent_runtime.testing.fake_acp_agent import write_launcher
from agent_runtime.testing.fake_model import FakeModelServer, RecordedRequest, Reply, ToolCall, has_tools

BACKEND = Path(__file__).resolve().parents[2]
PROFILE = "default"
FAKE_KEY = "fake-key-for-the-fake-model"
IMAGE_TOOL = "text-to-image:test-model"
SCENARIO_BUNDLE = "ai.stimma.stimma.scenarios"
# What a live run's harness processes are called, to wait until a scenario's sessions are gone.
HARNESS_PROGRAMS = ("claude", "agy", "antigravity")
VIDEO_TOOL = "image-to-video:test-i2v"
FAKE_ENDPOINTS = os.environ.get("STIMMA_FAKE_ENDPOINTS") == "1"
# A chat turn only each real client sends (the postflight check needs one from each real driver that ran).
REAL_TURNS = {
    "claude": lambda r: r.api == "anthropic" and r.headers.get("user-agent", "").startswith("claude-cli/"),
    "agy-real": lambda r: r.api == "gemini",
}


# -- drivers -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Driver:
    name: str  # what a scenario's parameter id shows
    provider_id: str
    kind: str
    model_id: str
    harness: str  # "pydantic", "claude" or "acp"

    @property
    def slug(self) -> str:
        return f"{self.provider_id}:{self.model_id}"


DRIVERS: dict[str, Driver] = {d.name: d for d in (
    Driver("local", "fake-local", "local", "fake-local-model", "pydantic"),
    # API-key OpenAI and Anthropic connections always carry the shipped catalog's models (config.py
    # refreshes them at load), so these must be catalog ids: another id isn't there, and the chat would
    # run on some other connection's model.
    Driver("openai", "fake-openai", "openai", "gpt-6.1-terra", "pydantic"),
    Driver("anthropic", "fake-anthropic", "anthropic", "claude-sonnet-5-5", "pydantic"),
    Driver("claude", "fake-claude", "claude", "claude-opus-5-5", "claude"),
    Driver("agy", "fake-agy", "antigravity", "gemini-4-neon", "acp"),
    # On an API key agy still offers its own model list; the model id goes into the Gemini request's path.
    Driver("agy-real", "fake-agy-real", "antigravity", os.environ.get("STIMMA_SCENARIO_AGY_MODEL", "gemini-4-neon"),
           "acp"),
)}
STAND_IN_ONLY = ("agy",)
REAL_ONLY = ("agy-real",)


def real_binary(name: str) -> Optional[tuple[str, Path]]:
    """A prepared real binary from the cache (``STIMMA_SCENARIO_BINARIES``: a version per program, default newest)."""
    wanted = dict(part.split("=", 1) for part in os.environ.get("STIMMA_SCENARIO_BINARIES", "").split(",")
                  if "=" in part)
    return fake_endpoints.cached(name, wanted.get(name))


def claude_cli(*, live: bool = False) -> Optional[str]:
    """The Claude Code binary to run: ``STIMMA_TEST_CLAUDE_CLI``, else ``claude`` on PATH (through a mise shim).

    In fake-endpoint mode, only the prepared binary cache counts. Live, only the real ``claude`` on
    PATH: a test stand-in never gets a plan's credential.
    """
    if FAKE_ENDPOINTS and not live:
        found = real_binary("claude")
        return str(found[1]) if found else None
    path = (None if live else os.environ.get("STIMMA_TEST_CLAUDE_CLI")) or shutil.which("claude")
    if not path:
        return None
    real = os.path.realpath(path)
    if os.path.basename(real) == "mise":
        try:
            real = subprocess.run(["mise", "which", "claude"], capture_output=True, text=True, timeout=20,
                                  check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
    return real if real and os.path.isfile(real) and os.access(real, os.X_OK) else None


def selected_drivers() -> list[str]:
    """``STIMMA_SCENARIO_DRIVERS=local,claude`` narrows a run; Claude needs its binary."""
    wanted = [d.strip() for d in os.environ.get("STIMMA_SCENARIO_DRIVERS", "").split(",") if d.strip()]
    absent = STAND_IN_ONLY if FAKE_ENDPOINTS else REAL_ONLY
    names = wanted or [n for n in DRIVERS if n not in absent]
    unknown = [n for n in names if n not in DRIVERS]
    if unknown:
        raise ValueError(f"unknown drivers {unknown}; expected some of {sorted(DRIVERS)}")
    misplaced = [n for n in names if n in absent]
    if misplaced:
        where = "the stand-in agy runs only outside" if FAKE_ENDPOINTS else "real agy runs only in"
        raise ValueError(f"{misplaced}: {where} fake-endpoint mode (tools/stimma test scenarios --real)")
    return names


def main_request(request: RecordedRequest) -> bool:
    """Which requests consume the script: a chat's turns, which offer Stimma's tools.

    Elsewhere a request with any tool is one (side calls such as titles offer
    none). Real agy offers its own tools on every request too, so a Gemini
    request is a turn when its system prompt lists the stimma server and it
    offers Stimma's tools (``mcp_stimma_<tool>``) or its proxy tool (Stimma's
    tools loaded lazily). An agy whose server is gone (its backend was killed)
    drops the listing but goes on asking with the tools it loaded: not a turn.
    """
    if request.api != "gemini":
        return has_tools(request)
    names = request.tool_names()
    offers = AGY_MCP_PROXY in names or any(name.startswith(AGY_MCP_PREFIX) for name in names)
    return offers and "# stimma" in request.system_text()


# -- the scripted model --------------------------------------------------------------------------------------

def offered_name(request: RecordedRequest, bare: str) -> str:
    """The name the request offered for a bare tool name (``run_code`` → ``mcp__stimma__run_code`` on Claude)."""
    names = request.tool_names()
    # Real agy offers its own tools by bare names Stimma's share (read_file): Stimma's own goes first.
    if AGY_MCP_PREFIX + bare in names:
        return AGY_MCP_PREFIX + bare
    if bare in names:
        return bare
    for name in names:
        if name.endswith("__" + bare) or name.endswith("_" + bare):
            return name
    return bare


# Real agy offers its own tools beside Stimma's, which it names with this prefix when they load eagerly.
AGY_MCP_PREFIX = "mcp_stimma_"
# The argument agy adds to every MCP tool it loads eagerly (a short summary it shows the user), required.
AGY_SUMMARY = "toolSummary"


def _required(request: RecordedRequest, name: str) -> list[str]:
    """The arguments a Gemini request's tool ``name`` requires, as the client declared them."""
    for tool in (request.body or {}).get("tools") or [] if isinstance(request.body, dict) else []:
        for declaration in tool.get("functionDeclarations") or [] if isinstance(tool, dict) else []:
            if isinstance(declaration, dict) and declaration.get("name") == name:
                schema = declaration.get("parametersJsonSchema") or declaration.get("parameters") or {}
                return list(schema.get("required") or [])
    return []


# agy's proxy tool for MCP tools it loads lazily (what agy does unless the session asks for them eagerly).
AGY_MCP_PROXY = "call_mcp_tool"
# A scripted call to the client's own tool (agy's run_command), sent by that name, never routed to Stimma's.
BUILTIN = "builtin:"


def builtin(name: str, **arguments: Any) -> ToolCall:
    """A call to one of the client's own tools (``run_command``), which Stimma must refuse."""
    return ToolCall(BUILTIN + name, arguments)


def offered_call(request: RecordedRequest, call: ToolCall) -> ToolCall:
    """``call`` as the request's client offers it: renamed (Claude), or through agy's MCP proxy tool.

    agy's own tools share names with Stimma's (``write_file``, ``read_file``),
    so on real agy a Stimma call goes to ``mcp_stimma_<tool>`` (or through the
    proxy, when agy loads Stimma's tools lazily); :func:`builtin` calls go to
    the client's own tool by name.
    """
    if call.name.startswith(BUILTIN):
        return ToolCall(call.name[len(BUILTIN):], call.arguments, id=call.id, extra_content=call.extra_content)
    offered = request.tool_names()
    named = offered_name(request, call.name)
    if named.startswith(AGY_MCP_PREFIX) and isinstance(call.arguments, dict) and \
            AGY_SUMMARY in _required(request, named) and AGY_SUMMARY not in call.arguments:
        # agy adds a required summary to every tool it loads eagerly and checks calls against it,
        # as the real model sees in the tool's arguments.
        return ToolCall(named, {**call.arguments, AGY_SUMMARY: "Scripted call"}, id=call.id,
                        extra_content=call.extra_content)
    if AGY_MCP_PROXY in offered:
        arguments = call.arguments if isinstance(call.arguments, dict) else json.loads(call.arguments or "{}")
        return ToolCall(AGY_MCP_PROXY, {"ServerName": "stimma", "ToolName": call.name, "Arguments": arguments},
                        id=call.id, extra_content=call.extra_content)
    return ToolCall(offered_name(request, call.name), call.arguments, id=call.id, extra_content=call.extra_content)


def bind(reply: Reply | Callable[[RecordedRequest], Reply]) -> Callable[[RecordedRequest], Reply]:
    """A script item that names each call the way the request offered it."""

    def responder(request: RecordedRequest) -> Reply:
        built = reply(request) if callable(reply) else reply
        if not built.tool_calls:
            return built
        calls = [offered_call(request, c) for c in built.tool_calls]
        return Reply(**{**built.__dict__, "tool_calls": calls})

    return responder


def call(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(name, arguments)


def code(source: str, **extra: Any) -> ToolCall:
    """A ``run_code`` call."""
    return ToolCall("run_code", {"code": source, **extra})


def generate_code(prompts: Iterable[str], *, video: bool = False, show: bool = True) -> str:
    """Code that renders each prompt on the fake image tool, in parallel (then a fake video of each), and shows them."""
    prompts = list(prompts)
    lines = [
        "import asyncio",
        "from stimma.tools.text_to_image import text_to_image_test_model",
        f"prompts = {prompts!r}",
        "results = await asyncio.gather(*[text_to_image_test_model(prompt=p, width=512, height=512) for p in prompts])",
    ]
    if video:
        lines += [
            "from stimma.tools.image_to_video import image_to_video_test_i2v",
            "results = await asyncio.gather(*[image_to_video_test_i2v(input_images=[r.path], prompt=p)"
            " for r, p in zip(results, prompts)])",
        ]
    if show:
        lines.append("for r in results:\n    stimma.show(r, role='final')")
    lines.append("print('rendered', [r.media_id for r in results])")
    return "\n".join(lines)


# -- the backend process -------------------------------------------------------------------------------------

def free_port() -> int:
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class BackendFailed(RuntimeError):
    pass


@dataclass
class Backend:
    """``main.py`` in its own process on a throwaway data folder."""

    root: Path
    env: dict[str, str]
    sandbox: str = "fake"
    port: int = field(default_factory=free_port)
    proc: Optional[subprocess.Popen] = None
    starts: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def log_path(self) -> Path:
        return self.root / "backend.log"

    def profile(self) -> str:
        """The profile id the backend settled on (a new install renames a plain id)."""
        import yaml

        try:
            config = yaml.safe_load((Path(self.env["STIMMA_DATA_DIR"]) / "config.yaml").read_text()) or {}
            return str(config["profiles"][0]["id"])
        except (OSError, KeyError, IndexError, TypeError):
            return PROFILE

    def start(self, timeout: float = 90.0) -> None:
        assert self.proc is None or self.proc.poll() is not None, "already running"
        self.starts += 1
        handle = open(self.log_path, "a")
        handle.write(f"\n===== start {self.starts} =====\n")
        handle.flush()
        self.proc = subprocess.Popen(
            # Its own app identity: the system keychain entries (a ChatGPT sign-in) are keyed by it,
            # so a scenario run never reads or replaces the app's own.
            [sys.executable, "main.py", f"--port={self.port}", f"--bundle-id={SCENARIO_BUNDLE}",
             f"--sandbox={self.sandbox}"], cwd=BACKEND, env=self.env,
            stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
        handle.close()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise BackendFailed(f"backend exited with {self.proc.returncode}; log: {self.tail()}")
            try:
                response = httpx.get(f"{self.url}/api/chats/agent/running", headers={"X-Profile-ID": self.profile()},
                                     timeout=2.0)
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        raise BackendFailed(f"backend didn't answer within {timeout:.0f}s; log: {self.tail()}")

    def stop(self, *, kill: bool = False, timeout: float = 30.0) -> None:
        """End the process: a clean shutdown (SIGTERM, as the app's quit does) or a crash (SIGKILL)."""
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGKILL if kill else signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait(10)

    def restart(self, *, kill: bool = False) -> None:
        self.stop(kill=kill)
        self.start()

    def tail(self, lines: int = 60) -> str:
        try:
            return "\n".join(self.log_path.read_text(errors="replace").splitlines()[-lines:])
        except OSError:
            return "(no log)"


# -- the rig -------------------------------------------------------------------------------------------------

class Timeout(AssertionError):
    pass


class Rig:
    """One backend, one fake model, one fake agy; a scenario drives chats through the backend's own routes."""

    def __init__(self, root: Path, model: FakeModelServer, *, live=None,
                 proxy: Optional[fake_endpoints.TrapProxy] = None) -> None:
        self.root = root
        self.model = model
        self.live = live
        self.proxy = proxy
        self.gates = root / "gates"
        self.gates.mkdir(parents=True, exist_ok=True)
        self.data = root / "data"
        self.acp_root = root / "agy"
        self.acp_script = self.acp_root / "script.json"
        self.acp_log = self.acp_root / "log.jsonl"
        self.acp_program = write_launcher(self.acp_root / "bin", script=self.acp_script, log_file=self.acp_log)
        self.write_acp_script()
        self.write_config()
        self.chats_made: list[int] = []
        self.harness_seen: dict[int, tuple[str, str]] = {}  # pid -> (start time, name)
        self.backend = Backend(root, self.environment(), sandbox="live" if live is not None else "fake")
        self.http = httpx.Client(base_url=self.backend.url, headers={"X-Profile-ID": PROFILE}, timeout=60.0)
        self._db: Optional[Path] = None

    # -- setup -----------------------------------------------------------------------------------------------

    def steers_natively(self, driver: Driver) -> bool:
        """A steer reaches the running turn; on agy only on a live-checked version, else it waits for the next turn."""
        if driver.harness != "acp":
            return True
        from agent_runtime.drivers import acp
        if driver.name in REAL_ONLY:
            found = real_binary("agy")
            version = found[0] if found else ""
        else:
            version = json.loads(self.acp_script.read_text()).get("version", "")
        return version in acp.STEER_TESTED_VERSIONS

    def write_acp_script(self, **extra: Any) -> None:
        script = {"version": "1.6.0", "signed_in": True,
                  "model": {"base_url": self.model.openai_base_url, "api_key": FAKE_KEY}, **extra}
        self.acp_root.mkdir(parents=True, exist_ok=True)
        self.acp_script.write_text(json.dumps(script))

    def providers(self) -> list[dict]:
        from ai_connections import picker
        from ai_connections.base import Model
        from config import LLMProviderConfig, LLMProviderModelConfig

        entries = []
        for driver in DRIVERS.values():
            if driver.harness == "pydantic":
                model = LLMProviderModelConfig(
                    id=driver.slug, model_id=driver.model_id, name=driver.model_id, max_context_tokens=64_000,
                    content_policy_enabled=False, input_modalities=["text", "image"])
                # Both vendors' addresses end in /v1, as the catalog's do (api.anthropic.com/v1).
                base = self.model.openai_base_url
                entries.append(LLMProviderConfig(id=driver.provider_id, kind=driver.kind, name=driver.name,
                                                 base_url=base, api_key=FAKE_KEY, models=[model]))
            elif driver.harness == "claude":
                model = picker.model_config("claude", driver.provider_id,
                                            Model(id=driver.model_id, name="Opus 5.5", series="opus",
                                                  efforts=["low", "medium", "high"]))
                entries.append(LLMProviderConfig(
                    id=driver.provider_id, kind="claude", name="Claude", base_url="plan://claude", models=[model],
                    env={"ANTHROPIC_BASE_URL": self.model.base_url, "ANTHROPIC_API_KEY": FAKE_KEY,
                         "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}))
            elif driver.name in REAL_ONLY:
                if not FAKE_ENDPOINTS:
                    continue
                model = picker.model_config("antigravity", driver.provider_id,
                                            Model(id=driver.model_id, name=driver.model_id, series="neon",
                                                  efforts=["low", "medium", "high"]))
                entries.append(LLMProviderConfig(
                    id=driver.provider_id, kind="antigravity", name="Antigravity (API key)",
                    base_url="plan://antigravity", models=[model],
                    env={"GEMINI_API_KEY": FAKE_KEY, "GOOGLE_GEMINI_BASE_URL": self.model.base_url}))
            else:
                if FAKE_ENDPOINTS:
                    continue
                model = picker.model_config("antigravity", driver.provider_id,
                                            Model(id=driver.model_id, name="Gemini 4 Neon", series="neon",
                                                  efforts=["low", "medium", "high"]))
                entries.append(LLMProviderConfig(
                    id=driver.provider_id, kind="antigravity", name="Antigravity", base_url="plan://antigravity",
                    models=[model], env={"FAKE_ACP_SCRIPT": str(self.acp_script), "FAKE_ACP_LOG": str(self.acp_log)}))
        out = [e.model_dump(mode="json", exclude_none=True) for e in entries]
        if self.live is not None:
            from live import provider_entry
            out.append(provider_entry(self.live))
        return out

    @property
    def live_driver(self) -> Optional[Driver]:
        """The live run's driver (a real connection), or None on the fake model."""
        if self.live is None:
            return None
        return Driver(self.live.name, self.live.provider_id, self.live.kind, self.live.model_id, self.live.harness)

    def existing_profile(self) -> str:
        """A live folder keeps its profile from run to run (the app renames a plain id once)."""
        import yaml

        try:
            config = yaml.safe_load((self.data / "config.yaml").read_text()) or {}
            return str(config["profiles"][0]["id"])
        except (OSError, KeyError, IndexError, TypeError):
            return PROFILE

    def write_config(self) -> None:
        import yaml

        library = self.data / "library"
        library.mkdir(parents=True, exist_ok=True)
        config = {
            "profiles": [{"id": self.existing_profile(), "name": "Scenarios",
                          "folders": [{"path": str(library), "allow_generate": True, "is_uploads_folder": True,
                                       "uploads_subfolder": "uploads"}],
                          "markers": [{"name": "favorite", "icon_svg": "heroicons:heart", "color": "#ef4444"}],
                          # Chats name their driver; everything else (titles, small calls) stays on the
                          # fake model, so a live run never opens a second session on the plan.
                          "agent": {"models": {"agent": {"model": DRIVERS["local"].slug},
                                               "fast": {"model": DRIVERS["local"].slug}}}}],
            "tool_providers": [], "generators": [],

            "llm_providers": self.providers(),
            "cloud": {"base_url": "http://127.0.0.1:1"},
            "clip": {"model": "ViT-g-14", "pretrained": "laion2b_s12b_b42k"},
            "face_detection": {"enabled": False},
            "telemetry": {"enabled": False},
            "server": {"host": "127.0.0.1", "log_level": "INFO"},
        }
        path = self.data / "config.yaml"
        path.touch(mode=0o600, exist_ok=True)
        os.chmod(path, 0o600)  # a live run's connection declares a plan credential
        path.write_text(yaml.safe_dump(config, sort_keys=False))
        # Antigravity is connected in Stimma, as a person's is once they've signed in; its sign-in is read
        # when the app asks (``sign_ins``).
        (self.data / "ai-connections.json").write_text(json.dumps({"antigravity": {"enabled": True}}))

    def environment(self) -> dict[str, str]:
        keep = ("PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "SSL_CERT_FILE", "SYSTEMROOT", "UV_CACHE_DIR")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        cli = claude_cli(live=self.is_live)
        if self.is_live and self.live.harness == "claude" and not cli:
            from live import LiveRefused
            raise LiveRefused("no claude on PATH: a live Claude run uses the real Claude Code only")
        if cli and not FAKE_ENDPOINTS:
            (bin_dir / "claude").unlink(missing_ok=True)
            (bin_dir / "claude").symlink_to(cli)
            if not self.is_live:
                # The desktop looks in its managed slot. Point the throwaway
                # profile at the same test program without copying the binary.
                slot = self.data / "programs" / "claude-code"
                program = slot / "versions" / "0.0.0-test" / "claude"
                program.parent.mkdir(parents=True, exist_ok=True)
                program.unlink(missing_ok=True)
                program.symlink_to(cli)
                (slot / "current").write_text("0.0.0-test\n")
        (bin_dir / "agy").unlink(missing_ok=True)
        real_agy = shutil.which("agy") if self.live is not None and self.live.harness == "acp" else None
        if self.live is not None and self.live.harness == "acp" and not real_agy:
            from live import LiveRefused
            raise LiveRefused("no agy on PATH: a live Antigravity run uses the real agy only")
        (bin_dir / "agy").symlink_to(os.path.realpath(real_agy) if real_agy else self.acp_program)
        # Only the rig's own claude and agy are found: never the person's.
        path = [str(bin_dir)] + [p for p in env.get("PATH", "").split(os.pathsep)
                                 if p and not (Path(p) / "agy").exists() and not (Path(p) / "claude").exists()]
        env.update({
            "PATH": os.pathsep.join(path),
            "HOME": str(home),
            "STIMMA_DATA_DIR": str(self.data),
            "STIMMA_CACHE_DIR": str(self.root / "cache"),
            "STIMMA_TEST_PROVIDER": "1",
            "STIMMA_TEST_LLM": "configured",
            "STIMMA_TEST_GATE_DIR": str(self.gates),
            # The agy connection's own commands (``agy usage``, the sign-in check) run the stand-in too.
            "FAKE_ACP_SCRIPT": str(self.acp_script),
            "FAKE_ACP_LOG": str(self.acp_log),
            "STIMMA_MODELS_BASE_URL": "http://127.0.0.1:1",
            "PYTHONUNBUFFERED": "1",
            "STIMMA_FLUENT_JUDGE": "none",
            "STIMMA_FLUENT_FIX_MODEL": "off",
            "NO_COLOR": "1",
            "TERM": "dumb",
        })
        if os.environ.get("STIMMA_ACP_TRACE"):
            env["STIMMA_ACP_TRACE"] = os.environ["STIMMA_ACP_TRACE"]
        if FAKE_ENDPOINTS:
            env.update(self.seal())
        return env

    def seal(self) -> dict[str, str]:
        """Fake-endpoint mode: Stimma isolated on its managed copies of the real programs, behind the trap proxy.

        Refuses (``NotSealed``) unless the run is sealed off from the network
        and every home and model address passes the preflight check.
        """
        fake_endpoints.require_sealed()
        assert self.proxy is not None and self.model.key == FAKE_KEY
        for name in ("claude", "agy"):
            found = real_binary(name)
            if found:
                fake_endpoints.seed_managed(self.data, name, *found)
        agy_home = self.data / "programs" / "antigravity-cli" / "home"
        # agy talks the public Gemini API on an API key (its own keys in this file are kept by the driver).
        settings = agy_home / ".gemini" / "antigravity-cli" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"modelProvider": "gemini"}))
        homes = [self.root / "home", agy_home, self.data / "programs" / "claude-code" / "home"]
        fake_endpoints.preflight(root=self.root, homes=homes, urls=[self.model.base_url])
        return {"STIMMA_HARNESS_ISOLATED": "1", **self.proxy.env()}

    def dump_requests(self) -> Path:
        """Write what the fake model received (credentials already redacted) to ``requests.jsonl``."""
        path = self.root / "requests.jsonl"
        with path.open("w") as out:
            for r in list(self.model.requests):
                out.write(json.dumps({"index": r.index, "method": r.method, "path": r.path, "api": r.api,
                                      "main": r.main, "model": r.model, "auth_ok": r.auth_ok,
                                      "foreign": r.auth_foreign, "disconnected": r.disconnected,
                                      "tools": r.tool_names(), "headers": r.headers, "body": r.body}) + "\n")
        return path

    def postflight(self) -> list[str]:
        """What proves the run touched nothing real (empty when clean); see ``fake_endpoints.postflight``."""
        if not FAKE_ENDPOINTS:
            return []
        reached = {n: REAL_TURNS[n] for n in sorted(self.used) if n in REAL_TURNS}
        return fake_endpoints.postflight(self.model, self.proxy, reached=reached)

    # -- lifecycle -------------------------------------------------------------------------------------------

    def start(self) -> None:
        self.backend.start()
        self.http.headers["X-Profile-ID"] = self.backend.profile()

    def close(self) -> None:
        self.http.close()
        self.backend.stop()

    def restart(self, *, kill: bool = False) -> None:
        if self.is_live:
            # A crash leaves the harness running in its own process group: the new backend starts
            # only once the old sessions are gone, so a plan never has two at once.
            self.harness_pids()
            self.backend.stop(kill=kill)
            self.wait_harness_gone(60, kill_after=20)
            self.backend.start()
            return
        self.backend.restart(kill=kill)

    # -- the model -------------------------------------------------------------------------------------------

    def script(self, *replies: Reply | Callable[[RecordedRequest], Reply]) -> None:
        self.model.script(*[bind(r) for r in replies])

    def clear(self) -> None:
        self.model.clear_script()
        self._acp_reset()
        for gate in self.gates.iterdir():
            gate.unlink()

    def _acp_reset(self) -> None:
        for suffix in (".pos",):
            Path(str(self.acp_script) + suffix).unlink(missing_ok=True)

    # -- routes ----------------------------------------------------------------------------------------------

    def api(self, method: str, path: str, *, ok: Iterable[int] = (200,), **kwargs: Any) -> Any:
        response = self.http.request(method, path, **kwargs)
        if response.status_code not in tuple(ok):
            raise AssertionError(f"{method} {path} -> {response.status_code}: {response.text[:600]}")
        return response.json() if response.content else None

    used: set = set()

    def new_chat(self, driver: Driver | str, **fields: Any) -> int:
        driver = DRIVERS[driver] if isinstance(driver, str) else driver
        self.used = self.used | {driver.name}
        chat = self.api("POST", "/api/chats", json={"name": fields.pop("name", "Scenario"), **fields})
        self.api("PATCH", f"/api/chats/{chat['id']}", json={"model_slug": driver.slug})
        self.chats_made.append(chat["id"])
        return chat["id"]

    def harness_pids(self) -> set[int]:
        """The Claude Code / agy processes this rig's backends started that are still alive.

        Found by program name only (never a command line): the current
        backend's descendants, plus any seen before that outlived their
        backend (a crash leaves them behind). Raises if the process table
        can't be read: unknown is never taken as "none".
        """
        # pid, parent, start time (five words, so a reused pid is never mistaken for ours), program name.
        # The C locale: lstart is always five words there, whatever the person's own locale.
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,lstart=,comm="], capture_output=True, text=True,
                             timeout=10, check=True, env={**os.environ, "LC_ALL": "C", "LANG": "C"}).stdout
        children: dict[int, list[tuple[int, str]]] = {}
        identity: dict[int, tuple[str, str]] = {}
        for line in out.splitlines():
            parts = line.split(None, 7)
            if len(parts) == 8 and parts[0].isdigit() and parts[1].isdigit():
                pid, name = int(parts[0]), os.path.basename(parts[7]).lower()
                children.setdefault(int(parts[1]), []).append((pid, name))
                identity[pid] = (" ".join(parts[2:7]), name)
        if not identity:
            raise RuntimeError("couldn't read the process table")
        found: set[int] = set()
        todo = [self.backend.proc.pid] if self.backend.proc is not None and self.backend.proc.poll() is None else []
        while todo:
            for pid, name in children.get(todo.pop(), []):
                todo.append(pid)
                if name.startswith(HARNESS_PROGRAMS):
                    found.add(pid)
        found |= {pid for pid, seen in self.harness_seen.items() if identity.get(pid) == seen}
        self.harness_seen.update({pid: identity[pid] for pid in found})
        return found

    def harness_processes(self) -> int:
        return len(self.harness_pids())

    def wait_harness_gone(self, timeout: float = 120.0, *, kill_after: Optional[float] = None) -> None:
        """Wait until no harness process of this rig is alive; past ``kill_after`` seconds, end them."""
        deadline = time.monotonic() + timeout
        start = time.monotonic()
        while (pids := self.harness_pids()) and time.monotonic() < deadline:
            if kill_after is not None and time.monotonic() - start > kill_after:
                for pid in pids:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGKILL)
            time.sleep(0.25)
        if self.harness_pids():
            raise AssertionError("a harness session is still open; not starting another")

    def end_sessions(self, timeout: float = 120.0) -> None:
        """Live: close every harness session the scenario opened before the next one starts.

        One session at a time per plan: the scenario's chats are deleted (which
        stops their turns and closes their sessions), and the next scenario
        waits until no Claude Code or agy process is left.
        """
        failed: Optional[BaseException] = None
        try:
            for chat_id in self.chats_made:
                self.api("DELETE", f"/api/chats/{chat_id}", ok=(200, 404))
        except BaseException as exc:  # noqa: BLE001 - the harness is still waited out below
            failed = exc
        self.chats_made.clear()
        dead = self.backend.proc is None or self.backend.proc.poll() is not None
        # With no backend left to close them, its sessions are ended here.
        self.wait_harness_gone(timeout, kill_after=20 if (dead or failed) else None)
        if failed is not None:
            raise failed

    @property
    def is_live(self) -> bool:
        return self.live is not None

    def turn(self, chat_id: int, text: str, *replies: Reply | Callable[[RecordedRequest], Reply],
             **extra: Any) -> dict:
        """Send the user's message; on the fake model, script the replies it stands for first.

        Written for both modes: the message tells a real model exactly what to do,
        and the replies are what the fake model does in its place.
        """
        if not self.is_live:
            self.script(*replies)
        return self.send(chat_id, text, **extra)

    def quiet(self, chat_id: int, seconds: float = 6.0) -> None:
        """Nothing more happens in the chat on its own: no turn starts, no item is written, nothing waits."""
        last = (self.items(chat_id) or [{"id": 0}])[-1]["id"]
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            assert not self.running(chat_id), "a turn started with nothing new arriving"
            time.sleep(0.25)
        later = [(r["item_type"], (r["message_text"] or "")[:60]) for r in self.items(chat_id) if r["id"] > last]
        assert not later, f"items written with nothing new arriving: {later}"
        left = [i for i in self.inputs(chat_id) if i["state"] in ("queued", "sent") and not i.get("deleted_at")]
        assert not left, f"inputs left waiting: {left}"

    def send(self, chat_id: int, text: str, **extra: Any) -> dict:
        return self.api("POST", f"/api/chats/{chat_id}/items",
                        json={"item_type": "user_message", "message_text": text, **extra})

    def steer(self, chat_id: int, text: str, steer_id: Optional[str] = None) -> Any:
        body: dict[str, Any] = {"message_text": text}
        if steer_id:
            body["steer_id"] = steer_id
        return self.api("POST", f"/api/chats/{chat_id}/steer", json=body, ok=(200, 409))

    def stop(self, chat_id: int, *, keep_generating: bool = False) -> Any:
        return self.api("POST", f"/api/chats/{chat_id}/stop", json={"keep_generating": keep_generating})

    def answer(self, chat_id: int, **response: Any) -> Any:
        return self.api("POST", f"/api/chats/{chat_id}/human-response", json=response)

    def sign_ins(self) -> list:
        """Ask every connection for its sign-in, as the app does when it opens (a plan resumes a session
        only under a sign-in Stimma knows)."""
        return self.api("GET", "/api/ai/connections")

    def running(self, chat_id: int) -> bool:
        return chat_id in self.api("GET", "/api/chats/agent/running")["chat_ids"]

    def background(self, chat_id: int) -> list:
        state = self.api("GET", "/api/chats/agent/running")["background"]
        return next((b["task_ids"] for b in state if b["chat_id"] == chat_id), [])

    # -- the fake generation backend -------------------------------------------------------------------------

    def release(self, name: str) -> None:
        """Open the gate ``simhold-<name>`` jobs wait at."""
        (self.gates / name).touch()

    # -- records ---------------------------------------------------------------------------------------------

    def db_path(self) -> Path:
        if self._db is None or not self._db.exists():
            found = sorted(p for p in self.data.rglob("*.db") if "profile" in str(p).lower() or p.name.startswith("stimma"))
            found = [p for p in found if p.stat().st_size > 0]
            if not found:
                raise AssertionError(f"no profile database under {self.data}")
            # The profile's database is the one with chat tables (a live folder may hold older profiles).
            profile = self.backend.profile()
            found = [p for p in found if profile in str(p)] or found
            for path in found:
                with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
                    if conn.execute("select 1 from sqlite_master where name='chat_items'").fetchone():
                        self._db = path
                        break
            if self._db is None:
                raise AssertionError(f"no database with chat_items among {found}")
        return self._db

    def query(self, sql: str, *args: Any) -> list[dict]:
        for attempt in range(20):
            try:
                with closing(sqlite3.connect(f"file:{self.db_path()}?mode=ro", uri=True, timeout=10)) as conn:
                    conn.row_factory = sqlite3.Row
                    return [dict(r) for r in conn.execute(sql, args).fetchall()]
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or attempt == 19:
                    raise
                time.sleep(0.1)
        return []

    def items(self, chat_id: int, item_type: Optional[str] = None) -> list[dict]:
        sql = "select * from chat_items where chat_id = ?"
        args: list[Any] = [chat_id]
        if item_type:
            sql += " and item_type = ?"
            args.append(item_type)
        rows = self.query(sql + " order by id", *args)
        for row in rows:
            row["meta"] = _json(row.get("item_metadata"))
        return rows

    def visible(self, chat_id: int, item_type: Optional[str] = None) -> list[dict]:
        return [r for r in self.items(chat_id, item_type) if not r.get("deleted_at")]

    def jobs(self, chat_id: int) -> list[dict]:
        return self.query("select * from runtime_jobs where chat_id = ? order by id", chat_id)

    def intents(self, chat_id: int) -> list[dict]:
        return self.query("select * from runtime_intents where chat_id = ? order by id", chat_id)

    def pauses(self, chat_id: int) -> list[dict]:
        return self.query("select * from runtime_pauses where chat_id = ? order by id", chat_id)

    def inputs(self, chat_id: int) -> list[dict]:
        return self.query("select * from runtime_inputs where chat_id = ? order by id", chat_id)

    def generation_jobs(self, ids: Optional[Iterable[int]] = None) -> list[dict]:
        rows = self.query("select * from generation_jobs order by id")
        if ids is not None:
            wanted = set(ids)
            rows = [r for r in rows if r["id"] in wanted]
        return rows

    def chat_generations(self, chat_id: int) -> list[dict]:
        """The queue's jobs for this chat's intents."""
        ids = [i["generation_job_id"] for i in self.intents(chat_id) if i.get("generation_job_id")]
        return self.generation_jobs(ids)

    def errors(self, chat_id: int) -> list[dict]:
        return [r for r in self.visible(chat_id, "error")]

    # -- waiting ---------------------------------------------------------------------------------------------

    def until(self, predicate: Callable[[], Any], timeout: float = 60.0, what: str = "condition",
              interval: float = 0.1) -> Any:
        if self.is_live:
            # Keep track of the harness processes while they run, so one a crash orphans is still known.
            self.harness_pids()
            # A real model (or a shared local server) is far slower than the script.
            timeout *= float(os.environ.get("STIMMA_LIVE_TIMEOUT_SCALE", "8"))
        deadline = time.monotonic() + timeout
        last_exc: Optional[BaseException] = None
        while time.monotonic() < deadline:
            try:
                value = predicate()
                if value:
                    return value
            except AssertionError as exc:
                last_exc = exc
            if self.backend.proc is not None and self.backend.proc.poll() is not None:
                raise BackendFailed(f"backend died while waiting for {what}: {self.backend.tail()}")
            if self.is_live:
                self.harness_pids()
            time.sleep(interval)
        raise Timeout(f"timed out after {timeout:.0f}s waiting for {what}"
                      + (f" (last: {last_exc})" if last_exc else ""))

    def settled(self, chat_id: int, timeout: float = 90.0, *, script_done: bool = True) -> None:
        """The chat is idle: no turn running, nothing queued, and (by default) the model's script used up."""

        def idle() -> bool:
            if script_done and self.model.pending():
                return False
            if self.running(chat_id):
                return False
            queued = [i for i in self.inputs(chat_id) if i["state"] in ("queued", "sent") and not i.get("deleted_at")]
            return not queued

        self.until(idle, timeout, f"chat {chat_id} to settle")
        # Ending a turn and noticing it ended are two steps; give the actor a beat to write its last items.
        time.sleep(0.3)

    def turn_started(self, chat_id: int, timeout: float = 60.0) -> None:
        self.until(lambda: self.running(chat_id), timeout, f"chat {chat_id} to start a turn", interval=0.05)

    def job_state(self, chat_id: int, tool: str, state: str | tuple[str, ...], timeout: float = 60.0) -> dict:
        states = (state,) if isinstance(state, str) else state

        def found():
            return next((j for j in self.jobs(chat_id) if j["tool_name"] == tool and j["state"] in states), None)

        return self.until(found, timeout, f"a {tool} job in {states}")


def _json(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def make_rig(*, live=None) -> tuple[Rig, FakeModelServer, Path]:
    """A rig on a throwaway folder, or (live) on the persistent live folder that keeps sign-ins."""
    if live is not None:
        import fcntl

        from live import LiveRefused, live_dir
        # One live run at a time on this computer, whatever its target or folder (a lock outside
        # STIMMA_LIVE_DIR), and each target in a folder of its own.
        import pwd

        # The account's own home (not $HOME or $TMPDIR, which a run can change).
        lock_dir = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock = open(lock_dir / "stimma-live-scenarios.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock.close()
            raise LiveRefused("another live scenario run is in progress on this computer") from exc
        base = live_dir()
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(base, 0o700)
        root = base / live.name
        root.mkdir(exist_ok=True, mode=0o700)
        os.chmod(root, 0o700)
    else:
        root = Path(tempfile.mkdtemp(prefix="stimma-scenarios-"))
    proxy = None
    if FAKE_ENDPOINTS:
        fake_endpoints.require_sealed()
        proxy = fake_endpoints.TrapProxy().start()
    model = FakeModelServer(main_filter=main_request, exhausted_reply=Reply(text="(no more script)"),
                            key=FAKE_KEY if FAKE_ENDPOINTS else None)
    model.start()
    rig = Rig(root, model, live=live, proxy=proxy)
    if live is not None:
        rig.live_lock = lock  # held (and released with the process) for the whole run
    return rig, model, root
