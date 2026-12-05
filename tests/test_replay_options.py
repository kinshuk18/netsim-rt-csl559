"""POST /api/live/replay: mode and surge whitelist, and the arguments passed to scripts/replay_live.py.

The subprocess is faked: no replay is started and nothing under data/live/ is written.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys

import httpx
import pytest

os.environ.setdefault("BOOKING_ADMIN_TOKEN", "test-admin-token")

from server.live import api  # noqa: E402
from server.main import app  # noqa: E402

ADMIN = {"X-Admin-Token": api.ADMIN_TOKEN}


class FakePopen:
    calls: list = []
    pid = 4242

    def __init__(self, args, **kw):
        FakePopen.calls.append((args, kw))

    def poll(self):
        return None                      # "still running"


@pytest.fixture(autouse=True)
def fake_spawn(monkeypatch, tmp_path: Path):
    FakePopen.calls = []
    monkeypatch.setattr(api.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(api, "BASE_DIR", tmp_path)       # keeps replay_last.log out of the real data/live/
    yield
    asyncio.run(api.reset_manager(tmp_path / "after.db"))


def _post(tmp_path: Path, *bodies: dict, headers: dict = ADMIN) -> list[httpx.Response]:
    async def go():
        await api.reset_manager(tmp_path / "replay.db")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            return [await c.post("/api/live/replay", json=b, headers=headers) for b in bodies]
    return asyncio.run(go())


def _expected(tmp_path: Path, mode: str = "virtual_queue", compress: str = "150.0") -> list[str]:
    return [sys.executable, str(tmp_path / "scripts" / "replay_live.py"), "--base", "http://test",
            "--source", "peak_day", "--mode", mode, "--compress-s", compress, "--gateways", "8",
            "--hold-timeout-s", "10.0", "--pay-mean-s", "1.0", "--pay-cv", "0.5", "--make-current", "--no-save"]


@pytest.mark.parametrize("body", [
    {"mode": "fifo"}, {"mode": "VIRTUAL_QUEUE"}, {"mode": "ST1"}, {"mode": "race; rm -rf /"}, {"mode": None},
    {"surge": 0}, {"surge": 3}, {"surge": 8}, {"surge": "2"}, {"surge": 2.0}, {"surge": True}, {"surge": None},
    {"surge": 2, "compress_s": 150},
])
def test_bad_mode_or_surge_is_422(tmp_path: Path, body: dict) -> None:
    assert _post(tmp_path, body)[0].status_code == 422
    assert FakePopen.calls == []


def test_no_new_fields_builds_the_same_arguments_as_before(tmp_path: Path) -> None:
    r = _post(tmp_path, {})[0]
    assert r.status_code == 200, r.text
    args, kw = FakePopen.calls[0]
    assert args == _expected(tmp_path)
    assert not kw.get("shell")
    assert r.json()["replay"]["mode"] == "virtual_queue" and r.json()["replay"]["compress_s"] == 150.0


def test_explicit_defaults_match_no_fields(tmp_path: Path) -> None:
    assert _post(tmp_path, {"mode": "st1", "surge": 1})[0].status_code == 200
    assert FakePopen.calls[0][0] == _expected(tmp_path)


def test_surge_2_gives_compress_75_and_names_the_surge(tmp_path: Path) -> None:
    assert _post(tmp_path, {"surge": 2})[0].status_code == 200
    assert FakePopen.calls[0][0] == _expected(tmp_path, compress="75.0") + [
        "--name", "Replay peak_day · virtual_queue · 2x surge"]


@pytest.mark.parametrize("short,mode", [("race", "baseline_race"), ("st1", "virtual_queue"),
                                        ("st2", "payment_queue"), ("st3", "leaky_bucket")])
def test_mode_mapping_at_4x(tmp_path: Path, short: str, mode: str) -> None:
    assert _post(tmp_path, {"mode": short, "surge": 4})[0].status_code == 200
    assert FakePopen.calls[0][0] == _expected(tmp_path, mode, "37.5") + [
        "--name", f"Replay peak_day · {mode} · 4x surge"]


@pytest.mark.parametrize("mode", ["baseline_race", "virtual_queue", "payment_queue", "leaky_bucket"])
def test_long_mode_names_are_accepted(tmp_path: Path, mode: str) -> None:
    r = _post(tmp_path, {"mode": mode})[0]
    assert r.status_code == 200, r.text
    assert FakePopen.calls[0][0] == _expected(tmp_path, mode)
    assert r.json()["replay"]["mode"] == mode and r.json()["replay"]["surge"] == 1


@pytest.mark.parametrize("sent,compress,label", [
    (120, "120.0", "120"), (37.5, "37.5", "37.5"), (150, "150.0", "150"), (3600, "3600.0", "3600")])
def test_custom_compress_s_records_no_surge_and_names_the_seconds(
        tmp_path: Path, sent: float, compress: str, label: str) -> None:
    r = _post(tmp_path, {"compress_s": sent})[0]
    assert r.status_code == 200, r.text
    assert FakePopen.calls[0][0] == _expected(tmp_path, compress=compress) + [
        "--name", f"Replay peak_day · virtual_queue · custom {label} s"]
    assert r.json()["replay"]["surge"] is None


@pytest.mark.parametrize("body,surge", [({}, 1), ({"surge": 1}, 1), ({"surge": 4}, 4),
                                        ({"surge": 2, "compress_s": 75}, 2)])
def test_surge_is_recorded_when_not_custom(tmp_path: Path, body: dict, surge: int) -> None:
    assert _post(tmp_path, body)[0].json()["replay"]["surge"] == surge


@pytest.mark.parametrize("value", [5, 3600.5])
def test_compress_s_bounds_are_unchanged(tmp_path: Path, value: float) -> None:
    r = _post(tmp_path, {"compress_s": value})[0]
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "compress_s"]
    assert FakePopen.calls == []


def test_second_replay_is_409_and_token_is_required(tmp_path: Path) -> None:
    assert [r.status_code for r in _post(tmp_path, {}, {"surge": 4})] == [200, 409]
    assert _post(tmp_path, {"mode": "race"}, headers={})[0].status_code == 401
    assert len(FakePopen.calls) == 1
