import os
from collections import defaultdict

import pytest


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    try:
        shard, total = map(int, os.environ["CI_SHARD"].split("/"))
    except (KeyError, ValueError) as error:
        raise pytest.UsageError("CI_SHARD must contain a shard number and total") from error
    if not 1 <= shard <= total:
        raise pytest.UsageError("CI_SHARD must be a shard number and total (for example 1/6)")

    by_file = defaultdict(list)
    for item in items:
        by_file[item.path].append(item)

    shards = [[] for _ in range(total)]
    for file_path in sorted(by_file, key=lambda path: (-len(by_file[path]), path)):
        tests = by_file[file_path]
        min(shards, key=len).extend(tests)

    selected_ids = {item.nodeid for item in shards[shard - 1]}
    config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in selected_ids])
    items[:] = [item for item in items if item.nodeid in selected_ids]
