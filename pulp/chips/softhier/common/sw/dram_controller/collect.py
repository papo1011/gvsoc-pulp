#!/usr/bin/env python3
"""Merge the runs of run.sh (one directory per test and controller) into assets/data/:

bandwidth.csv    layout and matmul sweeps: median GB/s of every point
activations.csv  layout and matmul sweeps: row openings per sample, averaged
clusters.csv     clusters test: median GB/s of all clusters together, when the first
                 cluster finished (share of the sample), and row openings per sample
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


def mean_activations(path, key):
    counts = defaultdict(list)
    for row in rows(path):
        counts[tuple(row[k] for k in key)].append(int(row["activates"]))
    return {k: sum(v) / len(v) for k, v in counts.items()}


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

    with (args.out / "clusters.csv").open("w", newline="") as sink:
        out = csv.writer(sink)
        out.writerow(
            (
                "controller",
                "layout",
                "clusters",
                "median_GB_per_s",
                "min_GB_per_s",
                "max_GB_per_s",
                "fastest_end_percent",
                "activates_per_sample",
            )
        )
        for controller in CONTROLLERS:
            run = args.runs / f"clusters.{controller}"
            if controller == "inorder":
                continue  # a lower bound for one stream only; not run
            acts = mean_activations(run / "dram.csv", ("layout", "clusters"))
            for row in rows(run / "bandwidth.csv"):
                out.writerow(
                    (controller, row["layout"], row["clusters"])
                    + (row["median_GB_per_s"], row["min_GB_per_s"], row["max_GB_per_s"])
                    + (row["fastest_end_percent"], f"{acts[row['layout'], row['clusters']]:.1f}")
                )


if __name__ == "__main__":
    main()
