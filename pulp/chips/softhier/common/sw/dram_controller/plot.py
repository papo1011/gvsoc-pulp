#!/usr/bin/env python3
"""Draw the controller benchmark's figures from assets/data/, one chart per image, into
assets/figures/ (run model.py first for model.png).

  one_tile.png    tile loads from 8 KiB matrix rows, with each controller
  two_arrays.png  two arrays read in turn, FR-FCFS against FIFO
  clusters.png    clusters reading one channel together, per layout and queue
  swizzle_256.png, swizzle_1k.png  tile layouts of a matrix with 256 KiB rows
  model.png       the model's bound against the measured bandwidth
"""

import csv
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dram_common import plot_sweep as plot

plt = plot.plt
HERE = Path(__file__).resolve().parent
DATA, FIGURES = HERE / "assets/data", HERE / "assets/figures"
# Controller: legend label, color, line style.
CONTROLLERS = {
    "frfcfs": ("FR-FCFS, 512 requests per bank (all other results)", "#3a3a3a", "-"),
    "fifo": ("FIFO per bank: no row-hit reordering", "#eb6834", "--"),
    "shared64": ("FR-FCFS, 64 requests in total (production size)", "#1f9e89", "-"),
    "window16": ("FR-FCFS, only 16 requests in total", "#2a78d6", "-"),
    "inorder": ("strictly in order", "#a3a3a3", "-"),
}
# Swizzle test: layout label, in plotting order.
TILE_LAYOUTS = {
    "packed": "packed\n(reference)",
    "row_major": "row-major\n256 KiB",
    "pad_64": "+64 B",
    "pad_8k_64": "+8 KiB\n+64 B",
    "lm_head": "256512 B\n(lm_head)",
    "spread": "spread\n(XOR)",
    "group": "group\n(XOR)",
}
# Controller in the model check: legend label.
MODEL_LABELS = {
    "window16": "16 requests in total (fitted)",
    "shared64": "64 requests in total",
    "fifo": "FIFO per bank",
    "frfcfs": "512 requests per bank (on the FIFO points)",
}
RUNS = [32 * 2**i for i in range(9)]  # 32 B ... 8 KiB
GB_TICKS = (2, 4, 8, 16, 32, 64)
DISTANCES = {
    512: "one array",
    16384: "16 KiB",
    32768: "32 KiB",
    65536: "64 KiB",
    262144: "256 KiB",
    1048576: "1 MiB",
    1048640: "1 MiB\n+ 64 B",
}
COUNTS = (1, 2, 4, 8, 16)
# Layout of the clusters test: legend label, color, line width.
LAYOUTS = {
    "partitioned": ("partitioned: each cluster owns its banks", "#2a78d6", 2.6),
    "staggered": ("staggered: strips start in different banks", "#6250d6", 1.8),
    "blocked": ("blocked: each strip contiguous", "#eb6834", 1.8),
    "row_major": ("row-major: strips side by side in each row", "#8a8a8a", 1.8),
}


def read(name):
    with (DATA / name).open() as source:
        return list(csv.DictReader(source))


def load():
    """{(controller, app, test, run, stride): median GB/s}."""
    return {
        (r["controller"], r["app"], r["test"], int(r["run"]), int(r["stride"])): float(
            r["median_GB_per_s"]
        )
        for r in read("bandwidth.csv")
    }


def save(figure, path):
    figure.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(path, dpi=160)
    figure.savefig(path.with_suffix(".svg"), metadata={"Date": None})
    plt.close(figure)


def one_tile_figure(values, path):
    figure, axis = plt.subplots(figsize=(8, 4.6))
    for controller, (label, color, style) in CONTROLLERS.items():
        axis.plot(
            RUNS,
            [values[controller, "matmul", "matmul", run, 8192] for run in RUNS],
            color=color,
            linestyle=style,
            marker="o",
            markersize=4,
            linewidth=2.2 if controller == "fifo" else 1.6,
            label=label,
        )
    axis.set_xscale("log", base=2)
    axis.set_xticks(RUNS, [plot.size_label(run) for run in RUNS])
    axis.set_yscale("log", base=2)
    axis.set_yticks(GB_TICKS, [f"{tick:g}" for tick in GB_TICKS])
    axis.minorticks_off()
    axis.set_ylim(1.5, 160)  # room for the legend
    axis.set_xlabel("Tile width (bytes read from each matrix row)")
    axis.set_ylabel("Bandwidth (GB/s)")
    axis.set_title("Tile loads from 8 KiB matrix rows, one cluster and its HBM channel", loc="left")
    axis.set_axisbelow(True)
    axis.legend(loc="upper left", fontsize=9)
    save(figure, path)


def two_arrays_figure(values, path):
    figure, axis = plt.subplots(figsize=(8, 4.6))
    xs = range(len(DISTANCES))
    width = 0.38
    for offset, controller in ((-width / 2, "frfcfs"), (width / 2, "fifo")):
        label, color, _ = CONTROLLERS[controller]
        axis.bar(
            [x + offset for x in xs],
            [values[controller, "layout", "operand_distance", 512, d] for d in DISTANCES],
            width,
            color=color,
            label=label,
        )
    axis.set_xticks(list(xs), list(DISTANCES.values()))
    axis.set_ylim(0, 32)
    axis.set_xlabel("Distance between the starts of the two arrays")
    axis.set_ylabel("Bandwidth (GB/s)")
    axis.set_title("Two arrays read in turn, 512 B of each", loc="left")
    axis.set_axisbelow(True)
    axis.grid(axis="x", visible=False)
    axis.legend(loc="upper right", fontsize=9)
    save(figure, path)


def clusters_figure(path):
    values = {
        (r["controller"], r["layout"], int(r["clusters"])): float(r["median_GB_per_s"])
        for r in read("clusters.csv")
    }
    figure, axis = plt.subplots(figsize=(8, 4.6))
    deep = [[values["frfcfs", layout, n] for layout in LAYOUTS] for n in COUNTS]
    axis.fill_between(
        COUNTS,
        [min(v) for v in deep],
        [max(v) for v in deep],
        color="#d9d9d9",
        linewidth=0,
        label="any layout, with a deep queue (DRAMSys default)",
    )
    for layout, (label, color, width) in LAYOUTS.items():
        axis.plot(
            COUNTS,
            [values["shared64", layout, n] for n in COUNTS],
            color=color,
            linewidth=width,
            marker="o",
            markersize=5,
            label=label,
        )
    axis.axhline(plot.PEAK_GB_PER_S, color=plot.REFERENCE, linewidth=0.8, linestyle="--")
    axis.text(1, plot.PEAK_GB_PER_S + 1, "channel peak", fontsize=8, color=plot.REFERENCE)
    axis.set_xscale("log", base=2)
    axis.set_xticks(COUNTS, [str(n) for n in COUNTS])
    axis.minorticks_off()
    axis.set_ylim(0, 70)
    axis.set_xlabel("Clusters reading the channel at the same time")
    axis.set_ylabel("Bandwidth of all clusters together (GB/s)")
    axis.set_title("One weight matrix in one HBM channel, 64-request controller queue", loc="left")
    axis.set_axisbelow(True)
    axis.legend(loc="lower left", fontsize=8.5)
    save(figure, path)


def model_figure(path):
    rows = [r for r in read("model.csv") if not r["test"].startswith(("clusters", "swizzle"))]
    figure, axis = plt.subplots(figsize=(6.4, 5.4))
    limits = (0.5, 90)
    ticks = (1, 2, 4, 8, 16, 32, 64)
    axis.fill_between(
        limits, [x / 1.15 for x in limits], [x * 1.15 for x in limits], color="#ececec", lw=0
    )
    axis.plot(limits, limits, color=plot.INK, linewidth=1, linestyle="--")
    for controller, label in MODEL_LABELS.items():
        points = [
            (float(r["predicted_GB_per_s"]), float(r["measured_GB_per_s"]))
            for r in rows
            if r["controller"] == controller
        ]
        close = sum(abs(m / p - 1) <= 0.15 for p, m in points)
        axis.scatter(
            *zip(*points),
            s=6 if controller == "frfcfs" else 18,
            color=CONTROLLERS[controller][1],
            alpha=0.85,
            label=f"{label}: {close} of {len(points)} within 15%",
        )
    axis.set_xscale("log", base=2)
    axis.set_yscale("log", base=2)
    axis.set_xticks(ticks, [f"{tick:g}" for tick in ticks])
    axis.set_yticks(ticks, [f"{tick:g}" for tick in ticks])
    axis.minorticks_off()
    axis.set_xlim(*limits)
    axis.set_ylim(*limits)
    axis.set_xlabel("Predicted from addresses, timings and queue (GB/s)")
    axis.set_ylabel("Simulated (GB/s)")
    axis.set_title("Model check: one cluster, every tile shape", loc="left")
    axis.legend(loc="upper left", fontsize=8)
    save(figure, path)


def swizzle_figure(run, path):
    values = {
        (r["controller"], r["layout"]): float(r["median_GB_per_s"])
        for r in read("swizzle.csv")
        if int(r["run"]) == run
    }
    figure, axis = plt.subplots(figsize=(8, 4.6))
    xs = range(len(TILE_LAYOUTS))
    width = 0.38
    for offset, controller in ((-width / 2, "frfcfs"), (width / 2, "shared64")):
        label, color, _ = CONTROLLERS[controller]
        bars = axis.bar(
            [x + offset for x in xs],
            [values[controller, layout] for layout in TILE_LAYOUTS],
            width,
            color=color,
            label=label,
        )
        axis.bar_label(bars, fmt="%.0f", fontsize=7.5, padding=2)
    axis.axhline(plot.PEAK_GB_PER_S, color=plot.REFERENCE, linewidth=0.8, linestyle="--")
    axis.set_xticks(list(xs), list(TILE_LAYOUTS.values()), fontsize=8.5)
    axis.set_ylim(0, 75)
    axis.set_ylabel("Bandwidth (GB/s)")
    axis.set_title(
        f"Tiles of 128 lines of {plot.size_label(run)} from a matrix with 256 KiB rows",
        loc="left",
    )
    axis.set_axisbelow(True)
    axis.grid(axis="x", visible=False)
    axis.legend(loc="upper right", fontsize=8.5)
    save(figure, path)


def main():
    values = load()
    one_tile_figure(values, FIGURES / "one_tile.png")
    two_arrays_figure(values, FIGURES / "two_arrays.png")
    clusters_figure(FIGURES / "clusters.png")
    swizzle_figure(256, FIGURES / "swizzle_256.png")
    swizzle_figure(1024, FIGURES / "swizzle_1k.png")
    if (DATA / "model.csv").exists():
        model_figure(FIGURES / "model.png")


if __name__ == "__main__":
    main()
