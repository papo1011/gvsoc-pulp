# Local HBM bandwidth: prefill with double buffering

Does the DRAM layout cost time in a matrix multiplication that RedMulE
computes while the next tiles load? The DM core of cluster 0 runs a
double-buffered `C = A × B` on RedMulE from its own HBM channel, as in the
prefill of an LLM, with three tile shapes and four layouts of A.

**In short**

- **Double buffering works as expected.** The multiplication takes as long as
  the longer of RedMulE alone and the loads alone, plus 3–12%: the start and
  the end of the pipeline (first load, last multiplication, last store), which
  nothing overlaps.
- **With a large tile the layout is hidden.** For a 128 × 512 tile RedMulE
  needs 135 µs and the loads 47–124 µs, so even 256 KiB rows cost only 5%.
- **With half the tile the worst layout costs 1.5×.** For 128 × 256 RedMulE
  needs half the time, but the loads with 256 KiB rows (105 µs) do not get
  shorter and outlast it (69 µs). Padding the
  rows by 8 KiB + 64 B brings it back to packed; the 8 KiB rows of
  Llama-3-8B cost 0–6%.

> **Simulator setup.** As in the
> [sequential sweep](../app_dram_bandwidth_sequential/README.md): DRAMSys with
> the repository's HBM4 timings, asynchronous wide-port arbiter, iDMA writing
> read data to TCDM in 512 B chunks. RedMulE: 32 × 32 FP16 units at 1 GHz,
> 1024 multiply-adds per cycle.

## What is measured

Each run computes two output tiles of `tm × tn`, each over 8 steps of 128
along K. At every step the iDMA loads an A tile (`tm × 128`) and a B tile
(`128 × tn`) into one of two buffers while RedMulE multiplies the tiles of the
step before from the other. When an output tile is done, the iDMA stores it to
HBM while RedMulE accumulates the next one in a second C buffer.

- **A**, the activations: row-major, with a row length of 8 KiB (Llama-3-8B's
  4096 BF16 values), 256 KiB (a power of two the address mapping keeps in
  4 banks per tile column, see the [layout sweep](../app_dram_bandwidth_layout/README.md)),
  or 256 KiB + 8 KiB + 64 B; or packed, each tile contiguous.
- **B**, the weights: packed tile by tile, as a compiler can do ahead of time.
- **Tile shapes:** 128 × 512, 128 × 256, and 32 × 256 (a short prompt).
  Decode multiplies a single row of A and is not in this sweep.

Every point runs three ways, three samples each: **RedMulE alone** on data
already in TCDM, **loads and stores alone** in the same order without
RedMulE, and **both**, double-buffered. The core times each run with the
simulator clock. After the double-buffered run it reads C back from HBM and
checks every element; the test values (B changes every two steps) also catch
a buffer used before its load ends. Code: [main.cpp](main.cpp).

## Results

One run on 2026-12-04; all 108 runs passed, and C was correct in every
double-buffered one. The medians are in
[assets/data/hbm4/prefill.csv](assets/data/hbm4/prefill.csv), with the
memspec of the run.

![Double-buffered time against RedMulE alone](assets/figures/time.png)

Bars: the double-buffered time, divided by the time of RedMulE alone (dashed
line at 1). Black ticks: the loads and stores alone, on the same scale. Each
bar is about as high as the higher of 1 and its tick.

- **128 × 512:** every layout loads in less time than RedMulE computes, so
  the bars stay at 1.03–1.08.
- **128 × 256:** RedMulE needs half the time, but A is the same 32 KiB per
  step. With 256 KiB rows each A tile row opens a new DRAM row in one of
  4 banks, and A loads at about 6 GB/s: the tick rises above 1 and the bar
  follows it to 1.60.
- **32 × 256:** RedMulE needs 20 µs, as long as the loads, mostly of B, so
  every layout shows: 8 KiB rows add 6%, 256 KiB rows 57%.

| Tile | A layout | RedMulE alone | Loads alone | Both | Against packed |
| --- | --- | ---: | ---: | ---: | ---: |
| 128 × 512 | packed | 134.7 µs | 47.1 µs | 139.3 µs | 1.00 |
| 128 × 512 | 8 KiB rows | 134.7 µs | 54.1 µs | 139.8 µs | 1.00 |
| 128 × 512 | 256 KiB rows | 134.7 µs | 123.8 µs | 145.8 µs | 1.05 |
| 128 × 512 | 256 KiB + 8 KiB + 64 B | 134.7 µs | 53.6 µs | 139.8 µs | 1.00 |
| 128 × 256 | packed | 69.1 µs | 28.3 µs | 72.0 µs | 1.00 |
| 128 × 256 | 8 KiB rows | 69.1 µs | 35.9 µs | 72.2 µs | 1.00 |
| 128 × 256 | 256 KiB rows | 69.1 µs | 105.0 µs | 110.5 µs | 1.53 |
| 128 × 256 | 256 KiB + 8 KiB + 64 B | 69.1 µs | 35.7 µs | 72.2 µs | 1.00 |
| 32 × 256 | packed | 20.0 µs | 20.6 µs | 23.1 µs | 1.00 |
| 32 × 256 | 8 KiB rows | 20.0 µs | 22.2 µs | 24.6 µs | 1.06 |
| 32 × 256 | 256 KiB rows | 20.0 µs | 34.3 µs | 36.3 µs | 1.57 |
| 32 × 256 | 256 KiB + 8 KiB + 64 B | 20.0 µs | 22.2 µs | 24.3 µs | 1.05 |

RedMulE alone reaches 97%, 95% and 82% of its 1024 multiply-adds per cycle
for the three shapes: the smallest jobs pay their start-up more often.

## For the compiler

- **A layout is free while the loads take less time than RedMulE.** Compare
  the two with the layout's bandwidth (from the address mapping) and the
  tile's compute, not with the channel's peak.
- **When the margin is not there, fix the layout.** Smaller tiles and short
  prompts lose it first; the 8 KiB + 64 B pad recovers packed time.

## Build and run

From the SDK root, in a shell set up as in the [SoftHier guide](../../../README.md#setup)
and after `make sh-hw`; the simulation takes about 50 minutes:

```bash
make sh-sw app=pulp/pulp/chips/softhier/common/sw/app_dram_bandwidth_prefill
make sh-run SH_TRACE_ARGS= RUN_DIR=build/sh_runs/prefill
```

Then, to analyse the run:

```bash
cd build/sh_runs/prefill
APP=../../../pulp/pulp/chips/softhier/common/sw/app_dram_bandwidth_prefill
python3 $APP/summarize.py simulation.log > prefill.csv
rm -f *.tdb
python3 $APP/plot.py .
```

A good run ends with `[dram-prefill] errors=0` and `SoftHier DRAM prefill: OK`.
`summarize.py` gives, for every point, the median time of the three runs, the
double-buffered time against the longer of the other two, the slowdown
against packed A, RedMulE's use of its peak and the iDMA's bandwidth.

## Regenerate the figure

```bash
APP_DIR="$PWD/pulp/pulp/chips/softhier/common/sw/app_dram_bandwidth_prefill"
python3 "$APP_DIR/plot.py"
```

`plot.py` reads `assets/data/hbm4/prefill.csv` and writes `time.png` into
`assets/figures/`. For a new run, `plot.py "$RUN_DIR"` draws it next to its
CSV (`--output-dir` changes this).
