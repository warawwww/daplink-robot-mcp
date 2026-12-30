"""Bounded observations and explicit RTT consumption. Mode and trusted paths are fixed by the host at startup."""

import re
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from .catalog import Catalog
from .channels import can_snapshot, consume_rtt, decoder_path, rtt_log, validate_can, validate_rtt
from .demo import replay
from .device import ID_CHANGE_GUIDANCE, DiagnosticError, identify, list_probes
from .elf import check_path
from .memory import ReadPlan, connect_image, now
from .recording import validate_recording
from .session import Session


def validate_capture(paths, samples, interval_ms):
    if not 1 <= len(paths) <= 12 or not 2 <= samples <= 30 or not 100 <= interval_ms <= 2000:
        raise DiagnosticError("Use 1..12 fields, 2..30 samples and intervals of 100..2000 ms")
    if (samples - 1) * interval_ms > 10000:
        raise DiagnosticError("Capture window exceeds 10 s")


def _capture(reader, paths, samples, interval_ms):
    plan = ReadPlan(reader.image, paths)
    start = time.monotonic()
    rows = []
    for i in range(samples):
        if i:
            time.sleep(interval_ms / 1000)
        begin = time.monotonic()
        values = plan.read(reader.bus)
        rows.append(
            {
                "t_ms": round((begin - start) * 1000, 1),
                "span_ms": round((time.monotonic() - begin) * 1000, 1),
                "values": values,
            }
        )
    return {"samples": rows, "interval_is_minimum": True}


class Robot:
    def __init__(self, config=None, mode="offline"):
        if mode not in ("offline", "demo", "live"):
            raise DiagnosticError("Unknown operation mode")
        self.mode = mode
        self.lock = Lock()
        default = Path(__file__).resolve().parents[2] / "robot.local.toml"
        cfg = Path(config).resolve() if config else default
        self.settings = tomllib.loads(cfg.read_text(encoding="utf-8-sig")) if cfg.is_file() else {}
        if config and not cfg.is_file():
            raise DiagnosticError(f"Missing config: {cfg}")
        root = self.settings.get("elf_root")
        self.root = (cfg.parent / root).resolve() if root else None
        self.session = Session(self, cfg.parent / "captures")
        self.switch = self.settings.get("switch", "dap.exe")
        self.serial = self.settings.get("serial")
        self.routes = {}
        for k, v in self.settings.get("routes", {}).items():
            if (
                not re.fullmatch("[0-9A-Fa-f]{8}", k)
                or not isinstance(v, str)
                or not v
                or k.lower() in self.routes
            ):
                raise DiagnosticError("Use unique 8-digit hex IDs and board names in [routes]")
            self.routes[k.lower()] = v
        self.presets = self.settings.get("presets", {})
        if not isinstance(self.presets, dict):
            raise DiagnosticError("Use [presets.<board>] tables in your config")
        for board, entries in self.presets.items():
            if not isinstance(entries, dict) or board == "auto":
                raise DiagnosticError("Each preset must belong to a named board")
            for name, paths in entries.items():
                if (
                    not name
                    or not isinstance(paths, list)
                    or not 1 <= len(paths) <= 24
                    or any(not isinstance(path, str) or not path for path in paths)
                    or len(paths) != len(set(paths))
                ):
                    raise DiagnosticError("Each preset needs a name and 1..24 unique field paths")
                for path in paths:
                    check_path(path)

    def _images(self, board, profile):
        return list(Catalog(self.root).images(board, profile))

    def _require(self, board, profile):
        images = self._images(board, profile)
        if not images:
            raise DiagnosticError("No matching local ELF. Set elf_root in robot.local.toml")
        return images

    def _route(self):
        board, serial = identify(self.switch, self.serial, routes=self.routes)
        return {"configured_board": board, "serial": serial, "radio_verified": False}

    @contextmanager
    def _reader(self, board, profile, *, consume=False):
        if self.mode == "offline":
            raise DiagnosticError("Hardware disabled. Start explicitly with --live or use --demo")
        if self.mode == "demo":
            image = self._require(board, profile)[0]
            yield replay(image)
            return
        from .transport import exclusive, open_swd

        with exclusive():
            route = self._route()
            selected = route["configured_board"]
            if selected != "auto" and board not in (selected, "auto"):
                raise DiagnosticError(
                    f"Switch configured for {selected}. No target change attempted"
                )
            # Match the actual build before checking user hints. Hints never decide a tie.
            if selected == "auto":
                catalog = Catalog(self.root)
                if not 1 <= sum(map(len, catalog.files.values())) <= 64:
                    raise DiagnosticError("Auto route needs 1..64 candidate builds")
                images = [img for key in catalog.files for img in catalog.images(key)]
            else:
                images = self._require(selected, "auto")
            with open_swd(route["serial"], consume=consume) as words:
                reader = connect_image(words, images)
                if board not in ("auto", reader.image.board) or profile not in (
                    "auto",
                    reader.image.profile,
                ):
                    raise DiagnosticError(
                        "Matched firmware differs from requested board or profile"
                    )
                yield reader

    def close(self):
        with self.lock:
            self.session.close()

    def call(self, operation, board="auto", profile="auto", **kw):
        if not self.lock.acquire(blocking=False):
            raise DiagnosticError("Telemetry busy; no queued hardware requests")
        try:
            return self._call(operation, board, profile, kw)
        finally:
            self.lock.release()

    def _call(self, op, board, profile, kw):
        if op in ("get_latest", "get_history"):
            return self.session.query(op, **kw)
        if op in ("stop_recording", "disconnect"):
            return self.session.execute(op)
        if op == "inventory":
            return {
                "mode": self.mode,
                "source": "local",
                "decoder": decoder_path().is_file(),
                "boards": {
                    key: {
                        "recording_presets": sorted(self.presets.get(key, {})),
                        "firmware": variants,
                    }
                    for key, variants in Catalog(self.root).inventory(profile).items()
                },
            }
        if op in ("probes", "route"):
            if self.mode != "live":
                raise DiagnosticError("Switch inspection requires --live")
            self.session.execute(op)
            from .transport import exclusive

            with exclusive():
                status = {"source": "switch_status", "after_id_change": ID_CHANGE_GUIDANCE}
                if op == "probes":
                    return {**status, "probes": list_probes(self.switch, self.routes)}
                return {**status, **self._route()}
        if op in ("describe", "search"):
            image = self._require(board, profile)[0]
            meta = {
                "source": "local",
                "board": image.board,
                "profile": image.profile,
                "elf_sha256": image.sha,
            }
            if op == "search":
                return {**meta, **image.search(**kw)}
            path = kw.get("path", "")
            return {**meta, "path": path, **image.describe(path)}
        if op not in {
            "connect",
            "start_recording",
            "identify",
            "read",
            "can",
            "rtt",
            "consume",
            "capture",
        }:
            raise DiagnosticError("Unknown operation")
        expected = kw.pop("elf_sha256", None)
        if expected is not None and not re.fullmatch("[a-fA-F0-9]{64}", expected):
            raise DiagnosticError("Supply the full ELF SHA-256 from search_symbols")
        if board != "auto" and not re.fullmatch(r"[A-Za-z0-9_][\w.-]{0,127}", board, re.ASCII):
            raise DiagnosticError("Select a board name from inventory")
        if op == "start_recording":
            validate_recording(kw.setdefault("interval_ms", 33), kw.setdefault("duration_s", 60))
            preset = kw.get("preset")
            if preset is not None:
                entries = self.presets.get(board, {})
                if preset not in entries or kw.get("paths") is not None:
                    raise DiagnosticError(
                        "Use paths or one preset from inventory for a named board"
                    )
                kw["paths"] = list(entries[preset])
            if not kw.get("paths") or len(set(kw["paths"])) != len(kw["paths"]):
                raise DiagnosticError("Select 1..24 unique fields or a preset")
        if op in ("read", "capture", "start_recording") and not 1 <= len(kw["paths"]) <= 24:
            raise DiagnosticError("Select 1..24 named fields")
        for path in kw.get("paths", []):
            check_path(path)
            if not path:
                raise DiagnosticError("Select a field, not the board object")
        if op == "capture":
            validate_capture(**kw)
        if op == "can":
            validate_can(**kw)
        if op == "consume":
            if board == "auto" or not expected:
                raise DiagnosticError(
                    "RTT consumption requires an explicit board and full ELF SHA-256"
                )
            if self.mode != "live":
                raise DiagnosticError("RTT consumption requires --live")
        if op in ("rtt", "consume"):
            validate_rtt(**kw)
        result = self.session.execute(
            op, board=board, profile=profile, expected=expected, options=kw
        )
        if result is not None:
            return result
        with self._reader(board, profile, consume=op == "consume") as reader:
            return self._observe(reader, op, kw, expected)

    def _observe(self, reader, op, kw, expected):
        image = reader.image
        if expected and image.sha != expected.lower():
            raise DiagnosticError("ELF changed. Repeat search_symbols before reading variables")
        start = time.monotonic()
        timestamp = now()
        match op:
            case "identify":
                data = {
                    "file": image.path.name,
                    **{k: v for k, v in image.describe("").items() if k in ("roots", "note")},
                }
            case "read":
                data = reader.values(kw["paths"])
            case "can":
                data = can_snapshot(reader, kw["bus"], kw["rounds"])
            case "consume":
                data = consume_rtt(reader, **kw)
            case "rtt":
                data = rtt_log(reader, kw["duration"], kw["limit"])
            case "capture":
                data = _capture(reader, **kw)
        return {
            "source": "swd" if self.mode == "live" else "simulation",
            "board": image.board,
            "profile": image.profile,
            "elf_sha256": image.sha,
            "match": "flash_samples" if self.mode == "live" else "local_replay",
            "utc": timestamp,
            "span_ms": round((time.monotonic() - start) * 1000, 1),
            "bytes_read": reader.bus.count,
            "note": "Non-atomic. Cached values can be old. Timestamps in microseconds are board-local.",
            "data": data,
        }
