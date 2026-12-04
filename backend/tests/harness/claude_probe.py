"""Running the unmodified Claude Code binary against the fake model.

Shared by the Claude capability tests. The binary comes from
``STIMMA_TEST_CLAUDE_CLI`` or ``claude`` on PATH; tests skip without one.
Every session runs in a throwaway HOME and CLAUDE_CONFIG_DIR with a dummy API
key aimed at the fake model, so no real account or sign-in is ever involved.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, ResultMessage

FAKE_API_KEY = "fake-key-for-the-fake-model"
EVIDENCE: list[str] = []


def claude_cli() -> Optional[str]:
    path = os.environ.get("STIMMA_TEST_CLAUDE_CLI") or shutil.which("claude")
    if path and os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    return None


def note(text: str) -> None:
    """Record a finding; printed with ``pytest -s`` and kept for the summary."""
    EVIDENCE.append(text)
    print(f"EVIDENCE: {text}")


@dataclass
class Sandbox:
    root: Path
    home: Path
    config: Path
    work: Path

    @classmethod
    def create(cls) -> "Sandbox":
        root = Path(tempfile.mkdtemp(prefix="claude-probe-"))
        sandbox = cls(root=root, home=root / "home", config=root / "config", work=root / "work")
        for path in (sandbox.home, sandbox.config, sandbox.work):
            path.mkdir(parents=True)
        return sandbox

    def remove(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def transcripts(self) -> list[Path]:
        return sorted((self.config / "projects").rglob("*.jsonl")) if (self.config / "projects").exists() else []

    def files(self, base: Path) -> list[str]:
        return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file())


def session_env(sandbox: Sandbox, base_url: str, **extra: str) -> dict[str, str]:
    """The variables a fake-model session declares (the SDK adds them over its own environment)."""
    env = {
        "HOME": str(sandbox.home),
        "CLAUDE_CONFIG_DIR": str(sandbox.config),
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_API_KEY": FAKE_API_KEY,
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    }
    env.update(extra)
    return env


def session_options(sandbox: Sandbox, base_url: str, *, mcp_servers: Optional[dict] = None,
                    env: Optional[dict[str, str]] = None, **overrides: Any) -> ClaudeAgentOptions:
    mcp_servers = mcp_servers or {}
    allowed = [f"mcp__{name}__{tool}" for name in mcp_servers for tool in ("echo", "slow", "slow_read", "image")]
    options: dict[str, Any] = dict(
        cli_path=claude_cli(),
        cwd=str(sandbox.work),
        env=env if env is not None else session_env(sandbox, base_url),
        setting_sources=[],
        tools=[],
        strict_mcp_config=True,
        mcp_servers=mcp_servers,
        allowed_tools=allowed,
        system_prompt="You are a test agent for Stimma.",
        model="claude-opus-5-5",
        stderr=lambda line: None,
    )
    options.update(overrides)
    return ClaudeAgentOptions(**options)


@dataclass
class Turn:
    messages: list[Any] = field(default_factory=list)

    def of(self, kind: type) -> list[Any]:
        return [m for m in self.messages if isinstance(m, kind)]

    @property
    def result(self) -> Optional[ResultMessage]:
        results = self.of(ResultMessage)
        return results[-1] if results else None


async def collect(client: ClaudeSDKClient, *, results: int = 1, timeout: float = 60.0,
                  sink: Optional[Turn] = None) -> Turn:
    """Read messages until ``results`` ResultMessages have arrived."""
    turn = sink or Turn()
    seen = 0
    async with asyncio.timeout(timeout):
        async for message in client.receive_messages():
            turn.messages.append(message)
            if isinstance(message, ResultMessage):
                seen += 1
                if seen >= results:
                    break
    return turn


async def run_turn(client: ClaudeSDKClient, prompt: str, *, timeout: float = 60.0) -> Turn:
    await client.query(prompt)
    return await collect(client, timeout=timeout)


def user_prompt(text: str, uuid: str, session_id: str = "default") -> dict:
    """A streamed user message carrying our own uuid (for resume-at-message)."""
    return {"type": "user", "uuid": uuid, "session_id": session_id, "parent_tool_use_id": None,
            "message": {"role": "user", "content": text}}


async def one(*messages: dict):
    for message in messages:
        yield message
