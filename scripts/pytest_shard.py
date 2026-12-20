"""Partition one offline pytest collection across the CI matrix."""

import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--ci-shard", nargs=2, type=int, metavar=("INDEX", "TOTAL"),
        help="Run one zero-based share of the collected tests.",
    )


def pytest_collection_modifyitems(config, items):
    shard = config.getoption("--ci-shard")
    if shard is None:
        return
    index, total = shard
    if not 0 <= index < total:
        raise pytest.UsageError("--ci-shard requires 0 <= INDEX < TOTAL")
    # Assign by stable ID order, but preserve the normal execution order.
    assigned = set(sorted(item.nodeid for item in items)[index::total])
    deselected = [item for item in items if item.nodeid not in assigned]
    items[:] = [item for item in items if item.nodeid in assigned]
    config.hook.pytest_deselected(items=deselected)
