"""Keep the probe, file lock and pyOCD context on the same owning thread."""

import logging
import time
from concurrent.futures import Future
from contextlib import ExitStack
from itertools import cycle
from queue import Empty, Queue
from threading import Thread

from .catalog import _digest
from .device import DiagnosticError
from .memory import Budget, Pacer, Reader, ReadPlan, fingerprint
from .recording import Recording

logger = logging.getLogger(__name__)
IDLE_SECONDS = 60


class Session:
    def __init__(self, robot, directory):
        self.robot = robot
        self.directory = directory
        self.queue = Queue()
        self.thread = None
        self.stack = ExitStack()
        self.reader = self.last = self.active = None
        self.keep = False
        self.cached_plan = None

    def query(self, op, **kw):
        recording = self.last
        if not recording:
            raise DiagnosticError("No recording in this MCP session")
        if op == "get_latest":
            return recording.view(latest=True)
        return recording.view(seconds=kw.get("seconds", 5), limit=kw.get("limit", 30))

    def execute(self, op, **kw):
        # Robot serializes commands. USB reads and context teardown stay on this worker.
        if self.thread is None:
            if op == "disconnect":
                return {"connected": False, "recording": self.last.view() if self.last else None}
            if op == "stop_recording":
                return self.query("get_latest")
            if op not in ("connect", "start_recording"):
                return None
            self.thread = Thread(target=self._run, name="robot-dap-session", daemon=True)
            self.thread.start()
        reply = Future()
        self.queue.put((op, kw, reply))
        return reply.result()

    def close(self):
        if self.thread:
            try:
                self.execute("shutdown")
            finally:
                self.thread.join()
                self.thread = None

    def _next_command(self):
        if not self.active:
            return self.queue.get(timeout=IDLE_SECONDS if self.reader else None)
        # A Windows queue timeout can round up by a whole clock tick. Use Python's
        # high-resolution sleep for the final 20 ms, without spinning or changing system timers.
        wake = min(self.active.due, self.active.end)
        remaining = wake - time.monotonic()
        if remaining > 0.020:
            try:
                return self.queue.get(timeout=remaining - 0.020)
            except Empty:
                pass
        remaining = wake - time.monotonic()
        if remaining > 0 and self.queue.empty():
            time.sleep(remaining)
        return self.queue.get_nowait()

    def _on_timeout(self):
        if not self.active:
            self._release()
        elif time.monotonic() >= self.active.end:
            self._stop("duration")
        else:
            try:
                self._sample()
            except Exception as exc:  # noqa: BLE001 - retain partial recordings on USB errors
                self._stop("error", exc)

    def _run(self):
        while True:
            try:
                op, kw, reply = self._next_command()
            except Empty:
                try:
                    self._on_timeout()
                except Exception:
                    # A detached USB device may also raise during close. Keep serving
                    # cached history and shutdown requests, even after teardown fails.
                    logger.exception("Error finalizing the probe session")
                continue
            try:
                reply.set_result(self._command(op, **kw))
            except Exception as exc:  # noqa: BLE001 - forward vendor errors to the requesting thread
                reply.set_exception(exc)
            if op == "shutdown":
                return

    def _release(self):
        self.reader = self.cached_plan = None
        self.keep = False
        self.stack.close()

    def _stop(self, reason, error=None):
        job, self.active = self.active, None
        if job:
            job.finish(reason, error)
        if not self.keep or error or reason in ("shutdown", "disconnect"):
            self._release()

    def _budget(self):
        return Budget(self.reader.bus.words, self.pacer)

    @staticmethod
    def _verify(bus, samples):
        for addr, expected in samples:
            if bus.block(addr, len(expected)) != expected:
                raise DiagnosticError("Flash changed. Reconnect to verify firmware")

    def _sample(self):
        bus = self._budget()
        if self.flash and time.monotonic() >= self.check_at:
            self._verify(bus, [next(self.rotation)])
            self.check_at = time.monotonic() + 1
        self.active.sample(bus)

    def _attach(self, board, profile, expected):
        reused = self.reader is not None
        if reused:
            image = self.reader.image
            if board not in ("auto", image.board) or profile not in ("auto", image.profile):
                raise DiagnosticError("Connected board or profile differs. Disconnect first")
            if expected and image.sha != expected.lower():
                raise DiagnosticError("ELF changed. Check the connected build")
        try:
            if reused:
                if _digest(image.path) != image.sha:
                    raise DiagnosticError("Local ELF changed. Reconnect to verify firmware")
                self.reader = Reader(self._budget(), image)
                self._verify(self.reader.bus, self.flash)
            else:
                self.reader = self.stack.enter_context(self.robot._reader(board, profile))
                image = self.reader.image
                if expected and image.sha != expected.lower():
                    raise DiagnosticError("ELF changed. Check the connected build")
                self.pacer = Pacer(self.reader.bus)
                self.flash = tuple(fingerprint(image).items()) if self.robot.mode == "live" else ()
                self.rotation = cycle(self.flash)
                # Load the immutable DWARF index before returning from connect.
                _ = image.roots
        except Exception:
            self._release()
            raise
        return {
            "source": "swd" if self.robot.mode == "live" else "simulation",
            "board": image.board,
            "profile": image.profile,
            "elf_sha256": image.sha,
            "reused": reused,
        }

    def _command(self, op, board="auto", profile="auto", expected=None, options=None):
        if op in ("disconnect", "shutdown"):
            self._stop(op)
            return {"connected": False, "recording": self.last.view() if self.last else None}
        if op == "stop_recording":
            if not self.last:
                raise DiagnosticError("No recording in this MCP session")
            self._stop("stopped")
            return self.last.view()
        if self.active:
            raise DiagnosticError("Busy recording. Use get_latest, get_history or stop_recording")
        if op not in ("connect", "start_recording"):
            if not self.reader:
                return None  # Use the normal one-shot path.
            if op in ("route", "probes", "consume"):
                raise DiagnosticError("Disconnect before inspecting Switch or consuming RTT")
        requested_at = time.monotonic()
        meta = self._attach(board, profile, expected)
        image = self.reader.image
        if op == "connect":
            self.keep = True
            return {**meta, "connected": True, "idle_timeout_s": IDLE_SECONDS}
        if op != "start_recording":
            try:
                return self.robot._observe(self.reader, op, options, expected)
            except DiagnosticError:
                raise
            except Exception:
                self._release()
                raise
        try:
            paths = options["paths"]
            preset = options.get("preset")
            # A partial preset must never satisfy an explicit request for the original paths.
            key = (preset, tuple(paths))
            if not self.cached_plan or self.cached_plan[0] != key:
                self.cached_plan = key, ReadPlan(image, paths, allow_missing=bool(preset))
            _, plan = self.cached_plan
            if plan.unavailable_paths:
                meta["unavailable_paths"] = plan.unavailable_paths
            self.active = Recording(
                self.directory,
                {**meta, "preset": preset},
                plan,
                options["interval_ms"],
                options["duration_s"],
                requested_at,
            )
            self.last = self.active
            self.check_at = time.monotonic() + 1
            self._sample()
            return self.last.view(latest=True)
        except Exception as exc:
            if self.active or not self.keep:
                self._stop("error", exc)
            raise
