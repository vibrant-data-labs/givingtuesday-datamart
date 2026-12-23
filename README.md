# Giving Tuesday Datamart

A data backbone for IRS Form 990 / 990-PF filings. It pulls Giving Tuesday's
public Datamart CSVs from S3 and the IRS Exempt Organizations Business
Master File from irs.gov, lands them in PostgreSQL with full lineage,
materializes canonical entity tables and a Postgres full-text-search surface
on top, runs grant-recipient matching, and exposes a read-only Python
client. A Next.js explorer (`peerlo`) sits in [`frontend/`](frontend/).

```
S3 (Giving Tuesday public bucket)      irs.gov (EO Business Master File)
        │                                        │
        ▼                                        ▼
   Staging tables          ── public.basic_fields, public.mission_statements, ..., public.eo_bmf
   (all-TEXT, lineage-stamped)
        │
        ▼
   Canonical tables        ── public.nonprofit_canonical, public.nonprofit_text (FTS), ...
   (typed, one row per real entity)
        │
        ▼
   Matched grants          ── public.unioned_grants
   (private-grants ↔ recipient EIN, plus Schedule I; grant inputs read
    through filing-version-deduped *_current relations, issue #33)
        │
        ▼
   GtDatamartClient        ── read-only Python client, used by the frontend
                              and by any downstream consumer
```

## What's in `gt_datamart`

A dedicated Postgres database, broken into four layers:

- **Staging** (`public.*`) — direct ingest of the source CSVs. One
  table per source (e.g. `basic_fields`, `mission_statements`, `programs`,
  `schedule_o`, `grants_to_domestic_organizations`, `privategrants`,
  `basic_fields_pf` from Giving Tuesday; `eo_bmf` from the IRS: every
  currently recognized exempt org, one row per EIN, with the 501(c)
  subsection, foundation code and NTEE code that no 990 carries — see
  [`docs/bmf-assessment.md`](docs/bmf-assessment.md)). Every column is
  `TEXT` so zero-padded EINs (`012345678`), ZIPs (`01234`), and phones
  round-trip intact; cast at query time (`SUM(totrevcuryea::bigint)`).
  Every row carries four lineage columns: `_source_version`,
  `_source_url`, `_ingested_at`, `_ingest_run_id`.
- **Canonical** (`public.*`) — typed materializations rebuilt from
  staging. One row per real entity (`nonprofit_canonical`,
  `funder_canonical`, optionally `person_canonical`); a per-EIN narrative
  built from the latest filing only with two GIN-indexed `tsvector`
  columns for full-text search (`nonprofit_text` — `text_tsv_compact`
  for stemmed/relevance-ranked matching, `text_tsv_compact_simple` for
  exact-term matching); a filtered Schedule O Part III narrative table
  (`schedule_o_part_iii`, printed lines rejoined into whole notes).
- **Matched grants** — `unioned_grants` is the consumer-facing grants
  table: 990-PF grants joined to their matched recipient EINs (via
  `grant_matching.py`) UNION'd with Schedule I grants. Indexed on both
  granter and grantee EIN.
- **Lineage** (`datamart_meta.*`) — `ingest_runs` records every staging
  ingest; `canonical_builds` records every canonical rebuild together
  with the `ingest_run_id` of every staging input it read.

## Setup

### 1. Install

The package is pip-installable. Two profiles:

```bash
# Read-only client only — for downstream consumers (notebooks, app
# backends). Dependency-light: just sqlalchemy + psycopg2-binary.
pip install -e .

# Full pipeline — ingestion, canonical build, grant matching.
# Pulls boto3, polars, rapidfuzz, pyarrow, etc. The tests also want the
# `reference` extra (recordlinkage, which the matcher's scorer is held to).
pip install -e '.[ingest]'
```

Requires Python ≥ 3.10.

### 2. Postgres

You need an empty Postgres database called `gt_datamart`. The pipeline
deliberately does not create databases for you — having a human do this
once means a typo in config can never silently provision a new database.

```bash
createdb gt_datamart
# or:
psql -h <host> -U <user> -d postgres -c "CREATE DATABASE gt_datamart;"
```

Configure connection details in either:

- A `config.ini` file with a `[postgres]` section pointing at your host —
  used by the ingest pipeline. Path resolved via
  `GT_DATAMART_CONFIG_PATH` (or legacy `VDL_GLOBAL_CONFIG_PATH`), falling
  back to `./config.ini`.

  When the datamart lives on a server other than the `[postgres]` host, add
  an optional `[postgres_datamart]` section naming it. Its keys override the
  same keys of `[postgres]`, what it leaves out is inherited, and the
  database is always `gt_datamart`. Without the section nothing changes.

  ```ini
  [postgres_datamart]
  host = <the datamart server>
  ```

  Every pipeline connection goes through `ingestion.datamart_config()`, so
  this section is the one place the datamart's host is set.
- Or the `GT_DATAMART_PG_*` environment variables, used by the
  read-only client. See [Read-only Python client](#read-only-python-client).

The ingest path uses `config.ini`; the read-only client uses the
environment variables. They are independent — set whichever you need.

### 3. Source data

Giving Tuesday's source CSVs live in the public-read S3 bucket
`gt990datalake-analytics-and-datamarts` (no AWS credentials required).
The pipeline lists the bucket and picks the newest matching file for
each registered source automatically. The IRS Business Master File is six
plain CSVs under `https://www.irs.gov/pub/irs-soi/` (`eo1`–`eo4`, `eo_xx`,
`eo_pr`, about 340 MB together), republished in place roughly monthly; the
pipeline versions them by the server's `Last-Modified`.

## Usage

All commands run as Python modules. Output is plain text tables, easy to
pipe or eyeball.

### Inspect

```bash
# What's in S3 right now? (no DB connection)
python -m givingtuesday_datamart.sources status

# What's loaded into gt_datamart, at what version, how long ago?
python -m givingtuesday_datamart.sources loaded
```

`status` lists each registered source alongside the newest matching file
in S3 — version date, filename, size. `loaded` queries the run-history
table and shows the latest run per source: status (`success` / `failed` /
`skipped` / `never`), version, row count, last-ingested-at, age, and a
count of validation warnings. Failed runs and validation warnings are
re-printed below the table so they don't disappear into JSONB.

### Refresh staging

```bash
# Refresh every default source. Skips a successful (source, version)
# pair — it's already loaded — and reports it as `skipped`.
python -m givingtuesday_datamart.sources refresh

# A single source.
python -m givingtuesday_datamart.sources refresh --source irs_990_missions

# Multiple specific sources.
python -m givingtuesday_datamart.sources refresh \
    --source irs_990_basic_fields \
    --source irs_990_missions

# Bypass the (source, version) idempotency check — drops and recreates
# the staging table from scratch.
python -m givingtuesday_datamart.sources refresh --source irs_990_missions --force

# The IRS Business Master File (six files into public.eo_bmf, ~5 min).
# Its version is the newest server Last-Modified, so a month with no
# republish is a `skipped`.
python -m givingtuesday_datamart.sources refresh --source irs_eo_bmf
```

Refresh streams CSVs straight from the source to Postgres `COPY`, in
batches of 50,000 rows, stamping the four lineage columns inline. A
multi-file source streams its files into the same table in order, each
row's `_source_url` naming its file, and the run's `source_manifest`
records every file's `Last-Modified`, bytes, sha256 and rows. Every
successful ingest runs a small validation pass (see
[Validation](#validation)). A failed run is recorded and does not block
retries — just rerun the same command.

### Build canonical tables

```bash
# Rebuild the canonical layer from current staging.
# DROP + CREATE inside a transaction; idempotent.
python -m givingtuesday_datamart.sources build-canonical
```

Run this after a successful `refresh`. It rebuilds:

- `public.nonprofit_canonical` — one row per EIN. Identity fields
  (name, DBAs, address) and the latest filing's identifiers, picked via
  `DISTINCT ON (filerein)` ordered by tax year desc, tax-period-end
  desc, ingested_at desc as deterministic tiebreaks. Every row is joined
  to the IRS Business Master File (`public.eo_bmf`) for `irs_name`,
  `irs_sort_name`, `subsection`, `classification`, `foundation_code`,
  `ntee_cd`, `group_exemption`, `ruling_year`, `filing_req_cd`,
  `bmf_status`, `bmf_tax_period`, the three `bmf_*_amt` amounts and an
  `in_bmf` flag (false for the ~140K revoked or terminated orgs, which
  stay because they hold historical grants). The 990 name is never
  replaced by the BMF's: for group-exemption subordinates the BMF name is
  the parent's. Orgs the BMF knows but no 990 does (990-N filers,
  churches: about 1.19M) are added as rows with the BMF name and
  `name_source = 'BMF'`; `name_source` is `990`, `990-EZ` or `BMF`.
- `public.nonprofit_text` — one row per EIN, built from the **latest
  taxyear only** across five source fields (mission statement, Part III
  program activities 1/2/3, Schedule O Part III narrative). `DENSE_RANK`
  over `(ein ORDER BY taxyear DESC NULLS LAST)` picks the latest year's
  rows; plain `DISTINCT` collapses byte-identical snippets within that
  filing (e.g. mission pasted verbatim into Schedule O). The deduped
  snippets are concatenated into `unique_text_compact` (the display
  surface) and feed two GIN-indexed `tsvector` columns: `text_tsv_compact`
  (`english` config: Snowball stemming + stopword removal, for
  relevance-ranked search) and `text_tsv_compact_simple` (`simple`
  config: lowercase + tokenize, for exact-term search). Trade-off:
  tokens that appeared only in older filings (e.g. a renamed program)
  are not in the FTS index. A per-EIN `n_snippets` column exposes the
  count of distinct snippets for monitoring.
- `public.funder_canonical` — analogous to `nonprofit_canonical` but
  built from the 990-PF universe, with the same BMF columns; the ~13K
  private foundations the BMF lists with a 990-PF requirement but no
  filing in our data are added with `name_source = 'BMF'`.
- `public.schedule_o_part_iii` — Schedule O rows filtered to Form
  990 / 990-EZ Part III continuation narratives only, via a
  case-insensitive regex on `sidfalrdesc`: "Part III" / "Part 3" /
  "Pt III" (also typed "Part 111" or "Part Three"), with or without "990",
  unless the label names another schedule ("Schedule A, Part III", "SCH A
  PART III") or another form ("FORM 990T PART III", "FORM 1023 PART III").
  The build logs how many Part III-looking notes it rejected and their most
  common labels.
  Where a filer's software stored one printed line per row, the lines are
  rejoined into one note; `lines_joined` says how many `schedule_o` rows a
  note holds (1 = as filed), and a joined note carries its first row's
  lineage. The order comes from `irs_extract.schedule_o.group_ordinal` for
  the filings our IRS patch loaded, and otherwise from physical row order,
  which Postgres does not guarantee: there only rows stored one after
  the other, or over a page break, are joined.

The build records itself in `datamart_meta.canonical_builds` together
with the `ingest_run_id` of every staging input — so a downstream
consumer can always answer "which source versions is this canonical
table derived from?".

### Officers tables (opt-in)

Two staging tables — `irs_990_officers` and `irs_990pf_officers` — are
flagged `skip_default_refresh=True` because the underlying CSVs are
large (~18 GB hot for the 990 side). They are not part of the default
`refresh` and the canonical layer that depends on them
(`person_canonical`, `org_person_role`) is built only when explicitly
requested:

```bash
# Explicit ingest:
python -m givingtuesday_datamart.sources refresh --source irs_990_officers
python -m givingtuesday_datamart.sources refresh --source irs_990pf_officers

# Then build the people canonical tables:
python -m givingtuesday_datamart.sources build-canonical --with-people
```

To make officers part of the default refresh, flip
`skip_default_refresh=False` for those entries in
[`registry.py`](givingtuesday_datamart/sources/registry.py).

### Match grants

```bash
# Match private-foundation grants to recipient EINs and rebuild
# public.unioned_grants. One process scores a full run in minutes; --workers N
# adds more, each with its own copy of much of the text (see Memory below).
python -m givingtuesday_datamart.grant_matching

# Test mode: cap input row counts. The output tables are still rebuilt.
python -m givingtuesday_datamart.grant_matching --limit 10000

# Score again, ignoring the scored pairs an earlier run on the same rows saved.
python -m givingtuesday_datamart.grant_matching --no-resume
```

Uses [RapidFuzz](https://rapidfuzz.github.io/RapidFuzz/) to compare
private-grant recipient names + addresses against the filer universe
(990 filers ∪ 990-PF filers ∪ the IRS Business Master File's names ∪ the
corrections registry —
[`data/corrections/org_identities.csv`](data/corrections/org_identities.csv)).
The BMF arm (`eo_bmf_unique_names_view`) contributes the IRS name of
record and, where set, the SORT_NAME line as separate alias rows at the
BMF address, keyed by EIN: it is what makes 990-N filers and churches
matchable at all, and it carries the IRS's spelling of every other org's
name. Lines that carry a host rather than the org are left out: a
SORT_NAME naming a trustee or a bank, a SORT_NAME that is a government or
public-institution name (a chapter's campus), and a government-named NAME
on a group subordinate's or a non-charity's record (a 4-H club filed
under its university's group exemption, a staff union named after the
university). Every matched row records which arm supplied the winning identity
in `match_source` (`basic_fields` / `basic_fields_pf` / `eo_bmf` /
`correction`), the filer name it matched (`match_name`) and the winning
pair's two scores (`match_name_score`, `match_addr_score`). Between the
final filter tiers and winner resolution a precision guard refuses the
non-exact wins the universe cannot hold: a grant row naming a government
or public institution ("city of", "county of", "university of" ...) may
match below an exact name only when the filer row says nothing the grant
row does not, so "university of utah" no longer resolves to the
University of Utah Asia Campus
([docs/matching-precision-guards.md](docs/matching-precision-guards.md)).
At the start of every run it reloads the corrections CSV,
rebuilds all six filing-version-deduped `_current` relations
([`current_grants.py`](givingtuesday_datamart/current_grants.py), issues
#33 and #34), and recreates the matching views — no separate step needed.

**Scoring.** A grant tuple is compared with the filer rows of its zip and,
anywhere, of its own cleaned name: 2.3 billion pairs in October 2026. No
rule accepts a pair whose names score under 0.70, so each zip's distinct
names are compared first, in compiled code, and addresses only for the
pairs that pass (`score_blocks`). The pairs are never listed. The measures
are the ones of every earlier run (Jaro-Winkler on the name, Levenshtein on
the address); the proof and the timings are in
[docs/matcher-scoring-2026-12.md](docs/matcher-scoring-2026-12.md).

**Restarts.** The pairs the final rules accept are saved as one file,
`s3://givingtuesday-datamart/grant_matching_scores/<fingerprint>.parquet`,
when all are scored. The fingerprint is a hash of the rows compared, in
order, the rules, the scoring code and RapidFuzz's version, so a run on the
same rows takes the file and goes straight to the ranking, and any change of
those scores afresh. A file that cannot be read is scored again. The build's
`source_runs -> 'matcher_scores'` names the fingerprint and the build that
scored it. Rerun with `--skip-rebuild` after a failed write phase.
`MATCHING_INPUT_SHAPE_VERSION` in `grant_matching.py` is still bumped by
hand when the dedup rules or the view definitions change: it is in the
stamp `--skip-rebuild` reads.

**Memory:** a full run's peak is not measured yet. In December 2026 a replay of
2.6 million of the 4.1 million tuples in one part passed 9.2 GB when a 16 GB
host shared with other jobs ran out, so do not run it beside other work on
16 GB. Take a host with room to spare, keep `--workers` low, and watch the
first run.

**Storage:** two phases of the run dip the shared instance's free
storage and give it back: the rebuild of the six `_current` relations
and the write of the two output tables. Postgres frees a dropped table's
files only when the transaction that dropped it commits, so a phase
holds the old and the new copy of whatever it rebuilds until it commits.
The rebuild commits one relation at a time (since October 2026; one
transaction for all six, held to the end of the reads, dipped 27 GB on
2026-10-30, the six copies being about 26 GB with their indexes), so its
dip is one relation's new copy with its indexes plus the sort spill of
that build, and which phase is the deeper depends on the class the
database instance runs as:

- On the enlarged class with the larger memory budget (`work_mem` 1 GB;
  the 2026-10-30 figures): the rebuild dips about 13 GB
  (`privategrants_current` is 11.4 GB, its spill a gigabyte or two) and
  the write phase about 26 GB, the deeper of the two. The write phase is
  one transaction by design, so a failure leaves both output tables as
  the last run left them; `--commit-between-outputs` commits
  `privategrants_w_recipients` in a transaction of its own before
  `unioned_grants` is rebuilt, roughly 9 GB less at the deepest point, at
  the cost of that guarantee: a failure in the second transaction leaves
  the two tables from different runs, the build row failed with the new
  table's count, until the matcher is rerun with `--skip-rebuild`. From
  the 59 GB free in October 2026, a floor of 30 GB or lower, or the
  watchdog's default 35 GB with the flag.
- On the medium class at the builder's defaults (`work_mem` 64 MB): the
  sorts of the `privategrants_current` build spill some 20 GB more, and
  that one build dipped 32 GB on 2026-10-27, deeper than the write phase
  and untouched by the flag. From 59 GB free, a floor of 25 GB or lower;
  a full run does not pass the default floor there.

Set the watchdog's floor
([`watchdog.py`](givingtuesday_datamart/watchdog.py), `--min-free-gb`,
35 GB by default) under the deeper phase's dip from the free storage the
run starts with. Two smaller things hold either way: the last run's join
table (`pf_grant_matching_temp_table`, under a gigabyte) is dropped in a
transaction of its own before the write phase, so its old copy is not
held through it, and the views over `privategrants_current` are
recreated in the transaction that rebuilds it, so no session sees them
gone. The refresh, the own-extract patch and the canonical build rebuild
the three basic-fields relations (about 8 GB of the 26) the same way,
one transaction each. The canonical build's own tables still build in
one transaction, so a failure leaves the canonical layer as it was: on
2026-10-27 that transaction took free storage from 69.8 to 56.3 GB during
`nonprofit_text`, while its four parallel workers spilled to temp files
at the server's default 4 MB `work_mem`, and gave it back at its commit,
a 13.5 GB dip. The identity builds now run at the builder's memory budget
(no parallel workers); that dip has not been measured since.

**Stamps:** every staging table an ingest completes, and every `_current`
relation, carries a stamp: a JSON table comment written in the
transaction that writes the table. A staging table's names the ingest run
and the own-extract patch run its rows come from; a relation's names its
inputs' stamps and a hash of its rules
([docs/current-relations-stamp.md](docs/current-relations-stamp.md)).
`python -m givingtuesday_datamart.current_grants --check` prints each
relation's state from the comments alone: current, stale, or blocked by an
input whose load is running, failed or was interrupted. Tables loaded and
relations built before the stamps carry none; `--adopt` stamps them once,
by night (`--verify` reads every row of a staging table instead of a
sample of its pages). Nothing is decided from the stamps yet: the
canonical build and the matcher move to them next.

### Trace a filing back to the IRS

```bash
# bare object id, GT data lake url, or the frontend proxy link all work
python -m givingtuesday_datamart.irs_source 202533119349102158

# save both; --cache avoids re-downloading index_<year>.csv on the next lookup
python -m givingtuesday_datamart.irs_source 202533119349102158 \
    --xml f.xml --pdf f.pdf --cache ~/.cache/irs_index
```

Turns the `url` a grant row cites into the IRS's public PDF image and the
filing XML — for defending a finding with the primary document, as in the
placeholder cases in
[docs/missing_grants_capture_analysis.md](docs/missing_grants_capture_analysis.md)
and the amended filings in
[docs/gt-duplication-report.md](docs/gt-duplication-report.md).

Stdlib only, no database. The PDF comes from TEOS, which keys on
(EIN, tax period, return type) — coarser than a filing, since an original and
its amendment share a tax period. Where the IRS index carries a `RETURN_ID`
that resolves to exactly one image; where it doesn't, every image for the
period is listed and `--pdf` waits for `--image N` rather than guessing.
Images are the whole return, so they run large for big filers (Fidelity's
FY2022 990 is 347 MB / 32,829 pages).

The XML is fetched from GT's mirror, which has been verified byte-identical
to the IRS original by SHA-256 across filings from 43 KB to 51 MB. Pulling it
from the IRS instead would mean cracking open a 250MB+ batch ZIP, and some
batches are Deflate64, which zlib cannot read — not worth carrying for a file
we can prove is the same. The IRS archive URL is printed either way.

### Recommended first run

Refresh smallest-to-largest so that errors surface fast:

```bash
python -m givingtuesday_datamart.sources refresh --source irs_990pf_basic_fields  # ~730 MB
python -m givingtuesday_datamart.sources refresh --source irs_990_missions        # ~1.0 GB
python -m givingtuesday_datamart.sources refresh --source irs_schedule_i_grants   # ~1.9 GB
python -m givingtuesday_datamart.sources refresh --source irs_990_basic_fields    # ~2.1 GB
python -m givingtuesday_datamart.sources refresh --source irs_990_programs        # ~2.2 GB
python -m givingtuesday_datamart.sources refresh --source irs_990pf_grants        # ~4.4 GB
python -m givingtuesday_datamart.sources refresh --source irs_schedule_o          # ~10  GB

python -m givingtuesday_datamart.sources build-canonical
python -m givingtuesday_datamart.grant_matching
```

End-to-end this is a multi-hour job; plan for an overnight run.

### Runbook: routine refresh (every new GT drop)

The order of operations for a recurring refresh, with what each step
gates. Staging → canonical and staging → matching are independent paths;
the regression gate needs matching's output.

```bash
# 1. See what's new in S3 vs what's loaded (optional, read-only).
python -m givingtuesday_datamart.sources status
python -m givingtuesday_datamart.sources loaded

# 2. Refresh staging. Validation (hard-fail + soft-warn) runs per
#    source automatically; already-loaded (source, version) pairs skip.
#    Reloading basic_fields / basic_fields_pf / basic_fields_ez also
#    rebuilds their _current relations (11 to 13 min each on the medium
#    instance class, 2026-10-26), each in a transaction of its own — the
#    client, the frontend and the canonical identity builds read those,
#    so a reload that left them behind would serve the previous drop. A
#    rebuild that fails part-way keeps the relations committed before
#    it; the error names the rest and the `current_grants --only`
#    command that rebuilds them (rerunning the refresh does not: its
#    sources are loaded already). The grants _current relations are NOT
#    rebuilt here; matching owns those.
python -m givingtuesday_datamart.sources refresh

# 3. Verify the refresh before building anything on top: every source
#    'success', row counts sane, warnings inspected.
python -m givingtuesday_datamart.sources loaded

# 4. Rebuild the canonical layer (~10 min). Checks that
#    basic_fields[_pf|_ez]_current match staging before building identity
#    from them, and rebuilds only the ones that don't, each committed
#    before the canonical transaction opens — normally a no-op, since
#    step 2 already did it. That transaction stops if a source was
#    ingested since the build began, so run it after step 2, not beside
#    it. Reads public.eo_bmf for the BMF columns, so refresh irs_eo_bmf
#    first when the IRS has republished.
python -m givingtuesday_datamart.sources build-canonical

# 5. Corrections preflight (~10 min, any machine). Required after any
#    edit to data/corrections/org_identities.csv; cheap insurance after
#    every refresh. Gates the expensive matching run: a FAIL here means
#    a correction row no longer blocks/scores/wins — fix the CSV first.
python -m givingtuesday_datamart.corrections_preflight

# 6. Grant matching — on a host with memory to spare (see Memory note above).
#    Rebuilds the _current dedup relations and matching views itself,
#    then matches and rebuilds privategrants_w_recipients +
#    unioned_grants (ANALYZE + indexes included). Full recompute on new
#    source versions, most of it the database phases since December
#    2026; a restart on identical inputs takes the saved scores.
python -m givingtuesday_datamart.grant_matching

# 7. Regression gate — run before trusting or shipping the new match
#    output. Compares coverage floors, sentinel filers, precision
#    ceilings, the match_source breakdown and the precision guard's own
#    rule against the last accepted baselines. On FAIL, follow
#    docs/matching-regression-runbook.md before touching any threshold.
python -m givingtuesday_datamart.matching_regression_checks
```

Post-run, if the numbers moved for a reason you accept (new data, an
accepted matcher change), update the baselines in
`matching_regression_checks.py` in the same commit as the change.

Two diagnostic tools that don't belong to the sequence but help when a
step surprises you:

- `python -m givingtuesday_datamart.match_explainer <EIN> --row '...'` —
  why a specific grant row did or didn't match a filer, with per-tier
  score margins and a `--try-correction` dry run.
- `python -m givingtuesday_datamart.corrections_scout` — ranked
  candidates for new corrections rows (high-dollar unmatched tuples with
  a plausible identity the matcher can't reach).

The pipeline's own logger ships without handlers; the `sources` and
preflight/regression CLIs configure logging themselves, but
`grant_matching` run as a module is silent at INFO level — wrap it if
you want progress output:

```bash
python -c "
import logging; logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
from givingtuesday_datamart.grant_matching import match_records; match_records()"
```

## Validation

Every successful staging refresh runs a validation pass before the run is
finalized ([`validation.py`](givingtuesday_datamart/validation.py)):

- **Hard-fail** — the run is marked `failed` and rolled back if: the row
  count is zero; lineage columns are missing on any row; or any required
  column has more than 1% NULL.
- **Soft-warn** — the run stays `success`, but warnings are recorded in
  the `validation` JSONB column when: the schema drifts from the prior
  successful run; or row count falls outside [0.8×, 2.0×] of the prior
  successful run.

Warnings show up in the `loaded` command's `warns` column and are
printed below the table.

## Read-only Python client

`GtDatamartClient` is a SQLAlchemy-based read-only client over the
canonical surface. It has no dependency on the heavier `[ingest]` extra
— `pip install -e .` is enough — so downstream consumers don't need to
pull in `boto3`, `polars`, etc. just to query the database.

```python
from givingtuesday_datamart.client import GtDatamartClient

# Connection precedence:
#   1. engine=...         (pre-built SQLAlchemy Engine)
#   2. url="postgresql://..."
#   3. host/port/user/password/database kwargs
#   4. GT_DATAMART_PG_HOST / _PORT / _USER / _PASSWORD / _DATABASE env vars
#      (port and database have sensible defaults)
client = GtDatamartClient()

hits = client.search_nonprofits(["climate", "wildfire"], limit=20)
exact = client.search_nonprofits(["needs based"], search_mode="exact", limit=20)
profile = client.get_nonprofit(ein="123456789")
years = client.get_basic_fields(eins=["123456789"], min_taxyear=2018)
# each BasicFieldsRow carries total_cash_contributions, government_grants
# (990 Part VIII line 1e, None when blank) and total_cash_contributions_no_gov,
# plus grants_to_domestic_orgs (Part IX line 1, None when blank) and
# total_functional_expenses (Part IX line 25), added in client 0.2.2
grants_received = client.get_grants(eins=["123456789"], role="grantee")
grants_made = client.get_grants(eins=["123456789"], role="granter")
funder_profiles = client.get_funder_profiles(["110303001", "23-2888152"])
```

### Bulk funder profiles

Client 0.2.1 adds `get_funder_profiles(eins)`, returning frozen `FunderProfile`
records keyed by normalized EIN. It deduplicates and sorts inputs and queries
at most 1,000 EINs per batch. Malformed identifiers fail before database access.
Unknown identifiers still return a record with null metadata and both
`has_nonprofit_record` and `has_funder_record` false.

Each profile carries `businessname1`, `businessname2`, `dba_name`, website,
city/state/country, latest tax year, optional filing text, canonical/text build
timestamps, presence flags, and `source_ref` provenance. PF canonical names take
precedence; PF DBA is null. Website and filing text come from the nonprofit
surface when present. Regular 990 DBA joins its two nonblank lines. Callers own
application IDs, description formatting, missing-source reports and publication.
Use `dataclasses.asdict()` for plain records; timestamps retain `datetime` values
(use `json.dumps(..., default=str)` when exporting JSON).

### Funder portfolio metrics

`get_funder_portfolio_metrics(eins, recipient_eins=..., min_taxyear=..., max_taxyear=...)`
returns `FunderPortfolioMetrics` in one bulk aggregate query. Source-wide counts
and grant-dollar totals span all available years in `unioned_grants`. Optional
recipient-set metrics use inclusive year bounds without restricting the totals.
Counts deduplicate recipient EINs across years; dollar sums retain every source
payment. Portfolio counts exclude unidentified recipients. Total dollars include every
reported grant amount, including unidentified recipients; those rows and their
amounts are reported separately and cannot contribute to a recipient scope. Missing amounts remain null; unknown funders retain null totals.
Integer dollar amounts preserve source precision. The client owns no LFT-specific
IDs, merged-organization counts, or UI filtering logic.

### `search_nonprofits` — `search_mode` semantics

`search_mode` picks both the indexed `tsvector` and the `tsquery`
constructor used to compile each keyword. Single-word inputs behave
identically across modes; multi-word inputs differ.

| input | mode | tsquery | matches |
|---|---|---|---|
| `"tutoring"` | `stemmed` | `tutor` | tutor / tutored / tutoring / tutors |
| `"tutoring"` | `exact` | `tutoring` | only `tutoring` |
| `"needs based"` | `stemmed` | `need & base` | any doc containing both stems, anywhere |
| `"needs based"` | `exact` | `needs <-> based` | only the adjacent phrase `"needs based"` |
| `"climate change"` | `stemmed` | `climat & chang` | any doc containing both stems, anywhere |
| `"climate change"` | `exact` | `climate <-> change` | only the adjacent phrase `"climate change"` |

- `stemmed` (default) — `text_tsv_compact` + `english` config +
  `plainto_tsquery`. Snowball stemming + stopword removal, tokens
  AND-ed with no positional constraint. Best for relevance-ranked
  discovery — over-restricting to a phrase hurts recall.
- `exact` — `text_tsv_compact_simple` + `simple` config +
  `phraseto_tsquery`. Lowercase + tokenize only, no stemming, no
  stopwords; multi-word inputs match as a phrase (tokens adjacent, in
  order via the `<->` operator). Best for precise term and phrase
  lookups.

Multiple keywords passed in one call are OR-ed together regardless of
mode (e.g. `["climate", "wildfire"]` matches docs containing either).

The methods return frozen dataclasses (`NonprofitHit`, `Nonprofit`,
`BasicFieldsRow`, `Grant`); the client deliberately does not depend on
pandas. Callers that want a DataFrame:

```python
from dataclasses import asdict
import pandas as pd
df = pd.DataFrame.from_records([asdict(h) for h in hits])
```

## Frontend (`peerlo`)

A Next.js explorer that reads `gt_datamart` directly via its own pg pool
([`frontend/src/lib/db.ts`](frontend/src/lib/db.ts)).

- **Search** — Postgres FTS over `nonprofit_text.text_tsv_compact`
  (stemmed/relevance-ranked), with a mode toggle (search by name, by
  narrative, or both).
- **Org profile** — canonical identity, narrative, lineage, multi-year
  basic fields, and server-side paginated grants tables on both sides
  (received and made).
- **`/about`** — explainer page.

Local development:

```bash
cd frontend
cp .env.local.example .env.local   # then fill in PG_HOST / PG_USER / PG_PASSWORD
npm install
npm run dev
```

The frontend reads `PG_HOST` / `PG_PORT` / `PG_DATABASE` / `PG_USER` /
`PG_PASSWORD` from `.env.local`.

## Verifying a refresh

Connect to `gt_datamart` to inspect the lineage and validation tables
directly:

```sql
-- All ingest runs, newest first, with validation JSONB
SELECT run_id, logical_name, source_version, status, row_count,
       finished_at - started_at AS duration, error, validation
FROM datamart_meta.ingest_runs
ORDER BY started_at DESC;

-- Most recent run per source
SELECT DISTINCT ON (logical_name)
    logical_name, source_version, status, row_count, finished_at
FROM datamart_meta.ingest_runs
ORDER BY logical_name, finished_at DESC;

-- Lineage stamped on every row of a staging table
SELECT DISTINCT _source_version, _ingest_run_id
FROM public.mission_statements;

-- Canonical build lineage: which staging runs fed the latest rebuild?
SELECT build_id, started_at, finished_at, source_runs
FROM datamart_meta.canonical_builds
ORDER BY started_at DESC LIMIT 5;
```

## Adding a new source

Edit
[`givingtuesday_datamart/sources/registry.py`](givingtuesday_datamart/sources/registry.py)
and append a new `_spec(...)` entry:

```python
_spec(
    logical_name="irs_new_thing",
    staging_table_name="public.new_thing",
    form_type="990",  # or "990-PF"
    description="Short human-readable description.",
    filename_regex=r"^(\d{4}_\d{2}_\d{2})_All_Years_NewThingPattern\.csv$",
    required_columns=("filerein",),
    indexes=(IndexSpec("ix_new_thing_filerein", ("filerein",)),),
),
```

Two non-obvious requirements:

1. The **first capture group** of `filename_regex` must capture
   `YYYY_MM_DD` so the resolver can pick the newest matching file.
2. `required_columns` are checked by validation; `indexes` are recreated
   by ingestion after every COPY (so they can never drift from
   declaration).

A source that is plain HTTPS files republished in place (no date in the
name) is a `SourceSpec` with `urls=` instead of `s3_bucket` +
`filename_regex`; the IRS BMF entry is the template. Its version is the
newest `Last-Modified` the server reports, so re-running `refresh` after a
republish ingests and otherwise skips. All files land in one table in list
order. If the files repeat a natural key, declare a `DedupeSpec` (which
row to keep per key; file order and physical row break ties) and a
`unique=True` index on it: staging then carries one row per key, the
validation records how many source rows were dropped, and consumers can
join on the key without doubling.

Verify before running `refresh`:

```bash
python -m givingtuesday_datamart.sources status
```

If the new source shows `NOT FOUND`, the regex doesn't match anything in
the bucket — fix it before running `refresh`. Source-CSV filenames are
slightly inconsistent (e.g. `990PFPart7p1Officers.csv` vs
`990PFPart7p1-Officers.csv`); make patterns tolerant (`-?`, character
classes) rather than exact.

## Design notes

- **All-TEXT staging.** Every staging column is `TEXT`. Zero-padded
  identifiers round-trip intact. Consumers cast at query time, or read
  typed columns from the canonical / unioned tables.
- **Streaming ingestion.** No on-disk cache, no pandas in the hot path.
  CSV is parsed via `csv.reader` over an `io.TextIOWrapper(newline="")`
  on a `BufferedReader` wrapping `response.iter_content()`. Quoted
  multi-line fields (mission statements, Schedule O narratives) are
  preserved — a naive `iter_lines` split would mangle them. The bytes
  are counted and SHA-256'd as they pass, so every ingest run records a
  content fingerprint of exactly what it loaded (`source_manifest`).
- **`COPY` in batches of 50,000.** Each batch is stamped with the four
  lineage columns inside the same `COPY` command — no second pass.
- **Indexes are declarative.** `SourceSpec.indexes` is the single source
  of truth; ingestion recreates indexes from the spec after every COPY.
- **Idempotency in the application layer**, not via DB constraints.
  Before creating a run row, we check `datamart_meta.ingest_runs` for an
  existing successful `(logical_name, source_version)`. Easy to reason
  about; easy to override with `--force`.
- **Database isolation.** `gt_datamart` is its own database, separate
  from any other Postgres database that might exist on the same host.
  A bad refresh can never damage unrelated data.

## Troubleshooting

**A `refresh` is reporting `skipped` and you want to actually re-ingest.**
Idempotency working as designed. Pass `--force` to drop the staging
table and re-run.

**`database "gt_datamart" does not exist`.** Run the one-time
`createdb gt_datamart` step in [Setup](#2-postgres).

**A source shows `NOT FOUND` in `status`.** The `filename_regex` in
`registry.py` doesn't match anything in the bucket. Check what's
actually there with `aws s3 ls
s3://gt990datalake-analytics-and-datamarts/EfileDataMarts/ --no-sign-request`,
then loosen the regex (`-?`, `[A-Z_]?`) rather than hard-coding the new
filename.

**A validation warning showed up in `loaded`.** Inspect the JSONB:

```sql
SELECT validation
FROM datamart_meta.ingest_runs
WHERE run_id = '<run_id from loaded output>';
```

The blob lists every check, its status, and a free-form `detail` field.

**`build-canonical` fails complaining about a missing staging table.**
The canonical layer reads from staging; if a source it depends on is
empty (e.g. `programs`, `mission_statements`, `schedule_o`), refresh
that source first.

**`GtDatamartClient` raises "missing connection components".** Either
pass `host` / `user` / `password` to the constructor, or set
`GT_DATAMART_PG_HOST`, `GT_DATAMART_PG_USER`, and `GT_DATAMART_PG_PASSWORD`
in the environment.

## Repo layout

```
givingtuesday_datamart/
  sources/
    spec.py             # SourceSpec / ColumnSpec / IndexSpec dataclasses
    registry.py         # One SourceSpec per ingested table
    resolver.py         # Picks the latest matching file from S3 (boto3 unsigned),
                        # or versions direct HTTPS files by Last-Modified
    __main__.py         # CLI: status, loaded, refresh, build-canonical
  ingestion.py          # ingest_source(); ingest_runs tracking; index rebuild
  write_data_to_sql.py  # Streaming CSV -> COPY (all-TEXT cols, lineage stamping)
  validation.py         # Hard-fail + soft-warn checks run after each refresh
  canonical/
    build.py            # Canonical layer: nonprofit_canonical, nonprofit_text (FTS),
                        # funder_canonical, schedule_o_part_iii, optional people
  client/
    client.py           # GtDatamartClient — read-only, no extra dependencies
    models.py           # Frozen dataclasses returned by the client
  grant_matching.py     # matching pipeline: RapidFuzz scores, rules, ranking;
                        # rebuilds privategrants_w_recipients + unioned_grants
  current_grants.py     # Filing-version dedup: *_current relations over the
                        # grants staging tables (issue #33)
  corrections_preflight.py  # Pre-run gate: every corrections CSV row still
                            # blocks/scores/wins (run after CSV edits)
  corrections_scout.py  # Ranked candidates for new corrections rows
  match_explainer.py    # Why did/didn't a grant row match an EIN (CLI + fns)
  matching_regression_checks.py  # Post-matching gate: coverage floors,
                                 # sentinel filers, precision ceilings
  exploratory/
    bmf_assessment.py   # public.eo_bmf vs gt_datamart: NTEE fill, coverage,
                        # name agreement, matcher gain
    bmf_alias_gain.py   # What the BMF alias arm wins, proved on a slice of
                        # unmatched grant tuples (no full matcher run)
    government_name_guard.py  # What the government-name guard refuses,
                              # measured on the last run's output
data/
  corrections/
    org_identities.csv  # Human-verified identity rows added to the filer
                        # universe (see docs/corrections-plan.md)
frontend/               # Next.js peerlo app (reads gt_datamart via pg pool)
docs/
  backbone-plan.md      # Detailed architecture + decision history
  matching-precision-guards.md  # The government-name guard: rule, measurements,
                                # alternatives weighed, follow-ups
  corrections-plan.md   # Corrections-registry design + curation workflow
  bmf-assessment.md     # What the IRS Business Master File adds (NTEE,
                        # subsection, identity spine) and how to rerun it
pyproject.toml          # pip-installable; [ingest] extra for the heavy path
```

## More

[`docs/backbone-plan.md`](docs/backbone-plan.md) is a deeper architecture
document — the phased roadmap, the trade-offs behind each layer, and
verification criteria. Useful when extending the pipeline beyond what's
covered here.

### Client 0.2.0: organization names and structured granters

Identity results now include `businessname1`, `businessname2`, and `dba_name`
alongside the existing name fields. DBA is the space-joined nonblank DBA lines;
it is null for PF identities and whenever no DBA is available. Search matching
is unchanged. `get_funder_identities(eins)` resolves current identities in bulk,
preferring the PF canonical row when both canonical tables contain the EIN.
Unknown EINs remain in the result with null names; malformed EINs raise an error.

`get_grant_summaries()` now returns `granters` instead of `granter_eins` and
`granter_names`. It resolves all funders in one additional bulk query. Serialize
with `dataclasses.asdict()` to obtain nested plain records:

```python
{
    "ein": "012345678",
    "taxyear": 2024,
    "total_grant_amount": 250000.0,
    "grant_count": 3,
    "granters": [
        {"ein": "987654321", "businessname1": "Example Foundation",
         "businessname2": None, "dba_name": None}
    ],
}
```

The total belongs to the recipient/year summary, not to each listed granter.
Individual grant rows additionally expose `granter_businessname1`,
`granter_businessname2`, and `granter_dba_name`; their existing name fallbacks
remain intact. Update vdl-tools and ed_tracker together before regenerating
GivingTuesday caches. No canonical rebuild is needed. Full data refresh and
publication are separate from installing this client update.
