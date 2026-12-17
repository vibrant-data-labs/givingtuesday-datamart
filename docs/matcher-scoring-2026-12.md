# The matcher's scorer: RapidFuzz, names first

*December 2026. Why a full matching run spent most of its time comparing
text, what replaced the old scorer, and the proof that the matches are the
same.*

## The problem

On 2026-10-30 the matcher took 3 h 51 min on an r6i.8xlarge and the
corrections preflight before it 2 h 49 min (the log of
[data-refresh-concordance-2026-10.md](data-refresh-concordance-2026-10.md)).
Of the matcher's time, 48 minutes went to listing and sorting 2.3 billion
candidate pairs and 108 to scoring them on twelve workers. Three causes:

- `recordlinkage` scores a pair by calling a Python function for its name
  and another for its address: about 31,000 pairs a second per worker.
- The address was scored for every pair. No final rule accepts a pair whose
  names score under 0.70, and about 2 in 100 of a sample's pairs reach that.
- The checkpoints were keyed on row positions, so any change of the inputs
  discarded them all. The run of 10-30 had 0.5% more pairs than the one of
  10-28 and reused none of its 45,855 chunks.

The preflight scored 369 million pairs the same way, on one core.

## What changed

`grant_matching.score_blocks` goes through the zips one at a time. It
compares each zip's distinct names with RapidFuzz's compiled Jaro-Winkler,
drops what cannot reach the rules' floor, adds the pairs with the same
cleaned name from any zip, and compares addresses (Levenshtein) only for
what is left. The measures, the thresholds, the guards and the ranking are
unchanged. The preflight uses the same function.

One file of scored pairs replaces the chunks. Its name is a hash of the rows,
the rules, the scoring functions' source and RapidFuzz's version, so a restart
after a failed write finds it and a changed input or scorer cannot. A file
that cannot be read is scored again. The build's
`source_runs -> 'matcher_scores'` says which build scored the pairs it ranked.

**Two traps.** RapidFuzz scores two empty strings 1, where the old code gave
0. Taken as it comes, a grant with no address would have matched a filer
with none on the name alone, whatever the states. `_similarity` puts the 0
back, and a test holds it. And its score cutoff is not exact: set 1e-9 under a
floor of 0.60, 0.80 or 0.85, it drops the pairs that score just that. At the
0.70 of the rules it loses none, so no run was touched. The cutoff is now 1e-6
under the floor, which keeps them at every floor tested (0.55 to 0.95).

**One known difference.** The two libraries count an accent typed as a
separate combining mark differently. Ordinary accented letters score the
same. No pair of the run below differs for it.

## The proof

`python -m givingtuesday_datamart.proofs.scorer_parity`, read-only.

| check | rows | result |
|---|---|---|
| Winners, against production's output of 2026-10-30 | all 4,094,226 grant tuples, the whole universe (3,356,738 rows) | 0 differences in EIN, tier, arm or filer name: the 2,594,841 matched tuples match the same, the other 1,499,385 stay unmatched |
| Pairs and scores, against the run's 46,086 stored chunks | all 27,696,287 pairs the final rules accept | 0 differences, to nine decimals |
| Pairs, against the same rules written in DuckDB | 32.9 million candidate pairs, MA and NY | the same 218,205 pairs |
| Pairs, scores and winners, against `recordlinkage` | made-up rows with empty addresses, names that clean to nothing, missing states | the same (`tests/test_score_blocks.py`) |

The stored pairs compare by universe row and scores, not by grant tuple: a
chunk names its tuple by position in the database's sort order. The replay
uses the name-only rule of that run, not the wider one merged after it
(PR #89), so a difference could only come from the scorer. The next run will
differ from October's by that rule.

Reading the tuples took 7 minutes on the db.t4g.medium by day: the instance
streams the rows and the proof finds the distinct ones. A first attempt that
grouped and sorted them in the database wrote 2 GB of temporary files in 30
seconds and raised its swap by 0.7 GB; the watchdog stopped it.

## Timings

On the t3.xlarge (4 vCPUs, 16 GB), one worker, every tuple of a full run, in
seconds:

| phase | new scorer | and new cleaning |
|---|---|---|
| clean names and addresses | 1,322 | 277 |
| find and score the pairs | 447 | 383 |
| rank | 269 | 208 |

Only the first line changed between the two runs. The other two fell because
the box was idle for the second and was not for the first.

In October finding and scoring the pairs took 156 minutes, the scoring on
twelve workers of an r6i.8xlarge. Now it takes about 7 on one of a machine an
eighth of the size.

**Memory.** The replay ran in eight parts of the tuples and peaked at 5.4 GB.
The matcher itself does not split its tuples. A replay of 2.6 million tuples
in one part had passed 9.2 GB when the box, shared with other jobs, ran out,
so a full run does not fit beside other work on 16 GB. I have not measured
what it needs alone.

**Cleaning.** `create_clean_address` tried one pattern of 420 abbreviations at
every position of every address. Each abbreviation is a single word, so
`clean_address` looks each word up once. The second replay above is the
proof: the same 0 differences in winners and in all 27,696,287 pairs' address
scores. `tests/test_address_cleaning.py` holds it to the old pattern on
20,000 made-up addresses.

**What is slow now.** The database phases: the rebuild of the `_current`
relations (37 minutes in October) and the write (24).

**Not run yet.** The matcher and the preflight, end to end, on this code.
