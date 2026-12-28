"""Partition CI tests without splitting stateful module-scoped fixtures.

Loaded explicitly with pytest -p ci_shard. Local test execution is unchanged.
Every shard collects the same suite and applies the same deterministic mapping.
Modules listed in ``ci_shard_weights.json`` use observed wall-clock seconds so
heavy modules spread across shards instead of piling onto one worker.
"""

from collections import Counter
import json
import os
from pathlib import Path

import pytest

_DEFAULT_SECONDS_PER_TEST = 0.05
_WEIGHTS_PATH = Path(__file__).with_name('ci_shard_weights.json')


def load_module_weights(path: Path = _WEIGHTS_PATH) -> dict[str, float]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding='utf-8'))
    return {str(name): float(weight) for name, weight in raw.items() if float(weight) > 0}


def module_assignments(nodeids, count, module_weights: dict[str, float] | None = None):
    counts = Counter(nodeid.split('::', 1)[0] for nodeid in nodeids)
    weights_map = load_module_weights() if module_weights is None else module_weights
    weights = {
        module: max(float(weights_map.get(module, 0.0)), item_count * _DEFAULT_SECONDS_PER_TEST)
        for module, item_count in counts.items()
    }
    loads = [0.0] * count
    assignments = {}
    for module in sorted(weights, key=lambda name: (-weights[name], name)):
        shard = min(range(count), key=lambda index: (loads[index], index))
        assignments[module] = shard
        loads[shard] += weights[module]
    return assignments


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    index, count = map(int, os.environ['STIMMA_TEST_SHARD'].split('/'))
    if not 1 <= index <= count:
        raise pytest.UsageError('STIMMA_TEST_SHARD must be INDEX/COUNT, starting at 1')
    assignments = module_assignments([item.nodeid for item in items], count)
    selected, deselected = [], []
    for item in items:
        destination = selected if assignments[item.nodeid.split('::', 1)[0]] == index - 1 else deselected
        destination.append(item)
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected
