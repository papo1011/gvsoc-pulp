#!/usr/bin/env python3
"""Count, for each data-layout sample, the DRAM reads, row openings and banks it used."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app_dram_bandwidth_layout.summarize import FIELDS, REGION, REGION_BYTES, measurements
from dram_common.analysis import row_counts_main

if __name__ == "__main__":
    row_counts_main(FIELDS, measurements, REGION, REGION + REGION_BYTES)
