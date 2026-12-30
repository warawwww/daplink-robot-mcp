import json

import pytest

from robot_dap.device import DiagnosticError, identify


def test_switch_addresses_are_hints_and_never_change_the_router():
    host = {"Ready": True, "Id": "fe120011", "Serial": "0000DEAD", "Mode": "master"}

    def invoke(args):
        assert args == ["dap.exe", "status", "--json"]
        return json.dumps({"Ok": True, "State": {"Devices": devices}})

    devices = [host]
    routes = {"fe120011": "cart", "fe120012": "sensor"}
    with pytest.raises(DiagnosticError, match="Unmapped"):
        identify("dap.exe", None, invoke, routes={})
    assert identify("dap.exe", None, invoke, routes=routes) == ("cart", "0000DEAD")
    devices = [host, dict(host, Serial="B00B", Id="fe120012")]
    with pytest.raises(DiagnosticError):
        identify("dap.exe", None, invoke, routes=routes)
    assert identify("dap.exe", "b00b", invoke, routes=routes) == ("sensor", "B00B")
    for change in ({"Ready": False}, {"Id": "abcd1234"}, {"Mode": "slave"}):
        devices = [dict(host, **change)]
        with pytest.raises(DiagnosticError):
            identify("dap.exe", None, invoke, routes=routes)
