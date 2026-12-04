"""Starting Claude Code with an environment Stimma chooses, not the one it inherited.

Claude Code signs in with its own stored login (under ``HOME``, or the
``CLAUDE_CONFIG_DIR`` a connection declares). Anything else in Stimma's own
environment could point it at another account or another app's session
(``ANTHROPIC_*``, ``CLAUDE_*``, ``CLAUDE_CODE_OAUTH_TOKEN``) or hand it secrets
it has no use for. So Claude Code always starts from an allowlist.

``environment(declared)``
    The full environment for running ``claude`` directly (``auth status``,
    ``auth login``...): the allowlisted variables of Stimma's environment plus
    ``declared``.

``client(options, env)``
    A ``ClaudeSDKClient`` for an Agent SDK session (model list, chat). Contract:

    * ``options.cli_path`` names the unmodified Claude Code program; it runs as
      is, with its own traffic. Nothing here reads a credential file.
    * ``env`` is what the connection declares (its sign-in home, update
      switches...); ``options.env`` must be empty.
    * Claude Code starts with exactly: ``environment(env)`` plus the variables
      the Agent SDK sets for itself (``CLAUDE_CODE_ENTRYPOINT``,
      ``CLAUDE_AGENT_SDK_VERSION``, the client app...). No other variable of
      Stimma's environment arrives, whatever it is named.
    * The Agent SDK builds the child's environment as ``{**os.environ,
      **options.env}`` and ``options.env`` can't remove anything, so the
      session's transport runs the SDK's own start-up code against the
      allowlisted environment instead of ``os.environ``.
    * Guards, for an SDK release that starts Claude Code differently (the SDK
      is pinned below 0.3 for this reason):

      - before running it, the start-up code must read ``os.environ`` and
        start the program with ``anyio.open_process``, and name no other way
        to start a process. This looks at that function's own code (and the
        functions defined in it), not at the helpers it calls;
      - right before the program starts, the names in its environment must
        be the allowlisted ones, the declared ones, or ones in ``SDK_SETS``;
      - right after, the program must have been started through that check.

      Any failure raises ``EnvironmentNotReplaced`` without running Claude
      Code with Stimma's environment. The real guard is the test suite's
      environment-dumping stand-in for Claude Code, which runs in every
      backend test run.
    * ``options.session_store`` isn't supported (the SDK skips it for a
      custom transport); passing one raises ``ValueError``.
"""
from __future__ import annotations

import dataclasses
import os
import sys
import types
from typing import Any, Mapping, Optional

# Every platform.
NAMES = (
    "PATH", "HOME", "USER", "USERNAME", "LOGNAME", "SHELL", "TZ",
    "LANG", "LANGUAGE", "TMPDIR", "TEMP", "TMP",
    # Networks that need a proxy or their own certificate authority, as Claude
    # Code documents them.
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "NODE_EXTRA_CA_CERTS",
)
PREFIXES = ("LC_",)
# What a Windows process needs to start and find its folders.
WINDOWS_NAMES = (
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "COMSPEC", "PATHEXT", "HOMEDRIVE", "HOMEPATH",
    # Where Git Bash is, when it isn't in the usual place (a path, not an account).
    "CLAUDE_CODE_GIT_BASH_PATH",
)
# Variables the Agent SDK sets for the program itself.
SDK_SETS = frozenset({
    "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_AGENT_SDK_CLIENT_APP",
    "CLAUDE_AGENT_SDK_DERIVED_CLIENT_APP", "CLAUDE_CODE_SDK_READS_SESSION_STATE",
    "CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING", "PWD", "TRACEPARENT", "TRACESTATE", "BAGGAGE",
})


# Fixed for every chat session (Claude Code chatting for Stimma), whatever the
# connection declares: Claude Code's own memory stays off (Stimma brings its
# memory in the context block), only Stimma updates the program, and only
# Stimma's own subagents run, in the foreground, inside the turn (no
# general-purpose or other built-in subagents, nothing left running after it).
CHAT_SESSION = {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "DISABLE_AUTOUPDATER": "1",
    "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS": "1",
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
}


def chat_declared(declared: Optional[Mapping[str, str]], extras: Optional[Mapping[str, str]] = None,
                  *, client_app: str) -> dict[str, str]:
    """What a chat session declares: the connection's own variables, the extras it
    lists (an enterprise gateway, Bedrock or Vertex), then the fixed chat variables."""
    env = {str(k): str(v) for k, v in (declared or {}).items()}
    for key, value in (extras or {}).items():
        env[str(key)] = str(value)
    env.update(CHAT_SESSION)
    env["CLAUDE_AGENT_SDK_CLIENT_APP"] = client_app
    return env


def _allowed(name: str, windows: bool) -> bool:
    key = name.upper() if windows else name
    if windows:
        return key in {n.upper() for n in NAMES + WINDOWS_NAMES} or key.startswith(PREFIXES)
    return key in NAMES or key.startswith(PREFIXES)


def environment(declared: Optional[Mapping[str, str]] = None,
                source: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """The allowlisted variables of ``source`` (Stimma's environment) plus ``declared``."""
    source = os.environ if source is None else source
    windows = sys.platform == "win32"
    env = {k: v for k, v in source.items() if _allowed(k, windows)}
    for key, value in (declared or {}).items():
        env[str(key)] = str(value)
    return env


def client(options: Any, env: Mapping[str, str]):
    """A ``ClaudeSDKClient`` whose Claude Code gets ``environment(env)`` and nothing else inherited."""
    from claude_agent_sdk import ClaudeSDKClient
    from claude_agent_sdk.client import _configure_can_use_tool

    if getattr(options, "env", None):
        raise ValueError("pass the declared environment as env, not options.env")
    if getattr(options, "session_store", None) is not None:
        raise ValueError("session_store isn't supported for Claude Code sessions started here")
    declared = {str(k): str(v) for k, v in env.items()}
    options = _configure_can_use_tool(dataclasses.replace(options, env=declared))
    return ClaudeSDKClient(options, transport=_transport_class()(prompt=_no_prompt(), options=options))


async def _no_prompt():
    return
    yield {}  # pragma: no cover


_TRANSPORT: Optional[type] = None


def _transport_class() -> type:
    global _TRANSPORT
    if _TRANSPORT is None:
        _TRANSPORT = _make_transport_class()
    return _TRANSPORT


class EnvironmentNotReplaced(RuntimeError):
    """The Agent SDK started (or would start) Claude Code with Stimma's own environment."""


# Ways of starting a process the SDK's start-up code must not name.
_OTHER_SPAWNS = frozenset({
    "subprocess", "Popen", "create_subprocess_exec", "create_subprocess_shell", "run_process",
    "system", "popen", "posix_spawn", "posix_spawnp", "fork", "forkpty",
    "execv", "execve", "execvp", "execvpe", "spawnv", "spawnve", "spawnvp", "spawnvpe", "startfile",
})


def _check_start_up_code(code: types.CodeType) -> None:
    """Raise unless ``code`` starts the program the one way the transport replaces."""
    names = set()
    pending = [code]
    while pending:
        current = pending.pop()
        names |= set(current.co_names)
        pending += [c for c in current.co_consts if isinstance(c, types.CodeType)]
    if code.co_freevars or not {"os", "environ", "anyio", "open_process"} <= set(code.co_names):
        raise EnvironmentNotReplaced("this Agent SDK starts Claude Code in a way Stimma can't check")
    if names & _OTHER_SPAWNS:
        raise EnvironmentNotReplaced(f"this Agent SDK may start Claude Code another way: {sorted(names & _OTHER_SPAWNS)}")


def _make_transport_class() -> type:
    import anyio
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    sdk_connect = SubprocessCLITransport.connect
    code = sdk_connect.__code__

    class AllowlistTransport(SubprocessCLITransport):
        """The SDK's subprocess transport, starting Claude Code from the allowlisted environment."""

        async def connect(self) -> None:
            if getattr(self, "_process", None):
                return
            _check_start_up_code(code)
            allowed_env = environment(dict(self._options.env))
            permitted = set(allowed_env) | SDK_SETS
            started: dict[str, dict] = {}

            async def open_process(*args, env=None, **kwargs):
                if env is None:
                    raise EnvironmentNotReplaced("the Agent SDK didn't pass an environment")
                unexpected = sorted(set(env) - permitted)
                if unexpected:
                    raise EnvironmentNotReplaced(f"variables outside the allowlist would reach Claude Code: {unexpected}")
                started["env"] = env
                return await anyio.open_process(*args, env=env, **kwargs)

            scope = dict(sdk_connect.__globals__)
            scope["os"] = _Proxy(os, environ=dict(allowed_env))
            scope["anyio"] = _Proxy(anyio, open_process=open_process)
            connect = types.FunctionType(code, scope, sdk_connect.__name__, sdk_connect.__defaults__)
            try:
                await connect(self)
            except Exception as exc:
                # The SDK reports a failed start as its own error; keep ours recognizable.
                if isinstance(exc.__cause__, EnvironmentNotReplaced):
                    raise exc.__cause__ from None
                raise
            if getattr(self, "_process", None) is not None and "env" not in started:
                await self.close()
                raise EnvironmentNotReplaced("the Agent SDK started Claude Code without the checked environment")

    return AllowlistTransport


class _Proxy:
    def __init__(self, target, **overrides) -> None:
        self._target = target
        self.__dict__.update(overrides)

    def __getattr__(self, name: str):
        return getattr(self._target, name)
