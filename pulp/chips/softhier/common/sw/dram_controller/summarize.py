#!/usr/bin/env python3
"""Summarize the tests of main.cpp: one row per (test, layout, clusters, run).

clusters: a sample spans the first cluster's start to the last cluster's end and
moves the bytes of all its clusters. `fastest_end_percent` is when the first cluster
finished, as a share of the sample: 100 means that all clusters finished together.
swizzle: cluster 0 alone; `stride` is the matrix row length (the run for packed).
"""

import argparse
from collections import defaultdict
import csv
from pathlib import Path
import re
import sys
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dram_common.analysis import require_success

NAME = "SoftHier DRAM controller"
PREFIX = "[dram-controller]"
LAYOUTS = ("row_major", "blocked", "staggered", "partitioned")
COUNTS = (1, 2, 4, 8, 16)
TILE_LAYOUTS = {  # matrix row length
    "packed": 0,
    "row_major": 262144,
    "pad_64": 262208,
    "pad_8k_64": 270400,
    "lm_head": 256512,
    "spread": 262144,
    "group": 262144,
}
TILE_RUNS = (256, 1024)
TILE_LINES = 128
RUN = 512
ROW = 8192
SAMPLE_BYTES = 256 * 1024
SAMPLES = 5
REGION = 4 << 20
REGION_BYTES = 33 << 20
FIELDS = ("test", "layout", "clusters", "run", "sample")


def stride(test, layout, run):
    if test == "swizzle":
        return TILE_LAYOUTS[layout] or run
    return ROW if layout == "row_major" else RUN


def expected_samples():
    keys = {
        ("clusters", layout, count, cluster, RUN, sample)
        for layout in LAYOUTS
        for count in COUNTS
        for cluster in range(count)
        for sample in range(SAMPLES)
    }
    keys |= {
        ("swizzle", layout, 1, 0, run, sample)
        for layout in TILE_LAYOUTS
        for run in TILE_RUNS
        for sample in range(SAMPLES)
    }
    return keys


def check_shape(row):
    """The copy each line reports must be the one the test defines."""
    test, layout, run = row["test"], row["layout"], row["run"]
    shape = (row["operation"], row["channel"], row["stride"])
    if shape != ("dma_read_2d", 0, stride(test, layout, run)):
        return False
    if test == "clusters":
        lines = SAMPLE_BYTES // RUN // row["clusters"]
        return (row["lines"], row["first_line"]) == (lines, row["sample"] * lines)
    return (row["lines"], row["tiles"]) == (TILE_LINES, SAMPLE_BYTES // (TILE_LINES * run))


def measurements(log):
    """One row per sample, its clusters merged; only complete, error-free runs."""
    require_success(log, name=NAME, prefix=PREFIX)
    header = re.findall(
        r"^\[dram-controller\] samples=(\d+) region=(\d+) region_bytes=(\d+) "
        r"sample_bytes=(\d+)$",
        log,
        re.M,
    )
    if header != [tuple(str(v) for v in (SAMPLES, REGION, REGION_BYTES, SAMPLE_BYTES))]:
        raise ValueError("Unexpected or duplicate sweep configuration")
    expected = expected_samples()
    samples = defaultdict(list)
    for line in log.splitlines():
        if not line.startswith(f"{PREFIX} cluster="):
            continue
        row = dict(field.split("=", 1) for field in line.split()[1:])
        row = {k: v if k in ("operation", "test", "layout") else int(v, 0) for k, v in row.items()}
        key = (
            row["test"],
            row["layout"],
            row["clusters"],
            row["cluster"],
            row["run"],
            row["sample"],
        )
        if key not in expected:
            raise ValueError(f"Unexpected or duplicate sample: {key}")
        expected.remove(key)
        if not check_shape(row):
            raise ValueError(f"Unexpected benchmark configuration: {key}")
        if row["errors"] or row["end_ps"] <= row["start_ps"]:
            raise ValueError(f"Data errors or invalid measurement interval: {key}")
        samples[key[:3] + key[4:]].append(row)
    if expected:
        raise ValueError(f"Missing samples, for example {min(expected)}")
    return [
        {
            "test": test,
            "layout": layout,
            "clusters": count,
            "run": run,
            "sample": sample,
            "start_ps": min(part["start_ps"] for part in parts),
            "end_ps": max(part["end_ps"] for part in parts),
            "first_end_ps": min(part["end_ps"] for part in parts),
            "bytes": sum(part["lines"] * part["run"] * part.get("tiles", 1) for part in parts),
        }
        for (test, layout, count, run, sample), parts in samples.items()
    ]


def summarize(rows):
    points = defaultdict(list)
    for row in rows:
        points[row["test"], row["layout"], row["clusters"], row["run"]].append(row)
    for (test, layout, count, run), samples in points.items():
        rates = [s["bytes"] * 1000 / (s["end_ps"] - s["start_ps"]) for s in samples]
        fastest = [
            100 * (s["first_end_ps"] - s["start_ps"]) / (s["end_ps"] - s["start_ps"])
            for s in samples
        ]
        yield (
            test,
            layout,
            count,
            run,
            stride(test, layout, run),
            len(samples),
            f"{median(rates):.6f}",
            f"{min(rates):.6f}",
            f"{max(rates):.6f}",
            f"{median(fastest):.1f}",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    try:
        rows = measurements(args.log.read_text(errors="replace"))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    writer = csv.writer(sys.stdout)
    writer.writerow(
        (
            "test",
            "layout",
            "clusters",
            "run",
            "stride",
            "samples",
            "median_GB_per_s",
            "min_GB_per_s",
            "max_GB_per_s",
            "fastest_end_percent",
        )
    )
    writer.writerows(summarize(rows))


if __name__ == "__main__":
    main()
