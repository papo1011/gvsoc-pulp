// Copyright 2026 ETH Zurich and University of Bologna.
// Licensed under the Apache License, Version 2.0, see LICENSE for details.
// SPDX-License-Identifier: Apache-2.0
//
// Prefill: a double-buffered matrix multiplication on RedMulE, as in the
// prefill of an LLM, to see when the DRAM layout of an operand costs time even
// though the loads overlap the compute. Cluster 0 computes C = A x B from its
// own HBM channel, in TILES output tiles of tm x tn, each accumulated over
// STEPS steps of TK along K. The DM core drives both the iDMA and RedMulE:
// while RedMulE multiplies step g, the iDMA loads step g + 1 into the other
// A/B buffers; when a C tile is done, the iDMA stores it while RedMulE
// accumulates the next tile in the other C buffer.
//
//   A  activations, tm x K row-major with a row length of `row` bytes;
//      row 0 stores each A tile packed, one after the other.
//   B  weights, packed tile by tile, as a compiler can do ahead of time.
//   C  tm x (TILES * tn) row-major.
//
// Every point runs three ways: RedMulE alone on data already in TCDM
// (compute), the same loads and stores without RedMulE (dma), and both
// together (overlap). With double buffering, overlap should take about as long
// as the longer of the other two.

#include "../dram_common/dma.h"

#include "archi_redmule.h"
#include "hal_redmule.h"

#define PRINTF_DISABLE_SUPPORT_LONG_LONG
#include "softhier_printf.h"

enum Mode : uint32_t
{
    COMPUTE,
    DMA,
    OVERLAP,
    MODES
};

struct TileShape
{
    uint32_t tm;
    uint32_t tn;
};

static const char *const MODE_NAMES[] = {"compute", "dma", "overlap"};
static constexpr uint32_t TK = 128;
static constexpr uint32_t STEPS = 8; // per output tile
static constexpr uint32_t TILES = 2; // output tiles, along N
static constexpr uint32_t SAMPLES = 3;
static constexpr TileShape SHAPES[] = {{128, 512}, {128, 256}, {32, 256}};
// A row length in bytes: packed tiles, Llama-3-8B's hidden size (4096 BF16
// values), a power of two the address mapping sends to one bank per tile
// column, and the same padded by 8 KiB + 64 B.
static constexpr uint32_t ROWS[] = {0, 8192, 262144, 270400};
static constexpr uint32_t MAX_TM = 128;
static constexpr uint32_t MAX_TN = 512;
static constexpr uint32_t MAX_ROW = 270400;

// FP16 values. B step s holds 1, 1, 2, 2, 1, 1, 2, 2: a buffer still holding
// step s - 2, or a buffer cleared to zero, gives another sum. A holds ones, so
// every element of C is TK * 12 = 1536.
static constexpr uint16_t ONE = 0x3c00;
static constexpr uint16_t TWO = 0x4000;
static constexpr uint16_t EXPECTED = 0x6600;
static_assert(TK == 128 && STEPS == 8, "EXPECTED is TK * 12 in FP16");

// TCDM: two A, two B and two C buffers, then a staging buffer.
static constexpr uint32_t A_SLOT = MAX_TM * TK * 2;
static constexpr uint32_t B_SLOT = TK * MAX_TN * 2;
static constexpr uint32_t C_SLOT = MAX_TM * MAX_TN * 2;
static constexpr uint32_t A_BUF = local(0x10000);
static constexpr uint32_t B_BUF = A_BUF + 2 * A_SLOT;
static constexpr uint32_t C_BUF = B_BUF + 2 * B_SLOT;
static constexpr uint32_t STAGE = C_BUF + 2 * C_SLOT;
static constexpr uint32_t STAGE_BYTES = 128 * 1024;
static_assert(STAGE + STAGE_BYTES <= ARCH_CLUSTER_TCDM_SIZE - 16,
              "The buffers must fit below the runtime barrier words");
static_assert(STAGE_BYTES >= C_SLOT && STAGE_BYTES >= B_SLOT,
              "The staging buffer holds a B or C tile");

// HBM channel 0, from 4 MiB.
static constexpr uint32_t A_HBM = 4 << 20;
static constexpr uint32_t B_HBM = 40 << 20;
static constexpr uint32_t C_HBM = 44 << 20;
static constexpr uint32_t A_FILL = STEPS * TK * 2; // bytes of each A row read
static_assert(A_HBM + (MAX_TM - 1) * MAX_ROW + A_FILL <= B_HBM, "A must fit below B");
static_assert(A_HBM + STEPS * MAX_TM * TK * 2 <= B_HBM, "Packed A must fit below B");
static_assert(B_HBM + TILES * STEPS * B_SLOT <= C_HBM, "B must fit below C");
static_assert(C_HBM + TILES * C_SLOT <= ARCH_HBM_NODE_ADDR_SPACE, "C must fit in HBM channel 0");

struct Kernel
{
    uint32_t tm;
    uint32_t tn;
    uint32_t row;

    uint32_t a_bytes() const
    {
        return tm * TK * 2;
    }
    uint32_t b_bytes() const
    {
        return TK * tn * 2;
    }
    uint32_t c_bytes() const
    {
        return tm * tn * 2;
    }
};

static uint64_t hbm(uint32_t offset)
{
    return (uint64_t)(ARCH_HBM_START_BASE + offset);
}

static void fill_words(uint32_t address, uint32_t bytes, uint32_t value)
{
    volatile uint32_t *words = (volatile uint32_t *)address;
    for (uint32_t i = 0; i < bytes / sizeof(uint32_t); ++i)
        words[i] = value;
    fence();
}

static void wait_dma()
{
    flex_dma_async_wait_all();
    fence();
}

// Let posted setup writes drain before the next timed run.
static void settle()
{
    const uint64_t deadline = flex_time_ps() + 100000000; // 100 us, untimed.
    while (flex_time_ps() < deadline)
    {
    }
}

// Ones in every A byte any layout reads: the packed tiles and, for each row
// length, A_FILL bytes of MAX_TM rows.
static void fill_a()
{
    fill_words(STAGE, STAGE_BYTES, ONE * 0x10001u);
    for (uint32_t done = 0; done < STEPS * MAX_TM * TK * 2; done += STAGE_BYTES)
        flex_dma_async_1d(hbm(A_HBM + done), STAGE, STAGE_BYTES);
    const uint32_t rows_per_copy = STAGE_BYTES / A_FILL;
    for (uint32_t row : ROWS)
        for (uint32_t first = 0; row && first < MAX_TM; first += rows_per_copy)
            flex_dma_async_2d(hbm(A_HBM + first * row), STAGE, A_FILL, row, A_FILL, rows_per_copy);
    wait_dma();
}

// B tile (t, s) of a tile width, packed, at index t * STEPS + s.
static void fill_b(uint32_t tn)
{
    const uint32_t bytes = TK * tn * 2;
    static constexpr uint16_t VALUES[] = {ONE, TWO};
    for (uint16_t value : VALUES)
    {
        fill_words(STAGE, bytes, value * 0x10001u);
        for (uint32_t g = 0; g < TILES * STEPS; ++g)
            if ((((g % STEPS) >> 1 & 1) ? TWO : ONE) == value)
                flex_dma_async_1d(hbm(B_HBM + g * bytes), STAGE, bytes);
        wait_dma();
    }
}

// Step g (tile g / STEPS, step g % STEPS) into the A and B buffers g % 2. The
// output tiles go along N, so every tile reads the same A rows.
static void load(const Kernel &k, uint32_t g)
{
    const uint32_t step = g % STEPS;
    const uint32_t slot = g % 2;
    const uint32_t a = A_BUF + slot * A_SLOT;
    if (k.row == 0)
        flex_dma_async_1d(a, hbm(A_HBM + step * k.a_bytes()), k.a_bytes());
    else
        flex_dma_async_2d(a, hbm(A_HBM + step * TK * 2), TK * 2, TK * 2, k.row, k.tm);
    flex_dma_async_1d(B_BUF + slot * B_SLOT, hbm(B_HBM + g * k.b_bytes()), k.b_bytes());
}

// C tile t from the C buffer t % 2 to its columns of C.
static void store(const Kernel &k, uint32_t t)
{
    flex_dma_async_2d(hbm(C_HBM + t * k.tn * 2), C_BUF + (t % 2) * C_SLOT, k.tn * 2,
                      TILES * k.tn * 2, k.tn * 2, k.tm);
}

// RedMulE has two job contexts and alternates them: job j (counted from the
// soft clear) uses context j % 2, whose STATUS bit is 0 or 8.
static uint32_t jobs;

static uint32_t submit(const Kernel &k, uint32_t g)
{
    const uint32_t slot = g % 2;
    while (hwpe_acquire_job() < 0)
    {
    }
    redmule_cfg(A_BUF + slot * A_SLOT, B_BUF + slot * B_SLOT, C_BUF + (g / STEPS % 2) * C_SLOT,
                k.tm, TK, k.tn, 0, g % STEPS ? GEMM : MATMUL, Float16);
    fence();
    hwpe_trigger_job();
    return jobs++;
}

// Valid until the context of `job` is acquired again, two jobs later.
static void wait_job(uint32_t job)
{
    const uint32_t busy = job % 2 ? 0x100 : 0x1;
    while (hwpe_get_status() & busy)
    {
    }
}

static void wait_jobs()
{
    while (hwpe_get_status())
    {
    }
    fence();
}

static void compute_only(const Kernel &k)
{
    for (uint32_t g = 0; g < TILES * STEPS; ++g)
        submit(k, g);
    wait_jobs();
}

// The overlap schedule without RedMulE: the same transfers in the same order.
static void dma_only(const Kernel &k)
{
    load(k, 0);
    wait_dma();
    for (uint32_t g = 0; g + 1 < TILES * STEPS; ++g)
    {
        if (g % STEPS == 0 && g)
            store(k, g / STEPS - 1);
        load(k, g + 1);
        wait_dma();
    }
    store(k, TILES - 1);
    wait_dma();
}

// The iDMA completes transfers in order, so waiting for a load also waits for
// the store issued before it: a C buffer is free long before RedMulE writes it
// again, two tiles later.
static void overlap(const Kernel &k)
{
    load(k, 0);
    wait_dma();
    for (uint32_t g = 0; g < TILES * STEPS; ++g)
    {
        const uint32_t job = submit(k, g);
        if (g + 1 == TILES * STEPS)
            break;
        if (g)
            wait_job(job - 1); // The A and B buffers (g + 1) % 2 are free.
        if (g % STEPS == 0 && g)
            store(k, g / STEPS - 1); // Job g - 1 finished that tile.
        load(k, g + 1);
        wait_dma();
    }
    wait_jobs();
    store(k, TILES - 1);
    wait_dma();
}

// Read C back from HBM, one tile at a time.
static uint32_t check_c(const Kernel &k)
{
    uint32_t errors = 0;
    for (uint32_t t = 0; t < TILES; ++t)
    {
        flex_dma_async_2d(STAGE, hbm(C_HBM + t * k.tn * 2), k.tn * 2, k.tn * 2, TILES * k.tn * 2,
                          k.tm);
        wait_dma();
        const volatile uint16_t *c = (const volatile uint16_t *)STAGE;
        for (uint32_t i = 0; i < k.tm * k.tn; ++i)
            errors += c[i] != EXPECTED;
    }
    return errors;
}

static uint32_t measure(Mode mode, const Kernel &k, uint32_t sample)
{
    random_idle(mode << 28 ^ sample << 24 ^ k.tm << 16 ^ k.tn << 4 ^ k.row);
    fence();
    const uint64_t start = flex_time_ps();
    if (mode == COMPUTE)
        compute_only(k);
    else if (mode == DMA)
        dma_only(k);
    else
        overlap(k);
    const uint64_t end = flex_time_ps();
    fence();
    const uint32_t errors = mode == OVERLAP ? check_c(k) : 0;
    printf("[dram-prefill] cluster=0 channel=0 mode=%s tm=%u tn=%u row=%u sample=%u "
           "start_ps=0x%08x%08x end_ps=0x%08x%08x errors=%u\n",
           MODE_NAMES[mode], k.tm, k.tn, k.row, sample, (uint32_t)(start >> 32), (uint32_t)start,
           (uint32_t)(end >> 32), (uint32_t)end, errors);
    return errors;
}

// The overlap run must find neither the C values of an earlier run in HBM nor
// the B data of an earlier run in TCDM: the dma run stores C buffers holding
// NaN, then the B buffers are cleared.
static uint32_t point(const Kernel &k, uint32_t sample)
{
    uint32_t errors = measure(COMPUTE, k, sample);
    fill_words(C_BUF, 2 * C_SLOT, 0xffffffffu);
    errors += measure(DMA, k, sample);
    fill_words(B_BUF, 2 * B_SLOT, 0);
    return errors + measure(OVERLAP, k, sample);
}

int main()
{
    // Returning parks all compute cores and every other cluster in WFI.
    if (flex_get_cluster_id() != 0 || !flex_is_dm_core())
        return 0;

    printf("[dram-prefill] samples=%u tk=%u steps=%u tiles=%u\n", SAMPLES, TK, STEPS, TILES);
    hwpe_soft_clear();
    fill_a();

    uint32_t errors = 0;
    for (const TileShape &shape : SHAPES)
    {
        fill_b(shape.tn);
        settle();
        for (uint32_t row : ROWS)
            for (uint32_t sample = 0; sample < SAMPLES; ++sample)
                errors += point({shape.tm, shape.tn, row}, sample);
    }
    printf("[dram-prefill] errors=%u\n", errors);
    const bool ok = errors == 0;
    printf("SoftHier DRAM prefill: %s\n", ok ? "OK" : "FAILED");
    flex_eoc(!ok);
    return !ok;
}
