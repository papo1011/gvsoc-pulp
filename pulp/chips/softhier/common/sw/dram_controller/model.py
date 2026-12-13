#!/usr/bin/env python3
"""Bandwidth bound of DMA reads from one HBM channel, from the address mapping, the DRAM
timings and the requests the memory controller can see at a time.

The controller only overlaps the row openings of the banks it has requests for. With
W requests of 32 B in its queue, over the next requests of the stream:

  per ACT   bytes read per row opening, counting the rows the banks already have open:
            FR-FCFS serves all requests of an open row in the queue first, FIFO serves
            each bank in arrival order
  banks     distinct banks with requests (K), pseudo-channels with requests (P), and
            bank groups per pseudo-channel (G: one read per tCCD_L in each group)
  bound     min(bus, K * per ACT / cycle, P * 4 * per ACT / tFAW, W * 32 B / t, issue)

  bus       per pseudo-channel min(32 GB/s, G * 32 B / tCCD_L); 32 GB/s in total for
            lines under 64 B, which the iDMA issues one 32 B line per cycle
  cycle     time a bank holds a row: open it (tRCD), read it, wait tRTP and close it
            (tRP), at least tRC. Its reads come T_READ apart: the other banks' reads
            share the data bus
  t         time a request holds its queue entry: T_HIT if its row is open when it
            arrives, T_MISS if the row must be opened (Little's law)
  issue     bytes per copy / time the core takes to issue one copy: the cycles of the
            firmware loop that issues the copies (issue_cycles.py), at F_CORE. The
            core and the DMA overlap, so the slower of the two sets the bandwidth

W is the smallest of the controller's queue, the 512 requests DRAMSys accepts and the
64 lines each cluster's network interface keeps in flight. A queue smaller than that
sees about SPAN * W requests of the stream, because requests to idle banks leave it
while others wait. Several clusters' requests are interleaved 64 B (one NoC flit) at a
time. SPAN, T_HIT and T_MISS are fitted on the layout and matmul sweeps with 16 and 64
requests (--fit); the other runs check the model. T_READ is measured in a DRAMSys trace of the 64-request runs: reads
of one open row come 3.9 ns apart (median, 8 reads per opening).

Without arguments it predicts every point of assets/data/ into assets/data/model.csv,
with the issue cycles of assets/data/issue_cycles.csv.
"""

import argparse
import csv
import itertools
import math
from pathlib import Path

import swizzle

HERE = Path(__file__).resolve().parent
DATA = HERE / "assets/data"

# HBM4-emulation-4000.json (tCK = 0.25 ns) and am_hbm4_emu_16Gb_pc_brc.json.
PC_PEAK = 32.0  # GB/s per pseudo-channel: one 32 B burst per ns (tCCD_S)
TRC, TFAW, TCCD_L = 45.0, 15.0, 2.5  # ns
TRCD, TRTP, TRP = 19.5, 6.0, 16.5  # ns
T_READ = 4.0  # ns between two reads of the same open row (measured)
REQUEST = 32  # bytes per DRAMSys request
ARBITER = 512  # requests DRAMSys accepts at a time (MaxActiveTransactions)
NOC_LINES = 64  # lines (bursts) one cluster keeps in flight (noc_outstanding)
BANK_BITS = (6, 7, 8, 13, 16, 17)  # pseudo-channel, bank group (3 bits), bank (2 bits)
# Fitted on the window16 and shared64 sweeps of one cluster.
SPAN, T_HIT, T_MISS = 1.25, 8.0, 36.0
QUEUES = {"frfcfs": None, "fifo": None, "window16": 16, "shared64": 64}
F_CORE = 1.0  # GHz: the cluster core issues one instruction per ns

MIB = 1 << 20
REGION = 4 * MIB


def bank(address):
    return sum(((address >> bit) & 1) << i for i, bit in enumerate(BANK_BITS))


def row(address):
    return (address >> 14) & 3 | (address >> 18) << 2


def requests(streams):
    """Requests in arrival order: each stream's lines split into 32 B requests, the
    streams interleaved 64 B at a time."""
    pieces = []
    for lines in streams:
        addresses = [base + offset for base, size in lines for offset in range(0, size, REQUEST)]
        pieces.append([addresses[i : i + 2] for i in range(0, len(addresses), 2)])
    merged = []
    for turn in range(max(len(p) for p in pieces)):
        for p in pieces:
            if turn < len(p):
                merged.extend(p[turn])
    return merged


def analyze(streams, queue=None, fifo=False, spans=(SPAN,)):
    """What the bounds need: the window, row openings, the share of requests that wait
    for an opening, and per span the banks, pseudo-channels and column bandwidth seen."""
    stream = requests(streams)
    in_flight = sum(NOC_LINES * max(size for _, size in lines) // REQUEST for lines in streams)
    window = min(queue or ARBITER, ARBITER, in_flight)
    open_rows, acts, misses = {}, 0, 0
    for first in range(0, len(stream), window):
        rows = {}
        for address in stream[first : first + window]:
            rows.setdefault(bank(address), []).append(row(address))
        for b, seen in rows.items():
            if fifo:
                for r in seen:
                    new = open_rows.get(b) != r
                    acts += new
                    misses += new
                    open_rows[b] = r
            else:
                opened = set(seen) - {open_rows.get(b)}
                acts += len(opened)
                misses += sum(r in opened for r in seen)
                open_rows[b] = seen[-1]
    queue_limited = queue is not None and queue < min(ARBITER, in_flight)
    seen = {}
    for span in spans:
        view = int(window * span) if queue_limited else window
        banks, channels, column = [], [], []
        for first in range(0, max(1, len(stream) - view + 1), max(1, view // 4)):
            used = {bank(a) for a in stream[first : first + view]}
            banks.append(len(used))
            channels.append(len({b & 1 for b in used}))
            column.append(
                sum(
                    min(PC_PEAK, len({b >> 1 & 7 for b in used if b & 1 == pc}) * REQUEST / TCCD_L)
                    for pc in (0, 1)
                )
            )
        seen[span] = tuple(sum(v) / len(v) for v in (banks, channels, column))
    smallest_line = min(size for lines in streams for _, size in lines)
    return {
        "window": window,
        "acts": acts,
        "miss_share": misses / len(stream),
        "per_act": len(stream) * REQUEST / max(acts, 1),
        "seen": seen,
        "bus": PC_PEAK if smallest_line < 64 else 2 * PC_PEAK,
    }


def bank_cycle(per_act):
    """ns a bank spends on one row opening that serves per_act bytes."""
    return max(TRC, TRCD + (per_act / REQUEST - 1) * T_READ + TRTP + TRP)


def bounds(a, span=SPAN, t_hit=T_HIT, t_miss=T_MISS):
    banks, channels, column = a["seen"][span]
    return {
        "bus": min(a["bus"], column),
        "bank": banks * a["per_act"] / bank_cycle(a["per_act"]),
        "tFAW": channels * 4 * a["per_act"] / TFAW,
        "queue": a["window"] * REQUEST / (t_hit + a["miss_share"] * (t_miss - t_hit)),
    }


def issue(copy_bytes, cycles):
    """GB/s the core can issue: copies of copy_bytes, one every `cycles` cycles."""
    return copy_bytes * F_CORE / cycles


def predict(streams, queue=None, fifo=False, issue_bound=None):
    """(GB/s, the bound that sets it, row openings) of reading `streams` once; with
    issue_bound, the GB/s the core can issue copies at."""
    a = analyze(streams, queue, fifo)
    b = bounds(a)
    if issue_bound:
        b["issue"] = issue_bound
    limit = min(b, key=b.get)
    return b[limit], limit, a["acts"]


# The first sample of each point, as each sweep's firmware reads it.
def matmul_lines(run, stride):
    stride = stride or run
    lines = 32 * 1024 // run
    height = 48 * MIB // stride // lines * lines
    return [(REGION + g % height * stride + g // height * run, run) for g in range(8 * lines)]


def row_length_lines(run, stride):
    stride = stride or run
    rows = 48 * MIB // stride
    lines = min(rows, 256)
    height = rows // lines * lines
    return [(REGION + g % height * stride + g // height * run, run) for g in range(8 * lines)]


def partitioned(count, cluster, line):
    walked = 0 if count >= 8 else (8 // count).bit_length() - 1
    chunk = line // 16
    bank_set = (cluster % 8) << walked | chunk & ((1 << walked) - 1)
    row_index = chunk >> walked
    return (
        REGION
        + cluster // 8 * 2 * MIB
        + (
            (line % 16) * 512
            | (bank_set & 1) << 13
            | (bank_set >> 1) << 16
            | (row_index & 3) << 14
            | (row_index >> 2) << 18
        )
    )


def cluster_lines(layout, count):
    lines = 256 * 1024 // 512 // count
    if layout == "row_major":
        return [[(REGION + g * 8192 + c * 512, 512) for g in range(lines)] for c in range(count)]
    if layout == "partitioned":
        return [[(partitioned(count, c, g), 512) for g in range(lines)] for c in range(count)]
    skew = [
        (c & 1) << 13 | (c >> 1 & 3) << 16 if layout == "staggered" else 0 for c in range(count)
    ]
    return [
        [(REGION + c * 2 * MIB + skew[c] + g * 512, 512) for g in range(lines)]
        for c in range(count)
    ]


def read(name):
    if not (DATA / name).exists():
        return []
    with (DATA / name).open() as source:
        return list(csv.DictReader(source))


def points():
    """(controller, test, size, stride, streams, measured GB/s, measured row openings,
    issue GB/s or None). The issue bound needs the firmware's loop, known for the
    swizzle and rows tests; the sweeps issue few large copies. The two-array test is
    left out: its issue loop (in the layout sweep's firmware) divides, whose latency
    depends on the operands; it caps one cluster at about 24 GB/s."""
    cycles = {
        (r["test"], r["layout"], r["addresses"], int(r["row"]), int(r["run"])): int(r["cycles"])
        for r in read("issue_cycles.csv")
    }

    def issued(test, r, row=0):
        key = test, r["layout"], r["addresses"] if test == "swizzle" else "computed", row
        c = cycles.get((*key, int(r["run"])))
        return issue(swizzle.SAMPLE_BYTES / int(r["copies"]), c) if c else None

    acts = {
        (r["controller"], r["app"], r["run"], r["stride"]): float(r["activates_per_sample"])
        for r in read("activations.csv")
    }
    for r in read("bandwidth.csv"):
        if r["controller"] not in QUEUES or r["test"] == "operand_distance":
            continue
        run, stride = int(r["run"]), int(r["stride"])
        lines = matmul_lines if r["app"] == "matmul" else row_length_lines
        # Packed points are logged with stride = run.
        streams = [lines(run, 0 if stride == run else stride)]
        measured = float(r["median_GB_per_s"])
        key = r["controller"], r["app"], r["run"], r["stride"]
        yield (r["controller"], r["test"], run, stride, streams, measured, acts[key], None)
    for r in read("clusters.csv"):
        if r["controller"] not in QUEUES:
            continue
        streams = cluster_lines(r["layout"], int(r["clusters"]))
        measured, opened = float(r["median_GB_per_s"]), float(r["activates_per_sample"])
        yield (
            r["controller"],
            f"clusters_{r['layout']}",
            int(r["clusters"]),
            "",
            streams,
            measured,
            opened,
            None,
        )
    layouts = swizzle.permutations()
    for r in read("swizzle.csv"):
        if r["controller"] not in QUEUES:
            continue
        run, measured, opened = int(r["run"]), float(r["median_GB_per_s"]), float(r["activates"])
        streams = [swizzle.lines(r["layout"], run, 0, layouts.get((run, r["layout"])))]
        test = f"swizzle_{r['layout']}_{r['addresses']}"
        yield (
            r["controller"],
            test,
            run,
            r["row_length"],
            streams,
            measured,
            opened,
            issued("swizzle", r),
        )
    for r in read("rows.csv"):
        if r["controller"] not in QUEUES:
            continue
        run, row, pad = int(r["run"]), int(r["row"]), int(r["pad"])
        streams = [swizzle.row_lines(r["layout"], row, pad, run)]
        measured, opened = float(r["median_GB_per_s"]), float(r["activates"])
        test = f"rows_{r['layout']}"
        bound = issued("rows", r, row)
        yield (r["controller"], test, run, row + pad, streams, measured, opened, bound)


def fit():
    """Grid search of SPAN, T_HIT and T_MISS on the sweeps with a small queue."""
    spans = (1, 1.25, 1.5, 2, 3)
    cases = [
        (analyze(streams, QUEUES[controller], spans=spans), measured)
        for controller, test, _, _, streams, measured, _, _ in points()
        if controller in ("window16", "shared64")
        and not test.startswith(("clusters", "swizzle", "rows"))
    ]
    grid = itertools.product(
        spans, [x / 2 for x in range(10, 25)], [x / 2 for x in range(40, 101, 2)]
    )
    errors = []
    for span, t_hit, t_miss in grid:
        logs = [math.log(m / min(bounds(a, span, t_hit, t_miss).values())) for a, m in cases]
        errors.append((math.sqrt(sum(x * x for x in logs) / len(logs)), span, t_hit, t_miss))
    rms, span, t_hit, t_miss = min(errors)
    print(f"SPAN = {span}, T_HIT = {t_hit}, T_MISS = {t_miss}: rms log error {rms:.3f}")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--fit", action="store_true", help="refit SPAN, T_HIT and T_MISS")
    if parser.parse_args().fit:
        fit()
        return
    rows = []
    for controller, test, size, stride, streams, measured, opened, issued in points():
        bound, limit, acts = predict(
            streams, QUEUES[controller], fifo=controller == "fifo", issue_bound=issued
        )
        rows.append(
            (controller, test, size, stride, measured, round(bound, 2), limit, opened, acts)
        )
    with (DATA / "model.csv").open("w", newline="") as sink:
        out = csv.writer(sink)
        out.writerow(
            ("controller", "test", "run_or_clusters", "stride", "measured_GB_per_s")
            + ("predicted_GB_per_s", "bound", "measured_activates", "predicted_activates")
        )
        out.writerows(rows)

    def group(test):
        return test.split("_")[0] if test.startswith(("clusters", "swizzle", "rows")) else ""

    for controller, kind in itertools.product(QUEUES, ("", "clusters", "swizzle", "rows")):
        ratios = [r[4] / r[5] for r in rows if r[0] == controller and group(r[1]) == kind]
        if ratios:
            close = sum(abs(x - 1) <= 0.15 for x in ratios)
            print(f"{controller + ' ' + kind:18} {close:3} of {len(ratios):3} points within 15%")


if __name__ == "__main__":
    main()
