"""Does the matcher's scorer give what production holds?

The run's scorer changed in December 2026 (``grant_matching.score_blocks``:
compiled similarity, names first, one block at a time). The tests hold it to
the library it replaced on made-up rows; this module holds it to a full
run's output, on that run's rows, and times it. Read-only everywhere: it
writes nothing to the database or to S3.

    # the winners: production's matched tuples against the whole universe, from
    # two frozen files (foreign_name_only's extract writes both)
    python -m givingtuesday_datamart.proofs.scorer_parity winners \\
        --universe universe.parquet --production production.parquet --out DIR --workers 4

    # the scores: every pair the run's chunks hold, on all the rows. The read
    # sorts 18 million grant rows on the shared instance: by night.
    python -m givingtuesday_datamart.proofs.scorer_parity extract --out DIR
    python -m givingtuesday_datamart.proofs.scorer_parity chunks --frozen DIR --prefix grant_matching_checkpoints/... --out DIR

``winners`` covers the tuples the run matched, so it finds a match lost or
moved, not one the new scorer would add; ``chunks`` covers every tuple. Both
exit 1 on a difference. ``--shares N`` scores the tuples in N parts, for a
host whose memory does not hold them at once: a tuple's winner depends on
the universe and the tuple alone.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import io
import json
import logging
import resource
import sys
import time
from pathlib import Path

import boto3
import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from sqlalchemy import text

from givingtuesday_datamart import grant_matching as gm
from givingtuesday_datamart._internal.db import get_session
from givingtuesday_datamart._internal.logger import logger
from givingtuesday_datamart.ingestion import datamart_config

UNIVERSE = "universe.parquet"
GRANTS = "grants.parquet"
# Production's column, and the same thing from a replay's matches.
COMPARED = {"production_ein": "ein", "production_tier": "tier", "production_source": "source", "production_name": "name"}
# The chunks hold the library's floats, RapidFuzz's differ in the last bit.
TOLERANCE = 1e-9


class Clock:
    """Seconds per phase, summed over the shares."""

    def __init__(self):
        self.seconds: dict[str, float] = {}

    def __call__(self, phase: str, work, *args, **kwargs):
        started = time.monotonic()
        result = work(*args, **kwargs)
        self.seconds[phase] = round(self.seconds.get(phase, 0.0) + time.monotonic() - started, 1)
        logger.info("%s: %.1f s", phase, time.monotonic() - started)
        return result


def peak_memory_gb() -> float:
    """The largest resident size of this process, or of one worker."""
    unit = 1 if sys.platform == "darwin" else 1024
    return round(max(resource.getrusage(who).ru_maxrss for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))
                 * unit / 1024 ** 3, 2)


def replay(universe: pd.DataFrame, grants: pd.DataFrame, matches: pd.DataFrame) -> pd.DataFrame:
    """What the matches give each grant tuple, on the tuples' index: the
    EIN, tier, arm and filer name; '' where nothing matched."""
    rows = matches.set_index(gm.INDEX_COLS[1])
    filer = rows[gm.INDEX_COLS[0]]
    found = pd.DataFrame({"ein": filer.map(universe["filerein_key"]), "tier": rows["match_tier"],
                          "source": filer.map(universe["source"]), "name": filer.map(universe["full_name"])})
    return found.reindex(grants.index).fillna("")


def winner_differences(grants: pd.DataFrame, found: pd.DataFrame) -> pd.DataFrame:
    """The tuples whose replayed match is not production's, in any of the
    four columns."""
    both = pd.concat([grants[gm._KEYS + list(COMPARED)], found], axis=1)
    differs = np.zeros(len(both), dtype=bool)
    for theirs, ours in COMPARED.items():
        differs |= (both[theirs].fillna("") != both[ours]).to_numpy()
    return both[differs]


def score_differences(stored: pd.DataFrame, scored: pd.DataFrame, tolerance: float = TOLERANCE) -> tuple[dict, pd.DataFrame]:
    """Two frames of scored pairs compared: counts, the largest difference
    of each score, and the pairs on one side only or scored apart."""
    both = stored.merge(scored, on=gm.INDEX_COLS, how="outer", suffixes=("_stored", "_scored"), indicator="side")
    apart = (both["side"] != "both").to_numpy()
    largest = {}
    for column in gm.SCORE_COLS:
        gap = (both[f"{column}_stored"] - both[f"{column}_scored"]).abs()
        largest[column] = float(gap.max()) if gap.notna().any() else 0.0
        apart |= (gap > tolerance).to_numpy()
    counts = {"stored": len(stored), "scored": len(scored), "stored_only": int((both["side"] == "left_only").sum()),
              "scored_only": int((both["side"] == "right_only").sum()), "different": int(apart.sum()),
              "largest_difference": largest}
    return counts, both[apart]


def _report(out: Path, name: str, summary: dict, differences: pd.DataFrame) -> int:
    out.mkdir(parents=True, exist_ok=True)
    differences.head(10_000).to_csv(out / f"{name}_differences.csv", index=False)
    summary["peak_memory_gb"] = peak_memory_gb()
    (out / f"{name}.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    print("PARITY: PASS" if differences.empty else f"PARITY: {len(differences):,} differences")
    return 0 if differences.empty else 1


def winners(universe_path: Path, production_path: Path, out: Path, workers: int, shares: int = 1) -> int:
    clock = Clock()
    universe = clock("read", pd.read_parquet, universe_path)
    tuples = clock("read", pd.read_parquet, production_path)
    n_tuples = len(tuples)
    clock("clean", gm.prepare, universe)
    differences, pairs = [], 0
    for share in range(shares):
        grants = tuples.iloc[share::shares].reset_index(drop=True)
        clock("clean", gm.prepare, grants)
        scored = clock("score", gm.score_blocks, universe, grants, gm.FINAL_FILTER_RULES, workers=workers)
        pairs += len(scored)
        matches = clock("rank", gm.all_matches, scored, universe, grants)
        differences.append(winner_differences(grants, replay(universe, grants, matches)))
    found = pd.concat(differences, ignore_index=True)
    summary = {"universe_rows": len(universe), "grant_tuples": n_tuples, "pairs_kept": pairs,
               "workers": workers, "shares": shares, "seconds": clock.seconds, "different": len(found),
               "different_ein": int((found["production_ein"] != found["ein"]).sum())}
    return _report(out, "winners", summary, found)


def extract(out: Path) -> None:
    """Freeze the two reads of a run, over the views as they stand: no view
    is recreated and no correction loaded, so the rows are the last run's
    as long as no source has been loaded since. A file already in ``out``
    is left as it is, so a universe another proof froze from the same run
    spares the shared instance that read."""
    out.mkdir(parents=True, exist_ok=True)
    with get_session(config=datamart_config()) as session:
        connection = session.connection()
        connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        for setting in ("work_mem = '64MB'", "max_parallel_workers_per_gather = 0", "statement_timeout = '60min'",
                        "lock_timeout = '5s'", "temp_file_limit = '12GB'", "application_name = 'scorer_parity'"):
            connection.execute(text("SET LOCAL " + setting))
        for name, query in ((UNIVERSE, gm.universe_sql()), (GRANTS, gm.grants_sql())):
            if (out / name).exists():
                logger.info("%s is frozen already: not read again", out / name)
                continue
            parts = pd.read_sql_query(text(query), connection.execution_options(stream_results=True), chunksize=200_000)
            frame = pd.concat(parts, ignore_index=True)
            frame.to_parquet(out / name, index=False)
            logger.info("Frozen %s: %s rows", name, f"{len(frame):,}")


def stored_chunks(bucket: str, prefix: str, threads: int = 32) -> pd.DataFrame:
    """Every pair a run's chunks hold that passes the final rules, in order."""
    s3 = boto3.client("s3")
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix.rstrip("/") + "/chunk_")
    keys = sorted(item["Key"] for page in pages for item in page.get("Contents", ()))
    if not keys:
        raise LookupError(f"no chunk under s3://{bucket}/{prefix}")

    def read(key: str) -> pd.DataFrame:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        return gm.filter_match_rules(pq.read_table(io.BytesIO(body)).to_pandas(), **gm.FINAL_FILTER_RULES)

    with cf.ThreadPoolExecutor(max_workers=threads) as pool:
        return pd.concat(pool.map(read, keys), ignore_index=True)


def chunks(frozen: Path, bucket: str, prefix: str, out: Path, workers: int, shares: int = 1) -> int:
    clock = Clock()
    universe = clock("read", pd.read_parquet, frozen / UNIVERSE)
    tuples = clock("read", pd.read_parquet, frozen / GRANTS)
    n_tuples = len(tuples)
    clock("clean", gm.prepare, universe)
    stored = clock("chunks", stored_chunks, bucket, prefix)
    position = gm.INDEX_COLS[1]
    totals, differences = [], []
    for share in range(shares):
        grants = tuples.iloc[share::shares].copy()       # its labels stay the run's row positions
        clock("clean", gm.prepare, grants)
        scored = clock("score", gm.score_blocks, universe, grants, gm.FINAL_FILTER_RULES, workers=workers)
        counts, apart = score_differences(stored[stored[position] % shares == share], scored)
        totals.append(counts)
        differences.append(apart)
    found = pd.concat(differences, ignore_index=True)
    summary = {"universe_rows": len(universe), "grant_tuples": n_tuples, "prefix": prefix, "workers": workers,
               "shares": shares, "seconds": clock.seconds,
               **{key: sum(t[key] for t in totals) for key in ("stored", "scored", "stored_only", "scored_only", "different")},
               "largest_difference": {c: max(t["largest_difference"][c] for t in totals) for c in gm.SCORE_COLS}}
    return _report(out, "chunks", summary, found)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("winners", "extract", "chunks"):
        command = commands.add_parser(name)
        command.add_argument("--out", type=Path, required=True)
        if name != "extract":
            command.add_argument("--workers", type=int, default=1)
            command.add_argument("--shares", type=int, default=1)
        if name == "winners":
            command.add_argument("--universe", type=Path, required=True)
            command.add_argument("--production", type=Path, required=True)
        if name == "chunks":
            command.add_argument("--frozen", type=Path, required=True)
            command.add_argument("--bucket", default="givingtuesday-datamart")
            command.add_argument("--prefix", required=True)
    args = parser.parse_args(argv)
    if args.command == "extract":
        extract(args.out)
        return 0
    if args.command == "winners":
        return winners(args.universe, args.production, args.out, args.workers, args.shares)
    return chunks(args.frozen, args.bucket, args.prefix, args.out, args.workers, args.shares)


if __name__ == "__main__":
    sys.exit(main())
