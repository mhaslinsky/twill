from collections import Counter
from types import SimpleNamespace

import pytest

from ci_shard import pytest_collection_modifyitems


def test_shards_keep_files_whole_and_cover_the_collection_once(monkeypatch):
    collected = [
        SimpleNamespace(nodeid=f"{file_name}::{index}", path=file_name)
        for file_name, count in [("small.py", 1), ("medium.py", 2), ("large.py", 3)]
        for index in range(count)
    ]
    selected = []
    for shard in ("1/2", "2/2"):
        monkeypatch.setenv("CI_SHARD", shard)
        excluded = []
        config = SimpleNamespace(
            hook=SimpleNamespace(
                pytest_deselected=lambda items, excluded=excluded: excluded.extend(items)
            )
        )
        items = collected.copy()
        pytest_collection_modifyitems(config, items)
        assert len(items) == 3
        assert items == [item for item in collected if item in items]
        assert {item.path for item in items}.isdisjoint(item.path for item in excluded)
        selected.extend(items)
    assert Counter(item.nodeid for item in selected) == Counter(item.nodeid for item in collected)


@pytest.mark.parametrize("value", [None, "", "invalid", "0/4", "5/4"])
def test_bad_shard_configuration_fails(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CI_SHARD", raising=False)
    else:
        monkeypatch.setenv("CI_SHARD", value)
    with pytest.raises(pytest.UsageError, match="CI_SHARD"):
        pytest_collection_modifyitems(None, [])
