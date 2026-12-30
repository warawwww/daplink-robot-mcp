import json
import subprocess
import sys


def cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "robot_dap", *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=25,
    )


def test_cli_refuses_implicit_hardware_access():
    reply = cli("identify")
    assert reply.returncode == 2
    assert "--live" in json.loads(reply.stdout)["error"]


def test_cli_demo_is_labeled_and_uses_an_example_board(kit):
    result = cli("--demo", "--config", str(kit / "robot.toml"), "--board", "cart", "read", "COUNT")
    assert result.returncode == 0, result.stderr
    obj = json.loads(result.stdout)
    assert obj["source"] == "simulation"
    assert obj["board"] == "cart"
    assert obj["data"] == {"COUNT": 0}
