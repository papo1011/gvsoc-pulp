#!/usr/bin/env python3
"""Merge the runs of run.sh (one directory per test and controller) into assets/data/:

bandwidth.csv    layout and matmul sweeps: median GB/s of every point
activations.csv  layout and matmul sweeps: row openings per sample, averaged
clusters.csv     clusters test: median GB/s of all clusters together, when the first
                 cluster finished (share of the sample), and row openings per sample
swizzle.csv      swizzle test: DMA copies and median GB/s, and per sample the reads
                 (32 B), row hits, misses, conflicts and openings, and reads per
                 opening; addresses computed while copying or precomputed (table)
rows.csv         rows test: the same per row length, layout and padding
"""

import argparse
from collections import defaultdict
import csv
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONTROLLERS = ("frfcfs", "fifo", "inorder", "window16", "shared64")
APPS = ("layout", "matmul")
KEY = ("controller", "app", "test", "run", "stride")


def rows(path, app=None):
    with path.open() as source:
        for row in csv.DictReader(source):
            if app:
                row.setdefault("test", app)
            yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, help="directory with <test>.<controller>/ runs")
    parser.add_argument("--out", type=Path, default=HERE / "assets/data")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    with (args.out / "bandwidth.csv").open("w", newline="") as sink:
        out = csv.writer(sink)
        out.writerow(KEY + ("median_GB_per_s", "min_GB_per_s", "max_GB_per_s"))
        for controller in CONTROLLERS:
            for app in APPS:
                for row in rows(args.runs / f"{app}.{controller}" / "bandwidth.csv", app):
                    out.writerow(
                        (controller, app, row["test"], row["run"], row["stride"])
                        + (row["median_GB_per_s"], row["min_GB_per_s"], row["max_GB_per_s"])
                    )

    with (args.out / "activations.csv").open("w", newline="") as sink:
        out = csv.writer(sink)
        out.writerow(KEY + ("activates_per_sample", "samples"))
        for controller in CONTROLLERS:
            for app in APPS:
                counts = defaultdict(list)
                for row in rows(args.runs / f"{app}.{controller}" / "dram.csv", app):
                    counts[row["test"], row["run"], row["stride"]].append(int(row["activates"]))
                for (test, run, stride), values in counts.items():
                    out.writerow(
                        (controller, app, test, run, stride)
                        + (f"{sum(values) / len(values):.1f}", len(values))
                    )

    own = {}  # this folder's firmware: (controller, test) -> bandwidth and DRAM rows
    for controller in CONTROLLERS:
        if controller == "inorder":
            continue  # a lower bound for one stream only; not run
        run = args.runs / f"controller.{controller}"
        dram = defaultdict(list)
        fields = ("test", "layout", "addresses", "row", "clusters", "run")
        for row in rows(run / "dram.csv"):
            dram[tuple(row[f] for f in fields)].append(row)
        for row in rows(run / "bandwidth.csv"):
            key = tuple(row[f] for f in fields)
            own.setdefault((controller, row["test"]), []).append((row, dram[key]))

    def mean(samples, column):
        return sum(float(s[column]) for s in samples) / len(samples)

    with (args.out / "clusters.csv").open("w", newline="") as sink:
        out = csv.writer(sink)
        out.writerow(
            ("controller", "layout", "clusters", "median_GB_per_s", "min_GB_per_s")
            + ("max_GB_per_s", "fastest_end_percent", "activates_per_sample")
        )
        for (controller, test), points in own.items():
            for row, samples in points if test == "clusters" else ():
                out.writerow(
                    (controller, row["layout"], row["clusters"], row["median_GB_per_s"])
                    + (row["min_GB_per_s"], row["max_GB_per_s"], row["fastest_end_percent"])
                    + (f"{mean(samples, 'activates'):.1f}",)
                )

    with (args.out / "swizzle.csv").open("w", newline="") as sink:
        out = csv.writer(sink)
        out.writerow(
            ("controller", "layout", "addresses", "run", "row_length", "copies")
            + ("median_GB_per_s", "min_GB_per_s", "max_GB_per_s")
            + ("reads_per_sample", "hits", "misses", "conflicts")
            + ("activates", "reads_per_activate")
        )
        for (controller, test), points in own.items():
            for row, samples in points if test == "swizzle" else ():
                reads, acts = mean(samples, "transactions"), mean(samples, "activates")
                out.writerow(
                    (controller, row["layout"], row["addresses"], row["run"], row["stride"])
                    + (
                        row["copies"],
                        row["median_GB_per_s"],
                        row["min_GB_per_s"],
                        row["max_GB_per_s"],
                    )
                    + tuple(
                        f"{mean(samples, c):.1f}"
                        for c in ("transactions", "hits", "misses", "conflicts", "activates")
                    )
                    + (f"{reads / acts:.2f}",)
                )

    with (args.out / "rows.csv").open("w", newline="") as sink:
        out = csv.writer(sink)
        out.writerow(
            ("controller", "row", "layout", "pad", "run", "copies", "median_GB_per_s")
            + ("min_GB_per_s", "max_GB_per_s", "reads_per_sample", "hits", "misses")
            + ("conflicts", "activates", "reads_per_activate")
        )
        for (controller, test), points in own.items():
            for row, samples in points if test == "rows" else ():
                reads, acts = mean(samples, "transactions"), mean(samples, "activates")
                out.writerow(
                    (controller, row["row"], row["layout"], int(row["stride"]) - int(row["row"]))
                    + (row["run"], row["copies"], row["median_GB_per_s"], row["min_GB_per_s"])
                    + (row["max_GB_per_s"],)
                    + tuple(
                        f"{mean(samples, c):.1f}"
                        for c in ("transactions", "hits", "misses", "conflicts", "activates")
                    )
                    + (f"{reads / acts:.2f}",)
                )


if __name__ == "__main__":
    main()
