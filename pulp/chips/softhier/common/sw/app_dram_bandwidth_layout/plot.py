#!/usr/bin/env python3
"""Draw the data-layout sweep's figures, one chart per image, from the CSVs in a
directory (by default assets/data/hbm4/, into assets/figures/).

  bandwidth.png     row_length test: bandwidth for each matrix row length and run
  banks.png         row_length test: banks a sample reads from (needs dram.csv)
  row_openings.png  operand_distance test: DRAM row openings per sample
                    (needs dram.csv)
"""

import argparse
import csv
from pathlib import Path
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dram_common import plot_sweep as plot

plt = plot.plt
HERE = Path(__file__).resolve().parent
DATA, FIGURES = HERE / "assets/data/hbm4", HERE / "assets/figures"
BANKS = 64  # 2 pseudo-channels x 8 bank groups x 4 banks in one HBM channel
SAMPLE_BYTES = 64 * 1024  # bytes an operand_distance sample reads (32 KiB per array)
DRAM_ROW_BYTES = 1024
# Row lengths in firmware order: four powers of two, then the two controls.
ROW_LENGTHS = {
    16384: "16 KiB",
    65536: "64 KiB",
    262144: "256 KiB",
    1048576: "1 MiB",
    256512: "256512 B\n(lm_head)",
    262208: "256 KiB\n+ 64 B",
}
POWERS_OF_TWO = 4
RUNS = {32: ("32 B runs (one burst)", "#2a78d6"), 256: ("256 B runs", "#eb6834")}
# Operand distances; one array (distance 0) is logged with stride = run = 512.
DISTANCES = {
    512: "One\narray",
    16384: "16 KiB",
    32768: "32 KiB",
    65536: "64 KiB",
    262144: "256 KiB",
    1048576: "1 MiB",
    1048640: "1 MiB\n+ 64 B",
}
TWO_ARRAYS = "#2a78d6"
ONE_ARRAY = "#6f6f6f"


def load(path):
    with Path(path).open() as source:
        return list(csv.DictReader(source))


def medians(dram, field):
    """Median of a dram.csv field for each (test, run, stride) point."""
    points = {}
    for row in dram:
        key = row["test"], int(row["run"]), int(row["stride"])
        points.setdefault(key, []).append(float(row[field]))
    return {key: median(values) for key, values in points.items()}


def axes(title, ylabel, labels, xlabel):
    figure, axis = plt.subplots(figsize=(8, 4.6))
    axis.set_xticks(range(len(labels)), labels)
    axis.set_xlabel(xlabel)
    axis.set_ylabel(ylabel)
    axis.set_title(title, loc="left")
    axis.grid(axis="x", visible=False)
    axis.set_axisbelow(True)
    return figure, axis


def save(figure, axis, path, **legend):
    axis.legend(loc="upper left", **legend)
    figure.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(path, dpi=160)
    figure.savefig(path.with_suffix(".svg"), metadata={"Date": None})
    plt.close(figure)


def row_length_bars(values, title, ylabel, path, reference, reference_label, top):
    """Grouped bars, one group per row length and one bar per run."""
    figure, axis = axes(
        title, ylabel, list(ROW_LENGTHS.values()), "Matrix row length (stride between lines)"
    )
    width = 0.38
    for index, (run, (label, color)) in enumerate(RUNS.items()):
        offset = (index - 0.5) * width
        axis.bar(
            [position + offset for position in range(len(ROW_LENGTHS))],
            [values["row_length", run, stride] for stride in ROW_LENGTHS],
            width,
            color=color,
            label=label,
        )
    # Powers of two on the left, the two controls on the right.
    axis.axvline(POWERS_OF_TWO - 0.5, color="#bbbbbb", linewidth=1, linestyle=":")
    axis.axhline(
        reference, color=plot.REFERENCE, linewidth=1, linestyle="--", label=reference_label
    )
    axis.set_ylim(0, top)
    # Below the reference line, above the short bars on the left.
    save(figure, axis, path, bbox_to_anchor=(0, 0.86))


def bandwidth_figure(rows, path):
    values = {
        (row["test"], int(row["run"]), int(row["stride"])): float(row["median_GB_per_s"])
        for row in rows
    }
    row_length_bars(
        values,
        "Tile column loads, one cluster and its HBM channel",
        "Bandwidth (GB/s)",
        path,
        plot.PEAK_GB_PER_S,
        f"Channel peak ({plot.PEAK_GB_PER_S:g} GB/s)",
        plot.PEAK_GB_PER_S * 1.12,
    )


def banks_figure(dram, path):
    row_length_bars(
        medians(dram, "banks"),
        "Banks a tile column load reads from",
        "Banks used in a sample",
        path,
        BANKS,
        f"All {BANKS} banks of the channel",
        BANKS * 1.12,
    )


def row_openings_figure(dram, path):
    values = medians(dram, "activates")
    figure, axis = axes(
        "Two arrays read in turn, 512 B of each",
        "Row openings per sample (64 KiB)",
        list(DISTANCES.values()),
        "Distance between the two arrays",
    )
    axis.bar(
        range(len(DISTANCES)),
        [values["operand_distance", 512, distance] for distance in DISTANCES],
        0.6,
        color=[ONE_ARRAY] + [TWO_ARRAYS] * (len(DISTANCES) - 1),
    )
    minimum = SAMPLE_BYTES // DRAM_ROW_BYTES
    axis.axhline(
        minimum,
        color=plot.REFERENCE,
        linewidth=1,
        linestyle="--",
        label=f"Each 1 KiB DRAM row opened once ({minimum})",
    )
    save(figure, axis, path)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("directory", type=Path, nargs="?", default=DATA)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    data = args.directory
    out = args.output_dir or (FIGURES if data.resolve() == DATA else data)
    bandwidth_figure(load(data / "bandwidth.csv"), out / "bandwidth.png")
    if (data / "dram.csv").exists():
        dram = load(data / "dram.csv")
        banks_figure(dram, out / "banks.png")
        row_openings_figure(dram, out / "row_openings.png")


if __name__ == "__main__":
    main()
