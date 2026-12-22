"""Before/after of the Schedule O Part III rule and line joining on real rows.

    pytest -m db tests/test_schedule_o_part_iii_db.py -s      # under a minute, prints the counts

Read-only and bounded: one 0.5% block sample of ``public.schedule_o`` and
lookups by EIN in ``irs_extract.schedule_o``. Runs the build's own
statements as CTEs; nothing is created.
"""

from __future__ import annotations

import re

import pytest
from sqlalchemy import text

from givingtuesday_datamart._internal.db import get_session
from givingtuesday_datamart.canonical import build as cb
from givingtuesday_datamart.ingestion import datamart_config

pytestmark = pytest.mark.db

COLUMNS = ["filerein", "url", "taxyear", "sidfalrdesc", "supinfdetexp"]
OLD_FILTER = (r"sidfalrdesc ~* '\m990\M' AND sidfalrdesc ~* '\mpart\s*(iii|3)\M'"
              r" AND sidfalrdesc !~* '\mschedule\s+[a-z]\M'")
SAMPLE = "(SELECT t.ctid, t.* FROM public.schedule_o t TABLESAMPLE SYSTEM (0.5) REPEATABLE (7))"
# The extract's rows as the patch writes them, their physical order reversed:
# only the ordinal can put them right. One block per filing keeps them unique.
EXTRACT = """(SELECT ('(' || DENSE_RANK() OVER (ORDER BY object_id) || ',' || (30000 - group_ordinal) || ')')::tid AS ctid,
                     'irs:' || _batch_id AS _source_version, x.*
              FROM irs_extract.schedule_o x WHERE filerein = ANY(:eins))"""


@pytest.fixture()
def session():
    try:
        cfg = datamart_config()
        cfg["postgres"]["host"]
    except Exception:  # noqa: BLE001
        pytest.skip("no datamart config.ini")
    with get_session(config=cfg) as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        s.execute(text("SET LOCAL statement_timeout = '90s'"))
        s.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
        yield s


def notes(session, source: str, **params):
    """The build's result over ``source``, as rows."""
    return session.execute(text(f"""
        WITH candidates AS MATERIALIZED ({cb._part_iii_candidates_sql(source)}),
             lines AS MATERIALIZED ({cb._repeated_labels_sql('candidates')}),
             joined AS MATERIALIZED ({cb._joined_lines_sql('lines', cb.IRS_SCHEDULE_O_TABLE)})
        {cb._part_iii_notes_sql('candidates', 'joined', COLUMNS)}"""), params).all()


def words(rows) -> list[str]:
    return sorted(w for r in rows for w in r.supinfdetexp.split())


def test_postgres_reads_the_patterns_as_python_does(session):
    rows = session.execute(text(f"""
        SELECT sidfalrdesc AS label, ({cb.SCHEDULE_O_PART_III_FILTER}) AS new, ({OLD_FILTER}) AS old, COUNT(*) AS n
        FROM {SAMPLE} s
        WHERE sidfalrdesc ~* '(iii|lll|111|3|three|sch)' AND COALESCE(supinfdetexp, '') <> ''
        GROUP BY 1, 2, 3""")).all()
    for r in rows:
        assert r.new == bool(re.search(cb.PART_III_PATTERN, r.label, re.I)
                             and not re.search(cb.OTHER_SCHEDULE_PATTERN, r.label, re.I)
                             and not re.search(cb.OTHER_FORM_PATTERN, r.label, re.I)), r.label
        assert not r.new or re.search(cb.PART_III_LOOSE_PATTERN, r.label, re.I), r.label
    old = sum(r.n for r in rows if r.old)
    new = sum(r.n for r in rows if r.new)
    lost = [(r.label, r.n) for r in rows if r.old and not r.new]
    print(f"\n{len(rows):,} labels; notes kept {old:,} -> {new:,} ({new / old - 1:+.1%}); no longer kept: {lost}")
    assert new > old
    assert all(re.search(f"{cb.OTHER_SCHEDULE_PATTERN}|{cb.OTHER_FORM_PATTERN}", label, re.I) for label, _ in lost)


def test_the_sample_changes_only_where_lines_are_joined(session):
    before = session.execute(text(f"""
        SELECT url, sidfalrdesc, supinfdetexp FROM {SAMPLE} s
        WHERE {cb.SCHEDULE_O_PART_III_FILTER} AND COALESCE(supinfdetexp, '') <> ''""")).all()
    after = notes(session, SAMPLE)
    joined = [r for r in after if r.lines_joined > 1]
    print(f"\nkept notes {len(before):,} -> {len(after):,}: {sum(r.lines_joined for r in joined):,} lines in "
          f"{len(joined):,} joined notes, {len({r.url for r in joined}):,} of {len({r.url for r in after}):,} filings")
    for r in joined[:12]:
        print(f"  {r.lines_joined:>3} {r.sidfalrdesc[:40]!r} {r.supinfdetexp[:150]!r}")
    assert sum(r.lines_joined for r in after) == len(before)
    as_filed = {(r.url, r.sidfalrdesc, r.supinfdetexp) for r in before}
    assert all((r.url, r.sidfalrdesc, r.supinfdetexp) in as_filed for r in after if r.lines_joined == 1)
    assert words(before) == words(after)


def test_the_end_of_a_page_is_its_last_row_also_where_rows_were_deleted(session):
    # SYSTEM samples whole pages, so each page's last row is in the sample.
    place = "split_part(btrim(t.ctid::text, '()'), ',', {})::int"
    r = session.execute(text(f"""
        WITH candidates AS MATERIALIZED ({cb._part_iii_candidates_sql(SAMPLE)}),
             slots AS (SELECT {place.format(1)} AS block, {place.format(2)} AS slot FROM {SAMPLE} t),
             places AS MATERIALIZED (SELECT block, slot, LEAD(slot) OVER (PARTITION BY block ORDER BY slot) AS next FROM slots)
        SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE c._ends_page) AS ends,
               COUNT(*) FILTER (WHERE c._ends_page <> (p.next IS NULL)) AS wrong,
               COUNT(*) FILTER (WHERE p.next > p.slot + 1) AS before_a_hole
        FROM candidates c JOIN places p ON p.block = c._block AND p.slot = c._slot""")).one()
    print(f"\n{r.n:,} notes, {r.ends:,} at the end of their page, {r.before_a_hole:,} before a deleted row")
    assert r.wrong == 0 and 0 < r.ends < r.n


def test_gulf_of_alaska_keeper_reads_as_filed(session):
    rows = [r for r in notes(session, EXTRACT, eins=["204422292"]) if r.taxyear == "2025"]
    for r in rows:
        print(f"\n{r.sidfalrdesc} ({r.lines_joined} lines): {r.supinfdetexp}")
    main = max(rows, key=lambda r: r.lines_joined)
    assert (main.sidfalrdesc, main.lines_joined) == ("Part III Line 4", 21)
    assert "in the log jams was approximately twice" in main.supinfdetexp      # crosses a line break
    assert len(rows) == 4      # two Line 2 notes, Line 4a, Line 4
