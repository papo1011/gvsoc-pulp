# Local HBM bandwidth: data layout

Which data layouts does the HBM address mapping handle badly? This app reads
layouts that send every read to a new row in the same few banks: tile column
loads from long matrix rows, and two arrays read in turn. The DM core of
cluster 0 copies them from HBM 0 into TCDM with 2D DMAs. There is no compute:
only the loads.

> **Simulator setup.** As in the
> [sequential sweep](../app_dram_bandwidth_sequential/README.md): DRAMSys with
> the repository's HBM4 timings, asynchronous wide-port arbiter, iDMA writing
> read data to TCDM in 512 B chunks. One cluster reads its own channel.

## The address mapping

DRAMSys (`am_hbm4_emu_16Gb_pc_brc.json`) splits a channel address like this:

| Address bits | Select |
| --- | --- |
| 0–5 | 64 B of one row (two 32 B bursts) |
| 6 | the pseudo-channel |
| 7–8, 13 | the bank group |
| 9–12 | more columns of the same row |
| 14–15, 18 and up | the row |
| 16–17 | the bank |

Bits 6, 7–8, 13 and 16–17 pick one of the channel's 64 banks (2
pseudo-channels × 8 bank groups × 4 banks); bits 14–15 and from 18 up pick only
the row. Lines `stride` bytes apart differ by multiples of the stride, so a
stride of 2^p never changes the bits below p: **from 16 KiB (2^14) on,
consecutive lines stay in the same pseudo-channel and bank group; from 256 KiB
(2^18) on, in the same bank, each in a new row.** A bank opens a row at most
every 45 ns (`tRC`), and each pseudo-channel at most four rows every 15 ns
(`tFAW`).

## What is measured

A sample issues its 2D copies back to back and waits once:
**bandwidth = bytes of the sample / elapsed time.** Five samples per point, each
reading lines no earlier sample read, after an untimed pseudo-random wait of
0–3.9 µs that keeps them from locking onto the DRAM refresh
([why](../app_dram_bandwidth_sequential/README.md#why-small-copies-are-noisy)).

**row_length** reads a tile column: `run` bytes from each matrix row, rows
`stride` bytes apart, in eight copies of up to 256 rows (48 at 1 MiB, the rows
that fit in the 48 MiB region). After a full pass down the column, the copies
move `run` bytes right, to the next tile column. Runs of 32 B (one burst) and
256 B.

| Row length (stride) | Changes between lines |
| --- | --- |
| 16 KiB | row bits 14–15, then bank bits 16–17 |
| 64 KiB | bank bits 16–17, then the row |
| 256 KiB, 1 MiB | the row only |
| 256512 B | bits 9 and up, so also bank group 13 and the bank: a row of Llama-3-8B's `lm_head` (128256 BF16 values) |
| 256 KiB + 64 B | bits 6 and up: the worst stride padded by 64 B |

**operand_distance** reads two arrays in turn, 512 B of each
(`A₀ B₀ A₁ B₁ …`), like the two operands of a kernel: 32 KiB of each per
sample, in 64 copies of 1 KiB. What varies is the distance between their
starts: 16, 32, 256 KiB and 1 MiB change only row bits, 64 KiB a bank bit,
1 MiB + 64 B also the pseudo-channel. One array alone is the reference.

After timing, the app checks the last copy of each sample against the pattern
written at setup. Code: [main.cpp](main.cpp).

## Build and run

From the SDK root, in a shell set up as in the [SoftHier guide](../../../README.md#setup)
and after `make sh-hw`; the simulation takes about 7 minutes:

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
`query_dram.py` counts, for every sample, the DRAM reads, row openings and
banks in the channel 0 database.

## Results

One run on 2026-12-03; all 95 samples passed the data check. The numbers are in
[assets/data/hbm4/](assets/data/hbm4/), with the memspec of the run (in the
CSVs, one array appears as stride 512).

### Tile column loads (`row_length`)

![Tile column loads](assets/figures/bandwidth.png)

Median bandwidth of five samples for each row length and run. Left of the
dotted line the power-of-two rows, right the two controls; the dashed line is
the channel's 64 GB/s.

| Row length | 32 B runs | 256 B runs |
| ---: | ---: | ---: |
| 16 KiB | 2.8 GB/s | 22.6 GB/s |
| 64 KiB | 2.9 GB/s | 23.4 GB/s |
| 256 KiB | 0.8 GB/s | 8.0 GB/s |
| 1 MiB | 1.4 GB/s | 11.0 GB/s |
| 256512 B (`lm_head`) | 5.6 GB/s | 33.4 GB/s |
| 256 KiB + 64 B | 8.5 GB/s | 17.6 GB/s |

**Power-of-two rows collapse.** In every point each line opens a new row
(`dram.csv`: one 32 B burst per opening with 32 B runs, two with 256 B runs),
so what matters is how many banks share the openings.

- **16 KiB:** 32 B runs go to 4 banks, 4 × 32 B / 45 ns = **2.8 GB/s**, as
  measured. A 256 B run spans bits 0–7: 4 banks per line, 64 B per opening, so
  16 × 64 B / 45 ns = 22.8 GB/s (measured 22.6). 64 KiB behaves the same.
- **256 KiB:** a whole pass down the column stays in one bank,
  32 B / 45 ns = **0.7 GB/s** (measured 0.8), about 1% of the channel. 1 MiB
  does a little better because its copies are short (48 rows): several tile
  columns, in other pseudo-channels and bank groups, are read at once.
- **`lm_head` row:** with 256 B runs it reaches all 64 banks; the limit is then
  `tFAW`, 2 × 4 × 64 B / 15 ns = **34.1 GB/s** (measured 33.4).
- **64 B of padding** moves the pseudo-channel and bank-group bits from line to
  line: 0.8 → 8.5 GB/s for 32 B runs, 8.0 → 17.6 GB/s for 256 B. It never
  reaches bank bits 16–17, so it stays at 16 banks, below the `lm_head` row.

![Banks used](assets/figures/banks.png)

How many of the channel's 64 banks the reads of a sample touched (median of
five samples, from `dram.csv`). Power-of-two rows use 4 to 32, the `lm_head`
row with 256 B runs all 64. The count covers all eight copies of a sample,
which move to the next tile column after each pass; one pass alone keeps fewer
banks busy at the same time (a single one at 256 KiB).

### Two arrays read in turn (`operand_distance`)

![Row openings](assets/figures/row_openings.png)

DRAM row openings per sample (median), for each distance between the arrays;
grey is one array alone. The dashed line is the minimum: 64 KiB read means 64
DRAM rows of 1 KiB. One array and 64 KiB sit exactly on it.

| Distance | Changes | Row openings | Bursts per opening | Bandwidth |
| --- | --- | ---: | ---: | ---: |
| one array | – | 64 | 32 | 23.9 GB/s |
| 16 KiB | row bit 14 | 361 | 5.7 | 23.7 GB/s |
| 32 KiB | row bit 15 | 356 | 5.8 | 23.9 GB/s |
| 64 KiB | bank bit 16 | 64 | 32 | 23.9 GB/s |
| 256 KiB | row bit 18 | 411 | 5.0 | 23.2 GB/s |
| 1 MiB | row bit 20 | 411 | 5.0 | 23.2 GB/s |
| 1 MiB + 64 B | row bit 20, pseudo-channel | 412 | 5.0 | 23.2 GB/s |

A 512 B block covers bits 0–8, so the blocks of A and B always share
pseudo-channels and bank groups 7–8. When the distance changes only row bits,
B's block falls in the banks of A's block, in another row: each switch closes a
row the other array still needs. **About six times more openings**: 5 to 6
bursts per opening instead of 32. At 64 KiB the arrays differ in bank bit 16
and each keeps its own rows open. Shifting B by 64 B more does not help: the block
already covers bit 6.

**The bandwidth does not show it.** Every distance gets 23.2–23.9 GB/s, like one
array: here the 64 small copies per sample set the pace, not the DRAM, whose
data bus is busy only about 40% of the time. The extra openings fit in the idle
time. With more traffic on the channel (larger copies, other clusters) they
would cost bandwidth; this run does not measure that.

### For the compiler

- **Avoid power-of-two matrix rows of 16 KiB and more under narrow tiles**, e.g.
  rows of 8192 BF16 values (the 8192-wide layers of Llama-3-70B). Shorter rows:
  see the [matmul sweep](../app_dram_bandwidth_matmul/README.md).
- **Or pad them:** 64 B already gives 2–10×. A pad that also changes bank-group
  bit 13 and bank bits 16–17 between rows should reach the `lm_head` level; not
  measured yet.
- **Place operands read together at distances that differ in a bank bit**
  (16–17), not only in row bits: 64 KiB apart kept the openings at the minimum.
- **Or change the mapping:** XOR-ing the bank bits with row bits (DRAMSys
  supports it) spreads power-of-two strides in hardware, without padding. Not
  tested here.

**What this sweep leaves out:** compute, writes of results, other clusters on
the NoC and on the channel. It measures load bandwidth, not kernel time.

## Regenerate the figures

```bash
APP_DIR="$PWD/pulp/pulp/chips/softhier/common/sw/app_dram_bandwidth_layout"
python3 "$APP_DIR/plot.py"
```

`plot.py` reads `assets/data/hbm4/` and writes every chart into
`assets/figures/`; `banks.png` and `row_openings.png` need `dram.csv`. For a new
run, `plot.py "$RUN_DIR"` draws the charts next to its CSVs (`--output-dir`
changes this).
