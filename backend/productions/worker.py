"""Run one production program and write its timeline document as JSON.

Started by ``runner.run_program`` as a fresh subprocess for every run. The request comes on
stdin and the response goes to stdout, one JSON object each. This file imports only the
standard library and ``program.py`` beside it, because it runs on every hand edit.

Request: {"program_source", "filename", "slots", "edits", "fonts"}
Response: {"ok": true, "timeline": {...}} or
          {"ok": false, "error_type", "message", "line"}
"""

import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))

ALLOWED_MODULES = frozenset({"math"})

_SAFE_BUILTINS = (
    "abs", "all", "any", "bool", "callable", "chr", "dict", "divmod", "enumerate", "filter", "float",
    "format", "frozenset", "hash", "int", "isinstance", "issubclass", "iter", "len", "list", "map",
    "max", "min", "next", "object", "ord", "pow", "range", "repr", "reversed", "round", "set", "slice",
    "sorted", "str", "sum", "tuple", "type", "zip", "property", "staticmethod", "classmethod", "super",
    "ArithmeticError", "AssertionError", "AttributeError", "Exception", "IndexError", "KeyError",
    "LookupError", "NameError", "NotImplementedError", "OverflowError", "RuntimeError",
    "StopIteration", "TypeError", "ValueError", "ZeroDivisionError", "True", "False", "None",
    "NotImplemented",
)
# Names a program may not reach for even as attributes: they lead out of the restricted world.
_FORBIDDEN_NAMES = frozenset({
    "__builtins__", "__import__", "__loader__", "__spec__", "eval", "exec", "compile", "open",
    "globals", "locals", "vars", "getattr", "setattr", "delattr", "input", "breakpoint", "help",
    "exit", "quit", "memoryview",
})

MAX_LOG_LINES = 200
MAX_TIMELINE_ITEMS = 5000


class SandboxError(Exception):
    pass


def _apply_limits():
    if os.name != "posix":
        return
    import resource

    cpu = int(os.environ.get("STIMMA_PRODUCTION_CPU_LIMIT", "10"))
    mem = int(os.environ.get("STIMMA_PRODUCTION_MEMORY_LIMIT_BYTES", str(512 * 1024 * 1024)))
    limits = [("RLIMIT_CPU", cpu), ("RLIMIT_FSIZE", 0), ("RLIMIT_CORE", 0), ("RLIMIT_NOFILE", 32),
              ("RLIMIT_DATA" if sys.platform == "darwin" else "RLIMIT_AS", mem)]
    for name, value in limits:
        lim = getattr(resource, name, None)
        if lim is None:
            continue
        try:
            soft, hard = resource.getrlimit(lim)
            target = value if hard == resource.RLIM_INFINITY else min(hard, value)
            resource.setrlimit(lim, (target, target))
        except (OSError, ValueError):
            pass


def _check_source(tree, filename):
    """Refuse the few constructs that lead out of the restricted world, with the program line."""
    import ast

    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            bad = [n for n in names if n.split(".")[0] not in ALLOWED_MODULES]
            if bad:
                raise _program_error(f"a program can only import math, not {', '.join(bad)}", line, "ImportError")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise _program_error(f"a program cannot use the attribute {node.attr}", line, "ProgramError")
        elif isinstance(node, ast.Name) and (node.id in _FORBIDDEN_NAMES or node.id.startswith("__")):
            raise _program_error(f"a program cannot use {node.id}", line, "ProgramError")
        elif isinstance(node, ast.AsyncFunctionDef):
            raise _program_error("a program cannot define async functions", line, "ProgramError")


class _Reported(Exception):
    def __init__(self, payload):
        super().__init__(payload["message"])
        self.payload = payload


def _program_error(message, line, error_type):
    return _Reported({"ok": False, "error_type": error_type, "message": message, "line": line})


def _restricted_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level or name.split(".")[0] not in ALLOWED_MODULES:
        raise ImportError(f"a program can only import math, not {name}")
    import math

    return math


def _error_lines(exc, filename):
    """(outermost, innermost) program lines in the traceback of exc."""
    outer = inner = None
    inner_name = None
    tb = exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        if code.co_filename == filename:
            if outer is None:
                outer = tb.tb_lineno
            inner = tb.tb_lineno
            inner_name = code.co_name
        tb = tb.tb_next
    return outer, inner, inner_name


def run(request):
    program_source = request["program_source"]
    filename = request.get("filename") or "video.py"
    if not isinstance(program_source, str):
        raise _program_error("the program is not text", None, "ProgramError")

    sys.path.insert(0, _HERE)
    import program as lib  # noqa: E402  (beside this file, imported only after the limits apply)

    lib.PROGRAM_FILENAME = filename

    import ast

    try:
        tree = ast.parse(program_source, filename=filename)
    except SyntaxError as e:
        raise _program_error(f"{e.msg}", e.lineno, "SyntaxError") from None
    _check_source(tree, filename)
    code = compile(tree, filename, "exec")

    import builtins

    safe = {name: getattr(builtins, name) for name in _SAFE_BUILTINS if hasattr(builtins, name)}
    log = []

    def _print(*args, sep=" ", end="\n", **_):
        if len(log) < MAX_LOG_LINES:
            log.append(sep.join(str(a) for a in args)[:2000])

    safe["print"] = _print
    safe["__import__"] = _restricted_import
    safe["__build_class__"] = builtins.__build_class__
    import math

    env = {"__builtins__": safe, "__name__": "production_program", "production": lib.production,
           "FULL": dict(lib.FULL), "math": math}

    try:
        exec(code, env)
        builds = [v for v in env.values() if callable(v) and hasattr(v, "__production__")]
        if not builds:
            raise lib.ProgramError("no build function found; decorate it with @production(width=..., height=..., "
                                   "fps=...)", line=None)
        if len(builds) > 1:
            raise lib.ProgramError("more than one function is decorated with @production; keep exactly one",
                                   line=None)
        timeline = lib.build_timeline(builds[0], request.get("slots") or {}, request.get("edits") or {},
                                      request.get("fonts"), rules=request.get("rules"))
    except _Reported:
        raise
    except lib.ProgramError as e:
        raise _program_error(str(e), e.line, "ProgramError") from None
    except RecursionError:
        outer, _, _ = _error_lines(sys.exc_info()[1], filename)
        raise _program_error("the program recursed too deeply", outer, "RecursionError") from None
    except MemoryError:
        raise _program_error("the program used too much memory", None, "MemoryError") from None
    except Exception as e:  # any Python error in the program is a normal outcome here
        outer, inner, inner_name = _error_lines(e, filename)
        message = f"{type(e).__name__}: {e}"
        if inner is not None and inner != outer and inner_name not in (None, "<module>"):
            message += f" (inside {inner_name}, at line {inner})"
        raise _program_error(message, outer, type(e).__name__) from None

    count = sum(len(t["items"]) for t in timeline["tracks"])
    if count > MAX_TIMELINE_ITEMS:
        raise _program_error(f"the program declared {count} items; the limit is {MAX_TIMELINE_ITEMS}", None,
                             "ProgramError")
    if log:
        timeline["log"] = log
    return {"ok": True, "timeline": timeline}


def main():
    raw = sys.stdin.buffer.read()
    _apply_limits()
    try:
        request = json.loads(raw.decode("utf-8"))
        response = run(request)
    except _Reported as r:
        response = r.payload
    except MemoryError:
        response = {"ok": False, "error_type": "MemoryError", "message": "the program used too much memory",
                    "line": None}
    except Exception as e:
        response = {"ok": False, "error_type": "WorkerError", "message": f"{type(e).__name__}: {e}", "line": None}
    try:
        out = json.dumps(response, ensure_ascii=False, allow_nan=False)
    except ValueError:
        out = json.dumps({"ok": False, "error_type": "ProgramError", "line": None,
                          "message": "the timeline holds a number that is not finite (NaN or infinity)"})
    sys.stdout.write(out)
    sys.stdout.flush()


if __name__ == "__main__":
    main()
