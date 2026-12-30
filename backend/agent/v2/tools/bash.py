"""Run shell commands in the session workspace."""

import asyncio
import os
import platform
import shutil
import signal
import sys
from pathlib import Path

from ..shell_confinement import (
    ConfinementUnavailable,
    confined_command,
    private_note,
    program_environment,
)
from ..tools_registry import tool, ToolParameter

MAX_OUTPUT = 10_000
MAX_TIMEOUT = 600


# Programs here run in place of the ones they're named after.
_SHIMS = Path(__file__).parent.parent / "shims"


def _traced_environment(workspace_dir) -> dict[str, str]:
    """The environment for a command, where any ffmpeg it runs, however it gets
    there, records what each file it writes was made from (``source_ledger``).
    The names don't start with STIMMA_: commands never see Stimma's settings."""
    env = program_environment()
    ffmpeg = shutil.which("ffmpeg", path=env.get("PATH"))
    if ffmpeg is None or is_windows_host():
        return env
    return {
        **env,
        "PATH": f"{_SHIMS}{os.pathsep}{env['PATH']}",
        "FFMPEG_RECORDER_WORKSPACE": str(Path(workspace_dir).resolve()),
        "FFMPEG_RECORDER_PYTHON": sys.executable,
        "FFMPEG_RECORDER_FFMPEG": ffmpeg,
    }


def is_windows_host() -> bool:
    return platform.system().lower() == "windows"


def get_shell_runtime_name() -> str:
    return "PowerShell" if is_windows_host() else "bash"


# Each command has its own process group, so ending the backend's group misses it.
# Kept after the command returns while a program it left in the background runs.
_running: set[asyncio.subprocess.Process] = set()


def stop_running_commands() -> None:
    """End everything commands started that still runs, for when the backend shuts down."""
    for proc in list(_running):
        _stop(proc)


def _group_left(proc: asyncio.subprocess.Process) -> bool:
    """Whether programs from this command still run."""
    if proc.returncode is None:
        return True
    if is_windows_host():
        return False
    try:
        # An ID isn't reused while its group exists, so a live process with the
        # finished shell's ID means the group is gone and this is someone else's.
        os.kill(proc.pid, 0)
        return False
    except ProcessLookupError:
        pass
    except PermissionError:
        return False
    try:
        os.killpg(proc.pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _stop(proc: asyncio.subprocess.Process) -> None:
    """End the shell and the programs it started, even if the shell itself has exited."""
    if not _group_left(proc):
        return
    try:
        if is_windows_host():
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # nothing left to end


@tool(
    name="bash",
    description=(
        "Run a shell command in the session workspace directory. "
        "Uses PowerShell on Windows and bash on other platforms. "
        "Use for external CLI tools such as ImageMagick. "
        "Use glob, grep, read_file, write_file, and edit_file for workspace files; "
        "use pathlib/shutil/zipfile in run_code for workspace folders, copies and archives. "
        "run Python and the stimma SDK through run_code or run_file."
    ),
    parameters=[
        ToolParameter(name="command", type="string", description="The shell command to run"),
        ToolParameter(
            name="purpose",
            type="string",
            description=(
                "A short plain-language description of what this command does, shown to the "
                'user if approval is needed (e.g. "Download the reference image", "Move '
                'results into the project folder").'
            ),
            required=False,
        ),
        ToolParameter(name="timeout", type="integer", description="Timeout in seconds (default 120, max 600)", required=False),
    ],
)
async def bash(command: str, timeout: int = 120, **kwargs) -> str:
    workspace_dir = kwargs.get("workspace_dir")
    if not workspace_dir:
        return "Error: no workspace directory available"

    timeout = min(max(timeout, 1), MAX_TIMEOUT)

    if is_windows_host():
        argv = ["powershell", "-NoProfile", "-Command", command]
    else:
        argv = [shutil.which("bash") or "/bin/sh", "-c", command]

    proc = None
    try:
        argv = await asyncio.to_thread(
            confined_command, argv, workspace_dir, kwargs.get("project_workspace_dir"))
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workspace_dir),
            env=_traced_environment(workspace_dir),
            start_new_session=not is_windows_host(),
        )
        _running.add(proc)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        if proc:
            _stop(proc)
        return f"Error: command timed out after {timeout}s"
    except asyncio.CancelledError:
        if proc:
            _stop(proc)
        raise
    except ConfinementUnavailable as e:
        return f"Error: {e}"
    except Exception as e:
        return f"Error running command: {e}"
    finally:
        _running.difference_update([p for p in _running if not _group_left(p)])

    output = ""
    if stdout:
        output += stdout.decode(errors="replace")
    if stderr:
        output += ("\n" if output else "") + stderr.decode(errors="replace")

    if not output:
        return f"(exit code {proc.returncode}, no output)"

    if len(output) > MAX_OUTPUT:
        output = f"... (truncated, showing last {MAX_OUTPUT} chars)\n" + output[-MAX_OUTPUT:]

    if stderr:
        note = private_note(command, stderr.decode(errors="replace"))
        if note:
            output += ("" if output.endswith("\n") else "\n") + note

    return output
