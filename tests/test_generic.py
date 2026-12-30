"""Exercise the public interface on fresh ARM ELFs, without external firmware or hardware."""

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from robot_dap.device import DiagnosticError
from robot_dap.service import Robot


def test_find_the_new_field_without_reusing_its_predecessors_address(kit):
    r = Robot(kit / "robot.toml", mode="demo")
    assert set(r.call("inventory")["boards"]) == {"cart"}
    for variant, new in [("release", "speed_rpm"), ("debug", "shaft_rpm")]:
        roots = r.call("describe", "cart", variant)["roots"]
        assert {"COUNT", "DRIVE", "OTHER"} <= set(roots)
        result = r.call("search", "cart", variant, query="rpm")
        paths = [item["path"] for item in result["matches"]]
        assert paths == [f"DRIVE.{new}"]
        assert r.call("describe", "cart", variant, path=paths[0])["type"] == "i32"
        assert r.call("describe", "cart", variant, path="DRIVE.samples")["length"] == 3
        out = r.call("read", "cart", variant, paths=[*paths, "COUNT", "OTHER", "DRIVE.samples[2]"])
        assert out["source"] == "simulation"
        assert out["data"][paths[0]] == 0
    with pytest.raises(DiagnosticError, match="shaft_rpm"):
        r.call("read", "cart", "debug", paths=["DRIVE.speed_rpm"])
    for path in ("DRIVE.blocked", "DRIVE.blocked.value", "DRIVE.samples[3]", "DRIVE.0x1000"):
        with pytest.raises(DiagnosticError):
            r.call("read", "cart", paths=[path])
    assert (
        r.call("capture", "cart", paths=["DRIVE.torque", "COUNT"], samples=2, interval_ms=100)[
            "data"
        ]["samples"][1]["values"]["COUNT"]
        == 0
    )


def test_cross_object_read_on_simulated_swd_stays_in_the_declared_statics(kit):
    from robot_dap.elf import Image
    from robot_dap.memory import Budget, Reader

    image = Image(kit / "debug/cart.elf", "cart")
    selected = {"DRIVE.shaft_rpm": -73, "COUNT": 9, "OTHER": 7}
    # A byte-sized static may share its aligned SWD word with unrelated data.
    memory = {}
    for key, value in selected.items():
        field = image.locate(key)
        base = field.start & ~3
        word = memory.setdefault(base, bytearray(b"\xa5" * 4))
        offset = field.start - base
        word[offset : offset + field.size] = value.to_bytes(field.size, "little", signed=value < 0)

    def words(addr, count):
        assert count == 1 and addr in memory
        return [int.from_bytes(memory[addr], "little")]

    assert Reader(Budget(words), image).values(selected) == selected


def test_route_and_unique_flash_match_on_simulated_switch(kit, monkeypatch):
    import json
    from contextlib import contextmanager

    from robot_dap.memory import fingerprint

    r = Robot(kit / "robot.toml", mode="live")
    host = {"Ready": True, "Serial": "0024", "Id": "FE120012", "Mode": "master"}

    def status(args):
        assert args == ["dap.exe", "status", "--json"]
        return json.dumps({"Ok": True, "State": {"Devices": [host]}})

    monkeypatch.setattr("robot_dap.device.switch_status", status)
    monkeypatch.setattr("psutil.process_iter", lambda fields: [])
    image = r._require("cart", "debug")[0]
    rom = fingerprint(image)
    trace = []

    @contextmanager
    def simulated(serial, *, consume=False):
        assert not consume
        assert serial == "0024"

        def words(addr, count):
            trace.append(addr)
            if addr == image.locate("DRIVE.shaft_rpm").start:
                assert count == 1
                return [432]
            assert addr in rom
            import struct

            return struct.unpack(f"<{count}I", rom[addr])

        yield words

    monkeypatch.setattr("robot_dap.transport.open_swd", simulated)
    probes = r.call("probes")
    route = r.call("route")
    assert probes["probes"][0]["configured_board"] == route["configured_board"] == "auto"
    assert not route["radio_verified"]
    assert probes["after_id_change"] == route["after_id_change"]
    assert "replug the PC-side DAPLink" in route["after_id_change"]
    assert "identify_firmware" in route["after_id_change"]
    assert not trace
    result = r.call("identify")
    assert result["board"] == "cart" and result["profile"] == "debug"
    assert all(a < 0x08100000 for a in trace)
    assert r.call("read", paths=["DRIVE.shaft_rpm"])["data"]["DRIVE.shaft_rpm"] == 432
    trace.clear()
    with pytest.raises(DiagnosticError):
        r.call("read", "cart", "release", paths=["DRIVE.speed_rpm"])
    with pytest.raises(DiagnosticError):
        r.call("read", "cart", paths=["DRIVE.speed_rpm"])
    assert all(a < 0x08100000 for a in trace)
    trace.clear()
    host["Id"] = "fe120011"
    assert r.call("route")["configured_board"] == "cart"
    host["Id"] = "aaaaaaaa"
    assert r.call("probes")["probes"][0]["configured_board"] is None
    with pytest.raises(DiagnosticError):
        r.call("identify")
    assert not trace


def test_ambiguous_firmware_must_not_read_ram_even_with_board_hint(kit, monkeypatch):
    import struct

    from robot_dap.memory import connect_image, fingerprint

    img = Robot(kit / "robot.toml")._require("cart", "debug")[0]
    rom = fingerprint(img)

    def flash_only(addr, words):
        assert addr < 0x08100000
        return struct.unpack(f"<{words}I", rom[addr])

    with pytest.raises(DiagnosticError, match="unique"):
        connect_image(flash_only, [img, img])


def test_offline_never_calls_switch_for_generic_tools(kit, monkeypatch):
    def refuse(*a):
        pytest.fail("Offline request tried to reach USB")

    monkeypatch.setattr("robot_dap.device.switch_status", refuse)
    robot = Robot(kit / "robot.toml")
    for op in ["probes", "route", "identify", "read"]:
        with pytest.raises(DiagnosticError, match="live"):
            robot.call(op, paths=["COUNT"])
    assert robot.call("search", "cart", query="rpm")["source"] == "local"
    with pytest.raises(DiagnosticError):
        robot.call("search", "../cart", query="rpm")


def test_mcp_discovery_search_describe_and_read_on_a_new_robot(kit):
    import asyncio
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "robot_dap.server", "--demo", "--config", str(kit / "robot.toml")],
        )
        async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
            await client.initialize()
            names = {t.name for t in (await client.list_tools()).tools}
            assert {"read_variables", "search_symbols", "start_recording"} <= names
            opts = {"board": "cart", "profile": "debug"}

            async def call(tool, **kw):
                answer = await client.call_tool(tool, {**opts, **kw})
                assert not answer.isError, str(answer.content)[:300]
                return answer.structuredContent

            who = await call("identify_firmware")
            assert who["source"] == "simulation" and who["board"] == "cart"
            hit = (await call("search_symbols", query="rpm"))["matches"][0]["path"]
            assert (await call("describe_type", path=hit))["type"] == "i32"
            assert (await call("read_variables", paths=[hit]))["data"] == {hit: 0}
            assert (await call("capture", paths=[hit], samples=2, interval_ms=100))["data"][
                "samples"
            ][1]["values"] == {hit: 0}
            assert (await call("connect"))["profile"] == "debug"
            started = await call("start_recording", paths=[hit], interval_ms=20)
            assert started["active"] and started["source"] == "simulation"
            await asyncio.sleep(0.12)
            for tool in ("get_latest", "get_history", "stop_recording", "disconnect"):
                result = await client.call_tool(tool, {})
                assert not result.isError, result.content
                reply = result.structuredContent
                if tool == "get_latest":
                    assert reply["sample"]["seq"] >= 1
                if tool == "get_history":
                    assert reply["columns"] == ["seq", "t_ms", "span_ms", hit]
                    assert reply["rows"][0][-1] == 0
                if tool == "stop_recording":
                    assert not reply["active"] and reply["samples"] >= 2
                if tool == "disconnect":
                    assert not reply["connected"]
            last = await call("start_recording", paths=[hit])
        import json

        assert json.loads(Path(last["path"]).read_text().splitlines()[-1])["reason"] == "shutdown"

    asyncio.run(run())


def test_in_place_rebuild_does_not_reuse_stale_fields(kit):
    import os

    with tempfile.TemporaryDirectory(dir=kit) as workspace:
        directory = Path(workspace)
        config = directory / "robot.toml"
        config.write_text("elf_root='.'\n")
        installed = directory / "sensor"
        shutil.copyfile(kit / "release/cart.elf", installed)
        stat = installed.stat()
        r = Robot(config, mode="demo")
        old = r.call("search", "sensor", query="rpm")
        assert old["matches"][0]["path"] == "DRIVE.speed_rpm"
        shutil.copyfile(kit / "debug/cart.elf", installed)
        os.utime(installed, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        new = r.call("search", "sensor", query="rpm")
        assert old["elf_sha256"] != new["elf_sha256"]
        assert new["matches"][0]["path"] == "DRIVE.shaft_rpm"
        with pytest.raises(DiagnosticError, match="changed"):
            r.call("read", "sensor", paths=["COUNT"], elf_sha256=old["elf_sha256"])
        reply = r.call("read", "sensor", paths=["DRIVE.shaft_rpm"], elf_sha256=new["elf_sha256"])
        assert reply["data"] == {"DRIVE.shaft_rpm": 0}
        assert set(r.call("inventory")["boards"]) == {"sensor"}


def test_search_pages_and_cli_on_another_build(kit):
    import json
    import sys

    r = Robot(kit / "robot.toml")
    first = r.call("search", "cart", query="Drive", limit=2)
    rest = r.call("search", "cart", query="Drive", offset=first["next_offset"])
    assert first["next_offset"] == 2 and len(rest["matches"]) == first["total"] - 2
    assert not {row["path"] for row in first["matches"]} & {row["path"] for row in rest["matches"]}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "robot_dap",
            "--config",
            str(kit / "robot.toml"),
            "--board",
            "cart",
            "search",
            "drive rpm",
        ],
        capture_output=True,
        check=True,
    )
    assert json.loads(result.stdout)["matches"][0]["path"] == "DRIVE.speed_rpm"


def test_persistent_recording_has_one_owner_and_continuous_history(kit, monkeypatch):
    import json
    import time
    from contextlib import contextmanager
    from threading import get_ident

    robot = Robot(kit / "robot.toml", mode="demo")
    opened = []
    original = robot._reader

    @contextmanager
    def traced(*args, **kw):
        assert not kw.get("consume")
        with original(*args, **kw) as reader:
            opened.append(("open", get_ident()))
            try:
                yield reader
            finally:
                opened.append(("close", get_ident()))

    monkeypatch.setattr(robot, "_reader", traced)
    try:
        who = robot.call("connect", "cart", "debug")
        assert who["source"] == "simulation" and not who["reused"]
        assert robot.call("connect", "cart")["reused"]
        assert robot.call("read", "cart", paths=["DRIVE.shaft_rpm"])["data"] == {
            "DRIVE.shaft_rpm": 0
        }
        for wrong in ({"profile": "release"}, {"board": "other"}, {"elf_sha256": "1" * 64}):
            with pytest.raises(DiagnosticError):
                robot.call("start_recording", paths=["COUNT"], **wrong)
        paths = ["DRIVE.shaft_rpm", "COUNT"]
        start = robot.call("start_recording", "cart", paths=paths, interval_ms=20, duration_s=5)
        assert start["active"] and start["sample"]["seq"] == 0 and start["reused"]
        assert start["sample"]["values"] == dict.fromkeys(paths, 0)
        with pytest.raises(DiagnosticError, match="recording"):
            robot.call("start_recording", "cart", paths=paths)
        with pytest.raises(DiagnosticError, match="recording"):
            robot.call("read", "cart", paths=paths)
        deadline = time.monotonic() + 3
        while robot.call("get_latest")["samples"] < 33 and time.monotonic() < deadline:
            time.sleep(0.025)
        history = robot.call("get_history", seconds=2, limit=5)
        assert history["active"] and history["truncated"] and len(history["rows"]) == 5
        assert history["rows"][-1][0] >= 32
        stop = robot.call("stop_recording")
        assert not stop["active"] and stop["samples"] > 30 and stop["actual_hz"] > 0
        assert robot.call("stop_recording")["samples"] == stop["samples"]
        assert len(opened) == 1
        assert not robot.call("disconnect")["connected"]
        assert opened == [("open", opened[0][1]), ("close", opened[0][1])]
        path = Path(stop["path"])
        assert path.parent == kit / "captures"
        log = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
        assert log[0]["elf_sha256"] == who["elf_sha256"]
        assert log[-1]["samples"] == stop["samples"] and log[-1]["reason"] == "stopped"
        assert [row["seq"] for row in log[1:-1]] == list(range(stop["samples"]))
        assert robot.call("get_latest")["sample"] == log[-2]
    finally:
        robot.close()


def test_one_call_recording_and_shutdown_flush(kit):
    import json
    import time

    robot = Robot(kit / "robot.toml", "demo")
    try:
        for options in (
            {"paths": []},
            {"paths": ["COUNT"], "interval_ms": 1},
            {"paths": ["COUNT"], "duration_s": -1},
            {"preset": "unknown"},
            {"paths": ["COUNT"], "duration_s": float("nan")},
            {"paths": ["DRIVE.blocked"]},
        ):
            with pytest.raises(DiagnosticError):
                robot.call("start_recording", "cart", **options)
        with pytest.raises(DiagnosticError):
            robot.call("get_latest")
        first = robot.call("start_recording", "cart", paths=["COUNT"], duration_s=0.15)
        assert not first["reused"]
        time.sleep(0.3)
        latest = robot.call("get_latest")
        assert not latest["active"] and latest["reason"] == "duration"
        assert latest["recording_id"] == first["recording_id"]
        second = robot.call("start_recording", "cart", paths=["COUNT"])
        assert not second["reused"] and second["recording_id"] != first["recording_id"]
        result = robot.call("disconnect")
        assert not result["connected"] and not result["recording"]["active"]
        third = robot.call("start_recording", "cart", paths=["COUNT"])
    finally:
        robot.close()
    assert json.loads(Path(third["path"]).read_text().splitlines()[-1])["reason"] == "shutdown"


def test_cli_record_is_one_command_and_closes(kit):
    import json
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "robot_dap",
            "--demo",
            "--board",
            "cart",
            "--config",
            str(kit / "robot.toml"),
            "record",
            "COUNT",
            "--duration-s",
            "0.21",
            "--interval-ms",
            "20",
        ],
        capture_output=True,
        check=True,
        timeout=15,
    )
    start, stop = map(json.loads, result.stdout.splitlines())
    assert start["active"] and start["sample"]["seq"] == 0
    assert not stop["active"] and stop["reason"] == "duration" and stop["samples"] > 1
    assert Path(stop["path"]).is_file()


@pytest.fixture
def virtual_link(kit, monkeypatch):
    import struct
    from contextlib import contextmanager
    from threading import Event, get_ident
    from types import SimpleNamespace

    from robot_dap.memory import fingerprint

    robot = Robot(kit / "robot.toml", "live")
    image = robot._require("cart", "release")[0]
    ram = image.locate("COUNT").start
    probe = SimpleNamespace(
        robot=robot,
        flash=fingerprint(image),
        closed=Event(),
        failed=False,
        opens=[],
        route_count=0,
        reads=[],
        frames=0,
    )

    def route():
        probe.route_count += 1
        return {"configured_board": "cart", "serial": "virtual"}

    @contextmanager
    def swd(serial, *, consume=False):
        assert not consume and serial == "virtual"
        probe.opens.append(get_ident())
        probe.closed.clear()

        def words(addr, count):
            assert get_ident() == probe.opens[-1] and 1 <= count <= 32
            probe.reads.append(addr)
            if addr == ram:
                assert count == 1
                if probe.failed:
                    raise OSError("virtual USB unplugged")
                probe.frames += 1
                return [probe.frames]
            return struct.unpack(f"<{count}I", probe.flash[addr])

        try:
            yield words
        finally:
            assert get_ident() == probe.opens[-1]
            probe.closed.set()
            if probe.failed:
                raise OSError("virtual USB release failed")

    monkeypatch.setattr("psutil.process_iter", lambda fields: [])
    monkeypatch.setattr("robot_dap.transport.open_swd", swd)
    monkeypatch.setattr(robot, "_route", route)
    try:
        yield probe
    finally:
        robot.close()


def test_session_uses_only_passive_port_verifies_flash_and_never_rereads_for_history(virtual_link):
    from robot_dap.transport import exclusive

    v = virtual_link
    robot = v.robot
    who = robot.call("connect", "cart")
    with pytest.raises(DiagnosticError, match="owns the probe"), exclusive():
        pytest.fail("Lost ownership")
    assert not v.frames
    with pytest.raises(DiagnosticError, match="Disconnect"):
        robot.call("consume", "cart", elf_sha256=who["elf_sha256"], duration=0.5, limit=5)
    start = robot.call("start_recording", "cart", paths=["COUNT"], interval_ms=2000)
    assert start["sample"]["values"]["COUNT"] == 1
    before = len(v.reads)
    for _ in range(10):
        assert robot.call("get_latest")["sample"] == start["sample"]
        assert robot.call("get_history")["rows"] == [[0, 0.0, start["sample"]["span_ms"], 1]]
    assert len(v.reads) == before
    robot.call("stop_recording")
    assert v.route_count == len(v.opens) == 1 and not v.closed.is_set()
    v.flash[next(iter(v.flash))] = bytes([0xFF]) * 32
    with pytest.raises(DiagnosticError, match="Flash changed"):
        robot.call("start_recording", "cart", paths=["COUNT"])
    assert v.frames == 1 and v.closed.is_set()
    with exclusive():
        pass


def test_disconnect_after_usb_error_preserves_partial_file(virtual_link):
    import json

    v = virtual_link
    v.robot.call("connect", "cart")
    first = v.robot.call("start_recording", "cart", paths=["COUNT"], interval_ms=30)
    v.failed = True
    assert v.closed.wait(2)
    latest = v.robot.call("get_latest")
    assert not latest["active"] and "unplugged" in latest["error"]
    assert latest["sample"]["values"]["COUNT"] == latest["samples"]
    tail = json.loads(Path(first["path"]).read_text().splitlines()[-1])
    assert tail["reason"] == "error" and tail["samples"] == latest["samples"]
    assert len(v.opens) == 1
    assert not v.robot.call("disconnect")["connected"]


def test_idle_release_and_flash_checks_during_stream(virtual_link, monkeypatch):
    monkeypatch.setattr("robot_dap.session.IDLE_SECONDS", 0.08)
    v = virtual_link
    v.robot.call("connect", "cart")
    assert v.closed.wait(2)
    v.robot.call("start_recording", "cart", paths=["COUNT"], interval_ms=50)
    assert len(v.opens) == 2 and not v.closed.is_set()
    v.flash[next(iter(v.flash))] = bytes([0xFF]) * 32
    assert v.closed.wait(2.5)
    latest = v.robot.call("get_latest")
    assert latest["samples"] > 1 and "Flash changed" in latest["error"]


def test_reuse_rejects_in_place_elf_replacement_even_with_old_mtime(kit):
    import os

    with tempfile.TemporaryDirectory(dir=kit) as workspace:
        directory = Path(workspace)
        config = directory / "robot.toml"
        config.write_text("elf_root='.'\n")
        image = directory / "cart.elf"
        shutil.copyfile(kit / "release/cart.elf", image)
        stamp = image.stat()
        robot = Robot(config, "demo")
        try:
            robot.call("connect", "cart")
            shutil.copyfile(kit / "debug/cart.elf", image)
            os.utime(image, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            with pytest.raises(DiagnosticError, match="Local ELF changed"):
                robot.call("start_recording", "cart", paths=["DRIVE.speed_rpm"])
            assert robot.call("read", "cart", paths=["DRIVE.shaft_rpm"])["data"] == {
                "DRIVE.shaft_rpm": 0
            }
        finally:
            robot.close()


def test_presets_follow_the_local_build_and_explicit_reads_stay_strict(kit):
    robot = Robot(kit / "robot.toml", mode="demo")
    assert robot.call("inventory")["boards"]["cart"]["recording_presets"] == ["motion"]
    try:
        robot.call("connect", "cart", "debug")
        data = robot.call("start_recording", "cart", preset="motion")
        assert data["paths"] == ["COUNT"]
        assert data["unavailable_paths"] == ["DRIVE.speed_rpm"]
        robot.call("stop_recording")
        assert robot.call("get_history")["columns"] == ["seq", "t_ms", "span_ms", "COUNT"]
        paths = ["DRIVE.speed_rpm", "COUNT"]
        with pytest.raises(DiagnosticError, match="shaft_rpm"):
            robot.call("start_recording", "cart", paths=paths)
        with pytest.raises(DiagnosticError, match="shaft_rpm"):
            robot.call("read", "cart", paths=paths)
        robot.call("disconnect")
        fresh = robot.call("start_recording", "cart", "release", preset="motion")
        assert fresh["paths"] == paths
        assert "unavailable_paths" not in fresh
    finally:
        robot.close()


@pytest.mark.parametrize(
    "body",
    [
        "[presets.cart]\nx = ['A', 'A']",
        "[presets.auto]\nx = ['COUNT']",
        "[presets.cart]\nx = ['0x20000000']",
        "[presets.cart]\nx = 1",
    ],
)
def test_invalid_presets_fail_before_usb(tmp_path, body):
    config = tmp_path / "robot.toml"
    config.write_text(body)
    with pytest.raises(DiagnosticError):
        Robot(config, "live")
