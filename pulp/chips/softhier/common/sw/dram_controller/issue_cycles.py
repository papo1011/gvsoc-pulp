#!/usr/bin/env python3
"""Cycles the core spends issuing one DMA copy, for every point of main.cpp's swizzle and
rows tests, read from the compiled firmware.

Each copy is issued by a loop of main.cpp's issue functions (one symbol per template
instance). Its cost is the innermost loop around the copy's start instruction (dmcpyi):
the cluster core runs one instruction per cycle, plus MUL_STALL cycles per multiplication,
whose result the next instructions wait for, and at least DIV_STALL per division (its
latency depends on the operands). Of the two loops of a function with a precomputed-table
mode, the table loop is the one that loads from memory.

Usage: issue_cycles.py softhier.elf  (writes assets/data/issue_cycles.csv; needs the
RISC-V objdump and nm, or OBJDUMP and NM in the environment)
"""

import argparse
import csv
import os
from pathlib import Path
import re
import subprocess

import swizzle

HERE = Path(__file__).resolve().parent
DATA = HERE / "assets/data"
MUL_STALL = 4  # Snitch: a multiplication's result is ready 5 cycles after it issues
DIV_STALL = 5  # at least; up to 37 for a 32-bit quotient
CUSTOM1, DMCPYI = 0b0101011, 0b0000010  # opcode and funct7 of dmcpyi
FIELDS = ("test", "layout", "addresses", "row", "run", "instructions", "multiplies")
FIELDS += ("divisions", "cycles")


def tool(name):
    return os.environ.get(name.upper(), f"riscv32-unknown-elf-{name}")


def functions(elf):
    """{address: [(address, word, mnemonic, operands)]} of every function, and its names."""
    names = {}
    for line in subprocess.run([tool("nm"), elf], capture_output=True, text=True).stdout.split(
        "\n"
    ):
        parts = line.split()
        if len(parts) == 3 and parts[1] in "tT":
            names.setdefault(int(parts[0], 16), []).append(parts[2])
    code, current = {}, None
    dump = subprocess.run([tool("objdump"), "-d", elf], capture_output=True, text=True).stdout
    for line in dump.split("\n"):
        start = re.match(r"^([0-9a-f]+) <.+>:$", line)
        if start:
            current = code.setdefault(int(start.group(1), 16), [])
            continue
        insn = re.match(r"^\s*([0-9a-f]+):\s+([0-9a-f]{8})\s+(\S+)\s*(.*)$", line)
        if insn and current is not None:
            current.append((int(insn.group(1), 16), int(insn.group(2), 16), *insn.group(3, 4)))
    return code, names


def issue_loops(body):
    """(instructions, multiplies, divisions, loads) of the innermost loop around each
    copy start of a function."""
    branches = []
    for address, _, mnemonic, operands in body:
        target = re.search(r"([0-9a-f]+) <", operands)
        # Conditional only: a jump back can join the paths of a switch.
        if mnemonic.startswith("b") and target:
            if int(target.group(1), 16) < address:
                branches.append((int(target.group(1), 16), address))

    def counts(code, copies=1):
        if any(m in ("jal", "jalr") and "ra" in o for _, _, m, o in code):
            raise ValueError(f"A call in the issue code at {code[0][0]:#x}")
        return (
            round(len(code) / copies),
            round(sum(m.startswith("mul") for _, _, m, _ in code) / copies),
            round(sum(m.startswith(("div", "rem")) for _, _, m, _ in code) / copies),
            sum(m.startswith("l") and m[1:2] in "bhw" for _, _, m, _ in code),
        )

    loops, unrolled = [], 0
    for address, word, _, _ in body:
        if word & 0x7F != CUSTOM1 or word >> 25 != DMCPYI:
            continue
        around = [(b - t, t, b) for t, b in branches if t <= address <= b]
        if not around:
            unrolled += 1
            continue
        first, last = min(around)[1:]
        loops.append(counts([x for x in body if first <= x[0] <= last]))
    # A loop the compiler unrolled (a few tiles): the whole function per copy.
    if unrolled and not loops:
        loops.append(counts(body, unrolled))
    elif unrolled:
        raise ValueError(f"Copies both in and out of loops at {body[0][0]:#x}")
    return loops


def points(name):
    """The (test, layout, addresses, row, run) points of one issue function, or None."""
    m = re.match(r"_Z\d+(issue_\w+?)ILm(\d+)ELm(\d+)E", name) or re.match(
        r"_Z\d+(issue_rows)ILm(\d+)E()", name
    )
    if not m:
        return None
    kind, size = m.group(1), int(m.group(2))
    run = swizzle.RUNS[size]
    other = int(m.group(3)) if m.group(3) else 0
    if kind == "issue_rows":
        tile = [layout for layout in swizzle.ROW_LENGTHS if layout not in ("spread", "group")]
        return {"computed": [("swizzle", layout, 0, run) for layout in tile]}
    if kind == "issue_xor":
        layout = swizzle.LAYOUTS[other]
        return {a: [("swizzle", layout, 0, run)] for a in ("table", "computed")}
    if kind == "issue_tiledram":
        layout = swizzle.TILEDRAM[other]
        return {a: [("swizzle", layout, 0, run)] for a in ("table", "computed")}
    row = swizzle.ROW_SWEEP[other]
    if kind == "issue_spread_row":
        return {"computed": [("rows", "spread", row, run)]}
    if kind == "issue_padded_row":
        padded = [layout for layout in swizzle.ROW_LAYOUTS if layout != "spread"]
        return {"computed": [("rows", layout, row, run) for layout in padded]}
    return None


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("elf", type=Path)
    args = parser.parse_args()
    code, names = functions(args.elf)
    rows = {}
    for address, body in code.items():
        for name in names.get(address, []):
            modes = points(name)
            if not modes:
                continue
            loops = sorted(issue_loops(body), key=lambda loop: -loop[3])
            # One mode, several loops (the compiler split the layouts): the slowest.
            if len(modes) == 1:
                loops = [max(loops, key=lambda loop: loop[0] + MUL_STALL * loop[1])]
            if len(loops) != len(modes):
                raise ValueError(f"{name}: {len(loops)} issue loops for {len(modes)} modes")
            # A table loop loads its addresses; a computed one does not.
            if len(loops) == 2 and not (loops[0][3] and not loops[1][3]):
                raise ValueError(f"{name}: cannot tell the table loop from the computed one")
            ordered = sorted(modes, key=lambda mode: mode != "table")
            for mode, (count, muls, divs, _) in zip(ordered, loops):
                cycles = count + MUL_STALL * muls + DIV_STALL * divs
                for test, layout, row, run in modes[mode]:
                    rows[test, layout, mode, row, run] = (count, muls, divs, cycles)
    with (DATA / "issue_cycles.csv").open("w", newline="") as sink:
        out = csv.writer(sink)
        out.writerow(FIELDS)
        for key in sorted(rows):
            out.writerow((*key, *rows[key]))
    print(f"{len(rows)} points written")


if __name__ == "__main__":
    main()
