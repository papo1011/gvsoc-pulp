"""Check the prefill accounting and the rejection of invalid sweeps."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app_dram_bandwidth_prefill.summarize import (
    MODES,
    SAMPLES,
    STEPS,
    TILES,
    TK,
    dma_bytes,
    ideal_compute_ns,
    measurements,
    points,
    summarize,
)


def duration_ns(mode, tm, tn, row):
    """Synthetic run: compute at the ideal rate, loads at 20 GB/s, overlap the longer."""
    compute = ideal_compute_ns(tm, tn)
    dma = dma_bytes(tm, tn) / 20
    return {
        "compute": compute,
        "dma": dma,
        "overlap": max(compute, dma) * (1 + row / 2**20),
    }[mode]


def complete_log():
    lines = [f"[dram-prefill] samples={SAMPLES} tk={TK} steps={STEPS} tiles={TILES}"]
    start = 1_000_000
    for tm, tn, row in points():
        for sample in range(SAMPLES):
            for mode in MODES:
                duration = round(duration_ns(mode, tm, tn, row) * 1000)
                lines.append(
                    f"[dram-prefill] cluster=0 channel=0 mode={mode} tm={tm} tn={tn} row={row} "
                    f"sample={sample} start_ps={start:#x} end_ps={start + duration:#x} errors=0"
                )
                start += duration + 1000
    return "\n".join([*lines, "[dram-prefill] errors=0", "SoftHier DRAM prefill: OK"])


class PrefillAnalysisTest(unittest.TestCase):
    def test_one_row_per_point(self):
        curve = summarize(measurements(complete_log()))
        self.assertEqual([(p["tm"], p["tn"], p["row"]) for p in curve], points())
        for point in curve:
            self.assertAlmostEqual(point["redmule_utilization"], 1, places=3)
            self.assertAlmostEqual(point["dma_GB_per_s"], 20, places=3)
            self.assertAlmostEqual(
                point["overlap_vs_predicted"], 1 + point["row"] / 2**20, places=3
            )
        packed = [point for point in curve if point["row"] == 0]
        self.assertTrue(all(point["slowdown_vs_packed"] == 1 for point in packed))

    def test_accounting_matches_the_firmware(self):
        # 16 steps of a 128 x 128 A tile and a 128 x 512 B tile, then two 128 x 512 C tiles.
        self.assertEqual(dma_bytes(128, 512), 16 * (32768 + 131072) + 2 * 131072)
        # 16 RedMulE jobs of 128 x 128 x 512 MACs at 1024 MACs per ns.
        self.assertEqual(ideal_compute_ns(128, 512), 16 * 8192)

    def test_rejects_invalid_or_partial_sweeps(self):
        log = complete_log()
        first = next(line for line in log.splitlines() if "cluster=" in line)
        invalid = (
            log.replace(first + "\n", ""),
            log.replace(first, first + "\n" + first),
            log.replace(f"samples={SAMPLES}", "samples=2", 1),
            log.replace("errors=0", "errors=1", 1),
            log.replace("channel=0", "channel=1", 1),
            log.replace("SoftHier DRAM prefill: OK", "SoftHier DRAM prefill: FAILED"),
        )
        for broken in invalid:
            with self.assertRaises(ValueError):
                measurements(broken)


if __name__ == "__main__":
    unittest.main()
