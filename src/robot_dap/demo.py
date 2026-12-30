"""Offline replay with synthetic DTCM and CAN slots. Never open a probe."""

import struct

from .device import DiagnosticError
from .memory import CAN_BASES, DTCM, Budget, Reader
from .rtt import Layout


def replay(image):
    ram = bytearray(0x20000)
    for root in image.roots.values():
        if root.used:
            ram[root.used.start - DTCM] = 1

    # A compatible RTT initializer yields a valid empty ring in the simulation.
    try:
        layout = Layout.from_image(image)
    except DiagnosticError:
        pass
    else:
        start = image.symbol("_SEGGER_RTT")[0] - DTCM
        ram[start : start + len(layout.initial)] = layout.initial

    def words(addr, count):
        for base in CAN_BASES.values():
            offset = addr - base - 44 * 4
            if count == 4 and 0 <= offset < 168 * 4:
                return [0x123 << 18, 4 << 16, 0x44332211, 0] if offset == 0 else [0] * 4
        off = addr - DTCM
        if not 0 <= off <= len(ram) - count * 4:
            raise DiagnosticError("Unsupported simulation range")
        return struct.unpack_from(f"<{count}I", ram, off)

    return Reader(Budget(words), image)
