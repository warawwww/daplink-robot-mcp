"""Keep simulated USB sessions independent from the vehicle and from other test runs."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def virtual_probe_lock(tmp_path, monkeypatch):
    monkeypatch.setattr("robot_dap.transport.PROBE_LOCK", tmp_path / "virtual-dap.lock")


@pytest.fixture(scope="session")
def kit(tmp_path_factory):
    if not shutil.which("rustc"):
        pytest.skip("ARM rustc required")
    target = "thumbv7em-none-eabihf"
    extras = [[]]
    if shutil.which("rustup"):
        local = subprocess.run(
            ["rustup", "toolchain", "list"], check=False, capture_output=True, text=True
        )
        extras.extend(
            [
                ["+" + line.split()[0]]
                for line in local.stdout.splitlines()
                if line and line[0].isdigit()
            ]
        )
    for extra in extras:
        cmd = ["rustc", *extra]
        found = subprocess.run(
            [*cmd, "--print", "target-libdir", "--target", target],
            check=False,
            capture_output=True,
            text=True,
        )
        if found.returncode == 0 and list(Path(found.stdout.strip()).glob("libcore-*.rlib")):
            compiler = cmd
            break
    else:
        pytest.skip("Install Rust thumbv7em-none-eabihf to run the standalone ARM tests")
    examples = Path(__file__).resolve().parents[1] / "examples"
    rust = (examples / "cart.rs").read_text(encoding="utf8")
    layout = (examples / "layout.ld").read_text(encoding="utf8")
    base = tmp_path_factory.mktemp("firmware")
    (base / "robot.toml").write_text(
        "elf_root='.'\n[routes]\n'fe120011'='cart'\n'fe120012'='auto'\n"
        "[presets.cart]\nmotion=['DRIVE.speed_rpm','COUNT']\n"
    )
    for mode, name in [("release", "speed_rpm"), ("debug", "shaft_rpm")]:
        (base / "layout.ld").write_text(
            layout.replace("*(.text .text.*)", f"LONG({len(mode)}) *(.text .text.*)")
        )
        (base / mode).mkdir()
        (base / "cart.rs").write_text(rust.replace("speed_rpm", name))
        subprocess.run(
            [
                *compiler,
                "--edition=2021",
                "--target",
                target,
                "-C",
                "debuginfo=2",
                "-C",
                "link-arg=-Tlayout.ld",
                "cart.rs",
                "-o",
                f"{mode}/cart.elf",
            ],
            cwd=base,
            check=True,
        )
    return base
