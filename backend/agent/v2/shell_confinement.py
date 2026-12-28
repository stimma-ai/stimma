"""Keep programs the agent starts away from Stimma's own files.

The operating system enforces this, for the program and everything it starts:

- Linux, including the server container: ``confine_exec.py``.
- macOS: a Seatbelt profile through ``/usr/bin/sandbox-exec``.
- Windows: nothing yet. Refusing reads there takes a separate user account set
  up by an administrator, so programs run unconfined with a cleaned environment.

Private: every Stimma data and cache folder on the machine. Given back: the
chat's workspace, its project folder, skills and memory. Everything else on the
computer is untouched; approval of shell commands governs that.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import app_dirs
from core.logging import get_logger

from .confine_exec import UNAVAILABLE

log = get_logger(__name__)

_LAUNCHER = Path(__file__).with_name("confine_exec.py")
_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_LINUX_METHODS = ("namespace", "landlock")

# Programs inherit the backend's environment, which can carry provider keys and
# the server supervisor's token.
_SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|COOKIE)(_[A-Z0-9]+)?$")


def looks_secret(name: str) -> bool:
    """Whether a variable or header with this name usually holds a credential."""
    return bool(_SECRET_NAME.search(name.upper().replace("-", "_")))

PRIVATE_NOTE = (
    "Note: Stimma's own files (accounts, settings, its database, other chats) are off limits "
    "to commands. Work in the workspace, and use the library tools for library media."
)

_warned_unconfined = False


class ConfinementUnavailable(RuntimeError):
    """This computer can't keep a program away from Stimma's files."""

    def __init__(self) -> None:
        super().__init__(UNAVAILABLE)


def program_environment() -> dict[str, str]:
    """The backend's environment without Stimma's settings or anything secret."""
    return {
        name: value for name, value in os.environ.items()
        if not name.upper().startswith("STIMMA_") and not looks_secret(name)
    }


def _linked_targets(folder: Path) -> list[Path]:
    """Where links directly inside ``folder`` lead, such as a library on another disk."""
    try:
        links = [Path(entry.path) for entry in os.scandir(folder) if entry.is_symlink()]
    except OSError:
        return []
    return [link.resolve() for link in links if link.exists()]


def private_roots() -> list[Path]:
    """Every existing file or folder that belongs to Stimma, outermost only."""
    data, cache = app_dirs.get_data_dir().resolve(), app_dirs.get_cache_dir().resolve()
    roots = {*app_dirs.get_all_stimma_owned_roots(), data, cache}
    headless = os.environ.get("STIMMA_HEADLESS_ROOT")
    if headless:
        # Also holds backups of the database and settings.
        roots.add(Path(headless).resolve())
    linked = [*_linked_targets(data), *_linked_targets(cache)]
    for database in data.glob("*/stimma_v1.db"):
        linked.extend(_linked_targets(database.parent))
    # A link that leads to a folder containing Stimma's data is not Stimma's own.
    roots.update(t for t in linked if not data.is_relative_to(t) and not cache.is_relative_to(t))
    existing = [root for root in roots if root.exists()]
    return sorted(r for r in existing if not any(r != o and r.is_relative_to(o) for o in existing))


def _shared_paths(workspace: Path, project_workspace: Path | None) -> tuple[list[Path], list[Path]]:
    """(writable, read-only) paths a chat's programs may use inside the private roots."""
    from memory_store import GLOBAL_FILE, PROJECT_FILE, resolve_memory_file

    from .stimpacks import get_user_stimpacks_dir
    from .tools._workspace_files import skill_resource_roots

    writable, readonly = [workspace], []
    if project_workspace is not None:
        writable.append(project_workspace)
    try:
        writable.append(get_user_stimpacks_dir())
        readonly.extend(skill_resource_roots().values())
        for name in (GLOBAL_FILE, PROJECT_FILE):
            target, _ = resolve_memory_file(workspace, name)
            if target is not None:
                writable.append(target)
    except Exception as exc:  # a run outside any profile has no skills or memory
        log.debug("no profile files to share with the program: %s", exc)
    headless = os.environ.get("STIMMA_HEADLESS_ROOT")
    if headless:
        readonly.append(Path(headless) / "app")  # Python and the other bundled programs

    def existing(paths):
        return list(dict.fromkeys(p.resolve() for p in paths if p.exists()))
    writable = existing(writable)
    # The user's own skills live inside the writable skills folder.
    return writable, [p for p in existing(readonly) if not any(p.is_relative_to(w) for w in writable)]


def _backend_ports() -> list[int]:
    """The backend's own port: its API answers any local program."""
    from core import listener

    try:
        return [listener.port()]
    except Exception:
        return []


def _seatbelt(private: list[Path], writable: list[Path], readonly: list[Path], ports: list[int]) -> list[str]:
    """sandbox-exec arguments. Later rules win over earlier ones."""
    params: list[str] = []

    def param(path: Path) -> str:
        name = f"P{len(params) // 2}"
        params.extend(["-D", f"{name}={path}"])
        return f'(param "{name}")'

    rules = ["(version 1)", "(allow default)"]
    rules += [f"(deny file* (subpath {param(root)}))" for root in private]
    shared = [p for p in (*writable, *readonly) if any(p.is_relative_to(r) for r in private)]
    # Programs look up each folder on the way to their own.
    parents = {a for p in shared for a in p.parents if any(a.is_relative_to(r) for r in private)}
    rules += [f"(allow file-read-metadata (literal {param(p)}))" for p in sorted(parents)]
    rules += [f"(allow file-read* process-exec* (subpath {param(p)}))" for p in readonly]
    rules += [f"(allow file* process-exec* (subpath {param(p)}))" for p in writable]
    rules += [
        # The keychain hands Stimma's sign-in to any program that asks through `security`.
        '(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.xpc"))',
        # Each of these has something outside the sandbox act for the program.
        "(deny job-creation)", "(deny appleevent-send)", "(deny lsopen)",
        "(deny process-info* (target others))",
        "(deny network-outbound (remote unix-socket))",
        '(allow network-outbound (literal "/private/var/run/mDNSResponder"))',  # name lookup
        *(f'(deny network-outbound (remote tcp "*:{port}"))' for port in ports),
    ]
    return [*params, "-p", "\n".join(rules)]


def confined_command(
    argv: list[str],
    workspace_dir: str | Path,
    project_workspace_dir: str | Path | None = None,
    *,
    required: bool = True,
) -> list[str]:
    """The command that runs ``argv`` in the workspace without reach into Stimma's files.

    With ``required`` a computer that can't do that raises
    :class:`ConfinementUnavailable`, or exits with the same message. Without
    it the program runs anyway, for callers that already check its arguments.
    """
    workspace = Path(workspace_dir).resolve()
    project = Path(project_workspace_dir).resolve() if project_workspace_dir else None

    if sys.platform == "win32":
        global _warned_unconfined
        if not _warned_unconfined:
            _warned_unconfined = True
            log.warning("Programs started by the agent are not confined on Windows")
        return argv

    private = private_roots()
    writable, readonly = _shared_paths(workspace, project)
    ports = _backend_ports()

    if sys.platform == "darwin":
        if not os.access(_SANDBOX_EXEC, os.X_OK):
            if required:
                raise ConfinementUnavailable()
            return argv
        return [_SANDBOX_EXEC, *_seatbelt(private, writable, readonly, ports), *argv]

    if not sys.platform.startswith("linux"):
        if required:
            raise ConfinementUnavailable()
        return argv
    policy = {
        "private": [str(p) for p in private],
        "writable": [str(p) for p in writable],
        "readonly": [str(p) for p in readonly],
        "ports": ports,
        "cwd": str(workspace),
        "required": required,
        "methods": list(_LINUX_METHODS),
    }
    return [sys.executable, "-I", "-S", str(_LAUNCHER), json.dumps(policy), *argv]


def private_note(command: str, output: str) -> str | None:
    """A plain explanation when a failed command was after Stimma's own files."""
    if sys.platform == "win32":
        return None
    text = f"{command}\n{output}"
    return PRIVATE_NOTE if any(str(root) in text for root in private_roots()) else None
