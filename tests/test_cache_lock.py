"""The result cache stays usable when another process holds the DuckDB file lock."""

import subprocess
import sys

import duckdb
import pytest

from server.cache import ResultCache

HOLDER = (
    "import sys, duckdb\n"
    "conn = duckdb.connect(sys.argv[1])\n"
    "print('locked', flush=True)\n"
    "sys.stdin.read()\n"  # hold the lock until the test closes stdin
)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows reports a held file with a different message")
def test_locked_file_falls_back_to_memory(tmp_path, caplog):
    db = tmp_path / "cache.duckdb"
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(db)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        with caplog.at_level("WARNING", logger="server.cache"):
            cache = ResultCache(str(db))
        warnings = [r for r in caplog.records if r.name == "server.cache"]
        assert len(warnings) == 1
        assert str(db) in warnings[0].getMessage()

        config = {"policy": "fcfs", "num_servers": 1}
        assert cache.get(config) is None
        cache.put(config, {"ok": True})
        assert cache.get(config) == {"ok": True}
    finally:
        holder.communicate("", timeout=30)


def test_other_io_errors_are_not_swallowed(tmp_path):
    with pytest.raises(duckdb.IOException):
        ResultCache(str(tmp_path))  # a directory, not a database file
