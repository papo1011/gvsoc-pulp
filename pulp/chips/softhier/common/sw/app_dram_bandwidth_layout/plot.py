#!/usr/bin/env python3
"""Draw the data-layout sweep's figures, one chart per image, from the bandwidth.csv
in a directory (by default assets/data/hbm4/, into assets/figures/).

  collapse.png  power-of-two matrix rows: tile loads against the same bytes packed
  fixes.png     a 256 KiB row padded, or of a length that is not a power of two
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
# Tile width (bytes read from each matrix row): label and color, the same in both figures.
RUNS = {32: ("32 B per row (one burst)", "#2a78d6"), 256: ("256 B per row", "#eb6834")}
POWERS_OF_TWO = (16384, 32768, 65536, 131072, 262144, 524288, 1048576)
FIXES = {
    262144: "256 KiB",
    262208: "256 KiB\n+ 64 B",
    270400: "256 KiB\n+ 8 KiB + 64 B",
    256512: "256512 B\n(lm_head)",
}
GB_TICKS = (0.5, 1, 2, 4, 8, 16, 32, 64)
BOTTOM = GB_TICKS[0]


def load(path):
    """{(run, stride): median GB/s} of the row_length test; packed rows have stride = run."""
    with Path(path).open() as source:
        return {
            (int(row["run"]), int(row["stride"])): float(row["median_GB_per_s"])
            for row in csv.DictReader(source)
            if row["test"] == "row_length"
        }


def axes(title, xlabel):
    figure, axis = plt.subplots(figsize=(8, 4.6))
    axis.set_yscale("log", base=2)
    axis.set_yticks(GB_TICKS, [f"{tick:g}" for tick in GB_TICKS])
    axis.minorticks_off()
    axis.set_ylim(BOTTOM, 200)  # room for the legend above the packed lines
    axis.set_ylabel("Bandwidth (GB/s)")
    axis.set_xlabel(xlabel)
    axis.set_title(title, loc="left")
    axis.set_axisbelow(True)
    return figure, axis


def packed_lines(axis, values):
    """The same bytes read packed, one dashed line per tile width."""
    for run, (label, color) in RUNS.items():
        axis.axhline(
            values[run, run],
            color=color,
            linewidth=1.2,
            linestyle="--",
            label=f"{label.split(' (')[0]}, same bytes packed",
        )


def save(figure, axis, path, **legend):
    axis.legend(**legend)
    figure.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(path, dpi=160)
    figure.savefig(path.with_suffix(".svg"), metadata={"Date": None})
    plt.close(figure)


def collapse_figure(values, path):
    figure, axis = axes(
        "Power-of-two matrix rows, one cluster and its HBM channel",
        "Matrix row length (bytes from one tile row to the next)",
    )
    axis.set_xscale("log", base=2)
    axis.set_xticks(POWERS_OF_TWO, [plot.size_label(stride) for stride in POWERS_OF_TWO])
    axis.set_xlim(POWERS_OF_TWO[0] / 1.5, POWERS_OF_TWO[-1] * 1.5)
    axis.minorticks_off()
    for run, (label, color) in RUNS.items():
        axis.plot(
            POWERS_OF_TWO,
            [values[run, stride] for stride in POWERS_OF_TWO],
            color=color,
            marker="o",
            label=label,
        )
    packed_lines(axis, values)
    save(figure, axis, path, loc="upper left", ncol=2)


def fixes_figure(values, path):
    figure, axis = axes(
        "Fixing a 256 KiB row: padding or a length that is not a power of two",
        "Matrix row length",
    )
    axis.set_xticks(range(len(FIXES)), list(FIXES.values()))
    axis.grid(axis="x", visible=False)
    width = 0.38
    for index, (run, (label, color)) in enumerate(RUNS.items()):
        positions = [position + (index - 0.5) * width for position in range(len(FIXES))]
        heights = [values[run, stride] for stride in FIXES]
        axis.bar(
            positions,
            [height - BOTTOM for height in heights],
            width,
            bottom=BOTTOM,
            color=color,
            label=label,
        )
        for position, height in zip(positions, heights):
            axis.text(position, height * 1.08, f"{height:.1f}", ha="center", fontsize=9)
    packed_lines(axis, values)
    save(figure, axis, path, loc="upper left", ncol=2)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("directory", type=Path, nargs="?", default=DATA)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    data = args.directory
    out = args.output_dir or (FIGURES if data.resolve() == DATA else data)
    values = load(data / "bandwidth.csv")
    collapse_figure(values, out / "collapse.png")
    fixes_figure(values, out / "fixes.png")


if __name__ == "__main__":
    main()
