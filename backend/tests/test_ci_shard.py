from ci_shard import load_module_weights, module_assignments


def test_partition_is_complete_stable_and_keeps_modules_together():
    nodes = [f'{module}::test_{i}' for module, size in [('a', 20), ('b', 11), ('c', 8), ('d', 4), ('e', 3)] for i in range(size)]
    mapping = module_assignments(nodes, 4, module_weights={})
    assert mapping == module_assignments(list(reversed(nodes)), 4, module_weights={})
    shards = [{node for node in nodes if mapping[node.split('::')[0]] == i} for i in range(4)]
    assert set.union(*shards) == set(nodes)
    assert sum(map(len, shards)) == len(nodes)
    assert all(shards)
    assert set(mapping) == {'a', 'b', 'c', 'd', 'e'}


def test_duration_weights_spread_heavy_modules_across_distinct_shards():
    nodes = [
        *[f'big_a.py::test_{i}' for i in range(40)],
        *[f'big_b.py::test_{i}' for i in range(25)],
        *[f'slow_a.py::test_{i}' for i in range(5)],
        *[f'slow_b.py::test_{i}' for i in range(5)],
    ]
    count_only = module_assignments(nodes, 2, module_weights={})
    assert count_only['slow_a.py'] == count_only['slow_b.py']
    weighted = module_assignments(nodes, 2, module_weights={'slow_a.py': 90.0, 'slow_b.py': 80.0})
    assert weighted['slow_a.py'] != weighted['slow_b.py']


def test_default_weights_file_loads_positive_durations():
    weights = load_module_weights()
    assert weights['tests/test_image_variants.py'] > 0
    assert weights['tests/test_trash.py'] > 0
