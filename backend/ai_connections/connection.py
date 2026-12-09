"""The shared connect flow for plan connections that run a vendor program.

A connection finds the program (the user's own copy when the connection
allows one, then Stimma's managed copy), installs the managed copy when
there is none, signs in with the program's own sign-in, and reads status and
models from the program.
Subclasses supply the program-specific parts.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from core.logging import get_logger

from . import model_series, programs, sessions
from .base import Kind, Limit, Model, Program, ProgramSource, Session, SessionError, Status
from .programs import ConnectionError_, ManagedProgram, Release

log = get_logger(__name__)

SIGN_IN_TIMEOUT = 15 * 60
STATUS_TTL = 2.0
POLL_SECONDS = 2.0
MODELS_TIMEOUT = 60.0
MODELS_FRESH_SECONDS = 3600  # a plan's live list is asked for again after this long


@dataclass
class Located:
    path: Path
    source: ProgramSource
    version: Optional[str] = None


@dataclass
class Account:
    signed_in: bool
    account: Optional[str] = None
    plan: Optional[str] = None
    limit: Optional[Limit] = None
    error: Optional[str] = None  # user-facing


class ModelList(list):
    """A model list and where it came from.

    ``live``: the plan gave this list in this call; only such a list moves
    model roles. ``current``: the plan's own list from this run of Stimma
    (just fetched, or cached), reduced with the series list in use now; it may
    replace the models the pickers show, even when it is empty. A saved or
    built-in list shown because the plan can't give one is neither.
    """

    def __init__(self, models=(), *, live: bool = True, current: Optional[bool] = None):
        super().__init__(models)
        self.live = live
        self.current = live if current is None else current


@dataclass
class _ModelsCacheEntry:
    raw: list  # the plan's own list; the series list is applied each time it's read
    at: float = field(default_factory=time.monotonic)


class ProgramConnection:
    kind: Kind
    program_name: str  # "Claude Code"
    service_name: str  # "Claude", for user-facing lines
    managed: ManagedProgram
    status_ttl: float = STATUS_TTL  # seconds before a sign-in answer is refreshed

    def __init__(self) -> None:
        self._latest_known: Optional[str] = None
        self._status_cache: Optional[tuple[float, tuple, Account]] = None
        self._refreshing: Optional[asyncio.Task] = None
        self._models_cache: dict[tuple, _ModelsCacheEntry] = {}
        self._models_lock = asyncio.Lock()
        programs.register_updater(self.update_managed)

    # -- program-specific parts ------------------------------------------

    def own_candidates(self) -> list[tuple[Path, ProgramSource]]:
        """The user's own copies, in preference order. None by default: Stimma runs its managed copy."""
        return []

    async def latest_release(self) -> Release:
        raise NotImplementedError

    async def read_account(self, located: Located) -> Account:
        raise NotImplementedError

    async def sign_in(self, entry: sessions.Entry, located: Located, headless: bool) -> None:
        """Run the program's sign-in until it finishes. Raise ConnectionError_ on failure."""
        raise NotImplementedError

    async def fetch_raw(self, located: Located) -> Optional[list]:
        """The plan's own live model list as the program gives it, or None when it can't."""
        raise NotImplementedError

    def reduce_raw(self, raw: list) -> list[Model]:
        """The models to show from a raw list, with the series list in use now."""
        raise NotImplementedError

    def fallback_raw(self) -> list:
        """A raw list to show when the plan has never given one."""
        return []

    async def fetch_models(self, located: Located) -> ModelList:
        """The plan's live list; the last one seen, or a built-in one, when it can't give it (``live`` False)."""
        raw = await self.fetch_raw(located)
        if raw:
            model_series.save_last_seen(self.kind, raw)
            return ModelList(self.reduce_raw(raw), live=True)
        saved = model_series.last_seen(self.kind) or self.fallback_raw()
        return ModelList(self.reduce_raw(saved), live=False)

    async def program_sign_out(self, located: Located) -> None:
        raise NotImplementedError

    def env(self, located: Located) -> Optional[dict]:
        """The program's whole environment for every run, its version check included."""
        raise NotImplementedError

    def owns_sign_in(self) -> bool:
        """True when the program's sign-in is Stimma's alone, so signing out of Stimma signs the program out.

        Isolated, every program signs in in its own managed home; otherwise a
        connection says whether its sign-in is shared with the user's own use.
        """
        return programs.isolated()

    def models_cache_key(self, located: Located, account: Account) -> tuple:
        return (str(located.path), located.version, account.account)

    # -- shared flow --------------------------------------------------------

    async def locate(self) -> Optional[Located]:
        if not programs.isolated():
            for path, source in self.own_candidates():
                env = self.env(Located(path, source))
                return Located(path, source, await programs.program_version(path, env))
        version = self.managed.current_version()
        if version:
            return Located(self.managed.path_for(version), "managed", version)
        return None

    async def account(self, located: Located, *, fresh: bool = False) -> Account:
        """The program's sign-in state. A stale answer is returned while a fresh one loads."""
        key = (str(located.path), located.version, programs.isolated())
        cached = self._status_cache
        if not fresh and cached and cached[1] == key:
            if time.monotonic() - cached[0] >= self.status_ttl and not self._refreshing:
                self._refreshing = asyncio.create_task(self._refresh_account(located, key))
            return cached[2]
        return await self._read_and_cache(located, key)

    async def _read_and_cache(self, located: Located, key: tuple) -> Account:
        acct = await self.read_account(located)
        self._status_cache = (time.monotonic(), key, acct)
        return acct

    async def _refresh_account(self, located: Located, key: tuple) -> None:
        try:
            await self._read_and_cache(located, key)
        except Exception:
            log.warning("refreshing sign-in status failed", kind=self.kind, exc_info=True)
            self._status_cache = None
        finally:
            self._refreshing = None

    def forget_account(self) -> None:
        self._status_cache = None

    async def status(self) -> Status:
        located = await self.locate()
        if located is None:
            return Status(kind=self.kind, state="not_installed", program=Program(name=self.program_name))
        program = Program(
            name=self.program_name,
            source=located.source,
            version=located.version,
            update_available=located.source == "managed" and programs.is_newer(self._latest_known, located.version),
        )
        if not programs.is_enabled(self.kind):
            # Not connected in Stimma; connect checks the program's own sign-in.
            return Status(kind=self.kind, state="signed_out", program=program)
        try:
            acct = await self.account(located)
        except Exception:
            log.warning("reading sign-in status failed", kind=self.kind, exc_info=True)
            return Status(kind=self.kind, state="error", program=program,
                          error=f"Couldn't check your {self.service_name} sign-in.")
        if acct.error:
            return Status(kind=self.kind, state="error", program=program, error=acct.error)
        if acct.signed_in:
            return Status(kind=self.kind, state="connected", program=program,
                          account=acct.account, plan=acct.plan, limit=acct.limit)
        return Status(kind=self.kind, state="signed_out", program=program)

    async def list_models(self) -> list[Model]:
        located = await self.locate()
        if located is None:
            return []
        acct = await self.account(located)
        key = self.models_cache_key(located, acct)
        model_series.refresh_soon()
        async with self._models_lock:
            hit = self._models_cache.get(key)
            if hit and time.monotonic() - hit.at < MODELS_FRESH_SECONDS:
                # Not asked again: the plan's own list, but not one it just gave.
                return ModelList(self.reduce_raw(hit.raw), live=False, current=True)
            raw = await self.fetch_raw(located)
            if raw:
                model_series.save_last_seen(self.kind, raw)
                self._models_cache[key] = _ModelsCacheEntry(raw)
                return ModelList(self.reduce_raw(raw), live=True)
            if hit:
                # The plan didn't answer this time; show what it gave earlier, but not as a fresh list.
                return ModelList(self.reduce_raw(hit.raw), live=False, current=True)
            saved = model_series.last_seen(self.kind) or self.fallback_raw()
            return ModelList(self.reduce_raw(saved), live=False)

    async def connect(self, *, headless: bool) -> Session:
        existing = sessions.active(self.kind)
        if existing:
            return existing.session
        session = Session(kind=self.kind, phase="signing_in", message=f"Connecting to {self.service_name}…")
        entry = sessions.register(session)
        entry.task = asyncio.create_task(self._run(entry, headless))
        return session

    async def _run(self, entry: sessions.Entry, headless: bool) -> None:
        session = entry.session
        try:
            located = await self.locate()
            if located is None:
                located = await self._install(session)
            session.phase = "signing_in"
            session.progress = None
            session.message = f"Checking your {self.service_name} sign-in…"
            acct = await self.account(located, fresh=True)
            if not acct.signed_in:
                await asyncio.wait_for(self.sign_in(entry, located, headless), SIGN_IN_TIMEOUT)
                acct = await self.account(located, fresh=True)
                if not acct.signed_in:
                    raise ConnectionError_("sign_in_failed", "Sign-in didn't finish. Try again.")
            programs.set_enabled(self.kind, True)
            self._models_cache.clear()
            session.message = f"Loading your {self.service_name} models…"
            await self._show_models(located, fill_roles=True)
            session.phase = "done"
            session.message = f"Connected to {self.service_name}."
        except asyncio.CancelledError:
            if session.phase != "cancelled":
                session.phase = "cancelled"
                session.message = None
        except asyncio.TimeoutError:
            self._fail(session, "timeout", "Sign-in took too long. Try again.")
        except ConnectionError_ as exc:
            self._fail(session, exc.code, exc.message)
        except Exception:
            log.exception("plan connection failed", kind=self.kind)
            self._fail(session, "failed", f"Couldn't connect to {self.service_name}. Try again.")
        finally:
            session.input = None
            if entry.terminal is not None:
                entry.terminal.close()
            proc = entry.state.pop("process", None)
            programs.kill_tree(proc)
            self.forget_account()
            sessions.finish(session)

    async def _show_models(self, located: Located, *, fill_roles: bool) -> None:
        """Put the plan's models in the pickers; after a new connection, fill unset model roles."""
        from . import picker

        try:
            models = await asyncio.wait_for(self.list_models(), MODELS_TIMEOUT)
        except Exception:
            log.warning("loading plan models failed", kind=self.kind, exc_info=True)
            return
        if fill_roles:
            await picker.plan_connected(self.kind, models)
        else:
            try:
                picker.sync_models(self.kind, models)
            except Exception:
                log.warning("could not refresh plan models", kind=self.kind, exc_info=True)

    async def refresh_picker(self) -> None:
        """Bring the pickers' copy of a connected plan's models up to date."""
        located = await self.locate()
        if located is None or not programs.is_enabled(self.kind):
            return
        status = await self.status()
        if status.state == "connected":
            await self._show_models(located, fill_roles=False)

    @staticmethod
    def _fail(session: Session, code: str, message: str) -> None:
        session.phase = "error"
        session.message = None
        session.error = SessionError(code=code, message=message)

    async def _install(self, session: Session) -> Located:
        session.phase = "installing"
        session.progress = 0
        session.message = f"Installing {self.program_name}…"

        def progress(pct: int) -> None:
            session.progress = pct

        try:
            release = await self.latest_release()
        except ConnectionError_:
            raise
        except Exception:
            log.warning("release lookup failed", kind=self.kind, exc_info=True)
            raise ConnectionError_("download_failed", f"Couldn't reach the {self.program_name} download. Check your connection and try again.")
        self._latest_known = release.version
        path = await self.managed.install(release, progress)
        session.progress = 100
        return Located(path, "managed", release.version)

    async def submit_input(self, session: Session, text: str) -> Session:
        entry = sessions.get(session.id)
        if entry is None or session.phase not in sessions.ACTIVE_PHASES:
            return session
        await self.deliver_input(entry, text)
        return session

    async def deliver_input(self, entry: sessions.Entry, text: str) -> None:
        """Hand pasted text to the running sign-in."""
        writer = entry.state.get("stdin")
        if writer is not None:
            writer.write(text.strip().encode() + b"\n")
            await writer.drain()
        elif entry.terminal is not None:
            entry.terminal.write(text.strip().encode() + b"\r")

    async def cancel(self, session: Session) -> Session:
        entry = sessions.get(session.id)
        if entry is None or session.phase not in sessions.ACTIVE_PHASES:
            return session
        session.phase = "cancelled"
        session.message = None
        session.input = None
        if entry.terminal is not None:
            entry.terminal.close()
        programs.kill_tree(entry.state.get("process"))
        if entry.task and not entry.task.done():
            entry.task.cancel()
        return session

    async def sign_out(self) -> Status:
        located = await self.locate()
        if located is not None and self.owns_sign_in():
            try:
                await self.program_sign_out(located)
            except Exception:
                log.warning("program sign-out failed", kind=self.kind, exc_info=True)
        programs.set_enabled(self.kind, False)
        self.forget_account()
        self._models_cache.clear()
        try:
            from . import picker

            picker.remove_models(self.kind)
        except Exception:
            log.warning("could not remove plan models", kind=self.kind, exc_info=True)
        return await self.status()

    async def update_managed(self) -> None:
        """Move Stimma's managed copy to the newest official version, between sessions."""
        current = self.managed.current_version()
        if not current:
            return
        release = await self.latest_release()
        self._latest_known = release.version
        if not programs.is_newer(release.version, current):
            return
        if sessions.any_active(self.kind):
            log.info("managed program update deferred: sign-in in progress", kind=self.kind)
            return
        log.info("updating managed program", kind=self.kind, current=current, latest=release.version)
        await self.managed.install(release)
        self._models_cache.clear()
        self.forget_account()


async def wait_for_sign_in(connection: ProgramConnection, located: Located, proc, *,
                           poll: Optional[float] = None, on_tick=None) -> None:
    """Wait until the program reports a sign-in or its sign-in process ends."""
    poll = POLL_SECONDS if poll is None else poll
    while True:
        if on_tick:
            on_tick()
        exited = proc.returncode is not None
        acct = await connection.account(located, fresh=True)
        if acct.signed_in:
            return
        if exited:
            raise ConnectionError_("sign_in_failed", "Sign-in didn't finish. Try again.")
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), poll)
        except asyncio.TimeoutError:
            pass
