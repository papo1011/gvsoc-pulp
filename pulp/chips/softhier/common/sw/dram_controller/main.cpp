// Copyright 2026 ETH Zurich and University of Bologna.
// Licensed under the Apache License, Version 2.0, see LICENSE for details.
// SPDX-License-Identifier: Apache-2.0
//
// Clusters sharing one HBM channel: 1 to 16 clusters read one weight matrix from
// HBM channel 0 at the same time, as when the clusters of a decode GEMV split the
// output columns of a 4096 x 4096 BF16 matrix (8 KiB rows). Cluster c reads the
// 512 B wide column strip c: 256 outputs, one 512 B line per matrix row. Four
// layouts of the same strips:
//
//   row_major    the matrix as it is: the strips sit side by side in every 8 KiB
//                row, so the clusters read different columns of the same DRAM rows.
//   blocked      each strip stored contiguously, the strips 2 MiB apart: every
//                cluster reads one sequential stream, and the streams use the same
//                banks at the same time, in different rows.
//   staggered    blocked, with strip c moved by bank-group bit 13 and bank bits 16
//                and 17 of the address mapping (am_hbm4_emu_16Gb_pc_brc.json), so
//                that at most two strips use the same banks at the same time, as
//                long as the clusters advance together.
//   partitioned  each cluster owns its banks for the whole copy. A 512 B line
//                always covers the 8 banks of bits 6 to 8; bits 13, 16 and 17 pick
//                one of 8 sets of 8 banks. The N clusters split the sets evenly (two
//                clusters per set, in different rows, for N = 16) and each reads
//                8 KiB (one row of each bank of a set) at a time, then its next
//                set, then the next rows.
//
// A sample moves 256 KiB: each of the N clusters reads 512 / N lines of 512 B, in
// one 2D copy (one per 8 KiB for partitioned). Cluster 0 picks a common start
// time, after an untimed random wait that keeps the samples from locking onto the
// DRAM refresh; every cluster prints its own start and end, and the sample spans
// the first start to the last end. Clusters that wait poll their own TCDM, so they
// send no traffic while the others measure.
//
// Swizzle test, cluster 0 alone: tiles of 128 lines of 64 B to 2 KiB from a matrix with
// 256 KiB rows. Row-major, consecutive lines of a tile differ only in row bits: they
// meet in the same banks, each in a new row. Ten layouts of the same tiles:
//
//   packed          each tile stored contiguously: the reference.
//   row_major       the 256 KiB rows as they are.
//   pad_64          the row stride padded to 256 KiB + 64 B, 256 KiB + 8 KiB + 64 B, and
//   pad_8k_64       256512 B (Llama-3-8B's lm_head rows), as in the layout sweep.
//   lm_head
//   spread          an XOR swizzle of row_major: the low line-index bits (row bits 18 up)
//                   are XORed into the bank bits a line leaves free (16, 17, 13, 8, 7, 6),
//                   so consecutive lines open rows in different banks.
//   group           the low line-index bits swapped with the column bits a line leaves
//                   free (9 to 12), so consecutive lines share one DRAM row per bank.
//   tiledram        the layout TileDRAM's selection picks for the tile (swizzle.py),
//   tiledram_best   and the best and worst of the layouts tied with it by TileDRAM's
//   tiledram_worst  criteria, by model.py: bit permutations of each 256 KiB sample
//                   (tile_layouts.h).
//
// A sample moves 256 KiB (2048 / run tiles, each one column block further right). Each
// layout is read with the fewest 2D copies its addresses allow (one per tile for the
// row layouts, one per 4 lines for spread and group, one per contiguous chunk and
// stride for TileDRAM) and the core computes their addresses while it issues them.
// The swizzled layouts run a second time with the addresses precomputed in a table:
// the difference is the cost of the address arithmetic.
//
// Rows test, cluster 0 alone: the same tiles (64 B to 2 KiB lines, 256 KiB per sample)
// from matrices with rows of 8 KiB, 22016 B, 28 KiB, 64 KiB, 256 KiB and 256512 B
// (BF16: 4096, 11008, 14336, 32768, 131072 and 128256 values), each stored
//
//   row_major    as it is,
//   pad_64 ...   with the row stride padded by 64 B, 512 B, 2 KiB + 64 B or 8 KiB + 64 B
//   pad_8256     (when the padding is at most 1/8 of the row),
//   pad_model    padded by what model.py predicts fastest (tile_layouts.h),
//   spread       or with the line bits XORed into the bank bits of the column offset that
//                a line leaves free and that keep the column inside the row (only for
//                some rows and lines), read 4, 2 or 1 lines per copy.
//
// Each sample reads 2 KiB of columns, side by side along the row while they fit, then
// on the next 128 lines. The core computes the addresses while it issues the copies.

#include "../dram_common/dma.h"
#include "tile_layouts.h"

#define PRINTF_DISABLE_SUPPORT_LONG_LONG
#include "softhier_printf.h"

enum Layout : uint32_t
{
    ROW_MAJOR,
    BLOCKED,
    STAGGERED,
    PARTITIONED,
    LAYOUTS
};

static const char *const LAYOUT_NAMES[] = {"row_major", "blocked", "staggered", "partitioned"};
static constexpr uint32_t RUN = 512;  // strip width: 256 BF16 outputs
static constexpr uint32_t ROW = 8192; // matrix row: 4096 BF16 inputs
static constexpr uint32_t MATRIX_ROWS = 4096;
static constexpr uint32_t STRIP = MATRIX_ROWS * RUN; // one strip stored contiguously
static constexpr uint32_t SET_LINES = 16;            // 8 KiB: one row of each bank of a bank set
static constexpr uint32_t SETS = 8;                  // bank sets of bits 13, 16 and 17
static constexpr uint32_t COUNTS[] = {1, 2, 4, 8, 16};
static constexpr uint32_t SAMPLE_BYTES = 256 * 1024; // all clusters together
static constexpr uint32_t SAMPLES = 5;
static constexpr uint32_t CHECK_LINES = 64; // the last lines of each copy
static constexpr uint32_t BUFFER = local(0x40000);
static constexpr uint32_t REGION = 4 * 1024 * 1024;
static constexpr uint32_t REGION_BYTES = 36 * 1024 * 1024;

// Synchronization words in the TCDM of every cluster, below the staging buffers.
// The counter, ready and error words are used in cluster 0 only.
static constexpr uint32_t COUNTER = 0x200;
static constexpr uint32_t FLAG = 0x204;
static constexpr uint32_t START = 0x208; // two words: low, high
static constexpr uint32_t READY = 0x210;
static constexpr uint32_t ERRORS = 0x214;
static constexpr uint32_t READY_MAGIC = 0x5ca1ab1e;

static_assert(ARCH_NUM_CLUSTER == 16, "The strips split an 8 KiB row over 16 clusters");
static_assert(ERRORS + 4 <= 0x1000, "The synchronization words must stay below SRC");
static_assert(DST + MAX_BYTES <= BUFFER, "Staging and timed buffers must not overlap");
static_assert(0x40000 + SAMPLE_BYTES <= ARCH_CLUSTER_TCDM_SIZE - 16,
              "One cluster's copy must fit below the runtime barrier words");
static_assert(REGION + REGION_BYTES <= ARCH_HBM_NODE_ADDR_SPACE,
              "The region must fit in HBM channel 0");
static_assert(REGION % MAX_BYTES == 0 && REGION_BYTES % MAX_BYTES == 0,
              "The region must cover whole pattern periods");

static constexpr uint32_t skew(uint32_t cluster)
{
    return (cluster & 1) << 13 | ((cluster >> 1) & 3) << 16;
}

static constexpr uint32_t log2(uint32_t n)
{
    return n <= 1 ? 0 : 1 + log2(n / 2);
}

// Line `line` of cluster c out of `count` in the partitioned layout. Of the 3 bank-set
// bits, the cluster fixes the top ones and walks the others; then it walks the rows
// (bits 14, 15 and 18 up).
static constexpr uint32_t partitioned(uint32_t count, uint32_t cluster, uint32_t line)
{
    const uint32_t walked = count >= SETS ? 0 : log2(SETS / count);
    const uint32_t chunk = line / SET_LINES;
    const uint32_t set = (cluster % SETS) << walked | (chunk & ((1u << walked) - 1));
    const uint32_t row = chunk >> walked;
    return REGION + cluster / SETS * STRIP +
           ((line % SET_LINES) * RUN | (set & 1) << 13 | (set >> 1) << 16 | (row & 3) << 14 |
            (row >> 2) << 18);
}

static constexpr uint32_t line_offset(Layout layout, uint32_t count, uint32_t cluster,
                                      uint32_t line)
{
    return layout == ROW_MAJOR   ? REGION + line * ROW + cluster * RUN
           : layout == BLOCKED   ? REGION + cluster * STRIP + line * RUN
           : layout == STAGGERED ? REGION + cluster * STRIP + skew(cluster) + line * RUN
                                 : partitioned(count, cluster, line);
}

static constexpr uint32_t stride(Layout layout)
{
    return layout == ROW_MAJOR ? ROW : RUN;
}

static constexpr uint32_t lines_per_copy(uint32_t count)
{
    return SAMPLE_BYTES / RUN / count;
}

// Every sample reads lines no other sample reads; all of them stay in the region.
static constexpr bool fits()
{
    for (uint32_t count : COUNTS)
    {
        const uint32_t last = SAMPLES * lines_per_copy(count) - 1;
        if (last >= MATRIX_ROWS)
            return false;
        for (uint32_t layout = 0; layout < LAYOUTS; ++layout)
            for (uint32_t cluster = 0; cluster < count; ++cluster)
                if (line_offset((Layout)layout, count, cluster, last) + RUN > REGION + REGION_BYTES)
                    return false;
    }
    return true;
}
static_assert(fits(), "Every sample must read its own lines inside the region");

static volatile uint32_t *own(uint32_t offset)
{
    return (volatile uint32_t *)local(offset);
}

static volatile uint32_t *of(uint32_t cluster, uint32_t offset)
{
    return (volatile uint32_t *)remote_cid(cluster, offset);
}

// Cluster 0 clears the counter before any cluster can arrive; every cluster
// clears its own flag before it first arrives.
static void sync_init(uint32_t cluster)
{
    *own(FLAG) = 0;
    if (cluster == 0)
    {
        *own(COUNTER) = 0;
        *own(ERRORS) = 0;
        fence();
        *own(READY) = READY_MAGIC;
    }
    fence();
    while (*of(0, READY) != READY_MAGIC)
    {
    }
}

// Every cluster arrives; cluster 0 waits for all of them, then releases each one
// with a common start time `delay_ps` from now.
static uint64_t sync(uint32_t cluster, uint32_t epoch, uint64_t delay_ps)
{
    fence();
    __atomic_fetch_add((uint32_t *)remote_cid(0, COUNTER), 1u, __ATOMIC_RELAXED);
    if (cluster == 0)
    {
        while (*own(COUNTER) != epoch * ARCH_NUM_CLUSTER)
        {
        }
        const uint64_t start = flex_time_ps() + delay_ps;
        for (uint32_t c = 0; c < ARCH_NUM_CLUSTER; ++c)
        {
            of(c, START)[0] = (uint32_t)start;
            of(c, START)[1] = (uint32_t)(start >> 32);
        }
        fence();
        for (uint32_t c = 0; c < ARCH_NUM_CLUSTER; ++c)
            *of(c, FLAG) = epoch;
    }
    while (*own(FLAG) != epoch)
    {
    }
    fence();
    return (uint64_t)own(START)[1] << 32 | own(START)[0];
}

// 0 to 3.9 us (one refresh interval, tREFI), pseudo-random but fixed by `key`.
static uint64_t random_delay_ps(uint32_t key)
{
    uint32_t hash = key ^ 0x9e3779b9u; // murmur3 finalizer
    hash = (hash ^ (hash >> 16)) * 0x85ebca6bu;
    hash = (hash ^ (hash >> 13)) * 0xc2b2ae35u;
    hash ^= hash >> 16;
    return (uint64_t)(hash % 3900) * 1000;
}

static void wait_until(uint64_t time_ps)
{
    while (flex_time_ps() < time_ps)
    {
    }
}

static uint32_t measure(Layout layout, uint32_t count, uint32_t cluster, uint32_t sample,
                        uint64_t start_at)
{
    const uint32_t lines = lines_per_copy(count);
    const uint32_t first_line = sample * lines;
    const uint32_t checked = lines < CHECK_LINES ? lines : CHECK_LINES;
    const uint32_t words = RUN / sizeof(uint32_t);
    volatile uint32_t *tail = (volatile uint32_t *)(BUFFER + (lines - checked) * RUN);
    for (uint32_t i = 0; i < checked * words; ++i)
        tail[i] = ~pattern(i);
    fence();
    wait_until(start_at);
    const uint64_t start = flex_time_ps();
    const uint32_t copies = layout == PARTITIONED ? lines / SET_LINES : 1;
    for (uint32_t copy = 0; copy < copies; ++copy)
    {
        const uint32_t line = first_line + copy * (lines / copies);
        const uint32_t source = line_offset(layout, count, cluster, line);
        flex_dma_async_2d((uint64_t)(BUFFER + copy * (lines / copies) * RUN),
                          (uint64_t)(ARCH_HBM_START_BASE + source), RUN, RUN, stride(layout),
                          lines / copies);
    }
    flex_dma_async_wait_all();
    const uint64_t end = flex_time_ps();
    fence();
    uint32_t errors = 0;
    for (uint32_t line = 0; line < checked; ++line)
    {
        const uint32_t source =
            line_offset(layout, count, cluster, first_line + lines - checked + line);
        for (uint32_t word = 0; word < words; ++word)
            errors += tail[line * words + word] !=
                      pattern((source / sizeof(uint32_t) + word) & PATTERN_MASK);
    }
    printf("[dram-controller] cluster=%u channel=0 operation=dma_read_2d test=clusters "
           "layout=%s clusters=%u run=%u stride=%u lines=%u sample=%u first_line=%u "
           "start_ps=0x%08x%08x end_ps=0x%08x%08x errors=%u\n",
           cluster, LAYOUT_NAMES[layout], count, RUN, stride(layout), lines, sample, first_line,
           (uint32_t)(start >> 32), (uint32_t)start, (uint32_t)(end >> 32), (uint32_t)end, errors);
    return errors;
}

// Swizzle test: tile layouts of a matrix with 256 KiB rows (see the top comment).
enum TileLayout : uint32_t
{
    TILE_PACKED,
    TILE_ROW_MAJOR,
    TILE_PAD_64,
    TILE_PAD_8K_64,
    TILE_LM_HEAD,
    TILE_SPREAD,
    TILE_GROUP,
    TILE_TILEDRAM, // TileDRAM's pick, then the best and worst of its tie (tile_layouts.h)
    TILE_TILEDRAM_BEST,
    TILE_TILEDRAM_WORST,
    TILE_LAYOUTS
};

static const char *const TILE_LAYOUT_NAMES[] = {
    "packed", "row_major", "pad_64",   "pad_8k_64",     "lm_head",
    "spread", "group",     "tiledram", "tiledram_best", "tiledram_worst"};
static constexpr uint32_t TILE_RUNS[] = {64, 128, 256, 512, 1024, 2048};
static constexpr uint32_t TILE_SIZES = sizeof(TILE_RUNS) / sizeof(TILE_RUNS[0]);
static constexpr uint32_t ROW_LENGTHS[] = {0, 262144, 262208, 270400, 256512, 262144, 262144};
static constexpr uint32_t LINE_BIT = 18; // the line index starts here in a 256 KiB row
static constexpr uint32_t TILE_LINES = 128;
static constexpr uint32_t UNIT = 32; // one DRAM request
static constexpr uint32_t UNIT_BIT = 5;
static constexpr uint32_t SWIZZLE_LINES = 4;   // spread and group: one 2D copy per 4 lines
static constexpr uint32_t MAX_CHUNK_BITS = 11; // TileDRAM copies: contiguous parts up to 64 KiB
// The bits a line leaves free, in the order the line-index bits go to them.
static constexpr uint32_t SPREAD_TARGETS[] = {16, 17, 13, 8, 7, 6};
static constexpr uint32_t GROUP_TARGETS[] = {9, 10, 11, 12};
static constexpr uint32_t CHECK_BYTES = 4096; // the last bytes of each sample are checked
// Precomputed source addresses (and strides) of the table mode, in the staging area
// fill_hbm no longer uses.
static constexpr uint32_t TABLE = SRC;

static_assert(sizeof(TILE_LAYOUT_NAMES) / sizeof(TILE_LAYOUT_NAMES[0]) == TILE_LAYOUTS,
              "One name per layout");
static_assert(sizeof(TILEDRAM_PERMUTATIONS) / sizeof(TILEDRAM_PERMUTATIONS[0]) == TILE_SIZES,
              "tile_layouts.h must have one entry per line size");
static_assert(TILEDRAM_BITS == 13 && (SAMPLE_BYTES >> UNIT_BIT) == 1u << TILEDRAM_BITS,
              "A TileDRAM layout places the 32 B requests of one 256 KiB sample");

static constexpr uint32_t bit(uint32_t value, uint32_t index)
{
    return value >> index & 1;
}

static constexpr uint32_t tiles_per_sample(uint32_t run)
{
    return SAMPLE_BYTES / (TILE_LINES * run);
}

// Offset of line `line` of tile `tile` (the tile-th column block of `run` bytes), for
// the layouts that keep the matrix rows.
// Always inlined: in issue_xor the layout and run are constants, and the loops below fold
// into a few shifts and XORs. Left to the compiler, it may keep a generic call that
// recomputes them for every copy, and the computed mode would measure that call.
__attribute__((always_inline)) static constexpr uint32_t line_offset(uint32_t layout, uint32_t run,
                                                                     uint32_t tile, uint32_t line)
{
    if (layout == TILE_PACKED)
        return (tile * TILE_LINES + line) * run;
    uint32_t offset = line * ROW_LENGTHS[layout] + tile * run;
    uint32_t source = LINE_BIT; // spread: XOR into the free bits; group: swap with them
    if (layout == TILE_SPREAD)
        for (uint32_t target : SPREAD_TARGETS)
            if (target >= log2(run))
                offset ^= bit(offset, source++) << target;
    if (layout == TILE_GROUP)
        for (uint32_t target : GROUP_TARGETS)
            if (target >= log2(run))
            {
                if (bit(offset, source) != bit(offset, target))
                    offset ^= 1u << source | 1u << target;
                ++source;
            }
    return offset;
}

// A TileDRAM layout as DMA copies: the low request bits that stay contiguous in the
// address form the chunk, the next bits that stay at one stride the repetitions, and
// the rest the copy index, whose bits move to their address bits in groups.
struct Copies
{
    uint32_t chunk_bits, repeat_bits, stride_bit, groups;
    uint32_t from[TILEDRAM_BITS], to[TILEDRAM_BITS], width[TILEDRAM_BITS];
};

static constexpr Copies copies(uint32_t size, uint32_t variant)
{
    const uint8_t *bits = TILEDRAM_PERMUTATIONS[size][variant];
    Copies out{};
    while (out.chunk_bits < MAX_CHUNK_BITS && bits[out.chunk_bits] == UNIT_BIT + out.chunk_bits)
        ++out.chunk_bits;
    const uint32_t first = out.chunk_bits;
    out.stride_bit = bits[first];
    out.repeat_bits = 1;
    while (first + out.repeat_bits < TILEDRAM_BITS &&
           bits[first + out.repeat_bits] == out.stride_bit + out.repeat_bits)
        ++out.repeat_bits;
    const uint32_t low = first + out.repeat_bits;
    for (uint32_t j = low; j < TILEDRAM_BITS; ++j)
    {
        if (j > low && bits[j] == bits[j - 1] + 1)
            ++out.width[out.groups - 1];
        else
        {
            out.from[out.groups] = j - low;
            out.to[out.groups] = bits[j];
            out.width[out.groups++] = 1;
        }
    }
    return out;
}

// Every TileDRAM layout moves the 13 request bits to the address bits 5 to 17.
static constexpr bool permutations_valid()
{
    for (uint32_t size = 0; size < TILE_SIZES; ++size)
        for (uint32_t variant = 0; variant < 3; ++variant)
        {
            uint32_t seen = 0;
            for (uint32_t j = 0; j < TILEDRAM_BITS; ++j)
                seen |= 1u << TILEDRAM_PERMUTATIONS[size][variant][j];
            if (seen != ((1u << TILEDRAM_BITS) - 1) << UNIT_BIT)
                return false;
        }
    return true;
}
static_assert(permutations_valid(), "Every TileDRAM layout must permute address bits 5 to 17");

// Spread and group: every copy reads 4 lines at one positive stride inside the region.
// The other row layouts grow with the tile and the line: their last line is the farthest.
static constexpr bool tiles_fit()
{
    for (uint32_t run : TILE_RUNS)
    {
        const uint32_t tiles = SAMPLES * tiles_per_sample(run);
        for (uint32_t layout = 0; layout < TILE_SPREAD; ++layout)
            if (line_offset(layout, run, tiles - 1, TILE_LINES - 1) + run > REGION_BYTES)
                return false;
        for (uint32_t layout = TILE_SPREAD; layout <= TILE_GROUP; ++layout)
            for (uint32_t tile = 0; tile < tiles; ++tile)
                for (uint32_t line = 0; line < TILE_LINES; line += SWIZZLE_LINES)
                {
                    const uint32_t first = line_offset(layout, run, tile, line);
                    const uint32_t step = line_offset(layout, run, tile, line + 1) - first;
                    for (uint32_t i = 2; i < SWIZZLE_LINES; ++i)
                        if (line_offset(layout, run, tile, line + i) != first + i * step)
                            return false;
                    if ((int32_t)step <= 0 ||
                        first + (SWIZZLE_LINES - 1) * step + run > REGION_BYTES)
                        return false;
                }
    }
    return true;
}
static_assert(tiles_fit(), "Every spread or group copy must read 4 lines at one stride");
static_assert(SAMPLES * SAMPLE_BYTES <= REGION_BYTES, "The TileDRAM samples must fit");
static_assert((32 * TILE_LINES / SWIZZLE_LINES) * 8 <= MAX_BYTES &&
                  (SAMPLE_BYTES >> UNIT_BIT) / 2 * 4 <= MAX_BYTES,
              "The precomputed addresses must fit in the staging area");

// HBM offset of request r = (tile, line, unit) of a sample, in the order it is read.
static uint32_t request_offset(uint32_t layout, uint32_t size, uint32_t sample, uint32_t request)
{
    const uint32_t run = TILE_RUNS[size];
    if (layout >= TILE_TILEDRAM)
    {
        const uint8_t *bits = TILEDRAM_PERMUTATIONS[size][layout - TILE_TILEDRAM];
        uint32_t offset = 0;
        for (uint32_t j = 0; j < TILEDRAM_BITS; ++j)
            offset |= bit(request, j) << bits[j];
        return REGION + sample * SAMPLE_BYTES + offset;
    }
    const uint32_t units = run / UNIT;
    const uint32_t tile = sample * tiles_per_sample(run) + request / (TILE_LINES * units);
    const uint32_t line = request / units % TILE_LINES;
    return REGION + line_offset(layout, run, tile, line) + request % units * UNIT;
}

static constexpr uint64_t hbm(uint32_t offset)
{
    return (uint64_t)ARCH_HBM_START_BASE + offset;
}

// The timed part of a sample: compute the addresses (or read them from the table) and
// issue the copies. Returns the number of copies. The issue functions stay out of line,
// one symbol per instance, so that issue_cycles.py finds each loop in the firmware.
template <uint32_t SIZE>
__attribute__((noinline, no_icf)) static uint32_t issue_rows(uint32_t layout, uint32_t sample)
{
    constexpr uint32_t run = TILE_RUNS[SIZE];
    constexpr uint32_t tiles = tiles_per_sample(run);
    const uint32_t stride = layout == TILE_PACKED ? run : ROW_LENGTHS[layout];
    for (uint32_t tile = 0; tile < tiles; ++tile)
    {
        const uint32_t source = REGION + line_offset(layout, run, sample * tiles + tile, 0);
        flex_dma_async_2d(BUFFER + tile * TILE_LINES * run, hbm(source), run, run, stride,
                          TILE_LINES);
    }
    return tiles;
}

template <uint32_t SIZE, uint32_t LAYOUT>
__attribute__((noinline, no_icf)) static uint32_t issue_xor(uint32_t sample, bool table)
{
    constexpr uint32_t run = TILE_RUNS[SIZE];
    constexpr uint32_t tiles = tiles_per_sample(run);
    constexpr uint32_t per_tile = TILE_LINES / SWIZZLE_LINES;
    volatile uint32_t *addresses = (volatile uint32_t *)TABLE;
    if (table)
        for (uint32_t copy = 0; copy < tiles * per_tile; ++copy)
            flex_dma_async_2d(BUFFER + copy * SWIZZLE_LINES * run, hbm(addresses[2 * copy]), run,
                              run, addresses[2 * copy + 1], SWIZZLE_LINES);
    else
        for (uint32_t copy = 0; copy < tiles * per_tile; ++copy)
        {
            const uint32_t tile = sample * tiles + copy / per_tile;
            const uint32_t line = copy % per_tile * SWIZZLE_LINES;
            const uint32_t source = line_offset(LAYOUT, run, tile, line);
            const uint32_t stride = line_offset(LAYOUT, run, tile, line + 1) - source;
            flex_dma_async_2d(BUFFER + copy * SWIZZLE_LINES * run, hbm(REGION + source), run, run,
                              stride, SWIZZLE_LINES);
        }
    return tiles * per_tile;
}

template <uint32_t SIZE, uint32_t VARIANT>
__attribute__((noinline, no_icf)) static uint32_t issue_tiledram(uint32_t sample, bool table)
{
    static constexpr Copies layout = copies(SIZE, VARIANT);
    constexpr uint32_t count = 1u << (TILEDRAM_BITS - layout.chunk_bits - layout.repeat_bits);
    constexpr uint32_t chunk = UNIT << layout.chunk_bits;
    constexpr uint32_t bytes = chunk << layout.repeat_bits;
    volatile uint32_t *addresses = (volatile uint32_t *)TABLE;
    if (table)
        for (uint32_t copy = 0; copy < count; ++copy)
            flex_dma_async_2d(BUFFER + copy * bytes, hbm(addresses[copy]), chunk, chunk,
                              1u << layout.stride_bit, 1u << layout.repeat_bits);
    else
    {
        const uint32_t block = REGION + sample * SAMPLE_BYTES;
        for (uint32_t copy = 0; copy < count; ++copy)
        {
            uint32_t source = block;
#pragma GCC unroll 13
            for (uint32_t group = 0; group < layout.groups; ++group)
                source |= (copy >> layout.from[group] & ((1u << layout.width[group]) - 1))
                          << layout.to[group];
            flex_dma_async_2d(BUFFER + copy * bytes, hbm(source), chunk, chunk,
                              1u << layout.stride_bit, 1u << layout.repeat_bits);
        }
    }
    return count;
}

template <uint32_t SIZE> static uint32_t issue_size(uint32_t layout, uint32_t sample, bool table)
{
    switch (layout)
    {
    case TILE_SPREAD:
        return issue_xor<SIZE, TILE_SPREAD>(sample, table);
    case TILE_GROUP:
        return issue_xor<SIZE, TILE_GROUP>(sample, table);
    case TILE_TILEDRAM:
        return issue_tiledram<SIZE, 0>(sample, table);
    case TILE_TILEDRAM_BEST:
        return issue_tiledram<SIZE, 1>(sample, table);
    case TILE_TILEDRAM_WORST:
        return issue_tiledram<SIZE, 2>(sample, table);
    default:
        return issue_rows<SIZE>(layout, sample);
    }
}

static uint32_t issue(uint32_t layout, uint32_t size, uint32_t sample, bool table)
{
    switch (size)
    {
    case 0:
        return issue_size<0>(layout, sample, table);
    case 1:
        return issue_size<1>(layout, sample, table);
    case 2:
        return issue_size<2>(layout, sample, table);
    case 3:
        return issue_size<3>(layout, sample, table);
    case 4:
        return issue_size<4>(layout, sample, table);
    default:
        return issue_size<5>(layout, sample, table);
    }
}

// The addresses of the table mode, before the timer starts.
static void fill_table(uint32_t layout, uint32_t size, uint32_t sample)
{
    const uint32_t run = TILE_RUNS[size];
    volatile uint32_t *addresses = (volatile uint32_t *)TABLE;
    if (layout >= TILE_TILEDRAM)
    {
        const Copies layout_copies = copies(size, layout - TILE_TILEDRAM);
        const uint32_t low = layout_copies.chunk_bits + layout_copies.repeat_bits;
        for (uint32_t copy = 0; copy < 1u << (TILEDRAM_BITS - low); ++copy)
            addresses[copy] = request_offset(layout, size, sample, copy << low);
        return;
    }
    const uint32_t per_tile = TILE_LINES / SWIZZLE_LINES;
    for (uint32_t copy = 0; copy < tiles_per_sample(run) * per_tile; ++copy)
    {
        const uint32_t tile = sample * tiles_per_sample(run) + copy / per_tile;
        const uint32_t line = copy % per_tile * SWIZZLE_LINES;
        const uint32_t source = line_offset(layout, run, tile, line);
        addresses[2 * copy] = REGION + source;
        addresses[2 * copy + 1] = line_offset(layout, run, tile, line + 1) - source;
    }
}

static uint32_t measure_tiles(uint32_t layout, uint32_t size, uint32_t sample, bool table)
{
    const uint32_t run = TILE_RUNS[size];
    const uint32_t first = (SAMPLE_BYTES - CHECK_BYTES) / UNIT; // first checked request
    volatile uint32_t *checked = (volatile uint32_t *)(BUFFER + first * UNIT);
    for (uint32_t i = 0; i < CHECK_BYTES / sizeof(uint32_t); ++i)
        checked[i] = ~pattern(i);
    if (table)
        fill_table(layout, size, sample);
    random_idle(layout << 24 | size << 16 | (uint32_t)table << 8 | sample);
    fence();
    const uint64_t start = flex_time_ps();
    const uint32_t count = issue(layout, size, sample, table);
    flex_dma_async_wait_all();
    const uint64_t end = flex_time_ps();
    fence();
    uint32_t errors = 0;
    const uint32_t words = UNIT / sizeof(uint32_t);
    for (uint32_t request = 0; request < CHECK_BYTES / UNIT; ++request)
    {
        const uint32_t source = request_offset(layout, size, sample, first + request);
        for (uint32_t word = 0; word < words; ++word)
            errors += checked[request * words + word] !=
                      pattern((source / sizeof(uint32_t) + word) & PATTERN_MASK);
    }
    const uint32_t stride =
        layout == TILE_PACKED ? run : (layout >= TILE_TILEDRAM ? 0 : ROW_LENGTHS[layout]);
    printf("[dram-controller] cluster=0 channel=0 operation=dma_read_2d test=swizzle "
           "layout=%s addresses=%s clusters=1 run=%u stride=%u lines=%u tiles=%u copies=%u "
           "sample=%u start_ps=0x%08x%08x end_ps=0x%08x%08x errors=%u\n",
           TILE_LAYOUT_NAMES[layout], table ? "table" : "computed", run, stride, TILE_LINES,
           tiles_per_sample(run), count, sample, (uint32_t)(start >> 32), (uint32_t)start,
           (uint32_t)(end >> 32), (uint32_t)end, errors);
    return errors;
}

// Rows test: the same tiles from matrices with other row lengths (see the top comment).
enum RowLayout : uint32_t
{
    ROW_PLAIN,
    ROW_PAD_64,
    ROW_PAD_512,
    ROW_PAD_2112,
    ROW_PAD_8256,
    ROW_PAD_MODEL, // the padding model.py predicts fastest (tile_layouts.h)
    ROW_SPREAD,
    ROW_LAYOUTS
};

static const char *const ROW_LAYOUT_NAMES[] = {"row_major", "pad_64",    "pad_512", "pad_2112",
                                               "pad_8256",  "pad_model", "spread"};
static constexpr uint32_t FIXED_PADS[] = {64, 512, 2112, 8256}; // used up to 1/8 of the row
static constexpr uint32_t ROW_COUNT = sizeof(SWEEP_ROWS) / sizeof(SWEEP_ROWS[0]);
static constexpr uint32_t SAMPLE_COLUMNS = SAMPLE_BYTES / TILE_LINES; // 2 KiB of every line

static_assert(sizeof(ROW_LAYOUT_NAMES) / sizeof(ROW_LAYOUT_NAMES[0]) == ROW_LAYOUTS,
              "One name per row layout");

static constexpr uint32_t row_pad(uint32_t layout, uint32_t row, uint32_t size)
{
    if (layout >= ROW_PAD_64 && layout <= ROW_PAD_8256)
        return FIXED_PADS[layout - ROW_PAD_64];
    return layout == ROW_PAD_MODEL ? MODEL_PADS[row][size] : 0;
}

static constexpr bool row_layout_used(uint32_t layout, uint32_t row, uint32_t size)
{
    if (layout == ROW_SPREAD)
        return SPREAD_LINES[row][size] != 0;
    if (layout >= ROW_PAD_64 && layout <= ROW_PAD_8256)
        return row_pad(layout, row, size) <= SWEEP_ROWS[row] / 8;
    return true;
}

// Spread XORs the line bits into the bank bits of the column offset that a line leaves
// free and that keep the column inside the row: bit i of the line goes to bits[i].
struct SpreadBits
{
    uint32_t count;
    uint32_t bits[sizeof(SPREAD_TARGETS) / sizeof(SPREAD_TARGETS[0])];
};

static constexpr SpreadBits spread_bits(uint32_t row, uint32_t size)
{
    SpreadBits spread{};
    for (uint32_t target : SPREAD_TARGETS)
        if (target >= log2(TILE_RUNS[size]) && SWEEP_ROWS[row] % (2u << target) == 0)
            spread.bits[spread.count++] = target;
    return spread;
}

__attribute__((always_inline)) static constexpr uint32_t
spread_column(const SpreadBits &spread, uint32_t column, uint32_t line)
{
    for (uint32_t i = 0; i < spread.count; ++i)
        column ^= bit(line, i) << spread.bits[i];
    return column;
}

// All of them at compile time: built at run time, the struct would be cleared on the
// stack with vector stores, which Ara cannot issue there.
struct SpreadTable
{
    SpreadBits of[ROW_COUNT][TILE_SIZES];
};

static constexpr SpreadTable spread_table()
{
    SpreadTable table{};
    for (uint32_t row = 0; row < ROW_COUNT; ++row)
        for (uint32_t size = 0; size < TILE_SIZES; ++size)
            table.of[row][size] = spread_bits(row, size);
    return table;
}

static constexpr SpreadTable SPREAD = spread_table();

// Each sample reads 2 KiB of columns, side by side along the row while they fit, then
// on the next 128 lines.
static constexpr uint32_t row_line_offset(uint32_t layout, uint32_t row, uint32_t size,
                                          uint32_t sample, uint32_t tile, uint32_t line)
{
    const uint32_t length = SWEEP_ROWS[row];
    const uint32_t blocks = length / SAMPLE_COLUMNS;
    line += sample / blocks * TILE_LINES;
    const uint32_t column = sample % blocks * SAMPLE_COLUMNS + tile * TILE_RUNS[size];
    if (layout != ROW_SPREAD)
        return line * (length + row_pad(layout, row, size)) + column;
    return line * length + spread_column(SPREAD.of[row][size], column, line);
}

static constexpr bool rows_fit()
{
    for (uint32_t row = 0; row < ROW_COUNT; ++row)
        for (uint32_t size = 0; size < TILE_SIZES; ++size)
            for (uint32_t layout = 0; layout < ROW_LAYOUTS; ++layout)
            {
                const uint32_t last = tiles_per_sample(TILE_RUNS[size]) - 1;
                const uint32_t end =
                    row_line_offset(layout, row, size, SAMPLES - 1, last, TILE_LINES - 1) +
                    TILE_RUNS[size];
                if (row_layout_used(layout, row, size) &&
                    (end > REGION_BYTES || SWEEP_ROWS[row] / SAMPLE_COLUMNS == 0))
                    return false;
            }
    return true;
}
static_assert(rows_fit(), "Every line of the rows test must stay in the region");

static uint32_t row_request_offset(uint32_t layout, uint32_t row, uint32_t size, uint32_t sample,
                                   uint32_t request)
{
    const uint32_t units = TILE_RUNS[size] / UNIT;
    const uint32_t tile = request / (TILE_LINES * units);
    const uint32_t line = request / units % TILE_LINES;
    return REGION + row_line_offset(layout, row, size, sample, tile, line) + request % units * UNIT;
}

// The issue loops fold the row length, line size and spread bits at compile time, like
// the swizzle test's, and compute the sample's first line and column once.
template <uint32_t SIZE, uint32_t ROW>
__attribute__((noinline, no_icf)) static uint32_t issue_padded_row(uint32_t layout, uint32_t sample)
{
    constexpr uint32_t run = TILE_RUNS[SIZE];
    constexpr uint32_t tiles = tiles_per_sample(run);
    constexpr uint32_t blocks = SWEEP_ROWS[ROW] / SAMPLE_COLUMNS;
    const uint32_t stride = SWEEP_ROWS[ROW] + row_pad(layout, ROW, SIZE);
    const uint32_t first =
        REGION + sample / blocks * TILE_LINES * stride + sample % blocks * SAMPLE_COLUMNS;
    for (uint32_t tile = 0; tile < tiles; ++tile)
        flex_dma_async_2d(BUFFER + tile * TILE_LINES * run, hbm(first + tile * run), run, run,
                          stride, TILE_LINES);
    return tiles;
}

template <uint32_t SIZE, uint32_t ROW>
__attribute__((noinline, no_icf)) static uint32_t issue_spread_row(uint32_t sample)
{
    constexpr uint32_t run = TILE_RUNS[SIZE];
    constexpr uint32_t length = SWEEP_ROWS[ROW];
    constexpr uint32_t tiles = tiles_per_sample(run);
    constexpr uint32_t blocks = length / SAMPLE_COLUMNS;
    constexpr uint32_t lines = SPREAD_LINES[ROW][SIZE] ? SPREAD_LINES[ROW][SIZE] : 1;
    constexpr uint32_t per_tile = TILE_LINES / lines;
    constexpr const SpreadBits &spread = SPREAD.of[ROW][SIZE];
    const uint32_t first_line = sample / blocks * TILE_LINES;
    const uint32_t first_column = sample % blocks * SAMPLE_COLUMNS;
    for (uint32_t copy = 0; copy < tiles * per_tile; ++copy)
    {
        const uint32_t column = first_column + copy / per_tile * run;
        const uint32_t line = first_line + copy % per_tile * lines;
        const uint32_t source = line * length + spread_column(spread, column, line);
        const uint32_t next = (line + 1) * length + spread_column(spread, column, line + 1);
        flex_dma_async_2d(BUFFER + copy * lines * run, hbm(REGION + source), run, run,
                          lines > 1 ? next - source : run, lines);
    }
    return tiles * per_tile;
}

template <uint32_t SIZE, uint32_t ROW>
static uint32_t issue_row_layout(uint32_t layout, uint32_t sample)
{
    return layout == ROW_SPREAD ? issue_spread_row<SIZE, ROW>(sample)
                                : issue_padded_row<SIZE, ROW>(layout, sample);
}

template <uint32_t SIZE>
static uint32_t issue_row_size(uint32_t layout, uint32_t row, uint32_t sample)
{
    static_assert(ROW_COUNT == 6, "One case per row length");
    switch (row)
    {
    case 0:
        return issue_row_layout<SIZE, 0>(layout, sample);
    case 1:
        return issue_row_layout<SIZE, 1>(layout, sample);
    case 2:
        return issue_row_layout<SIZE, 2>(layout, sample);
    case 3:
        return issue_row_layout<SIZE, 3>(layout, sample);
    case 4:
        return issue_row_layout<SIZE, 4>(layout, sample);
    default:
        return issue_row_layout<SIZE, 5>(layout, sample);
    }
}

static uint32_t issue_row(uint32_t layout, uint32_t row, uint32_t size, uint32_t sample)
{
    switch (size)
    {
    case 0:
        return issue_row_size<0>(layout, row, sample);
    case 1:
        return issue_row_size<1>(layout, row, sample);
    case 2:
        return issue_row_size<2>(layout, row, sample);
    case 3:
        return issue_row_size<3>(layout, row, sample);
    case 4:
        return issue_row_size<4>(layout, row, sample);
    default:
        return issue_row_size<5>(layout, row, sample);
    }
}

static uint32_t measure_rows(uint32_t layout, uint32_t row, uint32_t size, uint32_t sample)
{
    const uint32_t run = TILE_RUNS[size];
    const uint32_t first = (SAMPLE_BYTES - CHECK_BYTES) / UNIT; // first checked request
    volatile uint32_t *checked = (volatile uint32_t *)(BUFFER + first * UNIT);
    for (uint32_t i = 0; i < CHECK_BYTES / sizeof(uint32_t); ++i)
        checked[i] = ~pattern(i);
    random_idle(1u << 31 | layout << 24 | row << 16 | size << 8 | sample);
    fence();
    const uint64_t start = flex_time_ps();
    const uint32_t count = issue_row(layout, row, size, sample);
    flex_dma_async_wait_all();
    const uint64_t end = flex_time_ps();
    fence();
    uint32_t errors = 0;
    const uint32_t words = UNIT / sizeof(uint32_t);
    for (uint32_t request = 0; request < CHECK_BYTES / UNIT; ++request)
    {
        const uint32_t source = row_request_offset(layout, row, size, sample, first + request);
        for (uint32_t word = 0; word < words; ++word)
            errors += checked[request * words + word] !=
                      pattern((source / sizeof(uint32_t) + word) & PATTERN_MASK);
    }
    const uint32_t pad = row_pad(layout, row, size);
    printf("[dram-controller] cluster=0 channel=0 operation=dma_read_2d test=rows layout=%s "
           "addresses=computed clusters=1 run=%u row=%u pad=%u stride=%u lines=%u tiles=%u "
           "copies=%u sample=%u start_ps=0x%08x%08x end_ps=0x%08x%08x errors=%u\n",
           ROW_LAYOUT_NAMES[layout], run, SWEEP_ROWS[row], pad, SWEEP_ROWS[row] + pad, TILE_LINES,
           tiles_per_sample(run), count, sample, (uint32_t)(start >> 32), (uint32_t)start,
           (uint32_t)(end >> 32), (uint32_t)end, errors);
    return errors;
}

int main()
{
    // Returning parks the compute cores in WFI; the DM core of every cluster runs.
    if (!flex_is_dm_core())
        return 0;
    const uint32_t cluster = flex_get_cluster_id();
    sync_init(cluster);
    uint32_t epoch = 0;
    if (cluster == 0)
    {
        printf("[dram-controller] samples=%u region=%u region_bytes=%u sample_bytes=%u\n", SAMPLES,
               REGION, REGION_BYTES, SAMPLE_BYTES);
        fill_hbm(REGION, REGION_BYTES);
    }
    // Let posted setup writes drain before the first timed copy (100 us, untimed).
    wait_until(sync(cluster, ++epoch, 100000000));

    uint32_t errors = 0;
    for (uint32_t layout = 0; layout < LAYOUTS; ++layout)
        for (uint32_t count : COUNTS)
            for (uint32_t sample = 0; sample < SAMPLES; ++sample)
            {
                const uint32_t key = layout << 24 | count << 16 | sample;
                const uint64_t start_at = sync(cluster, ++epoch, 1000000 + random_delay_ps(key));
                if (cluster < count)
                    errors += measure((Layout)layout, count, cluster, sample, start_at);
            }
    // The other clusters wait in the final synchronization, polling their own TCDM.
    // Swizzled layouts run twice: addresses computed while copying, and precomputed.
    if (cluster == 0)
        for (uint32_t size = 0; size < TILE_SIZES; ++size)
            for (uint32_t layout = 0; layout < TILE_LAYOUTS; ++layout)
                for (uint32_t table = 0; table < (layout >= TILE_SPREAD ? 2u : 1u); ++table)
                    for (uint32_t sample = 0; sample < SAMPLES; ++sample)
                        errors += measure_tiles(layout, size, sample, table);
    if (cluster == 0)
        for (uint32_t row = 0; row < ROW_COUNT; ++row)
            for (uint32_t size = 0; size < TILE_SIZES; ++size)
                for (uint32_t layout = 0; layout < ROW_LAYOUTS; ++layout)
                    for (uint32_t sample = 0;
                         row_layout_used(layout, row, size) && sample < SAMPLES; ++sample)
                        errors += measure_rows(layout, row, size, sample);

    __atomic_fetch_add((uint32_t *)remote_cid(0, ERRORS), errors, __ATOMIC_RELAXED);
    sync(cluster, ++epoch, 0);
    if (cluster != 0)
        return 0;
    const uint32_t total = *own(ERRORS);
    printf("[dram-controller] errors=%u\n", total);
    printf("SoftHier DRAM controller: %s\n", total == 0 ? "OK" : "FAILED");
    flex_eoc(total != 0);
    return total != 0;
}
