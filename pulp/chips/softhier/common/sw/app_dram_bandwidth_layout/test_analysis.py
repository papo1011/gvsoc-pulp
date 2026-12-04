"""Check the data-layout accounting and the rejection of invalid sweeps."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app_dram_bandwidth_layout.summarize import (
    OPERAND_DISTANCES,
    REGION,
    REGION_BYTES,
    SAMPLES,
    measurements,
    points,
    shape,
    summarize,
)


def complete_log(rate=lambda test, run, stride: 10):
    """Synthetic sweep; `rate` gives bytes/ns for each point."""
    lines = [f"[dram-layout] samples={SAMPLES} region={REGION} region_bytes={REGION_BYTES}"]
    start = 1_000_000
    for test, run, stride in points():
        copy_lines, dmas, height = shape(test, run, stride)
        for sample in range(SAMPLES):
            duration = round(dmas * copy_lines * run * 1000 / rate(test, run, stride))
            lines.append(
                f"[dram-layout] cluster=0 channel=0 operation=dma_read_2d test={test} "
                f"run={run} stride={stride} lines={copy_lines} dmas={dmas} height={height} "
                f"sample={sample} first_line={sample * dmas * copy_lines} "
                f"start_ps={start:#x} end_ps={start + duration:#x} errors=0"
            )
            start += duration + 1000
    return "\n".join([*lines, "[dram-layout] errors=0", "SoftHier DRAM layout: OK"])


class LayoutAnalysisTest(unittest.TestCase):
    def test_one_point_per_test_run_and_stride(self):
        curve = summarize(measurements(complete_log(lambda test, run, stride: stride / 2**16)))
        self.assertEqual([(p["test"], p["run"], p["stride"]) for p in curve], points())
        for point in curve:
            self.assertAlmostEqual(point["median_GB_per_s"], point["stride"] / 2**16, places=3)

    def test_shapes_match_the_firmware(self):
        # 1 MiB rows: the 48 MiB region has 48 of them, one copy per tile column.
        self.assertEqual(shape("row_length", 32, 1 << 20), (48, 8, 48))
        self.assertEqual(shape("row_length", 256, 16384), (256, 8, 3072))
        # Packed rows (row length 0) are logged with stride = run: one long column.
        self.assertEqual(points()[:2], [("row_length", 32, 32), ("row_length", 256, 256)])
        self.assertEqual(shape("row_length", 256, 256), (256, 8, 196608))
        # Operands: 512 B of each array per copy, 32 KiB of each per sample.
        self.assertEqual(shape("operand_distance", 512, 65536), (2, 64, 2))
        # One array (distance 0) is logged with stride = run.
        self.assertEqual(points()[-len(OPERAND_DISTANCES)], ("operand_distance", 512, 512))

    def test_rejects_invalid_or_partial_sweeps(self):
        log = complete_log()
        first = next(line for line in log.splitlines() if "cluster=" in line)
        invalid = (
            log.replace(first + "\n", ""),
            log.replace(first, first + "\n" + first),
            log.replace(f"samples={SAMPLES}", "samples=2", 1),
            log.replace("errors=0", "errors=1", 1),
            log.replace("first_line=0 ", "first_line=1 ", 1),
            log.replace("lines=256 ", "lines=128 ", 1),
            log.replace("SoftHier DRAM layout: OK", "SoftHier DRAM layout: FAILED"),
        )
        for broken in invalid:
            with self.assertRaises(ValueError):
                measurements(broken)


if __name__ == "__main__":
    unittest.main()
