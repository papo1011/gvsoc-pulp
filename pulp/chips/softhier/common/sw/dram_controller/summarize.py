#!/usr/bin/env python3
"""Summarize the tests of main.cpp: one row per (test, layout, clusters, run).

clusters: a sample spans the first cluster's start to the last cluster's end and
moves the bytes of all its clusters. `fastest_end_percent` is when the first cluster
finished, as a share of the sample: 100 means that all clusters finished together.
swizzle and rows: cluster 0 alone. `row` is the matrix row length of the rows test,
`stride` the row stride (the run for packed, 0 for the TileDRAM layouts), `addresses`
whether the copies' addresses were computed while copying or read from a table, and
`copies` the DMA copies of a sample.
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
from dram_controller import swizzle

NAME = "SoftHier DRAM controller"
PREFIX = "[dram-controller]"
LAYOUTS = ("row_major", "blocked", "staggered", "partitioned")
COUNTS = (1, 2, 4, 8, 16)
SWIZZLED = ("spread", "group", *swizzle.TILEDRAM)  # also run with precomputed addresses
RUN = 512
ROW = 8192
SAMPLE_BYTES = 256 * 1024
SAMPLES = 5
REGION = 4 << 20
REGION_BYTES = 36 << 20
FIELDS = ("test", "layout", "addresses", "row", "clusters", "run", "sample")
MODEL_PADS = {key: pad for key, (pad, _) in swizzle.read_header()[1].items()}


def pad(layout, row, run):
    """Rows test: the padding of a layout."""
    if layout == "pad_model":
        return MODEL_PADS[row, run]
    return int(layout[4:]) if layout.startswith("pad_") else 0


def stride(test, layout, run, row=0):
    if test == "rows":
        return row + pad(layout, row, run)
    if test == "swizzle":
        return 0 if layout in swizzle.TILEDRAM else swizzle.ROW_LENGTHS[layout] or run
    return ROW if layout == "row_major" else RUN


def expected_samples():
    keys = {
        ("clusters", layout, "", 0, count, cluster, RUN, sample)
        for layout in LAYOUTS
        for count in COUNTS
        for cluster in range(count)
        for sample in range(SAMPLES)
    }
    keys |= {
        ("rows", layout, "computed", row, 1, 0, run, sample)
        for row in swizzle.ROW_SWEEP
        for run in swizzle.RUNS
        for layout, _ in swizzle.row_layouts(row, run, MODEL_PADS[row, run])
        for sample in range(SAMPLES)
    }
    keys |= {
        ("swizzle", layout, addresses, 0, 1, 0, run, sample)
        for layout in swizzle.LAYOUTS
        for addresses in (("computed", "table") if layout in SWIZZLED else ("computed",))
        for run in swizzle.RUNS
        for sample in range(SAMPLES)
    }
    return keys


def check_shape(row):
    """The copy each line reports must be the one the test defines."""
    test, layout, run = row["test"], row["layout"], row["run"]
    shape = (row["operation"], row["channel"], row["stride"])
    if shape != ("dma_read_2d", 0, stride(test, layout, run, row["row"])):
        return False
    if test == "rows" and row["pad"] != pad(layout, row["row"], run):
        return False
    if test == "clusters":
        lines = SAMPLE_BYTES // RUN // row["clusters"]
        return (row["lines"], row["first_line"]) == (lines, row["sample"] * lines)
    return (row["lines"], row["tiles"]) == (swizzle.LINES, swizzle.tiles(run))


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
        text = ("operation", "test", "layout", "addresses")
        row = {k: v if k in text else int(v, 0) for k, v in row.items()}
        row.setdefault("addresses", "")
        row.setdefault("row", 0)
        key = (
            row["test"],
            row["layout"],
            row["addresses"],
            row["row"],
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
        samples[key[:5] + key[6:]].append(row)
    if expected:
        raise ValueError(f"Missing samples, for example {min(expected)}")
    return [
        {
            "test": test,
            "layout": layout,
            "addresses": addresses,
            "row": length,
            "clusters": count,
            "run": run,
            "sample": sample,
            "start_ps": min(part["start_ps"] for part in parts),
            "end_ps": max(part["end_ps"] for part in parts),
            "first_end_ps": min(part["end_ps"] for part in parts),
            "bytes": sum(part["lines"] * part["run"] * part.get("tiles", 1) for part in parts),
            "copies": sum(part.get("copies", 1) for part in parts),
        }
        for (test, layout, addresses, length, count, run, sample), parts in samples.items()
    ]


def summarize(rows):
    points = defaultdict(list)
    for row in rows:
        points[tuple(row[f] for f in FIELDS[:-1])].append(row)
    for (test, layout, addresses, length, count, run), samples in points.items():
        rates = [s["bytes"] * 1000 / (s["end_ps"] - s["start_ps"]) for s in samples]
        fastest = [
            100 * (s["first_end_ps"] - s["start_ps"]) / (s["end_ps"] - s["start_ps"])
            for s in samples
        ]
        yield (
            test,
            layout,
            addresses,
            length,
            count,
            run,
            stride(test, layout, run, length),
            max(s["copies"] for s in samples),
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
            "addresses",
            "row",
            "clusters",
            "run",
            "stride",
            "copies",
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
