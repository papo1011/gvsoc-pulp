# Local HBM bandwidth: data layout

How much does the layout of a matrix cost, with the DRAM address mapping fixed?
The DM core of cluster 0 loads tile columns from matrices with different row
lengths, and two arrays read in turn, from its own HBM channel. There is no
compute: only the loads.

**In short**

- **Power-of-two rows from 16 KiB collapse.** A tile 256 B wide loads at
  8–23 GB/s instead of 62.8 GB/s for the same bytes packed; 32 B wide, at
  0.8–2.9 GB/s instead of 30.4.
- **The cause is the address mapping.** Rows a power of two apart differ only
  in row and bank bits, so every tile row opens a new DRAM row in the same few
  banks.
- **A small pad fixes most of it.** Padding a 256 KiB row by 8 KiB + 64 B (3%
  more memory) gives 16.5 and 33.8 GB/s instead of 0.8 and 8.0: the most the
  DRAM allows when every tile row opens a new DRAM row.

> **Simulator setup.** As in the
> [sequential sweep](../app_dram_bandwidth_sequential/README.md): DRAMSys with
> the repository's HBM4 timings, asynchronous wide-port arbiter, iDMA writing
> read data to TCDM in 512 B chunks.

## What is measured

**row_length:** a 2D DMA reads a tile column, `run` bytes (32 or 256) from each
of up to 256 matrix rows, `stride` bytes apart; a sample is eight such copies
issued back to back with one wait. The row lengths are the powers of two from
16 KiB to 1 MiB, and around 256 KiB the row padded by 64 B and by 8 KiB + 64 B
and a row of Llama-3-8B's `lm_head` (128256 BF16 values, 256512 B). The
reference reads the same bytes packed (stride = run).

**operand_distance:** two arrays read in turn, 512 B of each, like the two
operands of a kernel, at different distances between their starts.

**bandwidth = bytes of the sample / elapsed time**, five samples per point,
each on lines no earlier sample read, after an untimed pseudo-random wait that
keeps them from locking onto the DRAM refresh
([why](../app_dram_bandwidth_sequential/README.md#why-small-copies-are-noisy)).
After timing, the app checks the last copy of each sample against the pattern
written at setup. Code: [main.cpp](main.cpp).

## Results

One run on 2026-12-06; all 145 samples passed the data check. The numbers are
in [assets/data/hbm4/](assets/data/hbm4/), with the memspec of the run.

### Power-of-two rows

![Power-of-two matrix rows](assets/figures/collapse.png)

Solid lines: tile loads at each power-of-two row length, for tiles 32 B and
256 B wide. Dashed: the same bytes read packed. Both axes are logarithmic.

The mapping (see the [matmul sweep](../app_dram_bandwidth_matmul/README.md#why-where-the-addresses-land))
picks the pseudo-channel and the bank group with address bits 6–8 and 13, the
bank with bits 16–17, and only the row with bits 14–15 and from 18 up. Rows
2^p bytes apart differ only from bit p up: from 16 KiB the tile rows stay in
one pseudo-channel and bank group, at 128 KiB in two banks, from 256 KiB in a
single bank. So the curve has three steps, and 32 KiB and 512 KiB sit on the
step of their neighbours. Each tile row opens a new DRAM row, and a bank opens
one every 45 ns (`tRC`): 32 B / 45 ns = **0.7 GB/s**, the 0.8 GB/s measured at
256 KiB. From 512 KiB the region holds fewer matrix rows (96, then 48), so the
eight copies of a sample come back to rows that are still open and the
bandwidth rises a little.

### Fixes

![Fixing a 256 KiB row](assets/figures/fixes.png)

Rows of about 256 KiB: a power of two, padded, or of a length that is not a
power of two. Dashed: the same bytes packed.

- **+64 B** moves the pseudo-channel and bank-group bits from one tile row to
  the next, but never the bank bits: 10× faster for 32 B tiles, 2.2× for 256 B.
- **+8 KiB + 64 B** also moves bank-group bit 13 and, every eight rows, the
  bank: all 64 banks, 16.5 and 33.8 GB/s.
- **The `lm_head` row** (256512 B) is a multiple of 512 B, so it leaves bits
  6–8 unchanged: 33.4 GB/s with 256 B tiles, which span bits 6 and 7
  themselves, but 5.6 with 32 B tiles.

Spread over the banks, every tile row still opens a DRAM row, and a
pseudo-channel opens at most four rows every 15 ns (`tFAW`):
2 × 4 × 32 B / 15 ns = **17.1 GB/s** for 32 B tiles and
2 × 4 × 64 B / 15 ns = **34.1 GB/s** for 256 B tiles (64 B per opening). The
8 KiB + 64 B pad reaches both. Packed rows go faster because they read whole
DRAM rows; wider tiles move the ceiling up (see the matmul sweep).

| Row length | 32 B tiles | 256 B tiles |
| --- | ---: | ---: |
| packed (reference) | 30.4 GB/s | 62.8 GB/s |
| 16 KiB | 2.8 GB/s | 22.6 GB/s |
| 32 KiB | 2.8 GB/s | 23.0 GB/s |
| 64 KiB | 2.9 GB/s | 23.4 GB/s |
| 128 KiB | 1.6 GB/s | 14.4 GB/s |
| 256 KiB | 0.8 GB/s | 8.0 GB/s |
| 512 KiB | 0.9 GB/s | 10.2 GB/s |
| 1 MiB | 1.4 GB/s | 11.0 GB/s |
| 256 KiB + 64 B | 8.5 GB/s | 17.6 GB/s |
| 256 KiB + 8 KiB + 64 B | 16.5 GB/s | 33.8 GB/s |
| 256512 B (`lm_head`) | 5.6 GB/s | 33.4 GB/s |

### Two arrays read in turn

| Distance between the arrays | DRAM row openings per 64 KiB | Bandwidth |
| --- | ---: | ---: |
| one array (reference) | 64 | 23.9 GB/s |
| 64 KiB: differ in a bank bit | 72 | 23.9 GB/s |
| 16 KiB to 1 MiB: differ only in row bits | 356–412 | 23.2–23.9 GB/s |

At distances that change only row bits the two arrays share their banks, and
each switch closes the row the other one still needs: five to six times more
row openings. **This run cannot show what that costs**: issuing 64 small copies per
sample limits one cluster to about 24 GB/s, the reference included, and the
DRAM is idle more than half of the time. Several clusters on one channel would
load it enough to tell.

## For the compiler

- **Avoid power-of-two matrix rows of 16 KiB and more under narrow tiles**, or
  pad them so that the pad also changes the bank-group and bank bits (8 KiB +
  64 B here).
- **Place arrays read together at distances that differ in a bank bit**, not
  only in row bits.

## Build and run

From the SDK root, in a shell set up as in the [SoftHier guide](../../../README.md#setup)
and after `make sh-hw`; the simulation takes about 12 minutes:

```bash
make sh-sw app=pulp/pulp/chips/softhier/common/sw/app_dram_bandwidth_layout
make sh-run SH_TRACE_ARGS= RUN_DIR=build/sh_runs/layout
```

Then, to analyse the run:

```bash
cd build/sh_runs/layout
APP=../../../pulp/pulp/chips/softhier/common/sw/app_dram_bandwidth_layout
python3 $APP/summarize.py simulation.log > bandwidth.csv
python3 $APP/query_dram.py simulation.log . > dram.csv
rm -f *.tdb
python3 $APP/plot.py .
```

A good run ends with `[dram-layout] errors=0` and `SoftHier DRAM layout: OK`.
`summarize.py` gives the median, min and max bandwidth of every point;
`query_dram.py` counts the DRAM reads, row openings and banks of every sample
in the channel 0 database. In both CSVs, packed rows and one array alone
appear as stride = run.

## Regenerate the figures

```bash
APP_DIR="$PWD/pulp/pulp/chips/softhier/common/sw/app_dram_bandwidth_layout"
python3 "$APP_DIR/plot.py"
```

`plot.py` reads `assets/data/hbm4/bandwidth.csv` and writes `collapse.png` and
`fixes.png` into `assets/figures/`. For a new run, `plot.py "$RUN_DIR"` draws
them next to its CSVs (`--output-dir` changes this).
