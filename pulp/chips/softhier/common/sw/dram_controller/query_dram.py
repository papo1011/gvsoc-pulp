#!/usr/bin/env python3
"""Count, for each sample of the clusters test, the DRAM reads, row openings and banks
of all its clusters together."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dram_common.analysis import row_counts_main
from dram_controller.summarize import FIELDS, REGION, REGION_BYTES, measurements

if __name__ == "__main__":
    row_counts_main(FIELDS, measurements, REGION, REGION + REGION_BYTES)
