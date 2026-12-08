"""Driver scenarios: opt-in only.

These start real backend processes and Claude Code, so they are not part of
the ordinary backend run or CI. Run them with ``tools/stimma test scenarios``
(or ``STIMMA_SCENARIOS=1 uv run pytest tests/scenarios``). Narrow the drivers with
``STIMMA_SCENARIO_DRIVERS=local,claude``.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

ENABLED = os.environ.get("STIMMA_SCENARIOS") == "1"

if not ENABLED:
    collect_ignore_glob = ["test_*.py"]


def pytest_configure(config):
    config.addinivalue_line("markers", "scenarios: driver scenarios (opt-in, tools/stimma test scenarios)")


def pytest_collection_modifyitems(config, items):
    if not ENABLED:
        # Named on the command line, a file is collected anyway: still nothing runs without the opt-in.
        kept = [i for i in items if "scenarios" not in Path(str(i.fspath)).parts]
        if len(kept) != len(items):
            config.hook.pytest_deselected(items=[i for i in items if i not in kept])
            items[:] = kept
        return
    for item in items:
        if "scenarios" in str(item.fspath):
            item.add_marker(pytest.mark.scenarios)


@pytest.fixture(scope="session")
def rig():
    from rig import make_rig

    built, model, root = make_rig()
    built.start()
    try:
        yield built
    finally:
        built.close()
        model.stop()
        problems = built.postflight()
        if built.proxy is not None:
            print(f"\nhosts the programs tried (all refused): {built.proxy.census() or 'none'}")
            built.proxy.stop()
        if problems:
            raise AssertionError("fake-endpoint postflight failed: " + "; ".join(problems))
        if os.environ.get("STIMMA_SCENARIOS_KEEP"):
            built.dump_requests()
        if not os.environ.get("STIMMA_SCENARIOS_KEEP"):
            shutil.rmtree(root, ignore_errors=True)
        else:
            print(f"\nscenario data kept in {root}")


@pytest.fixture(autouse=True)
def fresh(rig):
    rig.clear()
    yield
    rig.clear()


def pytest_generate_tests(metafunc):
    if "driver" in metafunc.fixturenames and not ENABLED:
        # Not opted in: these are deselected; don't read the driver settings.
        metafunc.parametrize("driver", [pytest.param(None, id="off")])
        return
    if "driver" in metafunc.fixturenames:
        from rig import DRIVERS, FAKE_ENDPOINTS, claude_cli, real_binary, selected_drivers

        names = selected_drivers()
        params = []
        for name in names:
            marks = []
            if DRIVERS[name].harness == "claude" and claude_cli() is None:
                if FAKE_ENDPOINTS:
                    # A --real run must run the real programs; one missing is a failure, not a skip.
                    raise pytest.UsageError("no prepared claude (python -m agent_runtime.testing.fake_endpoints prep claude)")
                marks.append(pytest.mark.skip(reason="no claude binary (STIMMA_TEST_CLAUDE_CLI or claude on PATH)"))
            if name == "agy-real" and real_binary("agy") is None:
                raise pytest.UsageError("no prepared agy (python -m agent_runtime.testing.fake_endpoints prep agy)")
            params.append(pytest.param(DRIVERS[name], id=name, marks=marks))
        metafunc.parametrize("driver", params)
