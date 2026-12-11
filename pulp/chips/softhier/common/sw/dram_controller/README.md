# DRAM controller: request order, queue depth and clusters sharing a channel

The [matmul](../app_dram_bandwidth_matmul/README.md) and
[layout](../app_dram_bandwidth_layout/README.md) sweeps, rerun with five DRAMSys
controller configurations and nothing else changed (same firmware, HBM4 timings and
address mapping), and a test where 1 to 16 clusters read one HBM channel together
([main.cpp](main.cpp)). The questions are whether a compiler should also choose
**the order** of a DMA's requests, how much **the controller's queue** changes the
cost of a layout, and which layout **clusters sharing a channel** should use.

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

The sweeps ran on 2026-12-10 (the 64-request config on 2026-12-11) and the clusters
test on 2026-12-11; all simulations passed the data check. A second run of the
clusters test, with firmware that differed only in instruction timing, moved its
medians by 0.3% (median) and 7% (most). The numbers are in
[assets/data/](assets/data/): `bandwidth.csv` and `activations.csv` (sweeps: median
GB/s and row openings per sample), `clusters.csv` (clusters test) and `model.csv`
(model check).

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
- **With 64 requests the layout decides**: at 8 clusters partitioned reaches 62 GB/s,
  staggered 51, row-major and blocked 33-34. Partitioned keeps the minimum of one row
  opening per 1 KiB (256 per sample) up to 8 clusters with every controller; at 8
  clusters blocked opens 7.7x more rows, because the strips use the same banks on
  different rows.
- **The clusters do not advance together**: channel 0 sits next to cluster 0 in the
  mesh, and the NoC serves near clusters first. With 16 clusters the first one
  finishes at 20 to 42% of the sample and the far corner of the mesh last, with every
  controller. Staggered separates only strips at the same point of their copy, so at
  8 clusters it opens 4.8x more rows than partitioned. Row-major saves row openings
  only if the clusters read a DRAM row together, so each cluster opens its own rows
  (3174 per sample at 16 clusters, where reading together would need 256).

| GB/s at 8 / 16 clusters | row-major | blocked | staggered | partitioned |
| --- | --- | --- | --- | --- |
| 512 requests per bank | 57 / 58 | 57 / 56 | 62 / 61 | 62 / 56 |
| FIFO per bank | 35 / 41 | 27 / 25 | 47 / 48 | 62 / 60 |
| 64 requests in total | 34 / 39 | 33 / 34 | 51 / 52 | 62 / 56 |
| 16 requests in total | 16 / 17 | 15 / 15 | 21 / 21 | 52 / 47 |

Partitioned is the only layout that keeps its bandwidth with every controller. 52 GB/s
is also what one cluster gets from the 16-request controller with any of these
layouts except row-major.

### A model of the bandwidth from the addresses

![Model check](assets/figures/model.png)

[model.py](model.py) predicts the bandwidth of a DMA read from its addresses alone. It
splits the read into 32 B requests, maps them with the address mapping, cuts them into
the windows the controller can see (16, 64 or 512 requests) and counts in each window
the row openings (FR-FCFS: one per row not already open; FIFO: one per row switch) and
the banks with work. The bandwidth is the lowest of four limits:

| Limit | Bandwidth |
| --- | --- |
| data bus | 32 GB/s per pseudo-channel, less if few of its bank groups have work (tCCD_L) |
| tRC | banks with work x bytes per row opening / 45 ns |
| tFAW | pseudo-channels with work x 4 row openings x bytes per opening / 15 ns |
| queue | requests in the queue x 32 B / time each holds its entry (8 ns if its row is open, 38 ns if not) |

Its three constants (the two times, and that a small queue sees 1.25 times its size
of the stream) are fitted on the 16-request runs only. Each dot is one point of the
two sweeps with one cluster.

- 84 to 85 of 88 points are within 15% with the 16-request (fitted), 512-per-bank and
  FIFO controllers, and the row openings are within 5% on 87 to 88 of 88.
- With the 64-request controller, never used for fitting, 73 of 88 are within 15% and
  86 within 25%. The misses are matmul loads, up to 29% optimistic: all the banks in
  the queue open their next rows at the same time, and 64 requests cannot hide it.
- It ranks the tile shapes well with every controller (rank correlation 0.92 to 0.99),
  which is what choosing a layout needs.
- For several clusters it needs the order in which their requests arrive, which the
  NoC sets. It holds where that order cannot matter, the partitioned layout up to 8
  clusters (row openings exact, bandwidth within 15% on 15 of 16 points). Where
  clusters share banks it assumes that they advance together, and it is wrong.

### Take-home

- For one tile at a time, the compiler should choose the layout and the tile shape;
  reordering the DMA's requests gains nothing with any of these controllers.
- The order matters only when several streams share banks. A deep FR-FCFS controller
  hides it; a simpler one or a production-size queue does not. Base addresses that
  differ in a bank bit (64 KiB here) avoid it.
- When clusters share a channel, give each cluster its own banks: fix the bank bits
  above the DMA line per cluster (13, 16 and 17 here). Do not count on the clusters
  advancing together: with a 64-request queue and 8 clusters, staggered starts lose
  17% of the bandwidth, row-major and blocked about 45%.
- Evaluate layouts with a production-size queue: the DRAMSys default (512 requests
  per bank) hides most of these costs and makes every layout look alike.
- The model predicts these costs from the addresses, so a compiler can rank layouts
  without simulating; it needs an exposed-latency term to be exact with a 64-request
  queue.

## Run

From the SDK root, in a shell set up as in the [SoftHier guide](../../../README.md#setup),
after building the firmware of both sweeps into `build/sh_runs/layout` and
`build/sh_runs/matmul` (see their READMEs):

```bash
bash pulp/pulp/chips/softhier/common/sw/dram_controller/run.sh
python3 pulp/pulp/chips/softhier/common/sw/dram_controller/model.py
python3 pulp/pulp/chips/softhier/common/sw/dram_controller/plot.py
```

`run.sh` builds the clusters test, runs the two sweeps and the clusters test with
every config (14 simulations, 8 at a time: about an hour) and merges the results into
`assets/data/` with `collect.py`. Set `RUNS` to run only some of them (for example
`RUNS="clusters.shared64 layout.fifo"`; the merge needs all of them), `JOBS` to change
how many run at a time and `OUT` to change where the runs go
(`build/sh_runs/controller/`). `model.py` writes `model.csv` (`--fit` refits its three
constants) and `plot.py` draws `assets/figures/`.
