#!/usr/bin/env python3
"""Draw the prefill sweep's figure from the prefill.csv in a directory (by
default assets/data/hbm4/, into assets/figures/).

  time.png  double-buffered time and loads-alone time, both against RedMulE
            alone, per tile shape and A layout
"""

import argparse
import csv
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dram_common import plot_sweep as plot

plt = plot.plt
HERE = Path(__file__).resolve().parent
DATA, FIGURES = HERE / "assets/data/hbm4", HERE / "assets/figures"
# A row length: label and color.
LAYOUTS = {
    0: ("A tiles packed", "#2a78d6"),
    8192: ("8 KiB rows (Llama-3-8B)", "#1baf7a"),
    262144: ("256 KiB rows", "#eb6834"),
    270400: ("256 KiB + 8 KiB + 64 B rows", "#6250d6"),
}
WIDTH = 0.2


def load(path):
    with Path(path).open() as source:
        return [{key: float(value) for key, value in row.items()} for row in csv.DictReader(source)]


def time_figure(rows, path):
    figure, axis = plt.subplots(figsize=(8, 4.8))
    shapes = list(dict.fromkeys((row["tm"], row["tn"]) for row in rows))
    points = {(row["tm"], row["tn"], row["row"]): row for row in rows}
    for index, (row_length, (label, color)) in enumerate(LAYOUTS.items()):
        positions = [group + (index - 1.5) * WIDTH for group in range(len(shapes))]
        both, loads = [], []
        for tm, tn in shapes:
            point = points[tm, tn, row_length]
            both.append(point["overlap_us"] / point["compute_us"])
            loads.append(point["dma_us"] / point["compute_us"])
        axis.bar(positions, both, WIDTH, color=color, label=label)
        axis.plot(
            positions, loads, linestyle="none", marker="_", markersize=15, mew=2.5, color=plot.INK
        )
        for position, height, tick in zip(positions, both, loads):
            axis.text(position, max(height, tick) + 0.04, f"{height:.2f}", ha="center", fontsize=8)
    axis.plot(
        [],
        [],
        linestyle="none",
        marker="_",
        markersize=15,
        mew=2.5,
        color=plot.INK,
        label="loads and stores alone",
    )
    axis.axhline(1, color=plot.REFERENCE, linewidth=1.2, linestyle="--")
    axis.set_xticks(range(len(shapes)), [f"tile {tm:.0f} × {tn:.0f}" for tm, tn in shapes])
    axis.grid(axis="x", visible=False)
    axis.set_ylim(0, 2.3)
    axis.set_ylabel("Time / RedMulE alone")
    axis.set_title("Double-buffered matmul on one cluster, against RedMulE alone", loc="left")
    axis.set_axisbelow(True)
    axis.legend(loc="upper left", ncol=2)
    figure.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(path, dpi=160)
    figure.savefig(path.with_suffix(".svg"), metadata={"Date": None})
    plt.close(figure)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("directory", type=Path, nargs="?", default=DATA)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    data = args.directory
    out = args.output_dir or (FIGURES if data.resolve() == DATA else data)
    time_figure(load(data / "prefill.csv"), out / "time.png")


if __name__ == "__main__":
    main()
