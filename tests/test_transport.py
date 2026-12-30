import pytest

from robot_dap.device import DiagnosticError


def test_forbids_core_control_and_memory_writes_before_usb():
    from robot_dap.transport import ObserverProbe

    probe = ObserverProbe(object())
    for call in [
        lambda: probe.write_dp(4, 1 << 26),  # CDBGRSTREQ
        lambda: probe.write_dp(8, 0x10),  # banked write
        lambda: probe.write_ap(0x0C, 0),  # DRW
        lambda: probe.write_ap_multiple(0x0C, [0]),
        lambda: probe.write_ap(0x10, 0),  # BD0
        lambda: probe.write_ap(0x04, 0xE000EDF0),  # DHCSR
        lambda: probe.write_ap(0x04, 0x4000D400),  # peripheral control register
        probe.reset,
        lambda: probe.assert_reset(True),
    ]:
        with pytest.raises(DiagnosticError):
            call()


class SimulatedDAP:
    """An ADIv5 CMSIS-DAP link. Unsupported commands (incl. pins/reset) fail the test."""

    vidpid = (0xFAED, 0x4874)
    vendor_name = "Horco"
    product_name = "Simulator"
    has_swd_sequence = False
    supports_board_and_target_names = False
    bank = 0
    csw = 0x23000052
    closed = False
    tar = None

    def get_unique_id(self):
        return "ABCD1234"

    def identify(self, k):
        return 1

    def has_swo(self):
        return False

    def open(self):
        pass

    def close(self):
        self.closed = True

    def flush(self):
        pass

    def set_clock(self, hz):
        pass

    def set_deferred_transfer(self, on):
        pass

    def swj_sequence(self, *args):
        pass

    def connect(self, protocol):
        self.protocol = protocol

    def get_swj_mode(self):
        return self.protocol

    def disconnect(self):
        pass

    def write_reg(self, reg, data, **kw):
        if reg.value == 2:
            self.bank = data
        elif reg.value == 4 and not self.bank:
            self.csw = data
        elif reg.value == 5 and not self.bank:
            self.tar = data
        else:
            assert reg.value in (0, 1), "Unexpected data write"

    def read_reg(self, reg, now=True, **kw):
        if reg.value < 4:
            value = {0: 0x6BA02477, 1: 0xF0000000}[reg.value]
        else:
            value = {0: self.csw, 0xF4: 0, 0xF8: 0xE00FF003, 0xFC: 0x24770011}[
                self.bank + 4 * (reg.value - 4)
            ]
        return value if now else lambda: value

    def reg_read_repeat(self, count, reg, now=True, **kw):
        assert reg.value == 7 and self.bank == 0 and self.tar == 0x20011000
        data = [0x11223344] * count
        return data if now else lambda: data


def test_pyocd_to_cmsis_dap_end_to_end(monkeypatch):
    from pyocd.probe.pydapaccess import DAPAccess

    from robot_dap.transport import open_swd

    link = SimulatedDAP()
    monkeypatch.setattr(DAPAccess, "get_connected_devices", lambda: [link])
    with open_swd("abcd1234") as words:
        assert words(0x20011000, 2) == [0x11223344] * 2
        with pytest.raises(DiagnosticError):
            words(0xE000EDF0, 1)
    assert link.closed


def test_foreign_session_blocks_probe_before_enumeration(monkeypatch):
    from types import SimpleNamespace

    from robot_dap.transport import exclusive

    monkeypatch.setattr(
        "psutil.process_iter", lambda attrs: [SimpleNamespace(info={"name": "probe-rs.exe"})]
    )
    with pytest.raises(DiagnosticError, match="No connection attempted"), exclusive():
        pytest.fail("must not take the probe")


def test_live_service_with_virtual_usb_checks_board_and_closes_after_failures(kit, monkeypatch):
    from pyocd.probe.pydapaccess import DAPAccess

    from robot_dap.demo import replay
    from robot_dap.memory import fingerprint
    from robot_dap.service import Robot

    r = Robot(kit / "robot.toml", mode="live")
    monkeypatch.setattr("psutil.process_iter", lambda attrs: [])
    monkeypatch.setattr(
        "robot_dap.service.identify", lambda exe, serial, **kw: ("cart", "abcd1234")
    )
    image = r._require("cart", "release")[0]
    rom = fingerprint(image)
    ram = replay(image)

    class H7(SimulatedDAP):
        def reg_read_repeat(self, count, reg, now=True, **kw):
            import struct

            assert reg.value == 7 and self.bank == 0
            if self.tar in rom:
                data = struct.unpack(f"<{count}I", rom[self.tar])
            elif self.tar < 0x20000000:
                data = [0] * count
            else:
                data = ram.bus.words(self.tar, count)
            return data if now else lambda: data

    visited = []

    def probes():
        link = H7()
        visited.append(link)
        return [link]

    monkeypatch.setattr(DAPAccess, "get_connected_devices", probes)
    with pytest.raises(DiagnosticError, match="Switch configured"):
        r.call("identify", "other")
    assert not visited
    response = r.call("read", "cart", paths=["COUNT"])
    assert response["data"] == {"COUNT": 0}
    assert visited[-1].closed
    rom[0x8000000] = bytes(32)
    with pytest.raises(DiagnosticError, match="No unique flash"):
        r.call("identify")
    assert visited[-1].closed


@pytest.mark.parametrize(
    "operation,params",
    [
        ("capture", {"paths": ["COUNT"], "samples": 100, "interval_ms": 1}),
        ("read", {"paths": ["0x4000d400"]}),
        ("can", {"bus": 0, "rounds": 3}),
        ("rtt", {"duration": 20, "limit": 4}),
    ],
)
def test_invalid_requests_cannot_even_open_the_switch(operation, params, monkeypatch):
    from robot_dap.service import Robot

    def unexpected(*a, **kw):
        pytest.fail("Invalid request tried to reach the probe")

    monkeypatch.setattr("robot_dap.service.identify", unexpected)
    monkeypatch.setattr("psutil.process_iter", lambda attrs: [])
    with pytest.raises(DiagnosticError):
        Robot(mode="live").call(operation, "cart", **params)


def test_consumer_is_single_word_only_through_real_pyocd(kit, monkeypatch):
    """Run the actual pyOCD AP code against a fake probe. Observe every target write."""
    import struct

    from pyocd.probe.pydapaccess import DAPAccess

    from robot_dap.channels import decoder_path
    from robot_dap.memory import fingerprint
    from robot_dap.service import Robot

    if not decoder_path().is_file():
        pytest.skip("Build the optional Rust decoder for the full integration test")
    r = Robot(kit / "robot.toml", mode="live")
    image = r._require("cart", "release")[0]
    rom = fingerprint(image)
    ctrl, _ = image.symbol("_SEGGER_RTT")
    ring, n = image.symbol("defmt_rtt6BUFFER")
    name, _ = image.symbol("defmt_rtt4NAME")
    # examples/layout.ld places the zero-argument event at table index 1.
    frame = bytes([0, 1, 0x7E, 0])
    writes = []

    class RTT(SimulatedDAP):
        rd = 0

        def reg_read_repeat(self, count, reg, now=True, **kw):
            assert reg.value == 7 and self.bank == 0
            if self.tar == ctrl:
                raw = struct.pack(
                    "<16s8I", b"SEGGER RTT", 1, 0, name, ring, n, len(frame), self.rd, 1
                )
            elif self.tar == ring:
                raw = frame.ljust(4 * count, b"\0")
            else:
                raw = rom.get(self.tar, bytes(count * 4))
            values = struct.unpack(f"<{count}I", raw)
            return values if now else lambda: values

        def write_reg(self, reg, data, **kw):
            if reg.value == 7:
                writes.append((self.tar, data))
                assert self.tar == ctrl + 40 and self.csw & 7 == 2 and self.bank == 0
                self.rd = data
            else:
                super().write_reg(reg, data, **kw)

    link = RTT()
    monkeypatch.setattr("psutil.process_iter", lambda a: [])
    monkeypatch.setattr("robot_dap.service.identify", lambda *a, **k: ("cart", "ABCD1234"))
    monkeypatch.setattr(DAPAccess, "get_connected_devices", lambda: [link])
    options = {"duration": 0.2, "limit": 4}
    with pytest.raises(DiagnosticError):
        r.call("consume", "cart", elf_sha256="0" * 64, **options)
    assert r.call("rtt", "cart", **options)["data"]["bytes"] == 0
    assert not writes
    reply = r.call("consume", "cart", elf_sha256=image.sha, **options)
    assert reply["data"]["frames"][0]["message"] == "demo ready"
    assert writes == [(ctrl + 40, len(frame))]
    assert link.closed


def test_simulated_sessions_still_exclude_other_readers(monkeypatch):
    from robot_dap.transport import exclusive

    monkeypatch.setattr("psutil.process_iter", lambda attrs: [])
    with exclusive(), pytest.raises(DiagnosticError, match="Another telemetry reader"), exclusive():
        pytest.fail("Second reader acquired an occupied probe")
