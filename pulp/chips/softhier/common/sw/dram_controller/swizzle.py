#!/usr/bin/env python3
"""Tile layouts of the swizzle and rows tests (main.cpp), and TileDRAM's layout selection.

TileDRAM (Xu et al., arXiv 2610.23767) keeps the address mapping fixed and stores each
tile with a GF(2)-linear map of its coordinates, chosen for the order in which the tile
is read. This file implements its selection (Sec. 4.3 and App. A.4 to A.7) for the
tiles of the swizzle test under the HBM4 mapping am_hbm4_emu_16Gb_pc_brc:

  coordinates  one tile, 128 lines of 32 B requests: r = (line, unit), n = 7 + log2 of
               the requests per line bits, in the order the DMA issues them
  widths       b bank (row-buffer domain) label bits, c column bits (32 B requests in
               a 1 KiB DRAM row), n - b - c row bits: b = 6 (all 64 banks) and
               c = min(5, n - 6), the widths that win the ranking below
  candidates   W_D, the bank label: every choice of b of the n coordinate bits, and every
               such choice with one more coordinate bit XORed into one label bit
  kernel       for each W_D, the c-dimensional row-reuse kernel K of ker(W_D) that
               captures the most differences between consecutive requests to the same
               bank, built greedily (the paper's greedy route)
  completion   W_R: row bits whose joint kernel with W_D is K; W_C: c more bits that
               make the map invertible
  ranking      fewest row conflicts, then most banks, then fewest nonzero terms

The label bits go to the address bits of their field in order (column 5, 9 to 12; bank
6, 7, 8, 13, 16, 17; row 14, 15), and the tiles of a 256 KiB sample take the address bits
left over, lowest first: the tile index plays the role of TileDRAM's tile placement.

Many layouts tie on all three criteria, and TileDRAM keeps the first one it enumerates.
--header ranks the tie with model.py and writes tile_layouts.h for main.cpp: per line
size, TileDRAM's pick and the best and worst layouts of its tie by predicted bandwidth,
counting the cost of issuing their DMA copies with the addresses computed.

The rows test reads the same tiles from matrices with other row lengths. For each
row length and line size, --header also picks the padding model.py predicts fastest
with 64 requests (multiples of 64 B, at most 1/8 of the row and 16 KiB; the smallest
if several tie), and how many lines each spread copy can read at one stride.
"""

import argparse
import itertools
import re
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
REGION = 4 << 20
UNIT = 32
UNIT_BIT = 5
LINES = 128
SAMPLE_BYTES = 256 * 1024
SAMPLE_BITS = 13  # 32 B requests in a sample
RUNS = (64, 128, 256, 512, 1024, 2048)
# Address bits of each field inside a 256 KiB block, in label order.
COLUMN, BANK, ROW = (5, 9, 10, 11, 12), (6, 7, 8, 13, 16, 17), (14, 15)
# Row length of the layouts that keep the matrix rows (0: packed).
ROW_LENGTHS = {
    "packed": 0,
    "row_major": 1 << 18,
    "pad_64": (1 << 18) + 64,
    "pad_8k_64": (1 << 18) + 8192 + 64,
    "lm_head": 256512,
    "spread": 1 << 18,
    "group": 1 << 18,
}
TILEDRAM = ("tiledram", "tiledram_best", "tiledram_worst")
LAYOUTS = (*ROW_LENGTHS, *TILEDRAM)
LINE_BIT = 18  # the line index starts here in a 256 KiB row
# Address bits the line bits 18, 19, ... are XORed into (spread) or swapped with
# (group): those a line of the given size leaves free, in this order.
SPREAD_TARGETS = (16, 17, 13, 8, 7, 6)
GROUP_TARGETS = (9, 10, 11, 12)


def log2(n):
    return n.bit_length() - 1


def tiles(run):
    return SAMPLE_BYTES // (LINES * run)


def swizzle_targets(layout, run):
    targets = {"spread": SPREAD_TARGETS, "group": GROUP_TARGETS}.get(layout, ())
    return tuple(t for t in targets if t >= log2(run))


def line_offset(layout, run, tile, line):
    """Byte offset of a line of the layouts that keep the matrix rows."""
    if layout == "packed":
        return (tile * LINES + line) * run
    offset = line * ROW_LENGTHS[layout] + tile * run
    for source, target in enumerate(swizzle_targets(layout, run), LINE_BIT):
        if layout == "spread":
            offset ^= (offset >> source & 1) << target
        elif (offset >> source ^ offset >> target) & 1:
            offset ^= 1 << source | 1 << target
    return offset


def address(layout, run, sample, request, permutation=None):
    """HBM offset of request r = (tile, line, unit) of a sample, in issue order."""
    if layout in TILEDRAM:
        block = sample * SAMPLE_BYTES
        return REGION + block + sum(1 << p for j, p in enumerate(permutation) if request >> j & 1)
    units = run // UNIT
    tile, line, unit = request // (LINES * units), request // units % LINES, request % units
    return REGION + line_offset(layout, run, sample * tiles(run) + tile, line) + unit * UNIT


def lines(layout, run, sample=0, permutation=None):
    """The sample as DMA lines (address, bytes): contiguous requests merged."""
    out = []
    for request in range(1 << SAMPLE_BITS):
        start = address(layout, run, sample, request, permutation)
        if out and out[-1][0] + out[-1][1] == start:
            out[-1] = (out[-1][0], out[-1][1] + UNIT)
        else:
            out.append((start, UNIT))
    return out


# Rows test: row lengths in bytes (BF16: 4096, 11008, 14336, 32768, 131072 and 128256
# values), fixed paddings (used up to 1/8 of the row), and the model's padding search.
ROW_SWEEP = (8192, 22016, 28672, 65536, 262144, 256512)
FIXED_PADS = (64, 512, 2112, 8256)
MAX_PAD = 16384
PAD_STEP = 64
ROW_LAYOUTS = ("row_major", *(f"pad_{p}" for p in FIXED_PADS), "pad_model", "spread")


def row_spread_targets(row, run):
    """Spread inside a row: the line bits are XORed into the bank bits of the column
    offset that a line leaves free and that keep the column inside the row."""
    return tuple(t for t in SPREAD_TARGETS if t >= log2(run) and row % (2 << t) == 0)


def row_line_offset(layout, row, pad, run, sample, tile, line):
    """Offset of a line of the rows test. Each sample reads 2 KiB of columns, side by
    side along the row while they fit, then on the next 128 lines."""
    blocks = row // (SAMPLE_BYTES // LINES)
    line += sample // blocks * LINES
    column = sample % blocks * (SAMPLE_BYTES // LINES) + tile * run
    if layout != "spread":
        return line * (row + pad) + column
    for i, target in enumerate(row_spread_targets(row, run)):
        column ^= (line >> i & 1) << target
    return line * row + column


def spread_lines(row, run, samples=5):
    """Lines per spread copy: the most of 4, 2, 1 that every copy reads at one stride."""
    if not row_spread_targets(row, run):
        return 0
    for count in (4, 2, 1):
        good = True
        for sample, tile, line in itertools.product(
            range(samples), range(tiles(run)), range(0, LINES, count)
        ):
            offsets = [
                row_line_offset("spread", row, 0, run, sample, tile, line + i) for i in range(count)
            ]
            step = offsets[-1] - offsets[0] if count == 1 else offsets[1] - offsets[0]
            good &= all(offsets[i] - offsets[0] == i * step for i in range(count)) and (
                count == 1 or step > 0
            )
        if good:
            return count
    return 1


def row_layouts(row, run, model_pad):
    """(layout, pad) of the rows test for one row length and line size."""
    out = [("row_major", 0)]
    out += [(f"pad_{p}", p) for p in FIXED_PADS if p <= row // 8]
    out.append(("pad_model", model_pad))
    if row_spread_targets(row, run):
        out.append(("spread", 0))
    return out


def row_lines(layout, row, pad, run, sample=0):
    """The sample as DMA lines (address, bytes), in the order they are read."""
    return [
        (REGION + row_line_offset(layout, row, pad, run, sample, tile, line), run)
        for tile in range(tiles(run))
        for line in range(LINES)
    ]


def best_pad(row, run):
    import model

    pads = range(0, min(row // 8, MAX_PAD) + 1, PAD_STEP)
    scores = [
        (model.predict([row_lines("pad", row, pad, run)], 64, False)[0], -pad) for pad in pads
    ]
    bandwidth, pad = max(scores)
    return -pad, bandwidth


# TileDRAM's selection. A GF(2) matrix is a list of rows, each row a bit mask.


def parity(values):
    for shift in (16, 8, 4, 2, 1):
        values = values ^ (values >> shift)
    return values & 1


def labels(rows, values):
    out = values * 0
    for i, row in enumerate(rows):
        out |= parity(values & row) << i
    return out


def span(vectors):
    out = {0}
    for v in vectors:
        out |= {x ^ v for x in out}
    return out


def orthogonal(vectors, n):
    """All x of F2^n with x . v = 0 for every v."""
    return [x for x in range(1 << n) if all(bin(x & v).count("1") % 2 == 0 for v in vectors)]


def basis(vectors):
    out, seen = [], {0}
    for v in vectors:
        if v not in seen:
            out.append(v)
            seen |= {x ^ v for x in seen}
    return out


def in_kernel(vector, rows):
    return all(bin(vector & row).count("1") % 2 == 0 for row in rows)


def kernel(weights, domain, n, c):
    """Greedy route: grow K inside ker(W_D) one generator at a time, each time adding
    the difference that makes K capture the most weight; complete with any vector of
    ker(W_D) once the differences run out."""
    support = [d for d in weights if in_kernel(d, domain)]  # same bank: always true
    space, generators = {0}, []
    for _ in range(c):
        best, gain = None, -1
        for v in support:
            if v not in space:
                captured = sum(weights.get(x ^ v, 0) for x in space)
                if captured > gain:
                    best, gain = v, captured
        if best is None:
            best = next(v for v in range(1, 1 << n) if in_kernel(v, domain) and v not in space)
        generators.append(best)
        space |= {x ^ best for x in space}
    return space, generators


def evaluate(domain, n, c):
    """Row-state transition in issue order (Eq. 3): conflicts, banks used, K."""
    import numpy as np

    requests = np.arange(1 << n, dtype=np.int64)
    domains = labels(domain, requests)
    order = np.argsort(domains, kind="stable")
    same = domains[order][1:] == domains[order][:-1]
    differences = (requests[order][1:] ^ requests[order][:-1])[same]
    values, counts = np.unique(differences, return_counts=True)
    weights = dict(zip(values.tolist(), counts.tolist()))
    space, generators = kernel(weights, domain, n, c)
    banks = len(np.unique(domains))
    hits = sum(weights.get(x, 0) for x in space)
    return (1 << n) - banks - hits, banks, generators


def complete(domain, generators, n):
    """W_R with ker([W_D; W_R]) = K, then W_C: unit vectors that make the map invertible."""
    complement = orthogonal(generators, n)
    rows = basis(domain + complement)[len(domain) :]
    column = []
    for j in range(n):
        if len(basis(domain + rows + column + [1 << j])) > len(domain + rows + column):
            column.append(1 << j)
    return column, rows


def candidates(n, b):
    for chosen in itertools.combinations(range(n), b):
        yield [1 << j for j in chosen]
    for chosen in itertools.combinations(range(n), b):
        for row, extra in itertools.product(range(b), sorted(set(range(n)) - set(chosen))):
            domain = [1 << j for j in chosen]
            domain[row] |= 1 << extra
            yield domain


def select(run):
    """TileDRAM's ranking of one tile's candidates: the tied best, in enumeration order.
    The completion, needed only for the last criterion, is built for the candidates
    tied on the first two."""
    n = 7 + log2(run // UNIT)
    b, c = 6, min(5, n - 6)
    scored = [(evaluate(domain, n, c), domain) for domain in candidates(n, b)]
    first = min((conflicts, -banks) for (conflicts, banks, _), _ in scored)
    ranked = []
    for (conflicts, banks, generators), domain in scored:
        if (conflicts, -banks) == first:
            column, rows = complete(domain, generators, n)
            nonzero = sum(bin(v).count("1") for v in column + domain + rows)
            ranked.append(((conflicts, -banks, nonzero), len(ranked), (column, domain, rows)))
    best = min(score for score, _, _ in ranked)
    ties = [layout for score, _, layout in sorted(ranked) if score == best]
    return best, len(scored), ties


def permutation(run, layout):
    """Address bit of each bit of a sample's request index (tile, line, unit), for a
    bit-selection layout: the label bits go to their fields, the tile bits to the
    address bits left over."""
    column, domain, rows = layout
    n = 7 + log2(run // UNIT)
    target = {}
    for field, bits in ((column, COLUMN), (domain, BANK), (rows, ROW)):
        for vector, bit in zip(field, bits):
            assert bin(vector).count("1") == 1, "only bit-selection layouts are emitted"
            target[log2(vector)] = bit
    left = sorted(set(range(5, 5 + SAMPLE_BITS)) - set(target.values()))
    target.update(zip(range(n, SAMPLE_BITS), left))
    return tuple(target[j] for j in range(SAMPLE_BITS))


def read_header():
    """TileDRAM permutations {(run, layout): bits} and the rows test's
    {(row, run): (model pad, lines per spread copy)}, from tile_layouts.h."""
    text = re.sub(r"//.*", "", (HERE / "tile_layouts.h").read_text())

    def table(name):
        part = text[text.index(name) :]
        return [int(v) for v in re.findall(r"\d+", part[part.index("=") : part.index(";")])]

    bits = table("TILEDRAM_PERMUTATIONS")
    pads, lines_ = table("MODEL_PADS"), table("SPREAD_LINES")
    assert len(bits) == len(RUNS) * len(TILEDRAM) * SAMPLE_BITS, "unexpected tile_layouts.h"
    assert len(pads) == len(lines_) == len(ROW_SWEEP) * len(RUNS), "unexpected tile_layouts.h"
    permutation_of = {}
    for i, (run, layout) in enumerate(itertools.product(RUNS, TILEDRAM)):
        permutation_of[run, layout] = tuple(bits[i * SAMPLE_BITS : (i + 1) * SAMPLE_BITS])
    rows = {key: (pads[i], lines_[i]) for i, key in enumerate(itertools.product(ROW_SWEEP, RUNS))}
    return permutation_of, rows


def permutations():
    return read_header()[0]


# Cycles main.cpp's issue_tiledram loop takes per copy with the addresses computed: one
# shift, mask and OR per group of consecutive bits (issue_cycles.csv: 25 to 37).
ISSUE_BASE, ISSUE_PER_GROUP = 16, 3
MAX_CHUNK_BITS = 11  # main.cpp: contiguous parts of a copy up to 64 KiB


def tiledram_copies(permutation):
    """(copies per sample, groups of consecutive bits the address arithmetic moves) of
    a TileDRAM layout, as main.cpp's copies() splits it: each copy reads a contiguous
    chunk (the lowest request bits on address bits 5, 6, ...) repeated at one stride."""
    chunk = 0
    while chunk < MAX_CHUNK_BITS and permutation[chunk] == UNIT_BIT + chunk:
        chunk += 1
    stride, repeat = permutation[chunk], 1
    while chunk + repeat < SAMPLE_BITS and permutation[chunk + repeat] == stride + repeat:
        repeat += 1
    low = chunk + repeat
    groups = sum(
        1 for j in range(low, SAMPLE_BITS) if j == low or permutation[j] != permutation[j - 1] + 1
    )
    return 1 << (SAMPLE_BITS - low), groups


def tiledram_issue(permutation):
    """GB/s the core can issue a TileDRAM layout's copies at, addresses computed."""
    import model

    copies, groups = tiledram_copies(permutation)
    return model.issue(SAMPLE_BYTES / copies, ISSUE_BASE + ISSUE_PER_GROUP * groups)


def header():
    sys.path.insert(0, str(HERE))
    import model

    picks_of = []
    for run in RUNS:
        score, count, ties = select(run)
        bit_selections = [t for t in ties if all(bin(v).count("1") == 1 for v in t[1])]
        predicted = []
        for layout in bit_selections:
            p = permutation(run, layout)
            bound = tiledram_issue(p)
            streams = [lines("tiledram", run, 0, p)]
            predicted.append((model.predict(streams, 64, False, bound)[0], p))
        picks = (
            predicted[0],
            max(predicted, key=lambda x: x[0]),
            min(predicted, key=lambda x: x[0]),
        )
        low, high = min(x[0] for x in predicted), max(x[0] for x in predicted)
        print(
            f"{run:5} B lines: {count} candidates, best (conflicts, -banks, nonzero) = "
            f"{score}, {len(ties)} tied; model with 64 requests: {low:.1f} to {high:.1f} GB/s"
        )
        picks_of.append((run, len(ties), picks))
    pads, spreads = [], []
    for row in ROW_SWEEP:
        pads.append([best_pad(row, run) for run in RUNS])
        spreads.append([spread_lines(row, run) for run in RUNS])
        print(
            f"{row:7} B rows: model padding {[p for p, _ in pads[-1]]}, spread lines {spreads[-1]}"
        )
    text = [
        "// Generated by swizzle.py --header: do not edit.",
        "#pragma once",
        "#include <stdint.h>",
        "",
        "// TileDRAM layouts of the swizzle test, per line size: TileDRAM's pick (the first",
        "// of its tied best), and the best and worst of the tie by model.py with 64 requests",
        "// and the cost of issuing the copies with the addresses computed.",
        "// Entry j is the address bit (5 to 17 of a 256 KiB block) of bit j of a sample's",
        "// request index r = (tile, line, unit), in the order the DMA issues the requests.",
        f"static constexpr uint32_t TILEDRAM_BITS = {SAMPLE_BITS};",
        f"static constexpr uint8_t TILEDRAM_PERMUTATIONS[{len(RUNS)}][3][TILEDRAM_BITS] = {{",
    ]
    for run, tied, picks in picks_of:
        values = ", ".join(f"{x[0]:.1f}" for x in picks)
        text.append(f"    // {run} B lines, {tied} tied: {values}")
        entries = ["{" + ", ".join(map(str, p)) + "}" for _, p in picks]
        text.append(f"    {{{entries[0]},")
        text.append(f"     {entries[1]},")
        text.append(f"     {entries[2]}}},")
    text += [
        "};",
        "",
        "// Rows test, per row length and line size (64 B to 2 KiB): the padding model.py",
        "// predicts fastest with 64 requests, and the lines per spread copy (0: no spread).",
        f"static constexpr uint32_t SWEEP_ROWS[] = {{{', '.join(map(str, ROW_SWEEP))}}};",
        f"static constexpr uint32_t MODEL_PADS[{len(ROW_SWEEP)}][{len(RUNS)}] = {{",
    ]
    for row, entry in zip(ROW_SWEEP, pads):
        text += [f"    // {row} B rows", f"    {{{', '.join(str(p) for p, _ in entry)}}},"]
    text += ["};", f"static constexpr uint32_t SPREAD_LINES[{len(ROW_SWEEP)}][{len(RUNS)}] = {{"]
    for row, entry in zip(ROW_SWEEP, spreads):
        text += [f"    // {row} B rows", f"    {{{', '.join(map(str, entry))}}},"]
    text.append("};")
    (HERE / "tile_layouts.h").write_text("\n".join(text) + "\n")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--header", action="store_true", help="write tile_layouts.h")
    if parser.parse_args().header:
        header()
        return
    for run in RUNS:
        score, count, ties = select(run)
        print(f"{run:5} B lines: {count} candidates, best {score}, {len(ties)} tied")


if __name__ == "__main__":
    main()
