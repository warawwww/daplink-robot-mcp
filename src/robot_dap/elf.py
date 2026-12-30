"""Resolve inline Rust fields from the host ELF. No pointer dereference or DWARF execution."""

from __future__ import annotations

import hashlib
import io
import math
import re
import struct
from collections import deque
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from elftools.elf.elffile import ELFFile

from .device import DiagnosticError


class UnavailableField(DiagnosticError):
    """A named member, array element or scalar shape is absent in this build."""


def attr(die, key, default=None):
    value = die.attributes.get("DW_AT_" + key)
    return value.value if value else default


def name(die):
    return attr(die, "name", b"").decode("utf8", "replace")


def typ(die):
    return die.get_DIE_from_attribute("DW_AT_type")


def members(die):
    return {name(f): f for f in die.iter_children() if f.tag == "DW_TAG_member"}


def array_len(die):
    bounds = [v for v in die.iter_children() if v.tag == "DW_TAG_subrange_type"]
    if len(bounds) != 1 or attr(bounds[0], "count") is None:
        raise DiagnosticError("Unsupported array bounds")
    return attr(bounds[0], "count")


def size(die):
    if die.tag == "DW_TAG_array_type":
        return size(typ(die)) * array_len(die)
    return attr(die, "byte_size", 0)


def variants(die):
    part = next((v for v in die.iter_children() if v.tag == "DW_TAG_variant_part"), None)
    if not part:
        return None, {}
    tag = part.get_DIE_from_attribute("DW_AT_discr")
    cases = {}
    for case in part.iter_children():
        if case.tag == "DW_TAG_variant":
            field = next(iter(members(case).values()))
            cases[name(field)] = (attr(case, "discr_value"), field)
    return tag, cases


@dataclass(frozen=True)
class Discriminant:
    addr: int
    width: int
    cases: dict
    expected: str | None = None

    def active(self, read):
        raw = int.from_bytes(read(self.addr, self.width), "little")
        selected = self.cases.get(raw, self.cases.get(None))
        if selected is None:
            raise DiagnosticError("Invalid Rust discriminant. Check image or sample again")
        return selected


# A path keeps its variant guards even after projection to a scalar.
@dataclass(frozen=True)
class Field:
    start: int
    die: object
    guards: tuple = ()

    @property
    def size(self):
        return size(self.die)

    @property
    def end(self):
        return self.start + self.size

    @property
    def label(self):
        return name(self.die).split("<", 1)[0]

    def child(self, key):
        if self.die.tag == "DW_TAG_array_type":
            if not key.isdecimal() or int(key) >= array_len(self.die):
                raise UnavailableField(f"Array index out of range: {key}")
            item = typ(self.die)
            return Field(self.start + int(key) * size(item), item, self.guards)
        children = members(self.die)
        field = children.get("__" + key if key.isdecimal() else key)
        guards = self.guards
        if field is None:
            tag, cases = variants(self.die)
            if key not in cases:
                raise UnavailableField(
                    f"No field {key!r} on {self.label or self.die.tag}. Available: {list(children)[:20] + list(cases)[:10]}. Use search_symbols on this build"
                )
            field = cases[key][1]
            guards += (self.tag_reader(tag, cases, key),)
        off = attr(field, "data_member_location", 0)
        if not isinstance(off, int):
            raise DiagnosticError("Only fixed inline offsets are supported")
        return Field(self.start + off, typ(field), guards)

    def tag_reader(self, tag, cases, expected=None):
        return Discriminant(
            self.start + attr(tag, "data_member_location", 0),
            size(typ(tag)),
            {v: k for k, (v, _) in cases.items()},
            expected,
        )

    def unwrap(self):
        field = self
        for _ in range(20):
            wrapper = {
                "StaticCell": "val",
                "UnsafeCell": "value",
                "MaybeUninit": "value",
                "ManuallyDrop": "value",
                "ThreadModeMutex": "inner",
                "RefCell": "value",
                "Instant": "ticks",
                "Duration": "ticks",
            }.get(field.label)
            if field.label == "Option":
                field = field.child("Some").child("0")
            elif wrapper:
                field = field.child(wrapper)
            else:
                return field
        raise DiagnosticError("Too many nested wrappers")

    def keys(self):
        for key in members(self.die):
            yield key[2:] if key.startswith("__") and key[2:].isdecimal() else key

    def describe(self):
        tag = self.die.tag
        if tag == "DW_TAG_array_type":
            return {"length": array_len(self.die), "element": name(typ(self.die))[:120]}
        if tag == "DW_TAG_enumeration_type":
            return {"enum": list(self.enums().values())}
        _, cases = variants(self.die)
        return {
            "type": self.label,
            "bytes": self.size,
            "fields": list(self.keys()),
            "variants": list(cases),
        }

    def enums(self):
        return {
            attr(x, "const_value"): name(x)
            for x in self.die.iter_children()
            if x.tag == "DW_TAG_enumerator"
        }

    def scalar(self):
        """Freeze the decoder so sampling cannot access the lazy ELF/DWARF stream."""
        tag, cases = variants(self.die)
        if cases:
            variant = self.tag_reader(tag, cases)
            return Scalar(variant.addr, variant.width, self.label, self.guards, {}, variant)
        if self.die.tag not in ("DW_TAG_enumeration_type", "DW_TAG_base_type") or self.size not in (
            1,
            2,
            4,
            8,
        ):
            raise UnavailableField(f"Choose a scalar or enum, see describe: {self.label}")
        return Scalar(self.start, self.size, self.label, self.guards, self.enums())

    def spans(self):
        return self.scalar().spans()


@dataclass(frozen=True)
class Scalar:
    start: int
    size: int
    label: str
    guards: tuple
    enum: dict
    variant: Discriminant | None = None

    def spans(self):
        return [(g.addr, g.width) for g in self.guards] + [(self.start, self.size)]

    def decode(self, read):
        for guard in self.guards:
            if guard.active(read) != guard.expected:
                return None
        if self.variant:
            return self.variant.active(read)
        raw = read(self.start, self.size)
        if self.enum:
            value = self.enum.get(int.from_bytes(raw, "little"))
            if value is None:
                raise DiagnosticError("Invalid enum. Retry with matching ELF")
            return value
        if self.label == "bool":
            if raw not in (b"\0", b"\1"):
                raise DiagnosticError("Invalid bool")
            return bool(raw[0])
        if self.label in ("f32", "f64"):
            value = struct.unpack("<f" if self.size == 4 else "<d", raw)[0]
            return value if math.isfinite(value) else str(value)
        return int.from_bytes(raw, "little", signed=self.label.startswith("i"))


def check_path(path):
    if len(path) > 240 or (
        path and not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*|\.\d+|\[\d+\])*", path, re.ASCII)
    ):
        raise DiagnosticError("Use relative inline fields and fixed array indices only")


@dataclass(frozen=True)
class Static:
    key: str
    cell: Field
    field: Field
    used: Field | None

    def contains(self, address, n):
        return self.cell.start <= address and address + n <= self.cell.end and n > 0


class Image:
    """An immutable build. Only qualified, statically allocated DWARF objects can be read."""

    def __init__(self, path, board, profile=None):
        self.path = Path(path)
        self.board = board
        self.profile = profile or self.path.parent.name
        self.data = self.path.read_bytes()
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.elf = ELFFile(io.BytesIO(self.data))
        if (
            self.elf.elfclass != 32
            or not self.elf.little_endian
            or self.elf["e_machine"] != "EM_ARM"
            or self.elf["e_type"] != "ET_EXEC"
        ):
            raise DiagnosticError("Expected a 32-bit little-endian ARM firmware ELF")
        table = self.elf.get_section_by_name(".symtab")
        if not table or not self.elf.has_dwarf_info(strict=True):
            raise DiagnosticError("Build with DWARF and keep the full ELF")
        self.symbols = {}
        self.objects = {}
        for sym in table.iter_symbols():
            if sym["st_info"]["type"] != "STT_OBJECT":
                continue
            addr, n = sym["st_value"], sym["st_size"]
            self.symbols[sym.name] = (addr, n)
            if not 0x20000000 <= addr < addr + n <= 0x20020000:
                continue
            section = sym["st_shndx"]
            if not isinstance(section, int) or self.elf.get_section(section)["sh_flags"] & 3 != 3:
                continue
            key = sym.name.split(".llvm.")[0]
            self.objects.setdefault(addr, []).append((key, n))

    def symbol(self, suffix):
        matches = [
            pair for s, pair in self.symbols.items() if s.split(".llvm.")[0].endswith(suffix)
        ]
        if len(matches) != 1:
            raise DiagnosticError(f"Missing or ambiguous ELF symbol {suffix}")
        return matches[0]

    @cached_property
    def roots(self):
        # Direct DW_OP_addr only. Index candidate CUs without evaluating any expressions.
        dw = self.elf.get_dwarf_info()
        raw = self.elf.get_section_by_name(".debug_info").data()
        crate = self.path.stem.replace("-", "_")
        preferred = {
            p
            for p, syms in self.objects.items()
            if any(crate in k or not k.startswith("_") for k, _ in syms)
        }
        # When the binary was renamed, resolve the application globals by DWARF alone.
        if not any(crate in k for syms in self.objects.values() for k, _ in syms):
            preferred = set(self.objects)
        units = {}
        for hit in re.finditer(rb"\x05\x03..[\x00\x01]\x20", raw, re.DOTALL):
            addr = struct.unpack_from("<I", raw, hit.start() + 2)[0]
            if addr not in preferred:
                continue
            cu = dw.get_CU_containing(hit.start())
            units[cu.cu_offset] = (cu, hit.start())
        found = {}
        duplicates = set()
        for cu, stop in units.values():
            for die in cu.iter_DIEs():
                if die.offset > stop:
                    break
                if die.tag != "DW_TAG_variable" or "DW_AT_type" not in die.attributes:
                    continue
                loc = attr(die, "location")
                if not isinstance(loc, list) or len(loc) != 5 or loc[0] != 3:
                    continue
                addr = int.from_bytes(loc[1:], "little")
                if addr not in preferred:
                    continue
                key = name(die)
                if not re.fullmatch(r"[A-Za-z_]\w*", key, re.ASCII) or key == "_SEGGER_RTT":
                    continue
                try:
                    cell = Field(addr, typ(die))
                    if not any(
                        "defmt_rtt" not in k
                        and n == cell.size
                        and (k == key or k.endswith(f"{len(key)}{key}"))
                        for k, n in self.objects[addr]
                    ):
                        continue
                    if (
                        cell.die.tag in ("DW_TAG_pointer_type", "DW_TAG_reference_type")
                        or cell.label == "TaskPoolHolder"
                    ):
                        continue
                    body = cell.unwrap()
                    used = cell.child("used") if cell.label == "StaticCell" else None
                    root = Static(key, cell, body, used)
                    if not root.contains(body.start, body.size) or (
                        used and (used.size != 1 or not root.contains(used.start, 1))
                    ):
                        continue
                except (DiagnosticError, KeyError, StopIteration):
                    continue
                if key in found and found[key].cell.start != addr:
                    duplicates.add(key)
                found[key] = root
        return {k: found[k] for k in sorted(found.keys() - duplicates)}

    def resolve(self, path):
        check_path(path)
        tokens = re.findall(r"\w+", path, re.ASCII)
        root = self.roots.get(tokens.pop(0)) if tokens else None
        if not root:
            raise DiagnosticError(
                f"Use one of the static names in this build: {list(self.roots)[:30]}. Try search_symbols"
            )
        field = root.field
        for key in tokens:
            field = field.child(key).unwrap()
            if not root.contains(field.start, field.size):
                raise DiagnosticError("Field outside its static object")
        return root, field

    def locate(self, path):
        return self.resolve(path)[1]

    def describe(self, path):
        if not path:
            out = {"roots": {k: v.field.label or v.field.die.tag for k, v in self.roots.items()}}
            if not self.roots:
                out["note"] = (
                    "No eligible typed application statics in DTCM. Task pools and pointer targets are not inspected."
                )
            return out
        root, field = self.resolve(path)
        return {"root": root.key, "guarded": bool(field.guards), **field.describe()}

    @cached_property
    def index(self):
        # Store paths, not aliases. Arrays are represented by element zero only.
        queue = deque((k, root.field, 0) for k, root in self.roots.items())
        rows = []
        truncated = False
        while queue and len(rows) < 12000:
            path, field, depth = queue.popleft()
            try:
                check_path(path)
                tag = field.die.tag
                label = field.label or tag.removeprefix("DW_TAG_")
                kind = tag.removeprefix("DW_TAG_")
                if tag == "DW_TAG_array_type":
                    n = array_len(field.die)
                    label = f"[{name(typ(field.die))[:60]}; {n}]"
                    children = ["[0]"] if n else []
                else:
                    _, cases = variants(field.die)
                    children = ["." + k for k in (*field.keys(), *cases)]
                try:
                    field.spans()
                    readable = True
                except DiagnosticError:
                    readable = False
                rows.append(
                    {
                        "path": path,
                        "type": label[:100],
                        "kind": kind,
                        "readable": readable,
                        "guarded": bool(field.guards),
                    }
                )
                if depth >= 26 or len(path) > 225:
                    truncated |= bool(children)
                    continue
                for child in children:
                    if len(queue) + len(rows) >= 12000:
                        truncated = True
                        break
                    try:
                        nxt = field.child(child.strip(".[]")).unwrap()
                        if nxt.size > 0 and nxt.start >= field.start and nxt.end <= field.end:
                            queue.append((path + child, nxt, depth + 1))
                    except (DiagnosticError, KeyError, StopIteration):
                        continue
            except (DiagnosticError, KeyError, StopIteration):
                continue
        return rows, truncated or bool(queue)

    def search(self, query, limit=24, offset=0):
        if not 1 <= limit <= 80 or not 0 <= offset <= 12000 or not 1 <= len(query.strip()) <= 128:
            raise DiagnosticError("Use 1..128 search characters, limit 1..80, offset 0..12000")
        terms = query.lower().split()
        rows, partial = self.index

        def rank(row):
            path = row["path"].lower()
            leaf = path.rsplit(".", 1)[-1]
            what = leaf + " " + row["type"].lower()
            return (
                leaf != query.lower(),
                -sum(t in what for t in terms),
                not row["readable"],
                len(path),
                path,
            )

        hits = [
            row
            for row in rows
            if all(t in (row["path"] + " " + row["type"]).lower() for t in terms)
        ]
        hits.sort(key=rank)
        return {
            "matches": hits[offset : offset + limit],
            "total": len(hits),
            "index_truncated": partial,
            "next_offset": offset + limit if offset + limit < len(hits) else None,
            "note": "Search is local. Arrays show [0] as a template. Use describe_type for bounds and fields.",
        }
