"""Single-owner SWD observation with optional RTT acknowledgement. No CPU attachment, discovery, reset or recovery."""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

import psutil
from filelock import FileLock, Timeout
from pyocd.core.session import Session
from pyocd.coresight.ap import MEM_AP, AccessPort, APv1Address
from pyocd.coresight.dap import CDBGPWRUPREQ, CSYSPWRUPREQ, MASKLANE, TRNNORMAL
from pyocd.probe.cmsis_dap_probe import CMSISDAPProbe
from pyocd.probe.debug_probe import DebugProbe

from .device import DiagnosticError
from .memory import CAN_BASES, DTCM, FLASH, inside
from .rtt import Layout

PROBE_LOCK = Path(tempfile.gettempdir()) / "daplink-robot-mcp.lock"


def allowed(addr, length):
    return (
        inside(addr, length, (FLASH, 0x100000))
        or inside(addr, length, (DTCM, 0x20000))
        or any(inside(addr, length, (base + 44 * 4, 168 * 4)) for base in CAN_BASES.values())
    )


class ObserverProbe(CMSISDAPProbe):
    """Limit pyOCD to DP housekeeping and MEM-AP 0 CSW/TAR. Never permit DRW writes."""

    @property
    def associated_board_info(self):
        return None

    def refused(self, *args, **kwargs):
        raise DiagnosticError("Target write or reset refused")

    reset = assert_reset = write_ap_multiple = write_pins = swd_sequence = refused

    def write_dp(self, addr, data):
        # DP SELECT only for AP0 registers / AP identification. No debug reset requests.
        controls = {
            0: (0x1E,),
            4: (CSYSPWRUPREQ | CDBGPWRUPREQ | MASKLANE | TRNNORMAL,),
            8: (0, 0xF0),
        }
        if data not in controls.get(addr, ()):
            self.refused()
        super().write_dp(addr, data)

    def write_ap(self, addr, data):
        if addr != 0 and not (addr == 4 and data % 4 == 0 and allowed(data, 4)):
            self.refused()
        super().write_ap(addr, data)


class _RttProbe(ObserverProbe):
    """A single 32-bit DRW following a fresh TAR, only for the exact acknowledged batch."""

    _permit = None
    _word_transfer = False
    _armed = False

    def write_ap(self, addr, data):
        if addr == 0x0C:
            if (
                not self._armed
                or not self._word_transfer
                or self._permit is None
                or data != self._permit[1]
            ):
                self.refused()
            self._permit = None
            self._armed = False
            return CMSISDAPProbe.write_ap(self, addr, data)
        if addr == 0:
            self._word_transfer = data & 7 == 2
        if addr == 4 and self._permit is not None:
            if data != self._permit[0]:
                self.refused()
            self._armed = True
        return super().write_ap(addr, data)

    def acknowledge(self, ap, image, end):
        # Resolve locally, never take an address from the caller or from a pointer on the MCU.
        layout = Layout.from_image(image)
        if self._permit is not None or type(end) is not int or not 0 <= end < layout.size:
            self.refused()
        self._permit = (layout.read_word, end)
        self._armed = False
        try:
            ap.write_memory(layout.read_word, end, 32)
            ap.dp.flush()
            if self._permit is not None:
                self.refused()
        finally:
            self._permit = None
            self._armed = False


class _Port:
    def __init__(self, probe, ap):
        self.probe = probe
        self.ap = ap

    def __call__(self, addr, count):
        if addr % 4 or not 1 <= count <= 32 or not allowed(addr, 4 * count):
            raise DiagnosticError("Outside telemetry ranges")
        return self.ap.read_memory_block32(addr, count)

    def acknowledge_rtt(self, image, end):
        if not isinstance(self.probe, _RttProbe):
            raise DiagnosticError("This channel is read-only")
        self.probe.acknowledge(self.ap, image, end)


class ObserverSession(Session):
    def _load_user_script(self):
        # Ignore pyocd_user.py even when a client starts us from a firmware project.
        pass


@contextmanager
def exclusive():
    # Guard other instances before enumerating USB. Do not ask an existing client to exit.
    lock = FileLock(PROBE_LOCK, timeout=0)
    try:
        with lock:
            for proc in psutil.process_iter(["name"]):
                exe = (proc.info.get("name") or "").casefold().removesuffix(".exe")
                if exe in {"probe-rs", "openocd", "pyocd", "st-util", "probe-rs-debugger"}:
                    raise DiagnosticError(f"{exe} is running. No connection attempted")
            yield
    except Timeout as exc:
        raise DiagnosticError("Another telemetry reader owns the probe") from exc


@contextmanager
def open_swd(serial, *, consume=False):
    driver = _RttProbe if consume else ObserverProbe
    probes = [
        p for p in driver.get_all_connected_probes() if p.unique_id.casefold() == serial.casefold()
    ]
    if len(probes) != 1:
        raise DiagnosticError("No unique CMSIS-DAP match for the Switch serial")
    probe = probes[0]
    session = ObserverSession(
        probe,
        auto_open=False,
        options={
            "project_dir": os.getcwd(),
            "no_config": True,
            "target_override": "cortex_m",
            "connect_mode": "attach",
            "frequency": 2000000,
            "cmsis_dap.deferred_transfers": False,
        },
    )
    try:
        # No session context manager: its normal open() would initialise the target.
        session.open(init_board=False)
        dp = session.target.dp
        dp.connect(DebugProbe.Protocol.SWD)
        ap = AccessPort.create(dp, APv1Address(0))
        if not isinstance(ap, MEM_AP):
            raise DiagnosticError("Expected MEM-AP 0")

        yield _Port(probe, ap)
    finally:
        session.close()
