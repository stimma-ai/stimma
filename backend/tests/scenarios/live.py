"""Live mode: the dual-mode scenarios against one real driver and model.

Opt-in only (``STIMMA_SCENARIOS_LIVE=<target>``, or ``tools/stimma test
scenarios --live=<target>``). The scenarios in ``test_live.py`` run the same
way on the fake model (scripted replies) and live (the same user messages,
written so a real model does what the script does). Records are checked the
same way; only exact model-request counts are fake-only.

Targets and what each needs (all from the environment, never from code):

- ``claude``: the unmodified Claude Code binary through the official Agent
  SDK. Headless credential: ``CLAUDE_CODE_OAUTH_TOKEN`` from ``claude
  setup-token`` (never ``--bare``, which ignores it). ``STIMMA_LIVE_CLAUDE_MODEL``.
- ``chatgpt``: the ChatGPT plan through the app's own sign-in, kept in the
  live data folder. Sign in once with ``--sign-in chatgpt``.
  ``STIMMA_LIVE_CHATGPT_MODEL``.
- ``openai``: the same scenarios on an OpenAI API key (``OPENAI_API_KEY``),
  ``STIMMA_LIVE_OPENAI_MODEL``.
- ``agy``: Antigravity over ACP on a Gemini API key (``GEMINI_API_KEY``, the
  default: the driver authenticates with agy's gemini-api-key method).
  ``STIMMA_LIVE_AGY_PERSONAL=1`` opts in to the personal sign-in instead.
  ``STIMMA_LIVE_AGY_MODEL``.
- ``local``: an OpenAI-compatible local server, ``STIMMA_LIVE_LOCAL_URL``
  (its ``/v1`` base) and ``STIMMA_LIVE_LOCAL_MODEL``. ``STIMMA_LIVE_LOCAL_EXTRA_BODY``
  (JSON) is sent with each request. Thinking is switched with
  ``chat_template_kwargs`` and is off unless ``STIMMA_LIVE_LOCAL_THINKING=on``;
  ``STIMMA_LIVE_LOCAL_CONTEXT`` is the server's window (default 131072).

Rules: never on CI (any target). The paid targets (claude, chatgpt, openai,
agy) run on macOS only, one session at a time: scenarios and turns run one
after another, each scenario's chats are deleted and its harness processes
gone before the next starts (a run that can't close them stops), a crash
scenario waits for the old harness to exit before the backend comes back, one
lock refuses a second live run of any target on the computer (each target
keeps its own folder under the live folder), and chat titles and other small calls stay on the fake model so
they never open a second session on the plan. Each scenario declares its
turns; the plan is printed first and a run over ``STIMMA_LIVE_MAX_TURNS``
(default 50) is refused. Live Claude runs only the real ``claude`` on PATH
(``STIMMA_TEST_CLAUDE_CLI`` is ignored), live Antigravity only the real
``agy``. The live folder is private (0700) and its config.yaml, which holds
the declared credential, is 0600; the backend runs as its own app identity
(``ai.stimma.stimma.scenarios``), so keychain entries such as a ChatGPT
sign-in are never the app's own.

Waits are ``STIMMA_LIVE_TIMEOUT_SCALE`` (default 8) times the fake model's.

The live data folder (``STIMMA_LIVE_DIR``, default ``~/.cache/stimma-live-scenarios``)
persists between runs so sign-ins are kept; each run starts new chats.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

PAID = ("claude", "chatgpt", "openai", "agy")
TARGETS = (*PAID, "local")
DEFAULT_MAX_TURNS = 50


@dataclass(frozen=True)
class LiveTarget:
    name: str
    kind: str  # the connection kind in config
    harness: str  # "pydantic", "claude" or "acp"
    model_id: str
    # What the connection declares, and a key: never in a repr (a traceback would print them).
    env: dict = field(default_factory=dict, repr=False)
    base_url: str = ""
    api_key: Optional[str] = field(default=None, repr=False)
    extra_body: Optional[dict] = None

    @property
    def provider_id(self) -> str:
        return f"live-{self.name}"

    @property
    def slug(self) -> str:
        return f"{self.provider_id}:{self.model_id}"

    @property
    def paid(self) -> bool:
        return self.name in PAID


class LiveRefused(RuntimeError):
    pass


def target_name() -> Optional[str]:
    return os.environ.get("STIMMA_SCENARIOS_LIVE") or None


def live_dir() -> Path:
    return Path(os.environ.get("STIMMA_LIVE_DIR") or Path.home() / ".cache" / "stimma-live-scenarios")


def max_turns() -> int:
    try:
        return int(os.environ.get("STIMMA_LIVE_MAX_TURNS") or DEFAULT_MAX_TURNS)
    except ValueError:
        return DEFAULT_MAX_TURNS


def _need(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise LiveRefused(f"{name} is not set")
    return value


def resolve(name: str) -> LiveTarget:
    """The live target, checked against the rules. Raises LiveRefused with the reason."""
    if name not in TARGETS:
        raise LiveRefused(f"unknown live target {name!r}; expected one of {', '.join(TARGETS)}")
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        raise LiveRefused("live runs never run on CI")
    if name in PAID and sys.platform != "darwin":
        raise LiveRefused("live runs on a paid plan run on the Mac only")
    if name == "claude":
        env = {"CLAUDE_CODE_OAUTH_TOKEN": _need("CLAUDE_CODE_OAUTH_TOKEN")}
        return LiveTarget(name, "claude", "claude", os.environ.get("STIMMA_LIVE_CLAUDE_MODEL", "claude-sonnet-5-5"),
                          env=env)
    if name == "chatgpt":
        return LiveTarget(name, "chatgpt", "pydantic", os.environ.get("STIMMA_LIVE_CHATGPT_MODEL", "gpt-6-luna"))
    if name == "openai":
        return LiveTarget(name, "openai", "pydantic", os.environ.get("STIMMA_LIVE_OPENAI_MODEL", "gpt-6-luna"),
                          base_url="https://api.openai.com/v1", api_key=_need("OPENAI_API_KEY"))
    if name == "agy":
        env = {} if os.environ.get("STIMMA_LIVE_AGY_PERSONAL") == "1" else {"GEMINI_API_KEY": _need("GEMINI_API_KEY")}
        return LiveTarget(name, "antigravity", "acp", os.environ.get("STIMMA_LIVE_AGY_MODEL", "gemini-4-neon"), env=env)
    extra = os.environ.get("STIMMA_LIVE_LOCAL_EXTRA_BODY")
    return LiveTarget(name, "local", "pydantic", _need("STIMMA_LIVE_LOCAL_MODEL"),
                      base_url=_need("STIMMA_LIVE_LOCAL_URL").rstrip("/"), api_key="local",
                      extra_body=json.loads(extra) if extra else None)


def provider_entry(target: LiveTarget) -> dict:
    """The connection the live chats run on, as config.yaml holds it."""
    from ai_connections import picker
    from ai_connections.base import Model
    from config import LLMProviderConfig, LLMProviderModelConfig, LLMReasoningConfig

    if target.kind in ("claude", "antigravity"):
        series = target.model_id.split("-")[1] if "-" in target.model_id else target.model_id
        model = picker.model_config(target.kind, target.provider_id,
                                    Model(id=target.model_id, name=target.model_id, series=series,
                                          efforts=["low", "medium", "high"]))
        entry = LLMProviderConfig(id=target.provider_id, kind=target.kind, name=f"Live {target.name}",
                                  base_url=f"plan://{target.kind}", models=[model], env=dict(target.env))
    else:
        extra: dict = {}
        if target.name == "local":
            # The server's window, and thinking switched with chat_template_kwargs (vLLM / Qwen),
            # off unless STIMMA_LIVE_LOCAL_THINKING=on.
            thinking = os.environ.get("STIMMA_LIVE_LOCAL_THINKING", "off")
            extra["reasoning"] = LLMReasoningConfig(mode="optional", levels=["off", "on"], default=thinking,
                                                    quick_task="off", control="enable_thinking")
            extra["max_context_tokens"] = int(os.environ.get("STIMMA_LIVE_LOCAL_CONTEXT", "131072"))
        model = LLMProviderModelConfig(id=target.slug, model_id=target.model_id, name=target.model_id,
                                       **{"max_context_tokens": 128_000, **extra}, content_policy_enabled=False,
                                       input_modalities=["text", "image"], extra_body=target.extra_body)
        entry = LLMProviderConfig(id=target.provider_id, kind=target.kind, name=f"Live {target.name}",
                                  base_url=target.base_url or "https://api.openai.com/v1", api_key=target.api_key,
                                  models=[model])
    return entry.model_dump(mode="json", exclude_none=True)


def plan(turns_by_test: list[tuple[str, int]], target: LiveTarget) -> int:
    """Print the planned turns (one line per collected test, duplicates too); refuse a run over the cap."""
    total = sum(turns for _, turns in turns_by_test)
    print(f"\nLive run on {target.name} ({target.model_id}): {len(turns_by_test)} scenarios, "
          f"{total} planned model turns (cap {max_turns()}), one at a time.")
    for name, turns in turns_by_test:
        print(f"  {turns:>3}  {name}")
    if total > max_turns():
        raise LiveRefused(f"{total} planned turns is over the cap of {max_turns()} (STIMMA_LIVE_MAX_TURNS)")
    return total
