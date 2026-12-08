"""Sign the live scenarios' folder in to ChatGPT, through the app's own sign-in.

    cd backend && uv run python tests/scenarios/sign_in.py chatgpt

Starts the scenario backend on the live data folder (``STIMMA_LIVE_DIR``),
asks it to connect ChatGPT the way the app's settings do, prints the sign-in
page to open in a browser on this computer, and waits until the sign-in is
done. The sign-in stays in the live folder for later live runs.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))


def main(argv: list[str]) -> int:
    if argv[:1] != ["chatgpt"]:
        print("usage: sign_in.py chatgpt")
        return 2
    from live import LiveTarget
    from rig import make_rig

    target = LiveTarget("chatgpt", "chatgpt", "pydantic", "sign-in")
    rig, model, root = make_rig(live=target)
    rig.start()
    try:
        session = rig.api("POST", "/api/ai/connections/chatgpt/connect")
        if session.get("error"):
            print(f"ChatGPT sign-in couldn't start: {session['error']}")
            return 1
        print(f"\nOpen this page in a browser on this computer and sign in:\n\n  {session.get('auth_url')}\n")
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            state = rig.api("GET", f"/api/ai/connections/sessions/{session['id']}", ok=(200, 404))
            phase = (state or {}).get("phase")
            if phase == "done":
                print(f"Signed in. The sign-in is kept in {root}.")
                return 0
            if phase in ("error", "cancelled") or (state or {}).get("error"):
                print(f"Sign-in failed: {(state or {}).get('error')}")
                return 1
            time.sleep(2)
        print("Timed out waiting for the sign-in.")
        return 1
    finally:
        rig.close()
        model.stop()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
