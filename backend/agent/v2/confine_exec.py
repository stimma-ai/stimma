"""Start one program on Linux with Stimma's private files out of its reach.

Run as a standalone script (standard library only, no Stimma imports):

    python -I -S confine_exec.py '<policy json>' program arg...

It restricts itself, then execs the program, so the restrictions cover the
program and everything it starts. Policy keys, all absolute resolved paths:

- ``private``: files and folders to take away.
- ``writable`` / ``readonly``: places inside ``private`` to give back.
- ``ports``: local TCP ports to refuse (Stimma's own API has no login on them).
- ``cwd``: folder to start in.
- ``required``: refuse to run when the files can't be protected; otherwise run.
- ``methods``: file protections to try, in order.

``namespace`` gives the program its own view of the filesystem with an empty
folder where each private one was. Systems that forbid that to ordinary
processes (containers, Ubuntu 23.10+) get ``landlock``. Landlock can only add
permissions down a tree, so there everything except the folders leading to a
private one is allowed: the program can't list those few folders or create
entries directly in them.

A seccomp filter also refuses UNIX sockets. The system keyring, the user's
service manager and container daemons all listen on them, and would read private
files on the program's behalf.
"""

import ctypes
import json
import os
import platform
import signal
import stat
import struct
import sys

UNAVAILABLE = (
    "Shell commands are off on this computer because its system can't keep them "
    "away from Stimma's private files. Use run_code and the workspace file tools instead."
)
UNAVAILABLE_EXIT = 126

# The backend imports this module everywhere; Windows can't load a library by no name.
_libc = None if sys.platform == "win32" else ctypes.CDLL(None, use_errno=True)

CLONE_NEWNS = 0x00020000
CLONE_NEWUSER = 0x10000000
MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC = 0x1, 0x2, 0x4, 0x8
MS_REMOUNT, MS_BIND, MS_REC, MS_SLAVE = 0x20, 0x1000, 0x4000, 0x80000
PR_SET_SECCOMP, PR_CAPBSET_DROP, PR_SET_NO_NEW_PRIVS = 22, 24, 38


def _check(result):
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return result


def _syscall(number, *args):
    return _check(_libc.syscall(
        ctypes.c_long(number), *(a if hasattr(a, "_obj") else ctypes.c_long(a) for a in args)))


def _prctl(option, *args):
    values = [ctypes.c_ulong(a) if isinstance(a, int) else a for a in args]
    values += [ctypes.c_ulong(0)] * (4 - len(values))
    return _check(_libc.prctl(ctypes.c_int(option), *values))


def _mount(source, target, kind, flags, data=None):
    def enc(value):
        return None if value is None else os.fsencode(value)
    _check(_libc.mount(enc(source), enc(target), enc(kind), ctypes.c_ulong(flags), enc(data)))


def _inside(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


# -- its own view of the filesystem ------------------------------------------

def use_namespace(policy):
    uid, gid = os.getuid(), os.getgid()
    _check(_libc.unshare(ctypes.c_int(CLONE_NEWUSER | CLONE_NEWNS)))
    for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
        with open(f"/proc/self/{name}", "w") as f:
            f.write(text)
    _mount(None, "/", None, MS_REC | MS_SLAVE)

    # Hold on to what is given back before anything is covered.
    keep = []
    for writable, paths in ((True, policy["writable"]), (False, policy["readonly"])):
        for path in paths:
            if any(_inside(path, root) for root in policy["private"]):
                keep.append((path, writable, os.open(path, os.O_PATH | os.O_CLOEXEC)))
    keep.sort(key=lambda item: item[0].count("/"))

    for root in policy["private"]:
        if os.path.isdir(root):
            _mount("tmpfs", root, "tmpfs", MS_NOSUID | MS_NODEV, "mode=0111,size=1m")
        else:
            _mount("/dev/null", root, None, MS_BIND)

    for path, writable, fd in keep:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            os.makedirs(path, mode=0o111, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(path), mode=0o111, exist_ok=True)
            if not os.path.lexists(path):
                os.close(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_CLOEXEC, 0o600))
        _mount(f"/proc/self/fd/{fd}", path, None, MS_BIND | MS_REC)
        if not writable:
            _make_readonly(path)
    for root in policy["private"]:
        _make_readonly(root)

    # The program must not be able to undo the mounts, even when it runs as root.
    with open("/proc/sys/kernel/cap_last_cap") as f:
        last = int(f.read())
    for cap in range(last + 1):
        _prctl(PR_CAPBSET_DROP, cap)


def _make_readonly(path):
    flags = os.statvfs(path).f_flag
    keep = 0
    for held, wanted in ((os.ST_NOSUID, MS_NOSUID), (os.ST_NODEV, MS_NODEV), (os.ST_NOEXEC, MS_NOEXEC),
                         (os.ST_NOATIME, 0x400), (os.ST_NODIRATIME, 0x800), (os.ST_RELATIME, 0x200000)):
        if flags & held:
            keep |= wanted
    _mount(None, path, None, MS_REMOUNT | MS_BIND | MS_RDONLY | keep)


# -- Landlock ----------------------------------------------------------------

_LANDLOCK_CREATE, _LANDLOCK_ADD, _LANDLOCK_RESTRICT = 444, 445, 446
_EXECUTE, _WRITE_FILE, _READ_FILE, _READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
_TRUNCATE, _IOCTL_DEV = 1 << 14, 1 << 15
_FILE_RIGHTS = _EXECUTE | _WRITE_FILE | _READ_FILE | _TRUNCATE | _IOCTL_DEV
_CONNECT_TCP = 1 << 1


def landlock_abi():
    try:
        return _syscall(_LANDLOCK_CREATE, 0, 0, 1)
    except OSError:
        return 0


def _ruleset(fs, net=0):
    attr = struct.pack("QQ", fs, net) if net else struct.pack("Q", fs)
    buf = ctypes.create_string_buffer(attr, len(attr))
    return _syscall(_LANDLOCK_CREATE, ctypes.byref(buf), len(attr), 0)


def _restrict(ruleset):
    _syscall(_LANDLOCK_RESTRICT, ruleset, 0)
    os.close(ruleset)


def use_landlock(policy, abi):
    if abi < 1:
        raise OSError("Landlock is not available")
    rights = (1 << 13) - 1  # everything in the first version
    if abi >= 2:
        rights |= 1 << 13  # move and link between folders
    if abi >= 3:
        rights |= _TRUNCATE
    if abi >= 5:
        rights |= _IOCTL_DEV
    ruleset = _ruleset(rights)

    def allow(path, wanted):
        try:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return
        try:
            mode = os.fstat(fd).st_mode
            if stat.S_ISLNK(mode):
                return  # what it points to has its own rule
            if not stat.S_ISDIR(mode):
                wanted &= _FILE_RIGHTS
            rule = ctypes.create_string_buffer(struct.pack("=Qi", wanted & rights, fd), 12)
            _syscall(_LANDLOCK_ADD, ruleset, 1, ctypes.byref(rule), 0)
        finally:
            os.close(fd)

    def allow_around(folder):
        try:
            names = os.listdir(folder)
        except OSError:
            return
        for name in names:
            path = os.path.join(folder, name)
            if path in private:
                continue
            if any(_inside(root, path) for root in private):
                allow_around(path)
            else:
                allow(path, rights)

    private = set(policy["private"])
    allow_around("/")
    for path in policy["writable"]:
        allow(path, rights)
    for path in policy["readonly"]:
        allow(path, _READ_FILE | _READ_DIR | _EXECUTE)
    _restrict(ruleset)


def refuse_ports(ports):
    """Refuse TCP connections to ``ports``. Rules only allow, so allow the rest."""
    ruleset = _ruleset(0, _CONNECT_TCP)
    rule = (ctypes.c_uint64 * 2)(_CONNECT_TCP, 0)
    call, ref = _libc.syscall, ctypes.byref(rule)
    number, fd, kind, zero = (ctypes.c_long(v) for v in (_LANDLOCK_ADD, ruleset, 2, 0))
    refused = set(ports)
    for port in range(65536):
        if port not in refused:
            rule[1] = port
            _check(call(number, fd, kind, ref, zero))
    _restrict(ruleset)


# -- seccomp -----------------------------------------------------------------

# machine: (audit arch, socket, truncate)
_ARCHES = {"x86_64": (0xC000003E, 41, 76), "aarch64": (0xC00000B7, 198, 45)}
_IO_URING_SETUP = 425


def refuse_unix_sockets(block_truncate):
    arch, socket_nr, truncate_nr = _ARCHES[platform.machine()]
    allow, errno_ret = 0x7FFF0000, 0x00050000
    eacces, enosys = errno_ret | 13, errno_ret | 38
    load, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06

    def refuse_call(number, result):
        return [(jeq, 0, 1, number), (ret, 0, 0, result)]

    program = [
        (load, 0, 0, 4), (jeq, 1, 0, arch), (ret, 0, 0, enosys),
        (load, 0, 0, 0),
        # The x32 call numbers on x86_64 would sidestep the checks below.
        (jge, 0, 1, 0x40000000), (ret, 0, 0, enosys),
        # io_uring opens and connects sockets without the socket call.
        *refuse_call(_IO_URING_SETUP, enosys),
        *(refuse_call(truncate_nr, eacces) if block_truncate else []),
        (jeq, 0, 3, socket_nr), (load, 0, 0, 16), (jeq, 0, 1, 1), (ret, 0, 0, eacces),
        (ret, 0, 0, allow),
    ]
    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *ins) for ins in program))

    class Program(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    _prctl(PR_SET_SECCOMP, 2, ctypes.byref(Program(len(program), ctypes.addressof(code))))


# ----------------------------------------------------------------------------

def _works(setup):
    """Try ``setup`` in a throwaway child; a partial failure can't be undone."""
    pid = os.fork()
    if pid == 0:
        try:
            setup()
        except BaseException:
            os._exit(1)
        os._exit(0)
    return os.waitpid(pid, 0)[1] == 0


def confine(policy):
    """Apply the policy to this process. True if private files are out of reach."""
    abi = landlock_abi()
    _prctl(PR_SET_NO_NEW_PRIVS, 1)
    setups = {
        "namespace": lambda: use_namespace(policy),
        "landlock": lambda: use_landlock(policy, abi),
    }
    for method in policy["methods"]:
        if platform.machine() in _ARCHES and _works(setups[method]):
            setups[method]()
            break
    else:
        return False
    if policy["ports"] and abi >= 4:
        refuse_ports(policy["ports"])
    refuse_unix_sockets(block_truncate=method == "landlock" and abi < 3)
    return True


def main():
    policy, argv = json.loads(sys.argv[1]), sys.argv[2:]
    try:
        confined = confine(policy)
    except Exception:
        confined = False
    if not confined and policy["required"]:
        sys.stderr.write(UNAVAILABLE + "\n")
        sys.exit(UNAVAILABLE_EXIT)
    os.chdir(policy["cwd"])
    # Python ignores these; the program should start with the usual behavior.
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    main()
