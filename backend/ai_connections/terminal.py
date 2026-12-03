"""A program running in a pseudo-terminal, shared with the browser over a WebSocket.

Used for headless sign-in, where the user types or pastes at the program's own
prompt. Output is kept (bounded) so a viewer that connects late sees it all.
POSIX only; headless servers run on Linux.
"""
from __future__ import annotations

import asyncio
import os
import select
import sys
from pathlib import Path
from typing import Callable, Optional

from core.logging import get_logger

from .programs import kill_tree

log = get_logger(__name__)

SCROLLBACK_BYTES = 256 * 1024


class Terminal:
    def __init__(self, proc, master_fd: int):
        self.proc = proc
        self._fd = master_fd
        self._buffer = bytearray()
        self._subscribers: list[asyncio.Queue] = []
        self._listeners: list[Callable[[bytes], None]] = []
        self._closed = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(self._fd, self._on_readable)

    @classmethod
    async def spawn(cls, argv: list[str], *, env: dict, cwd: Optional[Path] = None,
                    cols: int = 100, rows: int = 30) -> "Terminal":
        if sys.platform == "win32":
            raise RuntimeError("Terminal sign-in needs a POSIX system")
        import pty

        master, slave = pty.openpty()
        _set_size(slave, cols, rows)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=slave, stdout=slave, stderr=slave, env=env,
                cwd=str(cwd) if cwd else None, start_new_session=True,
            )
        except BaseException:
            os.close(master)
            os.close(slave)
            raise
        os.close(slave)
        os.set_blocking(master, False)
        return cls(proc, master)

    @property
    def output(self) -> bytes:
        return bytes(self._buffer)

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def on_output(self, fn: Callable[[bytes], None]) -> None:
        self._listeners.append(fn)

    def subscribe(self) -> asyncio.Queue:
        """A queue of output chunks; ``None`` marks the end."""
        queue: asyncio.Queue = asyncio.Queue()
        self._subscribers.append(queue)
        if self.closed:
            queue.put_nowait(None)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        if queue in self._subscribers:
            self._subscribers.remove(queue)

    def write(self, data: bytes) -> None:
        if self.closed or not data:
            return
        view = memoryview(data)
        while view:
            try:
                n = os.write(self._fd, view)
            except BlockingIOError:
                # The program isn't reading; wait briefly rather than spin.
                if not select.select([], [self._fd], [], 1.0)[1]:
                    return
                continue
            except OSError:
                return
            view = view[n:]

    def resize(self, cols: int, rows: int) -> None:
        if not self.closed:
            _set_size(self._fd, cols, rows)

    async def wait(self) -> int:
        code = await self.proc.wait()
        await self._closed.wait()
        return code

    def close(self) -> None:
        kill_tree(self.proc)
        self._finish()

    def _on_readable(self) -> None:
        try:
            data = os.read(self._fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._finish()
            return
        self._buffer += data
        if len(self._buffer) > SCROLLBACK_BYTES:
            del self._buffer[: len(self._buffer) - SCROLLBACK_BYTES]
        for queue in self._subscribers:
            queue.put_nowait(data)
        for fn in self._listeners:
            try:
                fn(data)
            except Exception:
                log.warning("terminal output listener failed", exc_info=True)

    def _finish(self) -> None:
        if self._closed.is_set():
            return
        try:
            self._loop.remove_reader(self._fd)
        except (ValueError, OSError):
            pass
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._closed.set()
        for queue in self._subscribers:
            queue.put_nowait(None)


def _set_size(fd: int, cols: int, rows: int) -> None:
    import fcntl
    import struct
    import termios

    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(rows, 1), max(cols, 1), 0, 0))
    except OSError:
        pass
