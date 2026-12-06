// Copyright 2026 ETH Zurich and University of Bologna.
// Licensed under the Apache License, Version 2.0, see LICENSE for details.
// SPDX-License-Identifier: Apache-2.0
//
// Data layout: layouts that the DRAM address mapping (am_hbm4_emu_16Gb_pc_brc.json)
// sends to few banks, each read in a new row.
//
//   row_length        the tile loads of the matmul sweep at longer matrix rows.
//                     Power-of-two rows of 16 KiB to 1 MiB change only bank and
//                     row bits, from 256 KiB only row bits. Around 256 KiB: the
//                     row padded by 64 B and by 8 KiB + 64 B, and 256512 B, the
//                     rows of Llama-3-8B's lm_head (128256 BF16 values). Row
//                     length 0 reads the same bytes packed: the reference.
//   operand_distance  two arrays read together, 512 B of each in turn, like the
//                     two operands of a kernel; `stride` is the distance between
//                     their starts. Some distances put both arrays in the same
//                     banks. Stride 0 reads one array: the reference.
//
// A sample is `dmas` 2D copies of `lines` lines of `run` bytes, `stride` apart,
// issued back to back with one wait, after an untimed random wait that keeps the
// samples from locking onto the DRAM refresh. Line g of a point sits at
//   (g % height) * stride + (g / height) * step
// from the region: the copies walk down `height` lines, then move `step` bytes
// right. One cluster reads its own HBM channel.

#include "../dram_common/dma.h"

#define PRINTF_DISABLE_SUPPORT_LONG_LONG
#include "softhier_printf.h"

enum Test : uint32_t
{
    ROW_LENGTH,
    OPERAND_DISTANCE,
    TESTS
};

static const char *const TEST_NAMES[] = {"row_length", "operand_distance"};
static constexpr uint32_t TILE_RUNS[] = {32, 256};
// Packed (0), the powers of two, then the 256 KiB row padded and the lm_head row.
static constexpr uint32_t ROW_LENGTHS[] = {0,      16384,   32768,  65536,  131072, 262144,
                                           524288, 1048576, 262208, 270400, 256512};
static constexpr uint32_t TILE_ROWS = 256; // per copy, fewer if the region has fewer rows
static constexpr uint32_t OPERAND_BLOCK = 512;
static constexpr uint32_t OPERAND_DISTANCES[] = {0, 16384, 32768, 65536, 262144, 1048576, 1048640};
static constexpr uint32_t OPERAND_BYTES = 32 * 1024; // per array and sample
static constexpr uint32_t SAMPLES = 5;
static constexpr uint32_t BUFFER = local(0x40000);
static constexpr uint32_t REGION = 4 * 1024 * 1024;
static constexpr uint32_t REGION_BYTES = 48 * 1024 * 1024;

static_assert(DST + MAX_BYTES <= BUFFER, "Staging and timed buffers must not overlap");
static_assert(0x40000 + REPEATS * TILE_ROWS * 256 <= ARCH_CLUSTER_TCDM_SIZE - 16,
              "A row_length sample must fit below the runtime barrier words");
static_assert(REGION + REGION_BYTES <= ARCH_HBM_NODE_ADDR_SPACE,
              "The region must fit in HBM channel 0");
static_assert(REGION % MAX_BYTES == 0, "The region must start on a pattern period");

struct Shape
{
    uint32_t run;
    uint32_t stride;
    uint32_t lines; // per copy
    uint32_t dmas;  // per sample
    uint32_t height;
    uint32_t step;
};

static Shape shape(Test test, uint32_t run, uint32_t stride)
{
    if (test == ROW_LENGTH)
    {
        // Row length 0: the same bytes packed, one line right after the other.
        stride = stride ? stride : run;
        const uint32_t rows = REGION_BYTES / stride;
        const uint32_t lines = rows < TILE_ROWS ? rows : TILE_ROWS;
        return {run, stride, lines, REPEATS, rows / lines * lines, run};
    }
    // Line 0 of a copy is in the first array, line 1 in the second; one array
    // (stride 0) puts line 1 right after line 0.
    const uint32_t step = stride ? run : 2 * run;
    return {run, stride ? stride : run, 2, OPERAND_BYTES / run, 2, step};
}

static uint32_t line_offset(const Shape &s, uint32_t line)
{
    return REGION + (line % s.height) * s.stride + (line / s.height) * s.step;
}

// Every sample reads its own lines; row_length lines must not reach the next
// matrix row.
static bool fits(Test test, const Shape &s)
{
    const uint32_t last = SAMPLES * s.dmas * s.lines - 1;
    const uint32_t end = line_offset(s, last / s.height * s.height + s.height - 1) + s.run;
    return s.lines && end <= REGION + REGION_BYTES &&
           (test != ROW_LENGTH || (last / s.height + 1) * s.run <= s.stride);
}

// Only the last copy is checked; every copy uses the same code path.
static uint32_t check_copy(const Shape &s, uint32_t target, uint32_t first_line)
{
    const volatile uint32_t *buffer = (const volatile uint32_t *)target;
    const uint32_t words = s.run / sizeof(uint32_t);
    uint32_t errors = 0;
    for (uint32_t line = 0; line < s.lines; ++line)
    {
        const uint32_t base = line_offset(s, first_line + line) / sizeof(uint32_t);
        for (uint32_t word = 0; word < words; ++word)
            errors += buffer[line * words + word] != pattern((base + word) & PATTERN_MASK);
    }
    return errors;
}

static uint32_t measure(Test test, const Shape &s, uint32_t sample)
{
    const uint32_t copy_bytes = s.lines * s.run;
    const uint32_t first_line = sample * s.dmas * s.lines;
    const uint32_t last = BUFFER + (s.dmas - 1) * copy_bytes;
    volatile uint32_t *buffer = (volatile uint32_t *)last;
    for (uint32_t i = 0; i < copy_bytes / sizeof(uint32_t); ++i)
        buffer[i] = ~pattern(i);
    random_idle(test << 31 | sample << 28 | s.stride << 8 | s.run);
    fence();
    const uint64_t start = flex_time_ps();
    for (uint32_t dma = 0; dma < s.dmas; ++dma)
        flex_dma_async_2d(
            (uint64_t)(BUFFER + dma * copy_bytes),
            (uint64_t)(ARCH_HBM_START_BASE + line_offset(s, first_line + dma * s.lines)), s.run,
            s.run, s.stride, s.lines);
    flex_dma_async_wait_all();
    const uint64_t end = flex_time_ps();
    fence();
    const uint32_t errors = check_copy(s, last, first_line + (s.dmas - 1) * s.lines);
    printf("[dram-layout] cluster=0 channel=0 operation=dma_read_2d test=%s run=%u stride=%u "
           "lines=%u dmas=%u height=%u sample=%u first_line=%u "
           "start_ps=0x%08x%08x end_ps=0x%08x%08x errors=%u\n",
           TEST_NAMES[test], s.run, s.stride, s.lines, s.dmas, s.height, sample, first_line,
           (uint32_t)(start >> 32), (uint32_t)start, (uint32_t)(end >> 32), (uint32_t)end, errors);
    return errors;
}

static uint32_t sweep(Test test, uint32_t run, uint32_t stride, bool &failed)
{
    const Shape s = shape(test, run, stride);
    if (!fits(test, s))
    {
        printf("[dram-layout] test=%s run=%u stride=%u does not fit the region\n", TEST_NAMES[test],
               run, stride);
        failed = true;
        return 0;
    }
    uint32_t errors = 0;
    for (uint32_t sample = 0; sample < SAMPLES; ++sample)
        errors += measure(test, s, sample);
    return errors;
}

int main()
{
    // Returning parks all compute cores and every other cluster in WFI.
    if (flex_get_cluster_id() != 0 || !flex_is_dm_core())
        return 0;

    printf("[dram-layout] samples=%u region=%u region_bytes=%u\n", SAMPLES, REGION, REGION_BYTES);
    fill_hbm(REGION, REGION_BYTES);
    // Let posted setup writes drain before the first timed copy.
    const uint64_t deadline = flex_time_ps() + 100000000; // 100 us, untimed.
    while (flex_time_ps() < deadline)
    {
    }

    uint32_t errors = 0;
    bool failed = false;
    for (uint32_t stride : ROW_LENGTHS)
        for (uint32_t run : TILE_RUNS)
            errors += sweep(ROW_LENGTH, run, stride, failed);
    for (uint32_t stride : OPERAND_DISTANCES)
        errors += sweep(OPERAND_DISTANCE, OPERAND_BLOCK, stride, failed);
    printf("[dram-layout] errors=%u\n", errors);
    const bool ok = errors == 0 && !failed;
    printf("SoftHier DRAM layout: %s\n", ok ? "OK" : "FAILED");
    flex_eoc(!ok);
    return !ok;
}
