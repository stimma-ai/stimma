"""Where agy's own file tools may work in a Stimma chat.

agy's model is trained on agy's own ``read_file``, ``write_file`` and
``edit_file`` (absolute ``Path`` arguments), so in a chat they are allowed on
exactly the files Stimma's own file tools reach, and nowhere else:

- reads and writes inside the chat's workspace, resolved the way Stimma's file
  tools resolve a workspace path (``resolve_workspace_path``), and only where
  the file agy would touch is the file Stimma's tool would touch (a link or a
  virtual path that leads elsewhere, such as ``skills/`` without its link or
  ``memory/global.md``, is refused: the model uses Stimma's tool for it);
- writes never to a read-only tree (``.stimma/``, built-in stimpacks, element
  media) nor to a file whose Stimma write does more than write (a flow's
  ``program.py`` rebuilds the flow, ``memory/chat.md`` updates the chat's
  settings), which go through Stimma's own tools;
- reads of the tool descriptions agy saves for Stimma's MCP server in its own
  folder (``<agy folder>/antigravity-cli/mcp/stimma/``): agy tells the model to
  read them before it calls a tool it loads lazily.

Every other built-in tool (shell, browser, web, subagents...) stays refused.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Optional

# agy's own file tools, by the name its tool calls carry, and whether each writes.
FILE_TOOLS = {"read_file": False, "write_file": True, "edit_file": True}
# The Stimma tool a session must have for agy's own read (False) or write and edit (True) to be allowed.
STIMMA_COUNTERPART = {False: "read_file", True: "write_file"}
# The ACP kind agy reports for each (a read is "read", a write or edit "edit").
_KINDS = {False: ("read",), True: ("edit",)}
# Workspace files whose write through Stimma's own tool does more than write the file.
STIMMA_WRITES = frozenset({"program.py", "memory/chat.md"})
_DRIVE_URI = re.compile(r"^/[A-Za-z]:[\\/]")


def native_path(raw: Any) -> Optional[str]:
    """``raw`` as a path on this computer: ``file://`` undone, and on Windows the ``/C:/...`` form agy uses."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    path = raw
    if path.startswith("file://"):
        path = path[len("file://"):]
    if os.name == "nt" and _DRIVE_URI.match(path):
        path = path[1:]
    return path


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _protected_name(rel: Optional[str]) -> bool:
    """``rel`` is a protected file's name in any case (a new file, or one a link would create)."""
    return bool(rel) and rel.casefold() in {name.casefold() for name in STIMMA_WRITES}


def _is(a: str, b: str) -> bool:
    """``a`` and ``b`` name one file: the same path, or another name for an existing file (case, hard link)."""
    try:
        if os.path.exists(b) and os.path.exists(a):
            return os.path.samefile(a, b)
    except OSError:
        pass
    return _same(a, b)


def _within(path: str, root: str) -> bool:
    try:
        full = os.path.normcase(os.path.realpath(path))
        base = os.path.normcase(os.path.realpath(root))
        return os.path.commonpath([full, base]) == base
    except (ValueError, OSError):
        return False


def _relative(path: str, workspace: str) -> Optional[str]:
    """``path`` relative to the workspace as written (agy's cwd, or that folder's real location), or None."""
    for base in (os.path.normpath(workspace), os.path.realpath(workspace)):
        full = os.path.normpath(path if os.path.isabs(path) else os.path.join(workspace, path))
        try:
            if os.path.commonpath([os.path.normcase(full), os.path.normcase(base)]) != os.path.normcase(base):
                continue
        except ValueError:
            continue
        rel = os.path.relpath(full, base)
        if rel == os.curdir:
            return ""
        return Path(rel).as_posix()
    return None


class FileScope:
    """Which of agy's own file tool calls a chat allows."""

    def __init__(self, workspace: str, profile_id: Optional[str], schema_dir: Optional[Path] = None,
                 tools: Optional[set[str]] = None) -> None:
        self.workspace = workspace
        self.profile_id = profile_id
        self.schema_dir = str(schema_dir) if schema_dir is not None else None
        # Stimma's own tools in the session: agy's read needs Stimma's read_file, a write or edit its write_file.
        self.tools = set(tools) if tools is not None else set(STIMMA_COUNTERPART.values())

    def allows_path(self, raw: Any, *, write: bool) -> bool:
        path = native_path(raw)
        if path is None:
            return False
        if not write and self.schema_dir and os.path.isabs(path) and _within(path, self.schema_dir):
            return True
        if STIMMA_COUNTERPART[write] not in self.tools:
            return False  # a session without Stimma's own file tool gets none of agy's on the workspace
        rel = _relative(path, self.workspace)
        if not rel:
            return False  # outside the workspace, or the workspace folder itself
        if self.profile_id:
            from core.profile_context import ProfileScope
            with ProfileScope(self.profile_id):
                return self._allows(path, rel, write)
        return self._allows(path, rel, write)

    def _allows(self, path: str, rel: str, write: bool) -> bool:
        from agent.v2.tools._workspace_files import readonly_workspace_error, resolve_workspace_path

        resolved, err = resolve_workspace_path(self.workspace, rel)
        if err:
            return False
        full = path if os.path.isabs(path) else os.path.join(self.workspace, path)
        if not _same(full, str(resolved)):
            return False  # agy's file isn't the one Stimma's tool would use
        if write and (readonly_workspace_error(rel, self.workspace)
                      or _protected_name(rel) or _protected_name(_relative(os.path.realpath(full), self.workspace))
                      or any(_is(full, os.path.join(self.workspace, name)) for name in STIMMA_WRITES)):
            return False
        return True

    def allows(self, tool_call: dict) -> bool:
        """True when ``tool_call`` is agy's own read, write or edit and every path it names is allowed."""
        name = str(tool_call.get("name") or "")
        if name not in FILE_TOOLS:
            return False
        write = FILE_TOOLS[name]
        kind = tool_call.get("kind")
        if kind is not None and kind not in _KINDS[write]:
            return False
        raw = tool_call.get("rawInput")
        raw = raw if isinstance(raw, dict) else {}
        if "CommandLine" in raw or not isinstance(raw.get("Path"), str):
            return False  # the path agy runs the tool with is the one checked; the rest must agree
        paths = paths_of(tool_call)
        return bool(paths) and all(self.allows_path(p, write=write) for p in paths)


def paths_of(tool_call: dict) -> list[str]:
    """Every path a tool call names: its ``Path`` argument, its locations and the files its diffs change."""
    found: list[str] = []
    raw = tool_call.get("rawInput")
    if isinstance(raw, dict) and "Path" in raw:
        found.append(raw["Path"])
    for loc in tool_call.get("locations") or []:
        if isinstance(loc, dict) and "path" in loc:
            found.append(loc["path"])
    for item in tool_call.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "diff" and "path" in item:
            found.append(item["path"])
    return found
