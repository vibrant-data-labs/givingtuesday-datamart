"""Does the matcher's scorer give what production holds?

The run's scorer changed in December 2026 (``grant_matching.score_blocks``:
compiled similarity, names first, one block at a time). The tests hold it to
the library it replaced on made-up rows; this module holds it to a full
run's output, on that run's rows, and times it. Read-only everywhere: it
writes nothing to the database or to S3.

    # every grant tuple a run reads, from the grants view as it stands
    python -m givingtuesday_datamart.proofs.scorer_parity extract --out DIR

    # the replay, against production's winners and the run's stored chunks
    python -m givingtuesday_datamart.proofs.scorer_parity replay --universe universe.parquet \\
        --production production.parquet --grants DIR/grants.parquet \\
        --prefix grant_matching_checkpoints/... --out DIR --shares 8

``universe.parquet`` and ``production.parquet`` are the files
``foreign_name_only``'s extract writes. Without ``--grants`` the replay covers
the tuples production matched: it finds a match lost or moved. With it, a
tuple production does not hold must stay unmatched, so it finds a match added
too. With ``--prefix`` every pair the chunks hold is compared as well, by its
universe row and its four scores. Not by its grant tuple: a chunk names that
by its position in the database's sort order, which another machine's
collation does not give, and the sort itself is too much for the shared
instance (2026-12-16: 2 GB of temporary files in 30 seconds, stopped by the
watchdog). So the extract only streams the rows, and the grouping is done
here.

Exits 1 on a difference. ``--shares N`` scores the tuples in N parts, for a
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
import botocore.config
import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from sqlalchemy import text

from givingtuesday_datamart import grant_matching as gm
from givingtuesday_datamart._internal.db import get_session
from givingtuesday_datamart._internal.logger import logger
from givingtuesday_datamart.ingestion import datamart_config

GRANTS = "grants.parquet"
# Production's column, and the same thing from a replay's matches.
COMPARED = {"production_ein": "ein", "production_tier": "tier", "production_source": "source", "production_name": "name"}
# The chunks hold the library's floats, RapidFuzz's differ in the last bit:
# scores compare as integers of this many parts.
PARTS = 10 ** 9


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


# --- The grant tuples -------------------------------------------------------------


def distinct(parts, every: int = 10) -> pd.DataFrame:
    """The distinct rows of a stream of frames, held down as it goes."""
    held: list[pd.DataFrame] = []
    for number, part in enumerate(parts, 1):
        held.append(part.drop_duplicates())
        if number % every == 0:
            held = [pd.concat(held, ignore_index=True).drop_duplicates()]
            logger.info("%d parts read, %s distinct tuples", number, f"{len(held[0]):,}")
    return pd.concat(held, ignore_index=True).drop_duplicates(ignore_index=True)


def as_the_view_filters(tuples: pd.DataFrame) -> pd.DataFrame:
    """``privategrants_unique_names_view``'s two filters on the name."""
    named = (tuples["name1_key"].str.strip(" ") != "") | (tuples["name2_key"].str.strip(" ") != "")
    tuples = tuples[named]
    return tuples[~gm.placeholder_names(tuples)].reset_index(drop=True)


def extract(out: Path) -> None:
    """Freeze the grant tuples of a run, over the views as they stand: no
    view is recreated and no correction loaded, so the rows are the last
    run's as long as no source has been loaded since. The instance streams
    the rows; the distinct ones are found here."""
    out.mkdir(parents=True, exist_ok=True)
    with get_session(config=datamart_config()) as session:
        connection = session.connection()
        connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        for setting in ("work_mem = '16MB'", "max_parallel_workers_per_gather = 0", "statement_timeout = '60min'",
                        "lock_timeout = '5s'", "temp_file_limit = '4GB'", "application_name = 'scorer_parity'"):
            connection.execute(text("SET LOCAL " + setting))
        tuples = distinct(pd.read_sql_query(
            text(f"SELECT {', '.join(gm._KEYS)} FROM public.privategrants_w_column_keys_view WHERE taxyear::int >= 2015"),
            connection.execution_options(stream_results=True), chunksize=200_000))
    tuples = as_the_view_filters(tuples)
    tuples.to_parquet(out / GRANTS, index=False)
    logger.info("Frozen %s: %s rows", GRANTS, f"{len(tuples):,}")


# --- The winners ------------------------------------------------------------------


def eligible_before(grants: pd.DataFrame) -> pd.Series:
    """The name-only tier's tuples in the run of 2026-10-30: no state and no
    zip. The rule was widened after it (PR #89), and this proof is of the
    scorer, not of that."""
    return (grants["addressstate_key"].str.strip() == "") & (grants["addresszip_key"].str.strip() == "")


def replayed(universe: pd.DataFrame, grants: pd.DataFrame, matches: pd.DataFrame) -> pd.DataFrame:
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


# --- The pairs --------------------------------------------------------------------


def pair_keys(scored: pd.DataFrame) -> np.ndarray:
    """One row per pair, which does not name its grant tuple: the universe
    row with the zip and state scores, the name score, the address score."""
    row = (scored[gm.INDEX_COLS[0]].to_numpy(np.int64) * 4 + scored["zip_score"].to_numpy(np.int64) * 2
           + scored["state_score"].to_numpy(np.int64))
    return np.column_stack([row] + [np.rint(scored[column].fillna(-1).to_numpy() * PARTS).astype(np.int64)
                                    for column in ("name_score", "addr_score")])


def pairs_apart(stored: np.ndarray, scored: np.ndarray) -> int:
    """How many rows of two sets of ``pair_keys`` are not in the other, each
    counted as often as it occurs."""
    def ordered(keys):
        return keys[np.lexsort(keys.T[::-1])]

    stored, scored = ordered(stored), ordered(scored)
    if len(stored) == len(scored) and (stored == scored).all():
        return 0
    rows, which = np.unique(np.concatenate([stored, scored]), axis=0, return_inverse=True)
    sides = np.repeat([1, -1], [len(stored), len(scored)])
    return int(np.abs(np.bincount(which.ravel(), sides, minlength=len(rows))).sum())


def stored_chunks(bucket: str, prefix: str, threads: int = 16) -> np.ndarray:
    """The ``pair_keys`` of every pair a run's chunks hold that passes the
    final rules."""
    s3 = boto3.client("s3", config=botocore.config.Config(max_pool_connections=threads))
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix.rstrip("/") + "/chunk_")
    names = sorted(item["Key"] for page in pages for item in page.get("Contents", ()))
    if not names:
        raise LookupError(f"no chunk under s3://{bucket}/{prefix}")
    logger.info("Reading %s chunks", f"{len(names):,}")

    def read(name: str) -> np.ndarray:
        body = s3.get_object(Bucket=bucket, Key=name)["Body"].read()
        return pair_keys(gm.filter_match_rules(pq.read_table(io.BytesIO(body)).to_pandas(), **gm.FINAL_FILTER_RULES))

    with cf.ThreadPoolExecutor(max_workers=threads) as pool:
        return np.concatenate(list(pool.map(read, names)))


# --- The replay -------------------------------------------------------------------


def replay(universe_path: Path, production_path: Path, out: Path, grants_path: Path | None = None,
           bucket: str = "givingtuesday-datamart", prefix: str | None = None, workers: int = 1, shares: int = 1) -> int:
    clock = Clock()
    universe = clock("read", pd.read_parquet, universe_path)
    tuples = clock("read", pd.read_parquet, production_path)
    matched = len(tuples)
    if grants_path is not None:
        tuples = pd.read_parquet(grants_path).merge(tuples, on=gm._KEYS, how="outer", validate="one_to_one",
                                                    indicator="held")
        lacking = int((tuples["held"] == "right_only").sum())
        if lacking:
            raise ValueError(f"production holds {lacking:,} tuples the extract lacks: not the rows of that run")
        tuples = tuples.drop(columns="held").fillna("")
    n_universe, n_tuples = len(universe), len(tuples)
    clock("clean", gm.prepare, universe)
    differences, keys, pairs, winners = [], [], 0, 0
    for share in range(shares):
        grants = tuples.iloc[share::shares].reset_index(drop=True)
        clock("clean", gm.prepare, grants)
        scored = clock("score", gm.score_blocks, universe, grants, gm.FINAL_FILTER_RULES, workers=workers)
        pairs += len(scored)
        if prefix:
            keys.append(pair_keys(scored))
        matches = clock("rank", gm.all_matches, scored, universe, grants, eligible=eligible_before(grants))
        winners += len(matches)
        differences.append(winner_differences(grants, replayed(universe, grants, matches)))
        del scored, matches, grants
    found = pd.concat(differences, ignore_index=True)
    summary = {"universe_rows": n_universe, "grant_tuples": n_tuples, "matched_in_production": matched,
               "matched_in_replay": winners, "pairs_kept": pairs, "workers": workers, "shares": shares,
               "different": len(found), "different_ein": int((found["production_ein"] != found["ein"]).sum()),
               "added": int(((found["production_ein"] == "") & (found["ein"] != "")).sum())}
    if prefix:
        del universe, tuples
        stored = clock("chunks", stored_chunks, bucket, prefix)
        summary.update(prefix=prefix, pairs_stored=len(stored),
                       pairs_apart=clock("compare", pairs_apart, stored, np.concatenate(keys)))
    summary.update(seconds=clock.seconds, peak_memory_gb=peak_memory_gb())

    out.mkdir(parents=True, exist_ok=True)
    found.head(10_000).to_csv(out / "replay_differences.csv", index=False)
    (out / "replay.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    apart = summary.get("pairs_apart", 0)
    same = found.empty and not apart
    print("PARITY: PASS" if same else f"PARITY: {len(found):,} tuples and {apart:,} pairs differ")
    return 0 if same else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    frozen = commands.add_parser("extract")
    frozen.add_argument("--out", type=Path, required=True)
    run = commands.add_parser("replay")
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--universe", type=Path, required=True)
    run.add_argument("--production", type=Path, required=True)
    run.add_argument("--grants", type=Path)
    run.add_argument("--bucket", default="givingtuesday-datamart")
    run.add_argument("--prefix")
    run.add_argument("--workers", type=int, default=1)
    run.add_argument("--shares", type=int, default=1)
    args = parser.parse_args(argv)
    if args.command == "extract":
        extract(args.out)
        return 0
    if args.prefix and not args.grants:
        parser.error("--prefix needs --grants: the chunks hold every tuple's pairs")
    return replay(args.universe, args.production, args.out, args.grants, args.bucket, args.prefix,
                  args.workers, args.shares)


if __name__ == "__main__":
    sys.exit(main())
