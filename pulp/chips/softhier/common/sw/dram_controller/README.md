# DRAM controller: request order, queue depth, clusters and tile layouts

The [matmul](../app_dram_bandwidth_matmul/README.md) and
[layout](../app_dram_bandwidth_layout/README.md) sweeps, rerun with five DRAMSys
controller configurations and nothing else changed (same firmware, HBM4 timings and
address mapping), and three tests of [main.cpp](main.cpp): 1 to 16 clusters reading
one HBM channel together, tile layouts with the XOR swizzles of
[TileDRAM](https://arxiv.org/abs/2610.23767), and the same tiles from matrices with
other row lengths. The questions are whether a compiler should also choose **the
order** of a DMA's requests, how much **the controller's queue** changes the cost of a
layout, which layout **clusters sharing a channel** should use, whether **swizzling**
beats padding the matrix rows, and which **padding** each row length needs.

| Config | Scheduler | What it changes |
| --- | --- | --- |
| `frfcfs` | FR-FCFS, 512 requests per bank | nothing: the configuration of all the other results |
| `fifo` | FIFO per bank | no row-hit reordering inside a bank; the banks still work in parallel |
| `shared64` | FR-FCFS, 64 requests in total | a production-size queue (published HBM controllers have 32 to 64 entries) |
| `window16` | FR-FCFS, 16 requests in total | the controller sees few requests at a time |
| `inorder` | FIFO, strict command mux | reads leave in the order they arrived |

FR-FCFS serves first the requests that hit the row already open in their bank, then
the oldest; FIFO serves each bank's requests in arrival order. The configs are in
[configs/](configs/). Whatever the config, the controller holds at most 512 requests
of 32 B (DRAMSys' limit), and one cluster keeps at most 64 DMA bursts in flight.

## Results

The sweeps ran on 2026-12-10 (the 64-request config on 2026-12-11) and the tests of
main.cpp on 2026-12-13; all simulations passed the data check. Rerunning the
clusters test with different firmware moved its medians by 0.6% (median) and 10%
(most). The numbers are in [assets/data/](assets/data/): `bandwidth.csv` and
`activations.csv` (sweeps: median GB/s and row openings per sample), `clusters.csv`
(clusters test), `swizzle.csv` (tile layouts), `rows.csv` (other row lengths) and
`model.csv` (model check).

### One tile at a time: the order changes nothing, the queue does

![Tile loads with each controller](assets/figures/one_tile.png)

Each line is one controller loading tiles from 8 KiB matrix rows (Llama q_proj), as
in the matmul sweep; the x axis is the tile width. The orange dashed line (FIFO) lies
exactly on the black one (FR-FCFS).

- **FR-FCFS and FIFO give the same bandwidth** on 86 of the 88 single-stream points of
  both sweeps, and the same row openings on 87. Reordering the requests of one tile
  cannot open fewer rows: the rows a tile needs are fixed by its addresses, so the
  cost is set by the layout and the tile shape, not by the order.
- **The queue depth matters**: with 64 requests, the same loads are up to 31% slower
  (1 KiB tiles: 61.2 to 42.3 GB/s), and with 16 up to 4x slower (256 B tiles from
  4 KiB rows: 59.6 to 14.3 GB/s), with the same row openings. Too few requests cannot
  keep enough banks busy to hide the row openings.
- **Strictly in order** stops at about 23 GB/s even for 8 KiB tiles: it cannot let the
  two pseudo-channels transfer at the same time. No real controller works this way;
  it is shown as a lower bound.

### Two arrays read in turn: reordering pays

![Two arrays read in turn](assets/figures/two_arrays.png)

The layout sweep's `operand_distance` test reads two 32 KiB arrays 512 B at a time,
alternating (X, Y, X, Y...), like the two operands of a kernel. The x axis is the
distance between their starts.

| Distance | Bit it changes | Row openings per sample, FR-FCFS / FIFO |
| --- | --- | --- |
| one array | | 66 / 65 |
| 16 KiB, 32 KiB | row (14, 15) | 321 / 818, 265 / 643 |
| 64 KiB | bank (16) | 69 / 72 |
| 256 KiB, 1 MiB | row (18, 20) | 397 / 1024, 396 / 1024 |

When the distance changes only row bits, X and Y share every bank on different rows.
In arrival order, each switch from X to Y closes a row the next request reopens:
FIFO opens 2.5x more rows and loses 22-25% of the bandwidth. FR-FCFS sees several
requests per bank and serves the open row's ones first, so two arrays cost almost
the same as one. At 64 KiB the arrays use different banks and neither controller
pays.

### Clusters sharing a channel: give each cluster its own banks

![Clusters reading one HBM channel together](assets/figures/clusters.png)

1 to 16 clusters read one 4096 x 4096 BF16 weight matrix (8 KiB rows) from HBM
channel 0 at the same time, as in a decode GEMV split by output columns: cluster c
reads the 512 B column strip c, one 512 B line per matrix row. A sample moves 256 KiB
in total and lasts from the first cluster's start to the last one's end. The lines are
four layouts of the same strips, with the 64-request queue:

| Layout | Strip c |
| --- | --- |
| row-major | the matrix as it is: the strips side by side in each 8 KiB row |
| blocked | stored contiguously, the strips 2 MiB apart |
| staggered | blocked, moved by bank bits 13, 16 and 17 so the strips start in different banks |
| partitioned | in banks no other strip uses: bits 13, 16 and 17 pick 8 sets of 8 banks, the clusters split the sets (two clusters per set at 16) |

- **With the DRAMSys default (gray band) the layout hardly matters**: from 2 clusters
  up every layout reaches 51 to 62 GB/s, because 512 requests per bank let FR-FCFS
  regroup the requests of each row.
- **With 64 requests the layout decides**: at 8 clusters partitioned reaches 56 to 62
  GB/s, staggered 51, row-major and blocked 33-34. Partitioned's samples settle at
  about 57 or 61 GB/s with the same row openings, depending on the order in which the
  NoC delivers the clusters' requests: the median was 56 in the previous run, 62 in
  this one. Partitioned keeps the minimum of one row
  opening per 1 KiB (256 per sample) up to 8 clusters with every controller; at 8
  clusters blocked opens 7.7x more rows, because the strips use the same banks on
  different rows.
- **The clusters do not advance together**: channel 0 sits next to cluster 0 in the
  mesh, and the NoC serves near clusters first. With 16 clusters the first one
  finishes at 16 to 37% of the sample and the far corner of the mesh last, with every
  controller. Staggered separates only strips at the same point of their copy, so at
  8 clusters it opens 4.8x more rows than partitioned. Row-major saves row openings
  only if the clusters read a DRAM row together, so each cluster opens its own rows
  (3154 per sample at 16 clusters, where reading together would need 256).

| GB/s at 8 / 16 clusters | row-major | blocked | staggered | partitioned |
| --- | --- | --- | --- | --- |
| 512 requests per bank | 57 / 58 | 56 / 56 | 61 / 61 | 62 / 61 |
| FIFO per bank | 35 / 41 | 28 / 25 | 47 / 48 | 62 / 59 |
| 64 requests in total | 34 / 40 | 33 / 35 | 51 / 49 | 62 / 56 |
| 16 requests in total | 15 / 17 | 15 / 15 | 21 / 21 | 52 / 46 |

Partitioned is the only layout that keeps its bandwidth with every controller. 52 GB/s
is also what one cluster gets from the 16-request controller with any of these
layouts except row-major.

### Tile layouts: padding, XOR swizzles and TileDRAM

![Tile layouts per line width](assets/figures/swizzle.png)

One cluster reads tiles of 128 lines of 64 B to 2 KiB from a matrix with 256 KiB rows.
With a power-of-two row length every line of a tile falls in the same banks, on a
different DRAM row. A sample is 256 KiB (32 tiles of 64 B lines down to one of 2 KiB).
Ten placements of the same tiles:

| Layout | Line l of a tile | DMA copies per sample |
| --- | --- | --- |
| packed | the tile stored contiguously: the reference | one per tile (32 to 1) |
| row-major | at l x 256 KiB | one per tile |
| +64 B, +8 KiB +64 B | rows padded to 256 KiB + 64 B, or + 8 KiB + 64 B | one per tile |
| lm_head | rows of 256512 B (Llama 3 lm_head: 128256 BF16 values) | one per tile |
| spread | row-major, the line bits 18, 19, ... XORed into the bank bits a line leaves free (16, 17, 13, 8, 7, 6) | one per 4 lines (1024 to 32) |
| group | row-major, the line bits swapped with the column bits a line leaves free (9 to 12) | one per 4 lines |
| TileDRAM's pick | the layout TileDRAM's selection returns | 1024 |
| best, worst of the tie | of the layouts tied with it on all of TileDRAM's criteria, the fastest and slowest by model.py, counting the copies | 128; 4096 |

**TileDRAM's selection**, in [swizzle.py](swizzle.py), follows the paper (Sec. 4.3,
App. A.4 to A.7) on one tile's 32 B requests in the order the DMA issues them. It
tries every choice of 6 of the tile's coordinate bits as bank bits, and every such
choice with one more bit XORed in (364 to 73788 candidates per line size). For each it
builds the row-reuse kernel greedily, then ranks by fewest row conflicts, most banks
and fewest nonzero terms. Every line size ends in a tie: all the bit-selection
candidates (28 with 64 B lines, 1716 with 2 KiB) score the same, and TileDRAM keeps the
first it enumerates. Counting the copies each layout needs, the model predicts 1.2 to
64 GB/s across the tie.
[tile_layouts.h](tile_layouts.h) holds the three measured layouts per size.

**Address cost.** Each layout is read with the fewest 2D DMA copies its addresses
allow, and the core computes the addresses while it issues them, with the constant
shifts and masks a compiler would emit. The swizzled layouts run a second time with
the addresses precomputed in a table; the gap is the cost of the arithmetic.

![Cost of computing the addresses](assets/figures/swizzle_cost.png)

Median GB/s with the 64-request queue, addresses computed (precomputed in brackets):

| Layout | 64 B lines | 256 B | 1 KiB | 2 KiB |
| --- | --- | --- | --- | --- |
| packed | 60 | 60 | 60 | 60 |
| row-major | 2 | 6 | 20 | 29 |
| +64 B | 12 | 12 | 21 | 31 |
| +8 KiB +64 B | 34 | 33 | 40 | 50 |
| lm_head | 12 | 20 | 34 | 45 |
| spread | 5 (15) | 27 (34) | 54 (54) | 55 (55) |
| group | 3 (10) | 13 (35) | 48 (49) | 48 (47) |
| TileDRAM's pick | 8 (16) | 8 (16) | 8 (16) | 8 (16) |
| best of the tie | 61 (61) | 61 (60) | 61 (60) | 61 (62) |
| worst of the tie | 2 (4) | 1 (4) | 1 (4) | 1 (4) |

Reads (32 B) per sample and how DRAMSys served them, with the 64-request queue and
addresses computed. A hit finds its row open, a miss opens a closed bank, a conflict
first closes another row:

| Layout | 256 B lines: hits / misses / conflicts | openings | reads per opening | 2 KiB lines: hits / misses / conflicts | openings | reads per opening |
| --- | --- | --- | --- | --- | --- | --- |
| packed | 7936 / 64 / 192 | 256 | 32 | 7936 / 64 / 192 | 256 | 32 |
| row-major | 4096 / 8 / 4088 | 4096 | 2 | 7168 / 8 / 1016 | 1024 | 8 |
| +64 B | 4096 / 16 / 4080 | 4096 | 2 | 6976 / 16 / 1200 | 1216 | 6.7 |
| +8 KiB +64 B | 4096 / 64 / 4032 | 4096 | 2 | 6976 / 64 / 1152 | 1216 | 6.7 |
| lm_head | 4096 / 64 / 4032 | 4096 | 2 | 6976 / 64 / 1152 | 1216 | 6.7 |
| spread | 4096 / 64 / 4032 | 4096 | 2 | 7168 / 64 / 960 | 1024 | 8 |
| group | 7928 / 29 / 235 | 264 | 31 | 7936 / 8 / 248 | 256 | 32 |
| TileDRAM's pick | 7526 / 477 / 189 | 666 | 12 | 7538 / 467 / 187 | 654 | 13 |
| best of the tie | 7936 / 64 / 192 | 256 | 32 | 7936 / 64 / 192 | 256 | 32 |
| worst of the tie | 6732 / 1460 / 0 | 1460 | 5.6 | 7113 / 1079 / 0 | 1079 | 7.6 |

- **TileDRAM's criteria cannot tell its layouts apart.** Its tie runs from 1 to 61
  GB/s. The best by the model reads a sample in 128 copies of 2 KiB and reaches 61
  GB/s at every size, computed or precomputed, as fast as packed. The worst takes
  4096 copies of 64 B and reaches 1.2 to 1.6 GB/s (4 with precomputed addresses).
  Ranked without the copies, the model had picked as best a layout of 256 copies of 1
  KiB (40 GB/s computed, 59 precomputed), and as worst at 2 KiB one that opens the
  fewest rows possible and reaches 15 GB/s: each bank got 128 requests in a row, so
  the 64 in flight waited on one bank.
- **TileDRAM's pick is slow at every size**: it puts the lowest request bits on bank
  bits, so consecutive 32 B requests are never contiguous and a sample takes 1024
  copies of 8 x 32 B. That caps it at 16 GB/s with precomputed addresses and 8 GB/s
  with computed ones. Its extra openings are misses: its slow samples span several
  refreshes, which close every bank.
- **Computing the addresses costs up to 70%** when the copies are short: spread and
  group keep 31 to 38% of their bandwidth with 64 and 128 B lines. From 512 B
  (spread) or 1 KiB (group) the copies are long enough for the core to keep up, and
  the best TileDRAM layout (2 KiB copies) loses nothing.
- **Padding or swizzle depends on the line width.** Up to 256 B the best padding
  (+8 KiB +64 B: 33 to 34 GB/s, tFAW-bound) beats spread and group once their
  addresses are computed; from 512 B spread is ahead (34 to 55 GB/s against 27 to 50).
  The best TileDRAM layout gives 61 GB/s at every size, but it re-tiles the matrix
  like packed, which reaches 60 with one copy per tile. With 16 requests group keeps
  48 GB/s at 1 and 2 KiB, where padding and spread stay at 33 or less.
- **Fewer conflicts is not more bandwidth**: group opens as few rows as packed and
  runs at 3 to 48 GB/s, while spread opens 4 to 16 times more and is faster from 1
  KiB.

### Other row lengths: padding is usually enough

The same tiles (one cluster, 128 lines of 64 B to 2 KiB, 256 KiB per sample) from
matrices with six row lengths: 8 KiB, 64 KiB and 256 KiB, and three that are not powers
of two, Llama shapes in BF16: 22016 B (11008 values), 28 KiB (14336) and 256512 B
(128256, the lm_head above). Each row length is read

- as it is;
- padded by 64 B, 512 B, 2 KiB + 64 B or 8 KiB + 64 B, when that is at most 1/8 of the
  row;
- padded by what model.py predicts fastest with 64 requests: multiples of 64 B up to
  1/8 of the row and 16 KiB, chosen by `swizzle.py --header` into
  [tile_layouts.h](tile_layouts.h);
- with spread, where the row length leaves bank bits free above the line: every line
  width for 64 and 256 KiB rows, up to 256 B for the others.

![Rows as they are](assets/figures/rows_plain.png)

Each line is one row length, stored as it is, with the 64-request queue. Dashed lines
are the row lengths that are not powers of two.

![Best layout per row length](assets/figures/rows_best.png)

The same, with the fastest of the paddings and spread at each point.

Median GB/s with the 64-request queue: as it is → best layout (model's padding):

| Row length | 64 B lines | 256 B | 1 KiB | 2 KiB |
| --- | --- | --- | --- | --- |
| 8 KiB | 13 → 34 (34) | 25 → 33 (33) | 42 → 42 (41) | 55 → 55 (55) |
| 22016 B | 13 → 34 (34) | 33 → 34 (33) | 42 → 46 (46) | 44 → 55 (55) |
| 28 KiB | 13 → 32 (32) | 32 → 32 (32) | 45 → 45 (45) | 45 → 45 (45) |
| 64 KiB | 7 → 33 (33) | 23 → 34 (34) | 54 → 54 (54) | 55 → 55 (55) |
| 256512 B | 12 → 34 (29) | 20 → 31 (31) | 34 → 41 (41) | 45 → 55 (55) |
| 256 KiB | 2 → 34 (31) | 6 → 33 (31) | 20 → 54 (41) | 29 → 55 (55) |

- **Row lengths that are not powers of two skew themselves.** As they are, 22016 B and
  28 KiB rows reach 32 to 34 GB/s from 256 B lines, as fast as any padding. The bad
  case is a long power of two: 256 KiB rows run at 2 to 29 GB/s, 64 KiB rows at 7 with
  64 B lines.
- **Up to 512 B lines the ceiling is about 34 GB/s** (tFAW: each line opens its own
  row), and padding only reaches it. 64 B is enough for 8 KiB, 22016 B, 28 KiB and
  256512 B rows. 64 and 256 KiB rows need more (4416 B, 8 KiB + 64 B): 64 B moves their
  lines across 8 banks only.
- **Row openings do not explain it.** With 64 B lines every layout opens 4096 rows (2
  reads each) and runs at 2 to 34 GB/s: what changes is how many banks share them.
  With 2 KiB lines and 256 KiB rows, row-major and spread open 1024 rows each and run
  at 29 and 55 GB/s.
- **From 1 KiB lines padding matters less**: 8, 28 and 64 KiB rows gain nothing,
  22016 B and lm_head rows gain 11 to 25% (up to 55 GB/s with 2 KiB lines), and 256
  KiB rows go from 20 to 29 GB/s as they are to 41 to 55. A wrong padding costs up to
  10%: 2 KiB + 64 B on 28 KiB rows gives 41 GB/s with 2 KiB lines, 45 as they are.
- **The model's padding** is within 5% of the best measured padding on 32 of 36
  points, and beats every fixed padding by more than 5% on 10, by up to 26% (64 KiB
  rows with 64 B lines: 33 GB/s against 26). With 2 KiB lines it reaches 55 GB/s on
  lm_head and 256 KiB rows, where the best fixed padding gives 45 and 50. It misses by
  6 to 15%
  only up to 256 B lines on 256 KiB and lm_head rows, where its padding reaches 29 to
  32 GB/s and the best 34.
- **Spread wins only on 256 KiB rows with 1 KiB lines** (54 GB/s against 41 padded);
  with 2 KiB lines the model's padding beats it (55 against 52). Up to 256 B lines it gets 3 to 26 GB/s with every controller: the core
  issuing its copies and computing their addresses is the limit, not the DRAM.
- **The queue sets how much the layout matters.** With 512 requests per bank the best
  layouts reach 34 GB/s up to 512 B and 61 to 62 from 1 KiB, and only the long powers
  of two as they are fall behind. With 16 requests every layout stays at 12 to 14, 21
  or 30 to 33 GB/s, and only 256 KiB rows as they are stand out (1.4 GB/s). The
  64-request queue is where the choice matters.

### A model of the bandwidth from the addresses

![Model check](assets/figures/model.png)

[model.py](model.py) predicts the bandwidth of a DMA read from its addresses alone. It
splits the read into 32 B requests, maps them with the address mapping, cuts them into
the windows the controller can see (16, 64 or 512 requests) and counts in each window
the row openings (FR-FCFS: one per row not already open; FIFO: one per row switch) and
the banks with work. The bandwidth is the lowest of five limits:

| Limit | Bandwidth |
| --- | --- |
| data bus | 32 GB/s per pseudo-channel, less if few of its bank groups have work (tCCD_L) |
| bank cycle | banks with work x bytes per row opening / time a bank holds a row |
| tFAW | pseudo-channels with work x 4 row openings x bytes per opening / 15 ns |
| queue | requests in the queue x 32 B / time each holds its entry (8 ns if its row is open, 36 ns if not) |
| issue | bytes per DMA copy / time the core takes to issue one copy |

A bank holds a row for at least tRC (45 ns): it opens it (tRCD, 19.5 ns), reads it,
then waits tRTP and closes it (6 + 16.5 ns). In a DRAMSys trace of the 64-request
runs, reads of one open row come 3.9 ns apart, since the other banks' reads share the
data bus: with 8 reads per opening a bank reopens every 70 ns, and when the next
requests in the queue want the same banks, that time is not hidden. The model uses 4
ns. Its three other constants (the two times, and that a small queue sees 1.25 times
its size of the stream) are fitted on the 16- and 64-request runs of the two sweeps.
Each dot is one point of the two sweeps with one cluster.

The core issues each copy in a loop of the firmware: at 1 GHz and one instruction per
cycle, a copy takes as many ns as the loop has instructions, plus 4 per multiplication
(Snitch waits for its result). [issue_cycles.py](issue_cycles.py) counts them in the
compiled firmware: 16 to 18 per copy from a table, 25 to 80 with the addresses
computed. On the 58 points the core limits, the measured time per copy is within 3% of
the count on 57 (9% on the last). A compiler knows the loop it emits, so it can count
the same way. The issue limit is the lowest when copies are short: 64 B copies at 16
ns are 4 GB/s, and a copy needs 1 KiB to reach 64 GB/s.

- 82 to 86 of 88 points are within 15% with every controller, all of them within 25%
  with 64 requests, and the row openings are within 5% on 87 to 88 of 88.
- The bank cycle matters with 64 requests: with tRC instead, 73 of 88 points were
  within 15% and matmul loads up to 29% optimistic. The misses left are matmul loads
  with 64 and 128 B runs, up to 18% pessimistic.
- It ranks the tile shapes well with every controller (rank correlation 0.92 to
  0.996), which is what choosing a layout needs.
- For several clusters it needs the order in which their requests arrive, which the
  NoC sets. It holds where that order cannot matter, the partitioned layout up to 8
  clusters (row openings exact, bandwidth within 15% on 16 of 16 points). Where
  clusters share banks it assumes that they advance together, and it is wrong.
- On the tile layouts it predicts the row openings of the row and swizzle layouts
  exactly and the bandwidth within 15% on 85 of 90 points with 64 requests (81 to 86
  with the other queues), addresses computed or from a table; without the issue limit
  53. It underestimates group up to 256 B lines from a table (8 to 26 GB/s predicted,
  10 to 35 measured). On TileDRAM's tie it is within 5%: the best by the model is the
  fastest measured (61 GB/s, 64 predicted) and the worst the slowest (1.2 to 1.6).
- On the rows test it is within 15% on 182 of 186 padded points with 16 requests, 170
  and 171 with 512 per bank and FIFO, and 178 with 64 requests (141 with tRC), and on 24 of 24
  spread points with every queue (6 to 12 without the issue limit). With 64 requests
  it errs by up to 23%; with tRC it was optimistic by up to 64% (256 KiB rows padded
  by 2 KiB: 54 GB/s predicted, 33 measured) and picked that padding.

### Take-home

- For one tile at a time, the compiler should choose the layout and the tile shape;
  reordering the DMA's requests gains nothing with any of these controllers.
- The order matters only when several streams share banks. A deep FR-FCFS controller
  hides it; a simpler one or a production-size queue does not. Base addresses that
  differ in a bank bit (64 KiB here) avoid it.
- When clusters share a channel, give each cluster its own banks: fix the bank bits
  above the DMA line per cluster (13, 16 and 17 here). Do not count on the clusters
  advancing together: with a 64-request queue and 8 clusters, staggered starts reach
  51 GB/s and row-major and blocked 33 to 34, against 56 to 62 for partitioned.
- Evaluate layouts with a production-size queue: the DRAMSys default (512 requests
  per bank) hides most of these costs and makes every layout look alike.
- Swizzles and padding are both candidates, but on a DMA machine count the copies and
  the address arithmetic: a swizzle that splits a tile into many short copies loses up
  to 70% to them, and up to 256 B the right padding beats spread and group.
- Most row lengths need no swizzle: those that are not powers of two are fast as they
  are from 256 B lines, and a padding of 64 B to 8 KiB + 64 B fixes the others up to
  512 B lines. Spread pays only for long power-of-two rows read in lines of 1 KiB or
  more. A model-chosen padding gets within 5% of the best on 32 of 36 points.
- TileDRAM's criteria (row conflicts, banks, sparsity) leave hundreds of layouts tied,
  from 1 to 61 GB/s here, and its own pick reaches 8 (16 precomputed). Rank the
  candidates by predicted bandwidth instead, including the DMA copies: the model's
  best of the tie reaches 61 GB/s, as fast as packed.
- The model predicts these costs from the addresses and the cycles of the loop that
  issues the copies, both of which a compiler knows, so it can rank layouts without
  simulating. It is still pessimistic, by up to 26%, on group with short lines.

## Run

From the SDK root, in a shell set up as in the [SoftHier guide](../../../README.md#setup),
after building the firmware of both sweeps into `build/sh_runs/layout` and
`build/sh_runs/matmul` (see their READMEs):

```bash
bash pulp/pulp/chips/softhier/common/sw/dram_controller/run.sh
python3 pulp/pulp/chips/softhier/common/sw/dram_controller/model.py
python3 pulp/pulp/chips/softhier/common/sw/dram_controller/plot.py
```

`run.sh` builds main.cpp, runs the two sweeps and main.cpp with every config (14
simulations, 8 at a time: about two hours) and merges the results into `assets/data/`
with `collect.py`. Set `RUNS` to run only some of them (for example
`RUNS="controller.shared64 layout.fifo"`; the merge needs all of them), `JOBS` to change
how many run at a time and `OUT` to change where the runs go
(`build/sh_runs/controller/`). `run.sh` also writes `issue_cycles.csv`, the cycles
per copy of main.cpp's firmware (`issue_cycles.py`, needs the RISC-V `objdump` and `nm`
on the path). `model.py` writes `model.csv` (`--fit` refits its three constants) and
`plot.py` draws `assets/figures/`. `swizzle.py` runs TileDRAM's
selection and the padding search of the rows test; `swizzle.py --header` rewrites
`tile_layouts.h` (about 8 minutes, needs numpy). The DRAMSys traces (`*.tdb`, the
command timing of every request) of the 64-request runs stay in each run's folder,
only for the channels the samples read (about 5 GB for main.cpp): `TRACES` lists the
configs to keep them for, empty for none.
