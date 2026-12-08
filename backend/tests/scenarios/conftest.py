"""Driver scenarios: opt-in only.

These start real backend processes and Claude Code, so they are not part of
the ordinary backend run or CI. Run them with ``tools/stimma test scenarios``
(or ``STIMMA_SCENARIOS=1 uv run pytest tests/scenarios``). Narrow the drivers
with ``STIMMA_SCENARIO_DRIVERS=local,claude``.

Live mode (``STIMMA_SCENARIOS_LIVE=<target>``, see ``live.py``) collects only
``test_live.py`` and runs it on that one real driver, after printing the
planned turns.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

LIVE = os.environ.get("STIMMA_SCENARIOS_LIVE") or None
ENABLED = os.environ.get("STIMMA_SCENARIOS") == "1" or bool(LIVE)

if not ENABLED:
    collect_ignore_glob = ["test_*.py"]
elif LIVE:
    collect_ignore_glob = [p.name for p in Path(__file__).parent.glob("test_*.py") if p.name != "test_live.py"]


def pytest_configure(config):
    config.addinivalue_line("markers", "scenarios: driver scenarios (opt-in, tools/stimma test scenarios)")
    config.addinivalue_line("markers", "live_turns(n): model turns a scenario takes in live mode")


def pytest_collection_modifyitems(config, items):
    if not ENABLED:
        # Named on the command line, a file is collected anyway: still nothing runs without the opt-in.
        kept = [i for i in items if "scenarios" not in Path(str(i.fspath)).parts]
        if len(kept) != len(items):
            config.hook.pytest_deselected(items=[i for i in items if i not in kept])
            items[:] = kept
        return
    mine = [i for i in items if "scenarios" in Path(str(i.fspath)).parts]
    if LIVE and len(mine) != len(items):
        # A live run is only ever a run of the scenarios themselves: left exported in a wider run,
        # the scenarios step aside and nothing else is touched.
        config.hook.pytest_deselected(items=mine)
        items[:] = [i for i in items if i not in mine]
        return
    for item in mine:
        item.add_marker(pytest.mark.scenarios)
    if LIVE:
        from live import plan, resolve

        turns = []
        for item in mine:
            marker = item.get_closest_marker("live_turns")
            if marker is None:
                item.add_marker(pytest.mark.skip(reason="fake model only"))
                continue
            turns.append((item.nodeid, int(marker.args[0])))
        plan(turns, resolve(LIVE))


@pytest.fixture(scope="session")
def live_target():
    if not LIVE:
        return None
    from live import resolve
    return resolve(LIVE)


@pytest.fixture(scope="session")
def rig(live_target):
    from rig import make_rig

    built, model, root = make_rig(live=live_target)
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
        if live_target is not None:
            print(f"\nlive data kept in {root}")
        elif not os.environ.get("STIMMA_SCENARIOS_KEEP"):
            shutil.rmtree(root, ignore_errors=True)
        else:
            print(f"\nscenario data kept in {root}")


@pytest.fixture(autouse=True)
def fresh(rig):
    rig.clear()
    yield
    if not rig.is_live:
        rig.clear()
        return
    # One session at a time: this scenario's are gone before the next starts, or the run stops.
    try:
        rig.end_sessions()
        rig.clear()
    except BaseException as exc:  # noqa: BLE001
        pytest.exit(f"live run stopped: couldn't close a scenario's sessions ({type(exc).__name__})", returncode=3)


def pytest_generate_tests(metafunc):
    if "driver" in metafunc.fixturenames and not ENABLED:
        # Not opted in: these are deselected; don't read the driver settings.
        metafunc.parametrize("driver", [pytest.param(None, id="off")], indirect=True)
        return
    if "driver" in metafunc.fixturenames:
        if LIVE:
            # One real driver; the fixture below resolves it against the rules.
            metafunc.parametrize("driver", [pytest.param(None, id=f"live-{LIVE}")], indirect=True)
            return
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
        metafunc.parametrize("driver", params, indirect=True)


@pytest.fixture
def driver(request):
    if LIVE:
        return request.getfixturevalue("rig").live_driver
    return request.param
