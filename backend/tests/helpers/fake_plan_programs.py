"""Fake Claude Code and Antigravity CLI programs for plan-connection tests.

Each fake is a small Python script that answers the commands Stimma runs,
keeps its "sign-in" in a file under its own home, and appends one JSON line
per run to ``$FAKE_PROGRAM_LOG`` (arguments plus the variables tests check).
Nothing here touches the network or a real account.
"""
from __future__ import annotations

import sys
from pathlib import Path

LOGGED_ENV = (
    "CLAUDE_CONFIG_DIR", "DISABLE_UPDATES", "DISABLE_AUTOUPDATER", "CLAUDE_AGENT_SDK_CLIENT_APP",
    "ANTHROPIC_API_KEY", "BROWSER", "HOME", "DBUS_SESSION_BUS_ADDRESS", "AGY_CLI_DISABLE_AUTO_UPDATE",
    "GEMINI_API_KEY", "PATH", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
    "CLAUDE_CODE_DISABLE_THINKING", "MAX_THINKING_TOKENS", "CLAUDE_CODE_EXTRA_BODY",
)

_COMMON = '''
import json, os, subprocess, sys, time
LOGGED_ENV = {logged_env!r}
def record(extra=None):
    path = os.environ.get("FAKE_PROGRAM_LOG")
    if path:
        entry = {{"argv": sys.argv[1:], "program": sys.argv[0], "env": {{k: os.environ.get(k) for k in LOGGED_ENV}},
                 "env_names": sorted(os.environ),
                 "planted": {{k: v for k, v in os.environ.items() if "CANARY" in v}}}}
        entry.update(extra or {{}})
        with open(path, "a") as f:
            f.write(json.dumps(entry) + "\\n")
'''

CLAUDE = _COMMON + '''
args = sys.argv[1:]
cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
os.makedirs(cfg, exist_ok=True)
state = os.path.join(cfg, "fake-login.json")
record()

def sign_in():
    with open(state, "w") as f:
        json.dump({{"email": "person@example.com"}}, f)
    print("Login successful.", flush=True)
    sys.exit(0)

if args == ["--version"]:
    print("{version} (Claude Code)")
elif args[:2] == ["auth", "status"]:
    if os.path.exists(state):
        print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "email": "person@example.com",
                          "subscriptionType": "max"}}, indent=2))
    else:
        print(json.dumps({{"loggedIn": False, "authMethod": "none"}}, indent=2))
        sys.exit(1)
elif args[:2] == ["auth", "login"]:
    url = "https://claude.com/cai/oauth/authorize?code=true&state=fake"
    browser = os.environ.get("BROWSER")
    # FAKE_OPENS_BROWSER_ITSELF: the stand-in is never run (a browser opened
    # some other way), so only the printed address is known.
    if browser and not os.environ.get("FAKE_OPENS_BROWSER_ITSELF"):
        subprocess.call([browser, "https://claude.com/cai/oauth/authorize?redirect_uri=local&state=fake"])
    print("Opening browser to sign in...")
    print("If the browser didn't open, visit: " + url)
    print("Paste code here if prompted > ", end="", flush=True)
    if os.environ.get("FAKE_BROWSER_COMPLETES"):
        time.sleep(0.3)
        sign_in()
    line = sys.stdin.readline().strip()
    if line == "good-code":
        sign_in()
    print("Invalid code.", flush=True)
    sys.exit(1)
elif args[:2] == ["auth", "logout"]:
    if os.path.exists(state):
        os.remove(state)
    print("Successfully logged out.")
elif "--input-format" in args:
    record({{"initialize": True}})
    if os.environ.get("FAKE_CLAUDE_INIT_FAILS"):
        print("Not logged in", file=sys.stderr)
        sys.exit(1)
    # Sessions Claude Code keeps (without --no-session-persistence): <config>/projects/<cwd as a key>/<id>.jsonl,
    # where Claude Code keeps them; --resume continues one, --session-id names a new one.
    import re, uuid
    project = os.path.join(cfg, "projects", re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(os.getcwd())))
    resume = args[args.index("--resume") + 1] if "--resume" in args else next(
        (a.split("=", 1)[1] for a in args if a.startswith("--resume=")), None)
    if resume and not os.path.exists(os.path.join(project, resume + ".jsonl")):
        print("No conversation found with session ID: " + resume, file=sys.stderr)
        sys.exit(1)
    chosen = next((a.split("=", 1)[1] for a in args if a.startswith("--session-id=")), None)
    if chosen and resume:
        print("--session-id can only be used with --resume if --fork-session is also specified", file=sys.stderr)
        sys.exit(1)
    session = resume or chosen or str(uuid.uuid4())
    if not resume and "--no-session-persistence" not in args:
        os.makedirs(project, exist_ok=True)
        with open(os.path.join(project, session + ".jsonl"), "w") as f:
            f.write(json.dumps({{"type": "summary", "sessionId": session}}) + "\\n")
    for line in sys.stdin:
        msg = json.loads(line)
        if msg.get("type") == "user":
            # A prompt (a small call): answer from $FAKE_CLAUDE_REPLY, after $FAKE_CLAUDE_DELAY seconds.
            content = msg["message"]["content"]
            text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
            images = [b["source"]["media_type"] for b in content if b.get("type") == "image"]
            record({{"prompt": text, "images": images, "client_composed": msg.get("client_composed"),
                    "started": time.time(), "session": session, "resumed": bool(resume)}})
            time.sleep(float(os.environ.get("FAKE_CLAUDE_DELAY") or 0))
            reply = {{}}
            if os.environ.get("FAKE_CLAUDE_REPLY"):
                with open(os.environ["FAKE_CLAUDE_REPLY"]) as f:
                    reply = json.load(f)
            say = reply.get("text", "fake reply")
            if isinstance(say, list):
                pos_file = os.environ["FAKE_CLAUDE_REPLY"] + ".pos"
                pos = int(open(pos_file).read()) if os.path.exists(pos_file) else 0
                open(pos_file, "w").write(str(pos + 1))
                say = say[min(pos, len(say) - 1)]
            model = reply.get("model", "claude-haiku-9-0")
            print(json.dumps({{"type": "system", "subtype": "init", "session_id": session, "tools": [],
                              "mcp_servers": [], "model": model, "claude_code_version": "{version}"}}), flush=True)
            if reply.get("rate_limit"):
                print(json.dumps({{"type": "rate_limit_event", "uuid": "rl-1", "session_id": session,
                                  "rate_limit_info": reply["rate_limit"]}}), flush=True)
            error = reply.get("error")
            if not error:
                blocks = [{{"type": "thinking", "thinking": reply["thinking"], "signature": "x"}}] \\
                    if reply.get("thinking") else []
                blocks.append({{"type": "text", "text": say}})
                print(json.dumps({{"type": "assistant", "parent_tool_use_id": None, "session_id": session,
                                  "uuid": "a-1", "message": {{"model": model, "id": "m-1", "content": blocks}}}}),
                      flush=True)
            print(json.dumps({{"type": "result", "subtype": "success", "is_error": bool(error),
                              "duration_ms": 5, "duration_api_ms": 4, "num_turns": 1, "session_id": session,
                              "result": error or say, "api_error_status": reply.get("api_error_status"),
                              "usage": {{"input_tokens": 21, "output_tokens": 4}}, "total_cost_usd": 0}}),
                  flush=True)
            record({{"answered": time.time()}})
            continue
        if msg.get("type") != "control_request" or msg["request"].get("subtype") != "initialize":
            continue
        if os.environ.get("FAKE_CLAUDE_INIT"):
            with open(os.environ["FAKE_CLAUDE_INIT"]) as f:
                body = json.load(f)
            print(json.dumps({{"type": "control_response", "response": {{"subtype": "success",
                  "request_id": msg["request_id"], "response": body}}}}), flush=True)
        else:
            efforts = ["low", "medium", "high", "max"]
            models = [
                {{"value": "default", "resolvedModel": "claude-opus-9-1", "displayName": "Default (recommended)",
                  "description": "Use the default model", "supportsEffort": True, "supportedEffortLevels": efforts}},
                {{"value": "opus", "resolvedModel": "claude-opus-9-1", "displayName": "Opus",
                  "description": "Opus 9.1 · Best for everyday tasks", "supportsEffort": True,
                  "supportedEffortLevels": efforts}},
                {{"value": "claude-opus-8-0", "displayName": "Opus 8",
                  "description": "Opus 8 · Older", "supportsEffort": True, "supportedEffortLevels": efforts}},
                {{"value": "sonnet", "resolvedModel": "claude-sonnet-9-0", "displayName": "Sonnet",
                  "description": "Sonnet 9 · Efficient", "supportsEffort": True, "supportedEffortLevels": efforts}},
                {{"value": "haiku", "resolvedModel": "claude-haiku-9-0", "displayName": "Haiku",
                  "description": "Haiku 9 · Fastest", "supportsEffort": False}},
            ]
            print(json.dumps({{"type": "control_response", "response": {{"subtype": "success",
                  "request_id": msg["request_id"], "response": {{"models": models, "account": {{}}}}}}}}), flush=True)
else:
    print("unexpected arguments", args, file=sys.stderr)
    sys.exit(2)
'''

AGY = _COMMON + '''
args = sys.argv[1:]
home = os.path.expanduser("~")
gemini_dir = os.path.join(home, ".gemini")
if "--gemini-dir" in args:  # agy acp's own flag; other commands find the folder through HOME
    at = args.index("--gemini-dir")
    gemini_dir = args[at + 1]
    del args[at:at + 2]
gemini = os.path.join(gemini_dir, "antigravity-cli")
os.makedirs(gemini, exist_ok=True)
state = os.path.join(gemini, "fake-login")

if args == ["--version"]:
    record()
    print("{version}")
elif args[:2] == ["usage", "--json"]:
    record()
    if not os.path.exists(state):
        print("Error: Please sign in to view account usage. Launch the CLI without arguments to sign in.",
              file=sys.stderr)
        sys.exit(1)
    remaining = 0 if os.environ.get("FAKE_AGY_LIMIT") else 0.5
    print(json.dumps({{"status": "SUCCESS", "command": {{"name": "usage", "data": {{"groups": [
        {{"name": "Gemini Models", "buckets": [
            {{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": remaining,
              "reset_time": "2026-12-08T06:04:40Z"}}]}}]}}}}}}))
elif args == ["acp", "--login"]:
    record()
    try:
        # Like agy, open the page with whatever xdg-open is first on PATH.
        subprocess.call(["xdg-open", "https://accounts.google.com/o/oauth2/auth?client_id=fake&state=fake"])
    except OSError:
        pass
    print("Open this link in a browser to log in with Google:")
    print()
    print("  https://accounts.google.com/o/oauth2/auth?client_id=fake&state=fake")
    print()
    print("Then paste the authorization code, or the full URL of the page you land on, and press Enter:", flush=True)
    line = sys.stdin.readline().strip()
    if line != "good-code":
        print("Invalid authorization code.", flush=True)
        sys.exit(1)
    open(state, "w").write("signed in")
    os.makedirs(os.path.join(gemini, "log"), exist_ok=True)
    with open(os.path.join(gemini, "log", "cli-20261203_120000.log"), "a") as f:
        f.write("I1203 server_oauth.go:221] applyAuthResult: email=person@example.com, authMethod=consumer\\n")
    print("Signed in.", flush=True)
elif args == ["acp"]:
    for line in sys.stdin:
        msg = json.loads(line)
        if msg.get("method") == "initialize":
            record({{"client": msg["params"].get("clientInfo")}})
            result = {{"protocolVersion": 1, "agentCapabilities": {{"auth": {{"logout": {{}}}}}},
                      "agentInfo": {{"name": "Antigravity ACP Server", "version": "{version}"}}}}
        elif msg.get("method") == "logout":
            record({{"method": "logout"}})
            if os.path.exists(state):
                os.remove(state)
            result = {{}}
        else:
            result = {{}}
        print(json.dumps({{"jsonrpc": "2.0", "id": msg.get("id"), "result": result}}), flush=True)
elif args == ["models"]:
    record()
    print("Fetching available models...", file=sys.stderr)
    for row in [
        ("gemini-5-neon-high", "Gemini 5 Neon (High)"), ("gemini-5-neon-low", "Gemini 5 Neon (Low)"),
        ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
        ("gemini-5-hydrogen-medium", "Gemini 5 Hydrogen (Medium)"),
        ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
        ("claude-opus-9-1-high", "Claude Opus 9.1 (High)"),
    ]:
        print("\\t".join(row))
else:
    record()
    print("unexpected arguments", args, file=sys.stderr)
    sys.exit(2)
'''


def let_controls_through(monkeypatch) -> None:
    """Claude Code starts from an allowlist; let the fakes' own ``FAKE_*`` switches reach them."""
    from ai_connections import claude_launch

    monkeypatch.setattr(claude_launch, "PREFIXES", (*claude_launch.PREFIXES, "FAKE_"))


def script(kind: str, version: str = "9.1.0") -> str:
    body = {"claude": CLAUDE, "agy": AGY}[kind]
    return f"#!{sys.executable}\n" + body.format(version=version, logged_env=LOGGED_ENV)


def write(path: Path, kind: str, version: str = "9.1.0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script(kind, version))
    path.chmod(0o755)
    return path
