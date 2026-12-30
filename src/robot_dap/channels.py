"""Passive or explicitly consuming defmt and bounded CAN message RAM snapshots."""

import json
import os
import struct
import subprocess
import time
from pathlib import Path

from .device import DiagnosticError
from .rtt import Layout


def _cursor(reader):
    header = struct.unpack("<16s8I", reader.rtt_header())
    magic, up, down, _, base, size, wr, rd, flags = header
    if (
        magic != b"SEGGER RTT" + bytes(6)
        or up != 1
        or down != 0
        or (base, size) != reader.image.symbol("defmt_rtt6BUFFER")
        or not 0 < size <= 4096
        or wr >= size
        or rd >= size
    ):
        raise DiagnosticError("RTT header does not match this firmware")
    return size, wr, rd, flags & 3


def decoder_path():
    exe = "robot-defmt.exe" if os.name == "nt" else "robot-defmt"
    return Path(__file__).resolve().parents[2] / "decoder" / "target" / "release" / exe


def validate_rtt(duration, limit):
    if not 0.2 <= duration <= 5 or not 1 <= limit <= 64:
        raise DiagnosticError("RTT window 0.2..5 seconds, max 64 messages")
    exe = decoder_path()
    if not exe.is_file():
        raise DiagnosticError("Build decoder/Cargo.toml in release mode first")
    return exe


def rtt_log(reader, duration=1.0, limit=25):
    """Only collect new bytes. Never acknowledge data, set flags or search target memory."""
    exe = validate_rtt(duration, limit)
    size, start, rd, mode = _cursor(reader)
    wr = start
    end = time.monotonic() + duration
    data = bytearray()
    while (remaining := end - time.monotonic()) > 0:
        time.sleep(min(0.25, remaining))
        _, wr, rd, flags = _cursor(reader)
        if flags != mode:
            raise DiagnosticError("RTT flags changed; another client may be active")
        count = (wr - start) % size
        if count:
            head = min(count, size - start)
            data += reader.rtt_bytes(start, head)
            if count > head:
                data += reader.rtt_bytes(0, count - head)
            _, after, rd, last_mode = _cursor(reader)
            if last_mode != mode:
                raise DiagnosticError("RTT flags changed during read")
            if (after - wr) % size + count >= size:
                raise DiagnosticError("RTT ring overwritten while reading")
            start = wr
            wr = after
    pending = (wr - rd) % size
    result = decode_defmt(exe, reader.image.data, data) if data else {"frames": [], "malformed": 0}
    return {
        "bytes": len(data),
        "mode": mode,
        "acknowledgements": 0,
        "pending_bytes": pending,
        "free_bytes": size - 1 - pending,
        "total": len(result["frames"]),
        "frames": result["frames"][-limit:],
        "malformed": result["malformed"],
        "note": (
            "No new bytes. Unread frames occupy the ring. Passive viewing cannot release space."
            if pending and not data
            else "New bytes only. Partial frames, a full wrap or dropped logs may be missed. No RTT writes."
        ),
    }


def decode_defmt(exe, image, data):
    p = subprocess.run(
        [str(exe)],
        input=struct.pack("<I", len(image)) + image + data,
        capture_output=True,
        timeout=8,
        check=False,
    )
    if p.returncode:
        raise DiagnosticError("defmt decoder: " + p.stderr.decode(errors="replace")[:240])
    return json.loads(p.stdout)


def consume_rtt(reader, duration=1.0, limit=25):
    """Drain checked snapshots, then monitor; release each decoded batch exactly once."""
    exe = validate_rtt(duration, limit)
    layout = Layout.from_image(reader.image)
    frames = []
    total_bytes = acks = 0
    wr, rd = layout.cursors(reader)
    first_rd = rd
    backlog = 0
    deadline = None
    while True:
        count = (wr - rd) % layout.size
        if count:
            n = min(count, layout.size - rd)
            raw = reader.rtt_bytes(rd, n)
            if count > n:
                raw += reader.rtt_bytes(0, count - n)
            if len(raw) != count or raw[-1] != 0:
                raise DiagnosticError(
                    "Short or partial defmt batch. Cursor not advanced for this batch"
                )
            decoded = decode_defmt(exe, reader.image.data, raw)
            if decoded["malformed"] or not decoded["frames"]:
                raise DiagnosticError("Invalid defmt batch. Cursor not advanced for this batch")
            # A producer may have appended frames while the host copied or decoded these.
            latest, same_rd = layout.cursors(reader)
            if same_rd != rd or (latest - rd) % layout.size < count:
                raise DiagnosticError(
                    "RTT reader changed or producer restarted. No acknowledgement"
                )
            reader.acknowledge_rtt(wr)
            _, observed = layout.cursors(reader)
            if observed != wr:
                raise DiagnosticError("RTT acknowledgement readback failed. Stopped without retry")
            rd = wr
            acks += 1
            total_bytes += count
            frames.extend(decoded["frames"])
        if deadline is None:
            backlog = len(frames)
            deadline = time.monotonic() + duration
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))
        wr, current = layout.cursors(reader)
        if current != rd:
            raise DiagnosticError("RTT read offset changed between polls. Stop other consumers")
    return {
        "bytes": total_bytes,
        "acknowledgements": acks,
        "initial_read": first_rd,
        "final_read": rd,
        "backlog_frames": backlog,
        "new_frames": len(frames) - backlog,
        "total": len(frames),
        "frames": frames[-limit:],
        "omitted": max(0, len(frames) - limit),
        "note": "Consumed valid frames including backlog. Limit applies only to returned frames. Other RTT clients cannot consume them again.",
    }


def validate_can(bus, rounds):
    if bus not in (1, 2, 3) or not 1 <= rounds <= 4:
        raise DiagnosticError("CAN bus 1..3, snapshots 1..4")


def can_snapshot(reader, bus=3, rounds=1):
    validate_can(bus, rounds)
    slots = []
    for sample in range(rounds):
        if sample:
            time.sleep(0.1)
        for i in range(9):
            word, meta, payload = struct.unpack("<II8s", reader.can_slot(bus, i))
            if word == 0 and meta == 0:
                continue
            fifo = ("RX0", "RX1", "TX")[i // 3]
            ext = bool(word & (1 << 30))
            ident = word & 0x1FFFFFFF if ext else (word >> 18) & 2047
            dlc = (meta >> 16) & 15
            remote = bool(word & (1 << 29))
            slots.append(
                {
                    "sample": sample,
                    "fifo": fifo,
                    "slot": i % 3,
                    "extended": ext,
                    "id": f"0x{ident:08X}" if ext else f"0x{ident:03X}",
                    "dlc": dlc,
                    "remote": remote,
                    "truncated": dlc > 8,
                    "payload": "" if remote else payload[:dlc].hex(),
                    "timestamp": None if fifo == "TX" else meta & 65535,
                }
            )
    return {
        "bus": bus,
        "slots": slots,
        "rx_ids": sorted({s["id"] for s in slots if s["fifo"] != "TX"}),
        "note": "Non-atomic RAM slots may be stale, duplicated or torn. Not a bus trace, ACK, rate or proof of absence.",
    }
