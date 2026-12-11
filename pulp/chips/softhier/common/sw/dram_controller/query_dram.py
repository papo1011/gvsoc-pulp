#!/usr/bin/env python3
"""Count, for each sample of main.cpp, the DRAM reads, row openings and banks of all its
clusters together, and classify each read by the commands DRAMSys issued for it:

  hit       RD only: its row was open
  miss      ACT, RD: its bank was closed (first use, or after a refresh)
  conflict  PREPB, ACT, RD: another row was open and had to be closed first
"""

import argparse
from contextlib import closing
import csv
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dram_common.analysis import ROW_COLUMNS, row_counts
from dram_controller.summarize import FIELDS, REGION, REGION_BYTES, measurements

STATE_QUERY = """
SELECT SUM(precharges = 0 AND activates = 0), SUM(precharges = 0 AND activates > 0),
       SUM(precharges > 0)
FROM (SELECT SUM(p.PhaseName = 'PREPB') AS precharges, SUM(p.PhaseName = 'ACT') AS activates
      FROM Transactions AS t
      JOIN Phases AS p ON p.Transact = t.ID
      WHERE t.Command = 'R'
        AND t.TimeOfGeneration >= ? AND t.TimeOfGeneration < ?
        AND t.Address >= ? AND t.Address < ?
      GROUP BY t.ID)
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("database_dir", type=Path)
    args = parser.parse_args()
    low, high = REGION, REGION + REGION_BYTES
    try:
        rows = measurements(args.log.read_text(errors="replace"))
        counted = list(row_counts(FIELDS, rows, args.database_dir, low, high))
        (path,) = args.database_dir.glob("DRAMSysRecordable0_*.tdb")
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            states = [
                db.execute(STATE_QUERY, (row["start_ps"], row["end_ps"], low, high)).fetchone()
                for row in rows
            ]
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    writer = csv.writer(sys.stdout)
    writer.writerow((*FIELDS, *ROW_COLUMNS, "hits", "misses", "conflicts"))
    for counts, state in zip(counted, states):
        if sum(state) != counts[len(FIELDS)]:
            parser.exit(1, f"Unclassified reads in sample {counts[: len(FIELDS)]}\n")
        writer.writerow((*counts, *state))


if __name__ == "__main__":
    main()
