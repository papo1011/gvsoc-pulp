// Copyright 2026 ETH Zurich and University of Bologna.
// Licensed under the Apache License, Version 2.0, see LICENSE for details.
// SPDX-License-Identifier: Apache-2.0

#pragma once

#include <stddef.h>
#include "softhier_runtime.h"
#include "softhier_dma_pattern.h"

static_assert(ARCH_SHAPE_CATEGORY == 2 && ARCH_IS_TORUS == 0, "This benchmark requires a 2D mesh");
static_assert(ARCH_NUM_CLUSTER_X * ARCH_NUM_CLUSTER_Y == ARCH_NUM_CLUSTER,
              "The cluster count must match the mesh shape");
static_assert((uint64_t)ARCH_HBM_START_BASE +
                      (uint64_t)ARCH_NUM_CLUSTER * ARCH_HBM_NODE_ADDR_SPACE <=
                  (1ULL << 32),
              "The HBM map must fit in the 32-bit address space");

static constexpr uint32_t MAX_BYTES = 64 * 1024;
static constexpr uint32_t PATTERN_MASK = MAX_BYTES / sizeof(uint32_t) - 1;
static constexpr uint32_t REPEATS = 8;
static constexpr uint32_t SRC = local(0x1000);
static constexpr uint32_t DST = SRC + MAX_BYTES;
static_assert(0x1000 + 2 * MAX_BYTES < ARCH_CLUSTER_TCDM_SIZE - 16,
              "The buffers must fit below the runtime barrier words");
static_assert(MAX_BYTES <= ARCH_HBM_NODE_ADDR_SPACE, "The buffers must fit in one HBM channel");

static uint32_t pattern(uint32_t i, uint32_t cluster = 0)
{
    return 0x5a5a0000u ^ (i * 2654435761u) ^ (cluster * 0x01010101u);
}

static void fence()
{
    // The runtime's DMA intrinsics do not have compiler memory clobbers.
    asm volatile("fence rw, rw" ::: "memory");
}

static void copy(uint32_t dst, uint32_t src, uint32_t bytes)
{
    fence();
    flex_dma_async_1d((uint64_t)dst, (uint64_t)src, bytes);
    flex_dma_async_wait_all();
    fence();
}

static uint32_t check(uint32_t address, uint32_t bytes, uint32_t first, uint32_t cluster = 0,
                      uint32_t first_index = 0, uint32_t index_mask = 0xffffffffu)
{
    const volatile uint32_t *buffer = (const volatile uint32_t *)address;
    uint32_t errors = buffer[0] != first;
    for (uint32_t i = 1; i < bytes / sizeof(uint32_t); ++i)
        errors += buffer[i] != pattern((first_index + i) & index_mask, cluster);
    return errors;
}

// Untimed wait of 0 to 3.9 us before a sample, pseudo-random but fixed by `key`.
// DRAMSys refreshes each pseudo-channel every 3.9 us (tREFI). Samples of constant
// length and spacing would otherwise lock onto the refresh phase, so that either
// all samples of a size meet a refresh or none does.
static void random_idle(uint32_t key)
{
    uint32_t hash = key ^ 0x9e3779b9u; // murmur3 finalizer
    hash = (hash ^ (hash >> 16)) * 0x85ebca6bu;
    hash = (hash ^ (hash >> 13)) * 0xc2b2ae35u;
    hash ^= hash >> 16;
    const uint64_t deadline = flex_time_ps() + (uint64_t)(hash % 3900) * 1000;
    while (flex_time_ps() < deadline)
    {
    }
}

static void fill_source(uint32_t cluster)
{
    volatile uint32_t *src = (volatile uint32_t *)SRC;
    for (uint32_t i = 0; i < MAX_BYTES / sizeof(uint32_t); ++i)
        src[i] = pattern(i, cluster);
}

// Repeat the 64 KiB staging pattern over `bytes` of HBM channel 0 from `offset`.
// With `offset` on a pattern period, the word at offset o holds
// pattern((o / 4) & PATTERN_MASK).
static void fill_hbm(uint32_t offset, uint32_t bytes)
{
    fill_source(0);
    for (uint32_t done = 0; done < bytes; done += MAX_BYTES)
        copy(ARCH_HBM_START_BASE + offset + done, SRC, MAX_BYTES);
}
