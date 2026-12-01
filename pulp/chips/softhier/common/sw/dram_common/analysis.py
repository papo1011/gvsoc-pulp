"""Shared CSV and DRAMSys analysis for the HBM benchmarks."""

import argparse
import csv
import sqlite3
import sys
from contextlib import ExitStack, closing
from pathlib import Path
from statistics import median


# Reads of one sample (time window and address range) with their row openings,
# for the query_dram.py scripts that count them. A row opening (ACT) is recorded
# as a phase of the transaction that needed it, so ACT / RD is the row miss rate.
ROW_QUERY = """
SELECT COUNT(DISTINCT t.ID), SUM(CASE WHEN p.PhaseName IN ('RD', 'RDA') THEN t.DataLength END),
       SUM(p.PhaseName = 'ACT'),
       MIN(CASE WHEN p.PhaseName IN ('RD', 'RDA') THEN p.DataStrobeBegin END),
       MAX(CASE WHEN p.PhaseName IN ('RD', 'RDA') THEN p.DataStrobeEnd END),
       COUNT(DISTINCT CASE WHEN p.PhaseName IN ('RD', 'RDA')
                      THEN p.Rank || '-' || p.BankGroup || '-' || p.Bank END),
       COUNT(DISTINCT CASE WHEN p.PhaseName IN ('RD', 'RDA')
                      THEN p.Rank || '-' || p.BankGroup END),
       SUM(t.Command != 'R')
FROM Transactions AS t
JOIN Phases AS p ON p.Transact = t.ID
WHERE t.Command IN ('R', 'W')
  AND t.TimeOfGeneration >= ? AND t.TimeOfGeneration < ?
  AND t.Address >= ? AND t.Address < ?
"""


ROW_COLUMNS = (
    "transactions",
    "dram_bytes",
    "activates",
    "bursts_per_activate",
    "bus_window_ns",
    "bus_GB_per_s",
    "banks",
    "pc_bank_groups",
)


def row_counts(fields, rows, directory, low, high):
    """ROW_QUERY over channel 0's reads in [low, high) for each sample: one CSV row each."""
    paths = list(directory.glob("DRAMSysRecordable0_*.tdb"))
    if len(paths) != 1:
        raise ValueError(f"Expected one database for channel 0, found {len(paths)}")
    with closing(sqlite3.connect(paths[0].resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT UnitOfTime FROM GeneralInfo").fetchone() != ("PS",):
            raise ValueError("Expected picosecond timestamps")
        for row in rows:
            key = tuple(row[field] for field in fields)
            count, data, acts, begin, end, banks, groups, writes = db.execute(
                ROW_QUERY, (row["start_ps"], row["end_ps"], low, high)
            ).fetchone()
            if writes or not count:
                raise ValueError(f"Expected only reads in sample {key}")
            if data < row["bytes"]:
                raise ValueError(f"DRAM moved fewer bytes than requested: {key}")
            yield (
                *key,
                count,
                data,
                acts,
                f"{count / max(acts, 1):.2f}",
                f"{(end - begin) / 1000:.3f}",
                f"{data * 1000 / (end - begin):.6f}",
                banks,
                groups,
            )


def row_counts_main(fields, measurements, low, high):
    parser = argparse.ArgumentParser(description="Count the DRAM row openings of each sample")
    parser.add_argument("log", type=Path)
    parser.add_argument("database_dir", type=Path)
    args = parser.parse_args()
    try:
        rows = list(
            row_counts(fields, measurements(args.log.read_text()), args.database_dir, low, high)
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    writer = csv.writer(sys.stdout)
    writer.writerow((*fields, *ROW_COLUMNS))
    writer.writerows(rows)


def require_success(log, name, prefix):
    if f"{prefix} errors=0" not in log or f"{name}: OK" not in log or f"{name}: FAILED" in log:
        raise ValueError("Expected a successful data check")


def payload_bytes(row):
    return int(row["bytes"]) * int(row["repetitions"])


# Select requests generated during the CPU's measurement, including their
# responses even if they finish after the interval. X denotes maintenance
# transactions (e.g. refresh), not program reads/writes. The column command's
# data strobe is when its burst occupies the data bus of its pseudo-channel
# (Rank): from the first burst's start to the last burst's end is the DRAM-side
# window, without the cost of reaching the DRAM or returning the data.
QUERY = """
SELECT t.Command, COUNT(*), SUM(t.DataLength),
       AVG(p.PhaseEnd - t.TimeOfGeneration),
       MIN(p.PhaseEnd - t.TimeOfGeneration),
       MAX(p.PhaseEnd - t.TimeOfGeneration),
       MIN(d.DataStrobeBegin), MAX(d.DataStrobeEnd),
       SUM(d.DataStrobeEnd - d.DataStrobeBegin), COUNT(DISTINCT d.Rank)
FROM Transactions AS t
JOIN Phases AS p ON p.Transact = t.ID AND p.PhaseName = 'RESP'
JOIN Phases AS d ON d.Transact = t.ID AND d.PhaseName IN ('RD', 'RDA', 'WR', 'WRA')
WHERE t.Command IN ('R', 'W')
  AND t.TimeOfGeneration >= ? AND t.TimeOfGeneration < ?
  AND t.Address >= ? AND t.Address < ?
GROUP BY t.Command
ORDER BY t.Command
"""


def query_measurements(fields, measurements, directory):
    results = []
    with ExitStack() as stack:
        connections = {}
        for row in measurements:
            channel = row["channel"]
            if channel not in connections:
                paths = list(directory.glob(f"DRAMSysRecordable{channel}_*.tdb"))
                if len(paths) != 1:
                    raise ValueError(
                        f"Expected one database for channel {channel}, found {len(paths)}"
                    )
                connection = stack.enter_context(
                    closing(sqlite3.connect(paths[0].resolve().as_uri() + "?mode=ro", uri=True))
                )
                unit = connection.execute("SELECT UnitOfTime FROM GeneralInfo").fetchone()
                if unit != ("PS",):
                    raise ValueError(f"Expected picosecond timestamps, got {unit}")
                connections[channel] = connection
            # Count only the sample's own address range. Requiring reads only
            # also proves that no setup write was still pending in the window.
            lower = row["hbm_offset"]
            upper = lower + row["hbm_span"]
            stats = (
                connections[channel]
                .execute(QUERY, (row["start_ps"], row["end_ps"], lower, upper))
                .fetchall()
            )
            commands = {stat[0] for stat in stats}
            if commands != {"R"}:
                raise ValueError(f"Expected only reads, found {commands}")
            for command, count, byte_count, avg, minimum, maximum, *bus in stats:
                bus_begin, bus_end, busy, pseudo_channels = bus
                window = bus_end - bus_begin
                results.append(
                    (
                        *(row[field] for field in fields),
                        command,
                        count,
                        byte_count,
                        f"{avg / 1000:.3f}",
                        f"{minimum / 1000:.3f}",
                        f"{maximum / 1000:.3f}",
                        f"{byte_count * 1000 / (row['end_ps'] - row['start_ps']):.6f}",
                        f"{window / 1000:.3f}",
                        f"{byte_count * 1000 / window:.6f}",
                        f"{busy * 100 / (window * pseudo_channels):.2f}",
                    )
                )
    return results


def summarize(rows, peak):
    """One point per size: median, min and max bandwidth of its samples."""
    result = []
    for size in sorted({row["bytes"] for row in rows}):
        workers = [row for row in rows if row["bytes"] == size]
        rates = [payload_bytes(row) / row["total_ns"] for row in workers]
        rate = median(rates)
        result.append(
            {
                "bytes": size,
                "samples": len(workers),
                "repetitions": workers[0]["repetitions"],
                "median_ns_per_transfer": median(
                    row["total_ns"] / row["repetitions"] for row in workers
                ),
                "median_GB_per_s": rate,
                "min_GB_per_s": min(rates),
                "max_GB_per_s": max(rates),
                "nominal_peak_GB_per_s": peak,
                "nominal_utilization_percent": 100 * rate / peak,
            }
        )
    return result


def plateau(curve):
    """Require stability at the largest sizes; a transient flat spot is not enough.

    The last three medians must span at most 3%. The onset is the earliest size
    whose entire remaining suffix stays within 5% of the maximum median rate.
    This describes size saturation for this access pattern, not hardware proof.
    """
    rates = [row["median_GB_per_s"] for row in curve]
    if len(rates) < 3 or max(rates[-3:]) / min(rates[-3:]) > 1.03:
        return None
    threshold = max(rates) * 0.95
    for index in range(len(curve) - 2):
        if min(rates[index:]) >= threshold:
            return curve[index]["bytes"]
    return None


def query_main(fields, measurements):
    parser = argparse.ArgumentParser(description="Query DRAMSys records for an HBM benchmark")
    parser.add_argument("log", type=Path)
    parser.add_argument("database_dir", type=Path)
    args = parser.parse_args()
    try:
        rows = query_measurements(fields, measurements(args.log.read_text()), args.database_dir)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    writer = csv.writer(sys.stdout)
    writer.writerow(
        (
            *fields,
            "command",
            "transactions",
            "dram_bytes",
            "avg_latency_ns",
            "min_latency_ns",
            "max_latency_ns",
            "dram_GB_per_s",
            "bus_window_ns",
            "bus_GB_per_s",
            "bus_occupancy_percent",
        )
    )
    writer.writerows(rows)
