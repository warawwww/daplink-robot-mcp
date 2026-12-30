"""Bounded, 32-bit reads only. No address or length comes from a user or a target pointer."""

import struct
import time
from datetime import UTC, datetime

from .device import DiagnosticError
from .elf import UnavailableField

FLASH = 0x08000000
DTCM = 0x20000000
CAN_BASES = {1: 0x4000AC00, 2: 0x4000B800, 3: 0x4000C400}
MAX_WORDS = 32
BYTES_PER_SECOND = 4096


def now():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def inside(addr, count, region):
    return 0 < count and region[0] <= addr and addr + count <= region[0] + region[1]


class Pacer:
    """Share a byte budget across frames, allowing at most one 128-byte transfer of credit."""

    def __init__(self, previous):
        self.paid_until = previous.started + previous.count / BYTES_PER_SECOND

    def reserve(self, size):
        current = time.monotonic()
        cost = size / BYTES_PER_SECOND
        credit = MAX_WORDS * 4 / BYTES_PER_SECOND
        delay = self.paid_until + cost - credit - current
        if delay > 0:
            time.sleep(delay)
            current = time.monotonic()
        self.paid_until = max(self.paid_until, current) + cost


class Budget:
    """Limit a transaction even if a client asks for unrelated fields or a large array."""

    def __init__(self, words, pacer=None):
        self.pacer = pacer
        self.words = words
        self.count = 0
        self.started = time.monotonic()

    def block(self, addr, count):
        if addr % 4 or count % 4 or not 0 < count <= 4096:
            raise DiagnosticError("Word alignment or size limit")
        result = bytearray()
        for offset in range(0, count, MAX_WORDS * 4):
            n = min(MAX_WORDS, (count - offset) // 4)
            if self.count + 4 * n > 24576 or time.monotonic() - self.started > 20:
                raise DiagnosticError("Sample budget exhausted")
            if self.pacer is not None:
                self.pacer.reserve(4 * n)
            elif self.count:
                # Do not saturate the SWD link, including between small fields.
                time.sleep(
                    max(0.001, self.started + self.count / BYTES_PER_SECOND - time.monotonic())
                )
            words = self.words(addr + offset, n)
            if len(words) != n:
                raise DiagnosticError("Short SWD read")
            self.count += 4 * n
            result += struct.pack(f"<{n}I", *words)
        return bytes(result)


def fingerprint(image):
    result = {}
    for section, positions in (
        (".vector_table", [0]),
        (".text", [0, 0.25, 0.5, 0.75, 1]),
        (".rodata", [0.5, 1]),
    ):
        part = image.elf.get_section_by_name(section)
        if part is None or part["sh_size"] < 32:
            raise DiagnosticError("Unsupported firmware map")
        for position in positions:
            off = int((part["sh_size"] - 32) * position) & ~3
            addr = part["sh_addr"] + off
            if not inside(addr, 32, (FLASH, 0x100000)):
                raise DiagnosticError("Non-flash firmware identity range")
            result[addr] = part.data()[off : off + 32]
    return result


def connect_image(words, candidates):
    """Refuse absent/ambiguous matches before reading any application state."""
    bus = Budget(words)
    matches = []
    cache = {}
    for image in candidates:
        for addr, expected in fingerprint(image).items():
            if addr not in cache:
                cache[addr] = bus.block(addr, len(expected))
            if cache[addr] != expected:
                break
        else:
            matches.append(image)
    if len(matches) != 1:
        raise DiagnosticError(
            "No unique flash sample match. Check actual radio target and local ELF"
        )
    return Reader(bus, matches[0])


class ReadPlan:
    """Resolve addresses once per build and field set. Re-read all guards for every sample."""

    def __init__(self, image, paths, *, allow_missing=False):
        fields = {}
        roots = {}
        spans = set()
        self.unavailable_paths = []
        for path in paths:
            try:
                root, field = image.resolve(path)
                fields[path] = field.scalar()
            except UnavailableField:
                # Only built-in views may omit a missing field. Bounds, initialization,
                # transfer and decode errors must still fail the complete observation.
                if not allow_missing:
                    raise
                self.unavailable_paths.append(path)
                continue
            roots[root.key] = root
            for addr, width in fields[path].spans():
                if not root.contains(addr, width):
                    raise DiagnosticError("Field or guard outside its static object")
                start = addr & ~3
                end = (addr + width + 3) & ~3
                if not inside(start, end - start, (DTCM, 0x20000)):
                    raise DiagnosticError("Field outside DTCM")
                spans.add((root.key, start, end))
        if not fields and self.unavailable_paths:
            raise DiagnosticError(
                "No readable paths in this view. Use search_symbols on this build"
            )
        if not 1 <= len(fields) <= 80:
            raise DiagnosticError("Select 1 to 80 scalar fields")
        # Never merge across static objects. Only 32-bit aligned bus transfers are used.
        blocks = []
        for key, start, end in sorted(spans):
            if (
                blocks
                and key == blocks[-1][0]
                and start <= blocks[-1][2] + 12
                and end - blocks[-1][1] <= 128
            ):
                blocks[-1] = (key, blocks[-1][1], max(end, blocks[-1][2]))
            else:
                blocks.append((key, start, end))
        if sum(b - a for _, a, b in blocks) > 1536:
            raise DiagnosticError("Select fewer fields")
        self.fields = fields
        self.blocks = blocks
        self.guards = [(root.key, root.used.start) for root in roots.values() if root.used]
        self.byte_count = sum(b - a for _, a, b in blocks) + 4 * len(self.guards)

    def read(self, bus):
        for key, off in self.guards:
            if bus.block(off & ~3, 4)[off % 4] != 1:
                raise DiagnosticError(f"Static {key} is not initialized")
        data = [(a, bus.block(a, b - a)) for _, a, b in self.blocks]

        def fetch(addr, count):
            for start, raw in data:
                if inside(addr, count, (start, len(raw))):
                    return raw[addr - start : addr - start + count]
            raise DiagnosticError("Unplanned field read")

        return {key: f.decode(fetch) for key, f in self.fields.items()}


class Reader:
    def __init__(self, bus, image):
        self.bus = bus
        self.image = image

    def values(self, paths):
        return ReadPlan(self.image, paths).read(self.bus)

    def rtt_header(self):
        start, n = self.image.symbol("_SEGGER_RTT")
        if n != 48 or not inside(start, n, (DTCM, 0x20000)):
            raise DiagnosticError("Unsupported RTT layout")
        return self.bus.block(start, n)

    def rtt_bytes(self, offset, count):
        base, n = self.image.symbol("defmt_rtt6BUFFER")
        if not inside(base, n, (DTCM, 0x20000)) or not inside(offset, count, (0, n)):
            raise DiagnosticError("RTT request out of range")
        lo = offset & ~3
        hi = (offset + count + 3) & ~3
        if hi > n:
            raise DiagnosticError("Unaligned RTT buffer end")
        return self.bus.block(base + lo, hi - lo)[offset - lo : offset - lo + count]

    def acknowledge_rtt(self, end):
        if self.bus.count + 48 > 24576 or time.monotonic() - self.bus.started > 19:
            raise DiagnosticError("Insufficient RTT confirmation budget")
        self.bus.words.acknowledge_rtt(self.image, end)

    def can_slot(self, bus, index):
        if bus not in CAN_BASES or index not in range(9):
            raise DiagnosticError("Unknown CAN slot")
        # Embassy STM32 H7 layout. 44 filter words, 2 x 3 RX slots, 6 event words, 3 TX slots.
        word = 44 + 18 * index + (6 if index >= 6 else 0)
        return self.bus.block(CAN_BASES[bus] + word * 4, 16)
