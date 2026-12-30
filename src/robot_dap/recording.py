"""One host-side recording. Only the probe owner writes. Queries never touch SWD."""

import json
import time
from collections import deque
from threading import Lock
from uuid import uuid4

from .device import DiagnosticError
from .memory import BYTES_PER_SECOND, now


def validate_recording(interval_ms, duration_s):
    if not 20 <= interval_ms <= 2000 or not 0.1 <= duration_s <= 600:
        raise DiagnosticError("Use 20..2000 ms intervals and 0.1..600 s duration")


class Recording:
    def __init__(self, directory, meta, plan, interval_ms, duration_s, requested_at):
        key = uuid4().hex
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{key}.jsonl"
        self.period = max(interval_ms / 1000, plan.byte_count / BYTES_PER_SECOND)
        self.info = {
            **meta,
            "recording_id": key,
            "path": str(path),
            "paths": list(plan.fields),
            "interval_ms": interval_ms,
            "duration_s": duration_s,
            "scheduled_interval_ms": round(self.period * 1000, 3),
            "bytes_per_sample": plan.byte_count,
        }
        self.plan = plan
        self.lock = Lock()
        self.ring = deque(maxlen=3000)
        self.count = self.overruns = 0
        self.max_gap = self.last = self.begin = 0
        self.reason = self.error = None
        self.requested_at = requested_at
        self.file = path.open("x", encoding="utf8", newline="\n", buffering=1)
        try:
            self._write({"type": "recording", "utc": now(), **self.info})
        except Exception:
            self.file.close()
            raise

    def _write(self, row):
        self.file.write(json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n")

    def sample(self, bus):
        start = time.monotonic()
        utc = now()
        if self.count == 0:
            self.begin = start
            self.end = start + self.info["duration_s"]
        values = self.plan.read(bus)
        completed = time.monotonic()
        row = {
            "type": "sample",
            "seq": self.count,
            "utc": utc,
            "t_ms": round((start - self.begin) * 1000, 3),
            "span_ms": round((completed - start) * 1000, 3),
            "values": values,
        }
        self._write(row)
        with self.lock:
            if self.count:
                self.max_gap = max(self.max_gap, start - self.last)
            else:
                self.info["first_sample_ms"] = round((completed - self.requested_at) * 1000, 2)
            self.last = start
            self.ring.append(row)
            self.count += 1
            self.overruns += int(completed - start > self.period)
            # Start-to-start scheduling. A slow read never triggers a catch-up burst.
            self.due = start + self.period

    def _summary(self):
        elapsed = self.last - self.begin
        return {
            **self.info,
            "active": self.reason is None,
            "reason": self.reason,
            "error": self.error,
            "samples": self.count,
            "actual_hz": round((self.count - 1) / elapsed, 2) if elapsed > 0 else None,
            "max_gap_ms": round(self.max_gap * 1000, 3) if self.count > 1 else None,
            "overruns": self.overruns,
        }

    def view(self, *, latest=False, seconds=None, limit=30):
        with self.lock:
            result = self._summary()
            if latest:
                result["sample"] = self.ring[-1] if self.ring else None
                result["age_ms"] = (
                    round((time.monotonic() - self.last) * 1000, 1) if self.count else None
                )
            if seconds is not None:
                if not 0 < seconds <= 600 or not 1 <= limit <= 300:
                    raise DiagnosticError("Use a positive window up to 600 s and 1..300 rows")
                cutoff = (self.last - self.begin - seconds) * 1000
                rows = [row for row in self.ring if row["t_ms"] >= cutoff]
                result["truncated"] = len(rows) > limit or (
                    self.count > len(self.ring) and cutoff < self.ring[0]["t_ms"]
                )
                paths = result.pop("paths")
                result["columns"] = ["seq", "t_ms", "span_ms", *paths]
                result["rows"] = [
                    [row["seq"], row["t_ms"], row["span_ms"], *(row["values"][p] for p in paths)]
                    for row in rows[-limit:]
                ]
            return result

    def finish(self, reason, error=None):
        with self.lock:
            self.reason = reason
            self.error = (str(error) or type(error).__name__) if error is not None else None
            try:
                with self.file:
                    self._write({"type": "end", "utc": now(), **self._summary()})
            except OSError as exc:
                self.reason = "error"
                self.error = f"Could not finalize recording: {exc}"
