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

One file of scored pairs replaces the chunks. Its name is a hash of the rows
and the rules, so a restart after a failed write finds it and a changed
input cannot.

**One trap.** RapidFuzz scores two empty strings 1, where the old code gave
0. Taken as it comes, a grant with no address would have matched a filer
with none on the name alone, whatever the states. `_similarity` puts the 0
back, and a test holds it.

**One known difference.** The two libraries count an accent typed as a
separate combining mark differently. Ordinary accented letters score the
same. No winner below moved for it.

## The proof

`python -m givingtuesday_datamart.proofs.scorer_parity`, read-only.

| check | rows | result |
|---|---|---|
| Winners, against production's output of 2026-10-30 | all 2,594,841 matched tuples, the whole universe (3,356,738 rows) | 0 differences in EIN, tier, arm or filer name |
| Pairs and scores, against the old scorer | 1.5 million real pairs, MA and NY | the same pairs; scores equal to the last bit of a float |
| Pairs, against the same rules written in DuckDB | 32.9 million pairs, MA and NY | the same 218,205 pairs |
| Pairs, scores and winners, against `recordlinkage` | made-up rows with empty addresses, names that clean to nothing, missing states | the same (`tests/test_score_blocks.py`) |

The first check covers the tuples October matched. It would show a match
lost or moved, not a match added to one of the 1.5 million tuples that had
none. `scorer_parity chunks` closes that gap: it compares every pair with
the 46,086 chunks of 10-30, still in S3. **It has not been run.** It needs the
grants view read in full, which sorts 18 million rows on the shared
instance, so it waits for a night window.

## Timings

On the t3.xlarge (4 vCPUs, 16 GB), one worker, with other jobs holding
about three of the cores, the winners check took:

| phase | seconds |
|---|---|
| clean names and addresses | 1,013 |
| score | 344 |
| rank | 253 |

That is 5.7 minutes for 63% of a run's tuples, pairs found and scored. In
October the same two steps took 156 minutes for all of them, the scoring on
twelve workers of a faster machine.

**Memory.** The check ran in eight parts of the tuples and peaked at 4.7 GB.
In one part it had passed 9.2 GB when the box, shared with other jobs, ran
out. So a full run does not fit beside other work on 16 GB. I have not
measured what it needs alone.

**What is slow now.** Cleaning. `create_clean_address` runs a pattern of a few
hundred abbreviations once per row, on one core, and is the next thing to
fix. After it come the database phases: the rebuild of the `_current`
relations (37 minutes) and the write (24).
