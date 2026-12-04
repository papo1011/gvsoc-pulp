#!/usr/bin/env python3
"""Summarize the prefill sweep: one row per (tile shape, A row length) point.

compute_us, dma_us and overlap_us are the medians of the three runs of a point:
RedMulE alone, the loads and stores alone, and both double-buffered.
predicted_us is the longer of compute and dma; overlap_vs_predicted should be
close to 1. slowdown_vs_packed compares overlap with the packed A of the same
tile shape.
"""

import argparse
import csv
from pathlib import Path
import re
import sys
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dram_common.analysis import require_success

NAME = "SoftHier DRAM prefill"
PREFIX = "[dram-prefill]"
MODES = ("compute", "dma", "overlap")
TK = 128
STEPS = 8
TILES = 2
SAMPLES = 3
SHAPES = ((128, 512), (128, 256), (32, 256))
ROWS = (0, 8192, 262144, 270400)
REDMULE_MACS_PER_NS = 32 * 32  # 32 x 32 FMA units at 1 GHz
INTEGER_FIELDS = ("cluster", "channel", "tm", "tn", "row", "sample", "errors")


def points():
    """(tm, tn, row) in firmware order."""
    return [(tm, tn, row) for tm, tn in SHAPES for row in ROWS]


def dma_bytes(tm, tn):
    """Bytes the iDMA moves in one run: every step's A and B tiles, then the C tiles."""
    return TILES * STEPS * (tm * TK + TK * tn) * 2 + TILES * tm * tn * 2


def ideal_compute_ns(tm, tn):
    return TILES * STEPS * tm * TK * tn / REDMULE_MACS_PER_NS


def measurements(log):
    """Accept only complete, error-free, nonoverlapping sweeps."""
    require_success(log, name=NAME, prefix=PREFIX)
    header = re.findall(
        r"^\[dram-prefill\] samples=(\d+) tk=(\d+) steps=(\d+) tiles=(\d+)$", log, re.M
    )
    if header != [(str(SAMPLES), str(TK), str(STEPS), str(TILES))]:
        raise ValueError("Unexpected or duplicate sweep configuration")
    expected = {
        (mode, *point, sample) for point in points() for sample in range(SAMPLES) for mode in MODES
    }
    rows = []
    for line in log.splitlines():
        if not line.startswith(f"{PREFIX} cluster="):
            continue
        row = dict(field.split("=", 1) for field in line.split()[1:])
        row = {
            key: int(value, 0) if key in INTEGER_FIELDS or key.endswith("_ps") else value
            for key, value in row.items()
        }
        key = row["mode"], row["tm"], row["tn"], row["row"], row["sample"]
        if key not in expected:
            raise ValueError(f"Unexpected or duplicate sample: {key}")
        expected.remove(key)
        if (row["cluster"], row["channel"]) != (0, 0):
            raise ValueError(f"Unexpected cluster or channel: {key}")
        if row["errors"] or row["end_ps"] <= row["start_ps"]:
            raise ValueError(f"Data errors or invalid measurement interval: {key}")
        row["us"] = (row["end_ps"] - row["start_ps"]) / 1e6
        rows.append(row)
    if expected:
        raise ValueError(f"Missing {len(expected)} samples")
    intervals = sorted((row["start_ps"], row["end_ps"]) for row in rows)
    if any(first[1] > second[0] for first, second in zip(intervals, intervals[1:])):
        raise ValueError("Single-worker measurement windows must not overlap")
    return rows


def summarize(rows):
    times = {}
    for row in rows:
        times.setdefault((row["mode"], row["tm"], row["tn"], row["row"]), []).append(row["us"])
    result = []
    for tm, tn, row_length in points():
        compute, dma, overlap = (median(times[mode, tm, tn, row_length]) for mode in MODES)
        packed = median(times["overlap", tm, tn, 0])
        predicted = max(compute, dma)
        result.append(
            {
                "tm": tm,
                "tn": tn,
                "row": row_length,
                "compute_us": compute,
                "dma_us": dma,
                "overlap_us": overlap,
                "overlap_min_us": min(times["overlap", tm, tn, row_length]),
                "overlap_max_us": max(times["overlap", tm, tn, row_length]),
                "predicted_us": predicted,
                "overlap_vs_predicted": overlap / predicted,
                "slowdown_vs_packed": overlap / packed,
                "redmule_utilization": ideal_compute_ns(tm, tn) / 1000 / compute,
                "dma_GB_per_s": dma_bytes(tm, tn) / (dma * 1000),
            }
        )
    return result


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    try:
        curve = summarize(measurements(args.log.read_text()))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"{error}\n")
    writer = csv.DictWriter(sys.stdout, fieldnames=curve[0].keys())
    writer.writeheader()
    writer.writerows(curve)


if __name__ == "__main__":
    main()
