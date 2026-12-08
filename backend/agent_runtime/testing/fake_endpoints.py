"""Fake-endpoint mode: the real Claude Code and agy against the fake model, failing closed.

A fake-endpoint run drives the unmodified vendor programs, so it must be
impossible for one to reach a real model host or use a real sign-in. Each
layer below is enforced by code, checked before the run starts and again
after it ends:

1. **Network and mount namespaces (Linux).** :func:`run_sealed` re-runs a
   command (the whole pytest run, so the backend and every program it
   starts) in a new network namespace that has only loopback, so real hosts
   are unreachable by construction, and a new mount namespace where the
   host's per-user runtime folder (``/run/user``: the desktop bus, keyring
   and agent sockets, which a network namespace doesn't cut off) and
   machine-wide vendor settings (``/etc/claude-code``, whose managed settings
   could name a gateway and its token) are covered by empty folders.
   Unprivileged ``unshare`` is used where the kernel allows it; where it
   doesn't (Ubuntu's AppArmor restriction), ``sudo -n`` makes the
   namespaces and drops straight back to the calling user. With neither,
   the run refuses to start. The run keeps no supplementary groups, and
   host daemons' sockets (Docker, Podman) and name resolvers
   (systemd-resolved, nscd) are covered too. Inside, :func:`network_sealed`
   proves it: only ``lo`` exists, a connect to a public address fails, the
   hidden folders are empty, no daemon socket is reachable and a public
   name doesn't resolve.
2. **Trap proxy.** :class:`TrapProxy` on loopback, named in ``HTTPS_PROXY`` /
   ``HTTP_PROXY`` (``NO_PROXY`` keeps loopback direct), refuses every
   request and records the host each program tried: the census of what a
   binary reaches for (telemetry, updates, sign-in).
3. **Throwaway identity.** Every home is inside the run's temporary root and
   holds no credential file (:func:`preflight`); the environment the run
   starts with is an allowlist, so no API key or token of the person's is
   inherited.
4. **Loopback-only endpoints.** :func:`preflight` refuses any declared base URL
   that isn't ``127.0.0.1`` / ``localhost``.
5. **Postflight evidence** (:func:`postflight`): every model request carried
   the declared dummy key and no other credential, no request hit a path the
   fake doesn't serve, and each real driver that ran reached the fake.

Binaries come from a cache outside any repo (:func:`binary_cache`), filled
before the namespace is entered by :func:`prepare` with Stimma's own
installers (the vendor manifest and checksum), so the bytes are what users
get and nothing inside the run downloads.

Command line (run from ``backend``)::

    python -m agent_runtime.testing.fake_endpoints prep agy|claude [VERSION|latest]
    python -m agent_runtime.testing.fake_endpoints run -- CMD...
    python -m agent_runtime.testing.fake_endpoints check
"""
from __future__ import annotations

import errno
import json
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

# Set in the sealed command's environment; the rig checks it and the seal itself before running real programs.
SEALED_ENV = "STIMMA_FAKE_ENDPOINTS_SEALED"
# Variables the sealed command starts with (everything else, keys and tokens included, stays outside).
KEEP_ENV = ("PATH", "LANG", "LC_ALL", "TZ", "TERM", "TMPDIR", "UV_CACHE_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
            "STIMMA_SCENARIOS", "STIMMA_SCENARIO_DRIVERS", "STIMMA_SCENARIOS_KEEP", "STIMMA_FAKE_ENDPOINTS",
            "STIMMA_SCENARIO_BINARIES", "STIMMA_SCENARIO_AGY_MODEL", "STIMMA_HARNESS_BINS", "STIMMA_ACP_TRACE",
            "PYTEST_ADDOPTS")
# Host folders covered by an empty one inside: per-user sockets (desktop bus, keyring, agents), machine-wide
# vendor settings, and the host's name resolvers (whose sockets answer lookups from outside the namespace).
# Each must be empty inside a sealed run.
HIDDEN = ("/run/user", "/etc/claude-code", "/run/systemd/resolve", "/run/nscd")
# Host daemons' sockets a child could otherwise ask to run work outside the seal (covered by /dev/null).
MASKED_SOCKETS = ("/run/docker.sock", "/var/run/docker.sock", "/run/podman/podman.sock")
# Public addresses a sealed namespace must not reach (any one answering means the seal is broken).
PROBES = (("1.1.1.1", 443), ("8.8.8.8", 53), ("2606:4700:4700::1111", 443))
# Public names that must not resolve inside a sealed run (only /etc/hosts answers there).
RESOLVE_PROBES = ("api.anthropic.com", "generativelanguage.googleapis.com")
# Hosts that serve models or sign-ins: a program trying one is reported first.
MODEL_HOSTS = ("anthropic.com", "claude.ai", "claude.com", "googleapis.com", "accounts.google.com", "openai.com",
               "chatgpt.com", "cloudcode-pa.googleapis.com", "generativelanguage.googleapis.com")
# Files a real sign-in leaves in a home (Claude Code on Linux, agy's file storage, gcloud).
CREDENTIAL_FILES = (".credentials.json", "oauth_creds.json", "google_accounts.json", "application_default_credentials.json",
                    "credentials.db", "access_tokens.db")


class NotSealed(RuntimeError):
    """A fake-endpoint run can't prove it is closed off; it must not start."""


# -- the network namespace -----------------------------------------------------------------------------------


def _unprivileged_works() -> bool:
    if not shutil.which("unshare"):
        return False
    try:
        return subprocess.run(["unshare", "-rn", "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _sudo_works() -> bool:
    if not (shutil.which("sudo") and shutil.which("setpriv") and shutil.which("ip")):
        return False
    try:
        return subprocess.run(["sudo", "-n", "unshare", "--net", "true"], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def sealed_argv(argv: list[str], env: dict[str, str]) -> list[str]:
    """``argv`` wrapped to run in a loopback-only network namespace with exactly ``env``.

    Unprivileged first (``unshare -rn``, then a second user namespace maps the
    caller back to its own uid so programs don't run as root). Otherwise
    ``sudo -n`` makes the namespace, raises loopback and drops to the
    caller's uid, gid and groups at once. Raises :class:`NotSealed` when
    neither is possible.
    """
    if not sys.platform.startswith("linux"):
        raise NotSealed("fake-endpoint runs need a Linux network namespace")
    env = {**env, "STIMMA_HARNESS_BINS": str(binary_cache())}
    env_argv = ["env", "-i", *[f"{k}={v}" for k, v in env.items()], *argv]
    uid, gid = os.getuid(), os.getgid()
    # Inside, as root of the new namespaces: loopback up, host folders covered (each only where it exists).
    setup = " && ".join(["ip link set lo up",
                         *[f"{{ [ ! -d {d} ] || mount -t tmpfs -o mode=755 stimma-sealed {d}; }}" for d in HIDDEN],
                         *[f"{{ [ ! -S {s} ] || mount --bind /dev/null {s}; }}" for s in MASKED_SOCKETS]])
    if _unprivileged_works():
        inner = shlex.join(["unshare", f"--map-user={uid}", f"--map-group={gid}", "--user", "--", *env_argv])
        return ["unshare", "-rn", "--mount", "sh", "-c", f"{setup} && exec {inner}"]
    if _sudo_works():
        # No supplementary groups (a docker group would open the host's daemon).
        drop = ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--", *env_argv]
        return ["sudo", "-n", "unshare", "--net", "--mount", "--", "sh", "-c", f"{setup} && exec {shlex.join(drop)}"]
    raise NotSealed("can't make a network namespace here: unprivileged user namespaces are off and "
                    "`sudo -n` isn't available. Run on a box that allows one of them.")


def sealed_env(extra: Optional[dict] = None) -> dict[str, str]:
    """The allowlisted environment a sealed run starts with."""
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
    env.update(extra or {})
    env[SEALED_ENV] = "1"
    return env


def run_sealed(argv: list[str], *, cwd: Optional[Path] = None, extra_env: Optional[dict] = None) -> int:
    """Run ``argv`` sealed off from the network; returns its exit code."""
    wrapped = sealed_argv(argv, sealed_env(extra_env))
    return subprocess.call(wrapped, cwd=cwd)


def network_sealed() -> tuple[bool, str]:
    """Whether this process can reach nothing but loopback: only ``lo`` exists and public connects fail."""
    try:
        # This process's own namespace (sysfs may still show the host's, so it's not read).
        interfaces = sorted(name for _, name in socket.if_nameindex())
    except OSError as exc:
        return False, f"can't list network interfaces: {exc}"
    if interfaces != ["lo"]:
        return False, f"network interfaces other than loopback: {interfaces}"
    for host, port in PROBES:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(3)
        try:
            sock.connect((host, port))
        except OSError as exc:
            if exc.errno not in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                return False, f"{host}:{port} failed in an unexpected way ({exc}); not proof of a seal"
            continue
        else:
            return False, f"{host}:{port} is reachable"
        finally:
            sock.close()
    for folder in HIDDEN:
        try:
            left = os.listdir(folder)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return False, f"can't read {folder}: {exc}"
        if left:
            return False, f"{folder} isn't hidden (holds {sorted(left)[:5]})"
    for path in MASKED_SOCKETS:
        if os.path.exists(path) and stat.S_ISSOCK(os.stat(path).st_mode):
            return False, f"{path} is reachable"
    for name in RESOLVE_PROBES:
        try:
            socket.getaddrinfo(name, 443)
        except OSError:
            continue
        return False, f"{name} resolves: a host resolver is reachable"
    return True, "only loopback; host sockets and vendor settings hidden"


def require_sealed() -> None:
    """Raise :class:`NotSealed` unless this process runs inside a sealed run."""
    if os.environ.get(SEALED_ENV) != "1":
        raise NotSealed(f"not started through the sealed runner ({SEALED_ENV} unset)")
    ok, why = network_sealed()
    if not ok:
        raise NotSealed(why)


# -- the trap proxy ------------------------------------------------------------------------------------------


@dataclass
class TrapProxy:
    """An HTTP(S) proxy on loopback that refuses everything and records which hosts were tried."""

    hosts: list[str] = field(default_factory=list)
    _server: Optional[socket.socket] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def start(self) -> "TrapProxy":
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(64)
        self._server = server
        threading.Thread(target=self._serve, name="trap-proxy", daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.close()
            finally:
                self._server = None

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.getsockname()[1]}"

    def env(self) -> dict[str, str]:
        """Proxy variables for every program in the run (Node, Go and Python read them)."""
        loopback = "127.0.0.1,localhost,::1"
        return {"HTTPS_PROXY": self.url, "HTTP_PROXY": self.url, "https_proxy": self.url, "http_proxy": self.url,
                "ALL_PROXY": self.url, "NO_PROXY": loopback, "no_proxy": loopback}

    def model_hosts(self) -> list[str]:
        with self._lock:
            return sorted({h for h in self.hosts if _is_model_host(h)})

    def census(self) -> dict[str, int]:
        with self._lock:
            out: dict[str, int] = {}
            for host in self.hosts:
                out[host] = out.get(host, 0) + 1
            return dict(sorted(out.items()))

    def _serve(self) -> None:
        while self._server is not None:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._refuse, args=(conn,), daemon=True).start()

    def _refuse(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data and len(data) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            line = data.split(b"\r\n", 1)[0].decode("latin-1")
            parts = line.split()
            if len(parts) >= 2:
                target = parts[1]
                host = target.split(":", 1)[0] if parts[0] == "CONNECT" else (urlsplit(target).hostname or target)
                with self._lock:
                    self.hosts.append(host.lower())
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
        except OSError:
            pass
        finally:
            conn.close()


def _is_model_host(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in MODEL_HOSTS)


# -- preflight and postflight -------------------------------------------------------------------------------


def preflight(*, root: Path, homes: Iterable[Path], urls: Iterable[str]) -> None:
    """Refuse to start unless every home is a fresh folder under ``root`` and every model address is loopback."""
    root = root.resolve()
    for home in homes:
        resolved = Path(home).resolve()
        if root not in (resolved, *resolved.parents):
            raise NotSealed(f"a home outside the run's folder: {home}")
        if resolved.exists():
            for path in resolved.rglob("*"):
                if path.name in CREDENTIAL_FILES:
                    raise NotSealed(f"a credential file in a fresh home: {path.relative_to(root)}")
    for url in urls:
        host = urlsplit(url).hostname
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise NotSealed(f"a model address that isn't loopback: {url}")


def postflight(model, proxy: Optional[TrapProxy], *,
               reached: Optional[dict[str, Callable[..., bool]]] = None) -> list[str]:
    """What proves the run touched nothing real; returns the problems (empty when clean).

    ``reached``: for each real driver that ran, a test of a recorded request
    that only that client's chat turn passes; at least one must be at the
    fake, carrying the declared key.
    """
    problems = []
    foreign = model.foreign()
    if foreign:
        problems.append(f"{len(foreign)} request(s) carried a credential other than the declared dummy key: "
                        + ", ".join(sorted({f'{r.method} {r.path}' for r in foreign}))[:400])
    unknown = model.unknown()
    if unknown:
        problems.append("request(s) to paths the fake doesn't serve: "
                        + ", ".join(sorted({f'{r.method} {r.path}' for r in unknown}))[:400])
    unauthenticated = [r for r in model.model_requests() if r.auth_ok is not True]
    if unauthenticated:
        problems.append(f"{len(unauthenticated)} model request(s) without the declared key")
    requests = model.model_requests()
    for name, test in (reached or {}).items():
        if not any(r.main and r.auth_ok is True and test(r) for r in requests):
            problems.append(f"no chat turn of {name} reached the fake: the real client's traffic went somewhere else")
    return problems


# -- binaries -------------------------------------------------------------------------------------------------


def binary_cache() -> Path:
    """Where prepared binaries live: ``STIMMA_HARNESS_BINS``, else ``~/.cache/stimma-harness-bins``."""
    return Path(os.environ.get("STIMMA_HARNESS_BINS") or Path.home() / ".cache" / "stimma-harness-bins")


BINARY_NAMES = {"agy": "agy", "claude": "claude"}


def cached(name: str, version: Optional[str] = None) -> Optional[tuple[str, Path]]:
    """``(version, path)`` of a prepared binary: ``version``, else the newest prepared."""
    from ai_connections.programs import version_key

    folder = binary_cache() / name
    if not folder.is_dir():
        return None
    versions = [p.name for p in folder.iterdir() if (p / BINARY_NAMES[name]).is_file()]
    if version and version != "latest":
        return (version, folder / version / BINARY_NAMES[name]) if version in versions else None
    if not versions:
        return None
    newest = max(versions, key=version_key)
    return newest, folder / newest / BINARY_NAMES[name]


async def prepare(name: str, version: str = "latest") -> tuple[str, Path]:
    """Download ``name`` (``agy`` or ``claude``) into the cache with Stimma's own installer. Needs the network."""
    import tempfile

    if name not in BINARY_NAMES:
        raise ValueError(f"unknown program {name!r}")
    have = cached(name, version) if version != "latest" else None
    if have:
        return have
    with tempfile.TemporaryDirectory(prefix="stimma-harness-prep-") as scratch:
        os.environ["STIMMA_DATA_DIR"] = scratch
        if name == "agy":
            from ai_connections.antigravity import AntigravityConnection as Connection
        else:
            from ai_connections.claude import ClaudeConnection as Connection
        connection = Connection()
        release = await connection.latest_release()
        if version != "latest" and release.version != version:
            raise RuntimeError(f"the installer offers {name} {release.version}, not {version}")
        dest = binary_cache() / name / release.version / BINARY_NAMES[name]
        if not dest.is_file():
            installed = await connection.managed.install(release)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(installed, dest)
        return release.version, dest


def seed_managed(data_dir: Path, name: str, version: str, binary: Path) -> Path:
    """Put ``binary`` in a data folder's managed slot for ``name`` (what an isolated Stimma runs)."""
    folder = {"agy": "antigravity-cli", "claude": "claude-code"}[name]
    target = data_dir / "programs" / folder / "versions" / version / BINARY_NAMES[name]
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        try:
            os.link(binary, target)
        except OSError:
            shutil.copy2(binary, target)
    (data_dir / "programs" / folder / "current").write_text(version + "\n")
    return target


# -- command line ---------------------------------------------------------------------------------------------


def _main(argv: list[str]) -> int:
    import asyncio

    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    command, rest = argv[0], argv[1:]
    if command == "prep":
        name = rest[0] if rest else "agy"
        wanted = rest[1] if len(rest) > 1 else "latest"
        try:
            version, path = asyncio.run(prepare(name, wanted))
        except Exception as exc:  # offline, or the vendor's manifest moved: a prepared copy still runs
            have = cached(name, wanted)
            if not have:
                print(f"couldn't prepare {name}: {exc}", file=sys.stderr)
                return 1
            print(f"couldn't check for a newer {name} ({exc}); using the prepared {have[0]}", file=sys.stderr)
            version, path = have
        print(json.dumps({"program": name, "version": version, "path": str(path)}))
        return 0
    if command == "run":
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if not rest:
            print("run -- CMD...", file=sys.stderr)
            return 2
        if rest[0] in ("python", "python3"):
            rest = [sys.executable, *rest[1:]]  # this environment's interpreter, whatever PATH holds inside
        try:
            return run_sealed(rest, extra_env={"STIMMA_FAKE_ENDPOINTS": "1"})
        except NotSealed as exc:
            print(f"refusing to run: {exc}", file=sys.stderr)
            return 3
    if command == "check":
        ok, why = network_sealed()
        print(("sealed: " if ok else "NOT sealed: ") + why)
        return 0 if ok else 1
    print(f"unknown command {command!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
