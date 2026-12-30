"""Timing and bounds independent of USB, a firmware build and Windows timer resolution."""

from types import SimpleNamespace

import pytest

from robot_dap import memory, recording
from robot_dap.device import DiagnosticError


class Clock:
    elapsed = 0

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


def test_recording_bandwidth_is_shared_between_frames_with_bounded_credit(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(memory, "time", clock)

    def words(addr, count):
        assert count <= 32
        return [0] * count

    pacer = memory.Pacer(memory.Budget(words))
    for _ in range(2):
        start = clock.elapsed
        for i in range(100):
            frame = memory.Budget(words, pacer)
            frame.block(memory.DTCM, 120)
            assert frame.count == 120
            assert (i + 1) * 120 <= (clock.elapsed - start) * 4096 + 128
        clock.sleep(100)
    # The original per-request limits still apply.
    normal = memory.Budget(words)
    clock.sleep(21)
    with pytest.raises(DiagnosticError, match="budget"):
        normal.block(memory.DTCM, 4)


def test_history_and_measured_overruns_when_the_link_is_slow(monkeypatch, tmp_path):
    clock = Clock()
    monkeypatch.setattr(recording, "time", clock)

    def read(bus):
        clock.sleep(0.075)
        return {"angle": 0}

    plan = SimpleNamespace(byte_count=220, fields=["angle"], read=read)
    job = recording.Recording(tmp_path, {}, plan, 20, 600, 0)
    try:
        for _ in range(3002):
            job.sample(None)
    finally:
        job.finish("stopped")
    result = job.view(seconds=600, limit=10)
    assert result["scheduled_interval_ms"] == pytest.approx(53.711)
    assert len(job.ring) == 3000
    assert result["truncated"] and len(result["rows"]) == 10
    assert result["samples"] == result["overruns"] == 3002
    assert result["actual_hz"] == pytest.approx(13.33)
    assert result["max_gap_ms"] == 75
    assert len(job.view(seconds=0.1)["rows"]) == 2
    for args in ({"seconds": 0}, {"seconds": 1, "limit": 301}):
        with pytest.raises(DiagnosticError):
            job.view(**args)
