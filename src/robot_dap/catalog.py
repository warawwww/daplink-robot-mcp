"""Discover the operator's local ARM builds. Callers select names, never filesystem paths."""

import hashlib
import re
from functools import lru_cache

from .device import DiagnosticError
from .elf import Image

PROFILES = ("release", "debug")
MAX_FILE = 64 * 1024 * 1024


@lru_cache(maxsize=5)
def _load(path, board, profile, sha):
    image = Image(path, board, profile)
    if image.sha != sha:
        raise DiagnosticError("Firmware changed while loading. Retry with a stable build")
    return image


def _digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _candidates(folder):
    if not folder.is_dir() or folder.is_symlink():
        return
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in ("", ".elf") or not re.fullmatch(
            r"[A-Za-z0-9_][\w.-]{0,127}", path.stem, re.ASCII
        ):
            continue
        if path.is_symlink() or not path.is_file() or not 52 <= path.stat().st_size <= MAX_FILE:
            continue
        with path.open("rb") as f:
            head = f.read(20)
        if head[:6] == b"\x7fELF\x01\x01" and head[16:20] == b"\x02\x00\x28\x00":
            yield path


class Catalog:
    def __init__(self, root):
        self.files = {}
        if root is None:
            return
        for folder, variant in [(root, "release"), *((root / p, p) for p in PROFILES)]:
            for path in _candidates(folder):
                board = path.stem
                group = self.files.setdefault(board, {})
                if board == "auto" or variant in group:
                    raise DiagnosticError(f"Duplicate or reserved board name: {board} ({variant})")
                group[variant] = path

    def default(self):
        if len(self.files) == 1:
            return next(iter(self.files))
        raise DiagnosticError("Select a board from inventory and set elf_root in robot.local.toml")

    def select(self, board, profile="auto"):
        if profile not in (*PROFILES, "auto"):
            raise DiagnosticError("Use auto, release or debug")
        for build in PROFILES if profile == "auto" else (profile,):
            if path := self.files.get(board, {}).get(build):
                yield build, path

    def inventory(self, profile):
        return {
            board: [
                {"profile": p, "file": path.name, "sha256": _digest(path)}
                for p, path in self.select(board, profile)
            ]
            for board in sorted(self.files)
        }

    def images(self, board, profile="auto"):
        if board == "auto":
            board = self.default()
        for variant, path in self.select(board, profile):
            yield _load(path, board, variant, _digest(path))
