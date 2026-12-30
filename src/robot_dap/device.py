"""DAPLink Switch status is a route hint. It is not proof of a radio connection."""

import json
import subprocess

ID_CHANGE_GUIDANCE = (
    "Disconnect any open session before changing the DAPLink Switch radio ID. "
    "After a verified ID change or undo, including via dap.exe, immediately tell the user "
    "which target was configured and ask them to unplug and replug the PC-side DAPLink USB. "
    "Wait for confirmation, then verify the intended board with identify_firmware before "
    "telemetry or flashing. Status only shows the stored ID. Skip reminders for unchanged IDs."
)


class DiagnosticError(Exception):
    """An observation failed or was refused."""


def switch_status(args):
    try:
        return subprocess.check_output(args, timeout=6, stderr=subprocess.PIPE).decode("utf-8-sig")
    except (subprocess.SubprocessError, OSError, UnicodeError) as exc:
        raise DiagnosticError(f"DAPLink Switch status failed: {exc}") from exc


def list_probes(exe, routes=None, invoke=None):
    mapping = routes or {}
    try:
        reply = json.loads((invoke or switch_status)([exe, "status", "--json"]))
        if reply.get("Ok") is not True or reply.get("Changed"):
            raise DiagnosticError("Unexpected DAPLink Switch status")
        result = []
        for dev in reply["State"]["Devices"]:
            ident = (dev.get("Id") or "").lower()
            result.append(
                {
                    "serial": dev.get("Serial") or "",
                    "id": ident,
                    "ready": dev.get("Ready") is True,
                    "mode": dev.get("Mode"),
                    "configured_board": mapping.get(ident),
                    "radio_verified": False,
                }
            )
        return result
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DiagnosticError("Invalid DAPLink Switch JSON") from exc


def identify(exe, serial=None, invoke=None, *, routes=None):
    devices = [
        dev
        for dev in list_probes(exe, routes, invoke)
        if not serial or dev["serial"].casefold() == serial.casefold()
    ]
    if len(devices) != 1:
        raise DiagnosticError("Select exactly one DAPLink master by serial")
    host = devices[0]
    if not host["ready"] or host["mode"] != "master" or not host["serial"]:
        raise DiagnosticError("DAPLink master not ready")
    board = host["configured_board"]
    if not board:
        raise DiagnosticError(
            "Unmapped radio ID. See list_probes, then set [routes] in the local TOML"
        )
    return board, host["serial"]
