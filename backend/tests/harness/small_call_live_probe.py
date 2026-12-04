"""Live check of small calls (titles, quick tasks, Fluent, Improve...) on real Claude and Antigravity plans.

For each plan asked for, three small calls through ``agent_runtime.small_calls``,
the path every model call outside a chat turn takes on these plans:

1. plain: a one-word answer;
2. json: a flow ``llm()`` step's structured output (the flow's own JSON
   instruction appended to the prompt, the reply parsed the way flows parse it);
3. title: a chat title from the title code's own prompt
   (``routes.chats.title_messages``), cleaned the way chats clean it.

Each line reports pass or fail, the wait / start / model / total milliseconds
(start = finding the program, starting it and opening the session; model =
the prompt sent until the answer), the model that answered and the output.
Each call is one short session of the plan's own program on the plan's Fast
model: Claude Code with no tools, settings, MCP servers or session
persistence; agy with no MCP server and its conversation removed afterwards.

This sends real traffic on the signed-in accounts (three short replies per
plan). It refuses to run unless STIMMA_TEST_PLAN_LIVE=1.

    cd backend
    STIMMA_TEST_PLAN_LIVE=1 uv run python tests/harness/small_call_live_probe.py \\
        [--plans claude,antigravity] [--claude PATH] [--agy PATH] \\
        [--claude-config-dir DIR] [--agy-home DIR] [--claude-model ID] [--agy-model ID] \\
        [--effort LEVEL] [--json OUT]

Without paths, it runs the programs the connections find (the user's own
copies first) on the user's own sign-ins; ``--claude-config-dir`` /
``--agy-home`` run them on another sign-in home instead (an isolated
sandbox's managed home). The Claude model defaults to ``haiku`` (Claude Code
resolves the alias to the newest Haiku), the Antigravity model to the Fast
default of agy's own list (``agy models``), each at its cheapest effort.
The programs and sign-in homes are found first; the calls then run with
Stimma's data folder pointed at a scratch folder (removed at the end), so the
app's own data folder is never written.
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
from types import SimpleNamespace
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_runtime import small_calls  # noqa: E402

PLAIN = [{"role": "system", "content": "Follow the instruction exactly. Reply with one word only."},
         {"role": "user", "content": "Reply with the word ready."}]
JSON_PROMPT = "Name two colors you would see at a beach at sunset."
JSON_FORMAT = {"schema": {"colors": "list[str]"}}
TITLE_REQUEST = "a golden retriever running on a beach at sunset, warm light, shallow depth of field"


def _calls() -> list[tuple[str, list[dict], Any]]:
    from flow_runtime.production_evaluators import _parse_structured_response, _structured_response_instruction
    from routes.chats import _clean_auto_generated_name, title_messages

    def plain(text: str) -> tuple[bool, Any]:
        return "ready" in text.lower(), text

    def as_json(text: str) -> tuple[bool, Any]:
        try:
            value = _parse_structured_response(text, JSON_FORMAT)
        except Exception as exc:  # noqa: BLE001 - reported
            return False, f"unparsed: {exc}"
        ok = isinstance(value, dict) and isinstance(value.get("colors"), list) and len(value["colors"]) >= 1
        return ok, value

    def title(text: str) -> tuple[bool, Any]:
        cleaned = _clean_auto_generated_name(text)
        return bool(cleaned) and 1 <= len(cleaned.split()) <= 6, cleaned

    return [
        ("plain", PLAIN, plain),
        ("json", [{"role": "user", "content": JSON_PROMPT + _structured_response_instruction(JSON_FORMAT)}], as_json),
        ("title", title_messages(TITLE_REQUEST), title),
    ]


async def _agy_fast_default(path: str, home: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(model, cheapest effort) of the Fast default in agy's own list, without saving anything."""
    from ai_connections import antigravity, programs
    from ai_connections.antigravity import provider as agy
    from ai_connections.connection import Located

    env = agy.env(Located(Path(path), "own"))
    if home:
        env["HOME"] = home
    res = await programs.run([path, "models"], env=env, cwd=Path(home or Path.home()), timeout=60)
    models = antigravity.reduce_models(antigravity.parse_models_text(res.stdout))
    fast = next((m for m in models if "fast" in m.default_for), None) or (models[0] if models else None)
    return (fast.id, fast.efforts[0] if fast.efforts else None) if fast else (None, None)


async def _setup(kind: str, args) -> tuple[Any, dict]:
    """The endpoint config a Fast slot on this plan resolves to, and how the program is found."""
    from ai_connections.antigravity import provider as agy
    from ai_connections.claude import provider as claude
    from ai_connections.connection import Located
    from config import LLMEndpointConfig

    connection = claude if kind == "claude" else agy
    path = args.claude if kind == "claude" else args.agy
    if path:
        from ai_connections import programs

        located = Located(Path(path), "own")
        located = Located(Path(path), "own", await programs.program_version(Path(path), connection.env(located)))
    else:
        located = await connection.locate()
    if located is None:
        raise SystemExit(f"No {kind} program found; pass --{'claude' if kind == 'claude' else 'agy'}.")
    from ai_connections import programs

    extras: dict[str, str] = {}
    if kind == "claude":
        # The sign-in home, fixed now: the calls run with Stimma's data folder pointed elsewhere.
        home = args.claude_config_dir or (str(claude.managed.home) if programs.isolated() else None)
        if home:
            extras["CLAUDE_CONFIG_DIR"] = home
        model, effort = args.claude_model or "haiku", args.effort
    else:
        home = args.agy_home or (str(agy.managed.home) if programs.isolated() else None)
        if home:
            extras["HOME"] = home
        model, effort = args.agy_model, args.effort
        if not model:
            model, cheapest = await _agy_fast_default(str(located.path), home)
            effort = effort or cheapest
        if not model:
            raise SystemExit("agy listed no Gemini model (signed out?); pass --agy-model.")

    async def locate():
        return located

    connection.locate = locate
    config = LLMEndpointConfig(url=f"plan://{kind}", model=model, provider_kind=kind,
                               model_route_id=f"probe-{kind}:{model}", reasoning_level=effort)
    return config, extras, {"program": str(located.path), "source": located.source, "version": located.version,
                            "model": model, "effort": effort, "declared": sorted(extras)}


async def probe(kind: str, args, scratch: Path) -> dict:
    config, extras, setup = await _setup(kind, args)
    provider = SimpleNamespace(env=extras)
    small_calls._provider = lambda _config: provider  # the probe's own connection, never Stimma's settings
    # Stimma's own work folders for the programs go to a scratch folder, not the app's data folder.
    os.environ["STIMMA_DATA_DIR"] = str(scratch)
    results = []
    for name, messages, check in _calls():
        began = time.monotonic()
        row: dict[str, Any] = {"call": name}
        try:
            response = await small_calls.complete(config, messages)
            ok, output = check(response.content)
            row.update(ok=ok, output=output, model=response.model, timings=response.timings,
                       usage={"in": response.usage.prompt_tokens, "out": response.usage.completion_tokens})
        except small_calls.PlanCallError as exc:
            row.update(ok=False, error=exc.code, message=str(exc), resets_at=exc.resets_at,
                       raw=(exc.error.raw or "")[:300])
        except Exception as exc:  # noqa: BLE001 - reported
            row.update(ok=False, error=type(exc).__name__, message=str(exc)[:300])
        row["wall_ms"] = int((time.monotonic() - began) * 1000)
        results.append(row)
    await small_calls.drain()
    return {"plan": kind, "setup": setup, "calls": results, "passed": all(r.get("ok") for r in results)}


def print_report(reports: list[dict]) -> None:
    for report in reports:
        setup = report["setup"]
        print(f"{report['plan']}: {'PASS' if report['passed'] else 'FAIL'}  program {setup['program']} "
              f"({setup['source']} {setup.get('version') or ''}) model {setup['model']} effort {setup['effort']} "
              f"declared {setup['declared']}")
        for row in report["calls"]:
            t = row.get("timings") or {}
            timing = (f"wait {t.get('queued_ms')} start {t.get('start_ms')} model {t.get('model_ms')} "
                      f"total {t.get('total_ms')} ms" if t else f"wall {row['wall_ms']} ms")
            if "error" in row:
                print(f"  {row['call']:<6} FAIL {timing}  {row['error']}: {row['message']}"
                      + (f" (resets {row['resets_at']})" if row.get("resets_at") else ""))
            else:
                print(f"  {row['call']:<6} {'PASS' if row['ok'] else 'FAIL'} {timing}  [{row['model']}] "
                      f"{json.dumps(row['output'], ensure_ascii=False)[:200]}")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plans", default="claude,antigravity")
    parser.add_argument("--claude", default=None)
    parser.add_argument("--agy", default=None)
    parser.add_argument("--claude-config-dir", default=None)
    parser.add_argument("--agy-home", default=None)
    parser.add_argument("--claude-model", default=None)
    parser.add_argument("--agy-model", default=None)
    parser.add_argument("--effort", default=None)
    parser.add_argument("--json", default=None, help="also write the full report here")
    args = parser.parse_args()
    if os.environ.get("STIMMA_TEST_PLAN_LIVE") != "1":
        print("Refusing to run: this sends traffic on real Claude and Antigravity plans. "
              "Set STIMMA_TEST_PLAN_LIVE=1.")
        return 2
    plans = [p.strip() for p in args.plans.split(",") if p.strip()]
    unknown = sorted(set(plans) - set(small_calls.PLAN_KINDS))
    if unknown:
        print(f"Unknown plans {unknown}; choose from {list(small_calls.PLAN_KINDS)}.")
        return 2
    data_dir = os.environ.get("STIMMA_DATA_DIR")
    scratch = Path(tempfile.mkdtemp(prefix="stimma-small-call-probe-"))
    reports = []
    try:
        for kind in plans:
            reports.append(await probe(kind, args, scratch))
            # The next plan's programs are found where Stimma keeps them.
            if data_dir is None:
                os.environ.pop("STIMMA_DATA_DIR", None)
            else:
                os.environ["STIMMA_DATA_DIR"] = data_dir
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    print_report(reports)
    if args.json:
        Path(args.json).write_text(json.dumps(reports, indent=2, default=str))
    return 0 if all(r["passed"] for r in reports) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
