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
// Swizzle test, cluster 0 alone: tiles of 128 lines of 256 B or 1 KiB from a matrix
// with 256 KiB rows. Row-major, consecutive lines of a tile differ only in row bits:
// they meet in the same banks, each in a new row. Seven layouts of the same tiles:
//
//   packed       each tile stored contiguously: the reference.
//   row_major    the 256 KiB rows as they are.
//   pad_64       the row stride padded to 256 KiB + 64 B, 256 KiB + 8 KiB + 64 B, and
//   pad_8k_64    256512 B (Llama-3-8B's lm_head rows), as in the layout sweep.
//   lm_head
//   spread       a TileDRAM-style XOR swizzle of row_major: the low line-index bits
//                (row bits 18 up) are XORed into the bank bits a line leaves free
//                (16, 17, 13, and 8 for 256 B lines), so consecutive lines open rows
//                in different banks.
//   group        the low line-index bits swapped with the column bits a line leaves
//                free (9 to 12 for 256 B lines, 10 to 12 for 1 KiB), so 16 or 8
//                consecutive lines share one DRAM row in each bank.
//
// A sample moves 256 KiB (8 or 2 tiles, each one column block further right). Every
// layout is read with the same commands, one 2D copy per 4 lines, whose addresses are
// computed before the timer starts: the swizzle's address arithmetic is not timed.

#include "../dram_common/dma.h"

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
static constexpr uint32_t REGION_BYTES = 33 * 1024 * 1024;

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
    TILE_LAYOUTS
};

static const char *const TILE_LAYOUT_NAMES[] = {"packed",  "row_major", "pad_64", "pad_8k_64",
                                                "lm_head", "spread",    "group"};
static constexpr uint32_t TILE_RUNS[] = {256, 1024};
static constexpr uint32_t ROW_LENGTHS[] = {0, 262144, 262208, 270400, 256512, 262144, 262144};
static constexpr uint32_t LINE_BIT = 18; // the line index starts here in a 256 KiB row
static constexpr uint32_t TILE_LINES = 128;
static constexpr uint32_t COMMAND_LINES = 4;
// Source address and stride of each command, in the staging area fill_hbm no longer uses.
static constexpr uint32_t COMMANDS = SRC;
// The bits a line leaves free, in the order the line-index bits go to them.
static constexpr uint32_t SPREAD_BITS[2][4] = {{16, 17, 13, 8}, {16, 17, 13, 0}};
static constexpr uint32_t GROUP_BITS[2][4] = {{9, 10, 11, 12}, {10, 11, 12, 0}};
static constexpr uint32_t SWIZZLE_BITS[2] = {4, 3}; // for 256 B and 1 KiB lines

static_assert(SAMPLE_BYTES / (TILE_LINES * 1024) * TILE_LINES / COMMAND_LINES * 8 <= MAX_BYTES,
              "The commands must fit in the staging area");

static constexpr uint32_t bit(uint32_t value, uint32_t index)
{
    return value >> index & 1;
}

static constexpr uint32_t tiles_per_sample(uint32_t run)
{
    return SAMPLE_BYTES / (TILE_LINES * run);
}

// Line `line` of tile `tile` (the tile-th column block of `run` bytes).
static constexpr uint32_t tile_offset(TileLayout layout, uint32_t run, uint32_t tile, uint32_t line)
{
    if (layout == TILE_PACKED)
        return REGION + (tile * TILE_LINES + line) * run;
    uint32_t offset = line * ROW_LENGTHS[layout] + tile * run;
    const uint32_t size = run == 256 ? 0 : 1;
    for (uint32_t i = 0; i < SWIZZLE_BITS[size]; ++i)
    {
        const uint32_t source = LINE_BIT + i;
        if (layout == TILE_SPREAD)
            offset ^= bit(offset, source) << SPREAD_BITS[size][i];
        else if (layout == TILE_GROUP && bit(offset, source) != bit(offset, GROUP_BITS[size][i]))
            offset ^= 1u << source | 1u << GROUP_BITS[size][i];
    }
    return REGION + offset;
}

// Every command reads 4 lines at one stride, and every line stays in the region.
static constexpr bool tiles_fit()
{
    for (uint32_t layout = 0; layout < TILE_LAYOUTS; ++layout)
        for (uint32_t run : TILE_RUNS)
            for (uint32_t tile = 0; tile < SAMPLES * tiles_per_sample(run); ++tile)
                for (uint32_t line = 0; line < TILE_LINES; line += COMMAND_LINES)
                {
                    const uint32_t first = tile_offset((TileLayout)layout, run, tile, line);
                    const uint32_t step =
                        tile_offset((TileLayout)layout, run, tile, line + 1) - first;
                    for (uint32_t i = 0; i < COMMAND_LINES; ++i)
                    {
                        const uint32_t offset =
                            tile_offset((TileLayout)layout, run, tile, line + i);
                        if (offset != first + i * step || (int32_t)step <= 0 ||
                            offset + run > REGION + REGION_BYTES)
                            return false;
                    }
                }
    return true;
}
static_assert(tiles_fit(), "Every command must read 4 lines at one stride inside the region");

static uint32_t measure_tiles(TileLayout layout, uint32_t run, uint32_t sample)
{
    const uint32_t tiles = tiles_per_sample(run);
    const uint32_t first_tile = sample * tiles;
    const uint32_t per_tile = TILE_LINES / COMMAND_LINES;
    const uint32_t commands = tiles * per_tile;
    volatile uint32_t *table = (volatile uint32_t *)COMMANDS;
    for (uint32_t command = 0; command < commands; ++command)
    {
        const uint32_t tile = first_tile + command / per_tile;
        const uint32_t line = command % per_tile * COMMAND_LINES;
        const uint32_t source = tile_offset(layout, run, tile, line);
        table[2 * command] = source;
        table[2 * command + 1] = tile_offset(layout, run, tile, line + 1) - source;
    }
    const uint32_t tile_bytes = TILE_LINES * run;
    const uint32_t words = run / sizeof(uint32_t);
    volatile uint32_t *last = (volatile uint32_t *)(BUFFER + (tiles - 1) * tile_bytes);
    for (uint32_t i = 0; i < tile_bytes / sizeof(uint32_t); ++i)
        last[i] = ~pattern(i);
    random_idle(layout << 24 | run << 8 | sample);
    fence();
    const uint64_t start = flex_time_ps();
    for (uint32_t command = 0; command < commands; ++command)
        flex_dma_async_2d((uint64_t)(BUFFER + command * COMMAND_LINES * run),
                          (uint64_t)(ARCH_HBM_START_BASE + table[2 * command]), run, run,
                          table[2 * command + 1], COMMAND_LINES);
    flex_dma_async_wait_all();
    const uint64_t end = flex_time_ps();
    fence();
    uint32_t errors = 0;
    for (uint32_t line = 0; line < TILE_LINES; ++line)
    {
        const uint32_t source = tile_offset(layout, run, first_tile + tiles - 1, line);
        for (uint32_t word = 0; word < words; ++word)
            errors += last[line * words + word] !=
                      pattern((source / sizeof(uint32_t) + word) & PATTERN_MASK);
    }
    printf("[dram-controller] cluster=0 channel=0 operation=dma_read_2d test=swizzle "
           "layout=%s clusters=1 run=%u stride=%u lines=%u tiles=%u sample=%u "
           "start_ps=0x%08x%08x end_ps=0x%08x%08x errors=%u\n",
           TILE_LAYOUT_NAMES[layout], run, layout == TILE_PACKED ? run : ROW_LENGTHS[layout],
           TILE_LINES, tiles, sample, (uint32_t)(start >> 32), (uint32_t)start,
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
    if (cluster == 0)
        for (uint32_t layout = 0; layout < TILE_LAYOUTS; ++layout)
            for (uint32_t run : TILE_RUNS)
                for (uint32_t sample = 0; sample < SAMPLES; ++sample)
                    errors += measure_tiles((TileLayout)layout, run, sample);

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
