"""Validate the consumer against simulated rings, including wrap and competing readers."""

import struct
from types import SimpleNamespace

import pytest

from robot_dap.device import DiagnosticError

CTRL = 0x20000040
NAME = 0x20000020
BASE = 0x20000200
SIZE = 32
FRAME = b"\x02\x17\x00"


def control(wr=0, rd=0, flags=1, size=SIZE):
    return struct.pack("<16s8I", b"SEGGER RTT", 1, 0, NAME, BASE, size, wr, rd, flags)


class Image:
    data = b"fake"

    def __init__(self):
        self.symbols = {
            "_SEGGER_RTT": (CTRL, 48),
            "defmt_rtt4NAME": (NAME, 6),
            "defmt_rtt6BUFFER": (BASE, SIZE),
        }
        self.initial = control()
        section = SimpleNamespace(data=lambda: self.initial)

        class Data:
            def __getitem__(self, k):
                return {"sh_addr": CTRL, "sh_size": 48}[k]

            def data(self):
                return section.data()

        self.elf = SimpleNamespace(get_section_by_name=lambda k: Data() if k == ".data" else None)

    def symbol(self, k):
        return self.symbols[k]


class Ring:
    def __init__(self, raw=FRAME, rd=31):
        self.image = Image()
        self.acks = []
        self.ram = bytearray(SIZE)
        self.rd = self.wr = rd
        self.flags = 1
        self.add(raw)
        self.race = None

    def add(self, data):
        for b in data:
            self.ram[self.wr] = b
            self.wr = (self.wr + 1) % SIZE

    def rtt_header(self):
        return control(self.wr, self.rd, self.flags)

    def rtt_bytes(self, offset, count):
        b = bytes(self.ram[offset : offset + count])
        if self.race:
            before, self.race = self.race, None
            before(self)
        return b

    def acknowledge_rtt(self, end):
        self.acks.append(end)
        self.rd = end


def consume(ring, monkeypatch, decode=None):
    from robot_dap import channels

    monkeypatch.setattr(channels, "validate_rtt", lambda duration, limit: None)
    if decode is None:

        def decode(exe, image, raw):
            assert raw == FRAME
            return {"frames": [{"message": "decoded"}], "malformed": 0}

    monkeypatch.setattr(channels, "decode_defmt", decode)
    return channels.consume_rtt(ring, 0.2, 10)


def test_wrap_does_not_ack_bytes_produced_while_copying(monkeypatch):
    r = Ring()
    r.race = lambda ring: ring.add(FRAME)
    reply = consume(r, monkeypatch)
    assert r.acks == [2, 5]
    assert reply["backlog_frames"] == 1 and reply["new_frames"] == 1
    assert reply["bytes"] == 6 and reply["acknowledgements"] == 2


@pytest.mark.parametrize(
    "problem",
    [
        "bad-mode",
        "bad-layout",
        "bad-base",
        "short",
        "malformed",
        "changed",
        "reset",
        "partial",
        "decoder",
        "readback",
    ],
)
def test_do_not_ack_untrusted_or_incomplete_data(monkeypatch, problem):
    r = Ring(rd=3)
    if problem == "bad-mode":
        r.flags = 2
    if problem == "bad-layout":
        r.image.initial = control(size=16)
    if problem == "bad-base":
        r.image.symbols["defmt_rtt6BUFFER"] = (CTRL + 40, SIZE)
    if problem == "short":
        r.rtt_bytes = lambda offset, count: b""
    if problem == "changed":
        r.race = lambda ring: setattr(ring, "rd", 4)
    if problem == "reset":
        r.race = lambda ring: setattr(ring, "wr", 3)
    if problem == "partial":
        r.add(b"\x01")
    if problem == "readback":
        r.acknowledge_rtt = r.acks.append

    def decode(exe, image, raw):
        if problem == "decoder":
            raise DiagnosticError("failed")
        return {"frames": [{}], "malformed": int(problem == "malformed")}

    with pytest.raises(DiagnosticError):
        consume(r, monkeypatch, decode)
    assert r.acks == ([6] if problem == "readback" else [])


def test_empty_ring_has_no_writes(monkeypatch):
    ring = Ring(b"")
    result = consume(ring, monkeypatch)
    assert not ring.acks and not result["bytes"]


def test_consumer_requires_named_board_and_digest_before_usb(monkeypatch):
    from robot_dap.service import Robot

    monkeypatch.setattr("robot_dap.service.identify", lambda *a, **k: pytest.fail("USB attempted"))
    for board, digest in [("auto", "a" * 64), ("cart", None), ("cart", "1234")]:
        with pytest.raises(DiagnosticError, match="board|SHA"):
            Robot(mode="live").call("consume", board, duration=1, limit=25, elf_sha256=digest)


def test_probe_refuses_retargeting_different_values_and_reused_permits(monkeypatch):
    from robot_dap.transport import CMSISDAPProbe, _RttProbe

    seen = []
    monkeypatch.setattr(CMSISDAPProbe, "write_ap", lambda self, a, v: seen.append((a, v)))
    probe = _RttProbe(object())
    image = Image()

    def write_wrong_address(address, word, width):
        probe.write_ap(0, 2)
        probe.write_ap(4, address + 4)

    def write_wrong_value(address, word, width):
        probe.write_ap(0, 2)
        probe.write_ap(4, address)
        probe.write_ap(12, word + 1)

    def wrong_size(address, word, width):
        probe.write_ap(0, 1)
        probe.write_ap(4, address)
        probe.write_ap(12, word)

    for write in [write_wrong_address, write_wrong_value, wrong_size]:
        with pytest.raises(DiagnosticError):
            probe.acknowledge(SimpleNamespace(write_memory=write), image, 3)
        with pytest.raises(DiagnosticError):
            probe.write_ap(12, 3)
    with pytest.raises(DiagnosticError):
        probe.acknowledge(None, image, SIZE)
    assert not any(a == 12 for a, _ in seen)


def test_passive_reader_reports_a_stalled_full_ring_without_writing(monkeypatch):
    from robot_dap import channels

    monkeypatch.setattr(channels, "validate_rtt", lambda duration, limit: None)
    ring = Ring(bytes(SIZE - 1))
    result = channels.rtt_log(ring, 0.2, 10)
    assert result["frames"] == [] and result["bytes"] == 0
    assert result["pending_bytes"] == SIZE - 1 and result["free_bytes"] == 0
    assert result["acknowledgements"] == 0 and not ring.acks
