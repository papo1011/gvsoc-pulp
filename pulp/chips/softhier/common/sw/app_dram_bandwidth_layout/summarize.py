#!/usr/bin/env python3
"""Summarize the data-layout sweep: one row per (test, run, stride) point."""

import argparse
import csv
from pathlib import Path
import re
import sys
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dram_common.analysis import require_success

NAME = "SoftHier DRAM layout"
PREFIX = "[dram-layout]"
TILE_RUNS = (32, 256)
ROW_LENGTHS = (0, 16384, 32768, 65536, 131072, 262144, 524288, 1048576, 262208, 270400, 256512)
TILE_ROWS = 256
OPERAND_BLOCK = 512
OPERAND_DISTANCES = (0, 16384, 32768, 65536, 262144, 1048576, 1048640)
OPERAND_BYTES = 32 * 1024
SAMPLES = 5
REPEATS = 8
REGION = 4 << 20
REGION_BYTES = 48 << 20
FIELDS = ("operation", "test", "cluster", "channel", "run", "stride", "sample")


def points():
    """Mirror the firmware order. Row length 0 (packed) and distance 0 (one array)
    are logged as stride = run."""
    rows = [("row_length", run, stride or run) for stride in ROW_LENGTHS for run in TILE_RUNS]
    operands = [
        ("operand_distance", OPERAND_BLOCK, stride or OPERAND_BLOCK) for stride in OPERAND_DISTANCES
    ]
    return rows + operands


def shape(test, run, stride):
    """(lines per copy, copies per sample, height) of a point, as in the firmware."""
    if test == "row_length":
        rows = REGION_BYTES // stride
        lines = min(rows, TILE_ROWS)
        return lines, REPEATS, rows // lines * lines
    return 2, OPERAND_BYTES // run, 2


def measurements(log):
    """Accept only complete, error-free, nonoverlapping sweeps."""
    require_success(log, name=NAME, prefix=PREFIX)
    header = re.findall(
        r"^\[dram-layout\] samples=(\d+) region=(\d+) region_bytes=(\d+)$", log, re.M
    )
    if header != [(str(SAMPLES), str(REGION), str(REGION_BYTES))]:
        raise ValueError("Unexpected or duplicate sweep configuration")
    expected = {(*point, sample) for point in points() for sample in range(SAMPLES)}
    rows = []
    for line in log.splitlines():
        if not line.startswith(f"{PREFIX} cluster="):
            continue
        row = dict(field.split("=", 1) for field in line.split()[1:])
        row = {k: v if k in ("operation", "test") else int(v, 0) for k, v in row.items()}
        key = row["test"], row["run"], row["stride"], row["sample"]
        if key not in expected:
            raise ValueError(f"Unexpected or duplicate sample: {key}")
        expected.remove(key)
        lines, dmas, height = shape(row["test"], row["run"], row["stride"])
        if (row["operation"], row["cluster"], row["channel"]) != ("dma_read_2d", 0, 0) or (
            row["lines"],
            row["dmas"],
            row["height"],
            row["first_line"],
        ) != (lines, dmas, height, row["sample"] * dmas * lines):
            raise ValueError(f"Unexpected benchmark configuration: {key}")
        if row["errors"] or row["end_ps"] <= row["start_ps"]:
            raise ValueError(f"Data errors or invalid measurement interval: {key}")
        row["bytes"] = dmas * lines * row["run"]
        row["total_ns"] = (row["end_ps"] - row["start_ps"]) / 1000
        rows.append(row)
    if expected:
        raise ValueError(f"Missing {len(expected)} samples")
    intervals = sorted((row["start_ps"], row["end_ps"]) for row in rows)
    if any(first[1] > second[0] for first, second in zip(intervals, intervals[1:])):
        raise ValueError("Single-worker measurement windows must not overlap")
    return rows


def summarize(rows):
    result = []
    for test, run, stride in points():
        point = test, run, stride
        samples = [row for row in rows if (row["test"], row["run"], row["stride"]) == point]
        rates = [row["bytes"] / row["total_ns"] for row in samples]
        result.append(
            {
                "test": test,
                "run": run,
                "stride": stride,
                "bytes_per_sample": samples[0]["bytes"],
                "median_GB_per_s": median(rates),
                "min_GB_per_s": min(rates),
                "max_GB_per_s": max(rates),
            }
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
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
