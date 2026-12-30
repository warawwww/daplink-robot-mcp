"""Validate the only writable object: one host-owned offset in a defmt RTT up channel."""

import struct
from dataclasses import dataclass

from .device import DiagnosticError
from .memory import DTCM, inside

HEADER = struct.Struct("<16s8I")
READ_OFFSET = struct.calcsize("<16s6I")


@dataclass(frozen=True)
class Layout:
    read_word: int
    size: int
    initial: bytes

    @classmethod
    def from_image(cls, image):
        ctrl, length = image.symbol("_SEGGER_RTT")
        base, size = image.symbol("defmt_rtt6BUFFER")
        name, n = image.symbol("defmt_rtt4NAME")
        region = (DTCM, 0x20000)
        if (
            length != HEADER.size
            or ctrl % 4
            or base % 4
            or size % 4
            or not 4 <= size <= 4096
            or not inside(ctrl, length, region)
            or not inside(base, size, region)
            or not (ctrl + length <= base or base + size <= ctrl)
            or n != 6
            or not inside(name, n, region)
        ):
            raise DiagnosticError("Unsupported defmt RTT control block or buffer")
        section = image.elf.get_section_by_name(".data")
        if section is None or not inside(ctrl, length, (section["sh_addr"], section["sh_size"])):
            raise DiagnosticError("Expected an initialized RTT header in .data")
        offset = ctrl - section["sh_addr"]
        initial = HEADER.pack(b"SEGGER RTT", 1, 0, name, base, size, 0, 0, 1)
        if section.data()[offset : offset + length] != initial:
            raise DiagnosticError(
                "Unsupported RTT initializer. Expected one nonblocking defmt channel"
            )
        return cls(ctrl + READ_OFFSET, size, initial)

    def cursors(self, reader):
        raw = reader.rtt_header()
        # Only the two offsets may differ from the trusted ELF initializer.
        if (
            len(raw) != HEADER.size
            or raw[:36] != self.initial[:36]
            or raw[44:] != self.initial[44:]
        ):
            raise DiagnosticError(
                "RTT header, buffer or flags changed. No further acknowledgements"
            )
        wr, rd = struct.unpack_from("<II", raw, 36)
        if wr >= self.size or rd >= self.size:
            raise DiagnosticError("RTT cursor outside buffer")
        return wr, rd
