"""Which Schedule O labels are Part III, and the rejoining of printed lines.

Offline: the label patterns are the build's own strings, read by ``re``, and
the joining is the build's own SQL, run on DuckDB.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from givingtuesday_datamart.canonical import build as cb


def kept(label: str) -> bool:
    """``SCHEDULE_O_PART_III_FILTER``, by Python's ``re``."""
    return bool(re.search(cb.PART_III_PATTERN, label, re.I)
                and not re.search(cb.OTHER_SCHEDULE_PATTERN, label, re.I)
                and not re.search(cb.OTHER_FORM_PATTERN, label, re.I))


PART_III = (
    "FORM 990, PART III, LINE 4A", "FORM 990-EZ, PART III", "FORM 990, PAGE 2, PART III, LINE 4D",
    "Form 990, Part III, Line 4d: Other Program Services Description", "990 PAGE 2 PART 3",
    "Part III Line 4", "PART III", "PART3, LINE1", "Other program services Part III line 31",
    "PART I, LINE 1 AND PART III, LINES 1 AND 4A:",
    "Pt III, Line 31", "PTIII,Line 28", "Pt. III, Line 2", "Pt 3, Line 4c", "PT3 LINE 1",
    "FORM 990 PART 111 LINE 4A", "PART111,LINE 28", "990 EZ PART lll PRIMARY EXEMPT PURPOSE", "PART THREE LINE 28",
    "PARTIIIL4", "CoreFormPartIII_PartIIILine4d Description of other program services",
    "Schedule O, Part III, Line 4d", "FORM 990 SCH O PART III", "Part III, schedule of programs",
    "FORM 990 THE PART III", "Form 990-PF, Part III", "FORM 990 PART III 1023 MEALS SERVED",
    "FORM 990, PART III, LINE 4A: FORM 1040 PREPARATION", "FORM NO. 990 PART III", "FORM: 990, PART III", "FORM 99, PART III, LINE 4D",
    "FORM 900-EZ, PART III, LINE 28", "FORM 909, PART III, LINE 4D", "FORM 940-EZ, PART III, LINE 28-N/A", "FORM 9900 PART III",
    "2012 FORM 990-EZ PART III", "FORM 990 (2012) PART III", "SCHEDULE (O) PART III", "Part III: Schedule of events",
)
NOT_PART_III = (
    "Schedule A, Part III", "SCHEDULE A PART III LINE 12", "FORM 990, SCHEDULE G, PART III",
    "SCH A PART III LINE 2", "Sch A, Part III, Line 2 & Line 3", "FORM 990 SCHED. A PART III SECTION A",
    "Sch. F, Part III", "SCH-D PART III", "Form 990, Part III, Section Sch I, Line 4e", "Schedule I, Pt III, Col (b)",
    "FORM 990T PART III 18 990T PART III LINE 18", "990-T PART III", "FORM 1023 PART III", "Form 1023-EZ, Part III",
    "FORM 4562 PART III", "FORM 8868, PART III",
    "FORM NO. 1023 PART III", "FORM: 4562 PART III", "FORM 4562, PAGE 2, PART III", "FORM 1099 PART III", "FORM 2848 PART III",
    "FORM 3800 PART III", "FORM 8283 PART III", "FORM 926 PART III", "FORM 4797 PART III 1250 PROPERTY DUPLEXES",
    "FORM 990-T, PAGE 2, PART III, LINE 38", "STATEMENT FOR PART III LINE 42 OF FORM 990T",
    "Schedule: A, Part III", "SCHEDULE (A) PART III", "SCHEDULE #A PART III", "SCHEDULE_A PART III",
    "FORM 990, SHEDULE H, PART III, LINE 2",
)
NOT_EVEN_NEAR = (
    "FORM 990, PART II", "Part VIII, Line 1", "FORM 990, PART VI, SECTION B, LINE 11B", "PART XIII", "Pt II, Line 24",
    "FORM 990 - ORGANIZATION'S MISSION", "RECEIPT III", "", "Apt 3",
)


@pytest.mark.parametrize("label", PART_III)
def test_part_iii_labels_are_kept(label):
    assert kept(label)
    assert re.search(cb.PART_III_LOOSE_PATTERN, label, re.I)      # or the build would never read it


@pytest.mark.parametrize("label", NOT_PART_III + NOT_EVEN_NEAR + ("PART 30", "Part 3A", "PART IIII", "PART 1111", "PART IIL4", "PART II LINE 4",
                                                                  "SCH A PART 111", "PART 11, LINE 1"))
def test_other_labels_are_not(label):
    assert not kept(label)


@pytest.mark.parametrize("label", NOT_PART_III + ("PART-III", "PART IIIA", "PART 30"))
def test_a_rejected_label_that_looks_like_part_iii_is_read_for_the_log(label):
    assert re.search(cb.PART_III_LOOSE_PATTERN, label, re.I)


@pytest.mark.parametrize("label", NOT_EVEN_NEAR)
def test_the_loose_pattern_leaves_the_rest_alone(label):
    assert not re.search(cb.PART_III_LOOSE_PATTERN, label, re.I)


def test_the_patterns_hold_nothing_sqlalchemy_or_the_quotes_would_change():
    for pattern in (cb.PART_III_PATTERN, cb.OTHER_SCHEDULE_PATTERN, cb.OTHER_FORM_PATTERN, cb.PART_III_LOOSE_PATTERN):
        assert not re.search(r"['%:]|\\[mMyb]", pattern)


# ---- printed lines ----

WRAPPED = [
    "Island field cleanup work commencing June 12. Teams of volunteers",
    "began joining the project June 13 and continued doing so through",
    "August. Despite rugged terrain, 440 tons of plastic were collected",
    "and prepared for helicopter slinging along the coastline.",
]
LABEL = "Part III Line 4"


def note(text, slot, *, ordinal=None, label=LABEL, url="u1", ein="1", version="2026_06_25", kept=True, block=7,
         ends_page=False):
    """A candidate row; with ``ordinal`` it came from the IRS extract."""
    return dict(filerein=ein, url=url, sidfalrdesc=label, supinfdetexp=text, taxyear="2025",
                _source_version="irs:2026_01A" if ordinal is not None else version, _kept=kept,
                _block=block, _slot=slot, _ends_page=ends_page, _object_id=url, ordinal=ordinal)


def build(rows, irs=True):
    """The build's three statements over ``rows``: (text, lines_joined), in text order."""
    duckdb = pytest.importorskip("duckdb")
    db = duckdb.connect()
    db.execute("""CREATE TABLE candidates (filerein text, url text, sidfalrdesc text, supinfdetexp text,
                  taxyear text, _source_version text, _kept bool, _block bigint, _slot int, _ends_page bool,
                  _object_id text)""")
    db.execute("CREATE TABLE irs (object_id text, sidfalrdesc text, supinfdetexp text, group_ordinal int)")
    for r in rows:
        r = dict(r)
        ordinal = r.pop("ordinal")
        db.execute(f"INSERT INTO candidates VALUES ({', '.join('?' * len(r))})", list(r.values()))
        if ordinal is not None:
            db.execute("INSERT INTO irs VALUES (?, ?, ?, ?)", [r["url"], r["sidfalrdesc"], r["supinfdetexp"], ordinal])
    db.execute(f"CREATE TABLE lines AS {cb._repeated_labels_sql('candidates')}")
    db.execute(f"CREATE TABLE joined AS {cb._joined_lines_sql('lines', 'irs' if irs else None)}")
    columns = ["filerein", "url", "sidfalrdesc", "supinfdetexp", "taxyear", "_source_version"]
    out = db.execute(cb._part_iii_notes_sql("candidates", "joined", columns)).fetchall()
    return sorted((r[3], r[-1]) for r in out)


def test_printed_lines_become_one_note_in_physical_order():
    assert build([note(t, i + 1) for i, t in enumerate(WRAPPED)]) == [(" ".join(WRAPPED), 4)]
    assert build([note(t, i + 1) for i, t in enumerate(WRAPPED)], irs=False) == [(" ".join(WRAPPED), 4)]


def test_a_run_goes_on_over_a_page_boundary():
    rows = [note(t, s, block=b, ends_page=s == 19) for t, (b, s) in zip(WRAPPED, ((7, 18), (7, 19), (8, 1), (8, 2)))]
    assert build(rows) == [(" ".join(WRAPPED), 4)]


def test_a_run_ends_where_other_notes_fill_the_rest_of_the_page():
    rows = [note(t, s, block=b) for t, (b, s) in zip(WRAPPED, ((7, 9), (7, 10), (8, 1), (8, 2)))]
    assert build(rows) == sorted([(" ".join(WRAPPED[:2]), 2), (" ".join(WRAPPED[2:]), 2)])


def test_the_extracts_ordinal_wins_over_the_physical_order():
    rows = [note(t, slot, ordinal=13 + i) for i, (t, slot) in enumerate(zip(WRAPPED, (4, 1, 3, 2)))]
    assert build(rows) == [(" ".join(WRAPPED), 4)]


def test_a_displaced_row_without_an_ordinal_is_left_out_not_misplaced():
    rows = [note(t, slot) for t, slot in zip(WRAPPED, (5, 6, 7, 1))]
    assert build(rows) == sorted([(" ".join(WRAPPED[:3]), 3), (WRAPPED[3], 1)])


def test_a_patched_filing_the_extract_no_longer_holds_falls_back_to_the_physical_order():
    rows = [note(t, i + 1, version="irs:2026_01A") for i, t in enumerate(WRAPPED)]
    assert build(rows) == [(" ".join(WRAPPED), 4)]


def test_whole_paragraphs_stay_as_filed():
    paragraphs = ["We ran a food pantry in three counties and served " + "many " * 30 + "families",
                  "The after-school program tutored children " + "every day " * 15 + "of the year"]
    assert build([note(t, i + 1) for i, t in enumerate(paragraphs)]) == sorted((t, 1) for t in paragraphs)


@pytest.mark.parametrize("items", [
    ["Program Service Expenses 249, Grants and allocations 0, Revenue 0 PRIZE COUPONS",
     "Program Service Expenses 2,773, Grants and allocations 0, Revenue 0 LEARNING INCENTIVE"],
    ["Expenses: $5938.00 including grants of: $0.00 Revenue: $0.00", "Support Local Non-Profits"],
    ["Housing", "Transit equity"],
    ["Marine debris cleanup of the island shoreline began in 2025.", "Marine debris monitoring ended."],
])
def test_lists_of_items_stay_as_filed(items):
    assert build([note(t, i + 1, ordinal=i) for i, t in enumerate(items)]) == sorted((t, 1) for t in items)


def test_lines_join_only_within_their_filing_and_label_and_when_consecutive():
    two = WRAPPED[:2]
    apart = [note(two[0], 1, ordinal=0), note(two[1], 2, ordinal=11)]
    labels = [note(two[0], 1), note(two[1], 2, label="Part III Line 4a")]
    filings = [note(two[0], 1), note(two[1], 2, url="u2")]
    for rows in (apart, labels, filings):
        assert build(rows) == sorted((t, 1) for t in two)


def test_two_versions_of_a_filing_join_to_the_same_text():
    rows = [note(t, i + 1 + 10 * v, url=f"u{v}", ordinal=i) for v in (1, 2) for i, t in enumerate(WRAPPED)]
    assert build(rows) == [(" ".join(WRAPPED), 4)] * 2      # nonprofit_text's DISTINCT keeps one


def test_a_repeated_line_is_kept_once_per_time_it_was_filed():
    lines = [WRAPPED[0], WRAPPED[1], WRAPPED[0], WRAPPED[1]]
    assert build([note(t, s, ordinal=i) for i, (t, s) in enumerate(zip(lines, (3, 1, 2, 4)))]) == [(" ".join(lines), 4)]


def test_rejected_notes_never_reach_the_table():
    assert build([note(t, i + 1, kept=False) for i, t in enumerate(WRAPPED)]) == []


# ---- the build ----

class _Result(list):
    def keys(self):
        return ["filerein", "sidfalrdesc", "supinfdetexp"]

    def all(self):
        return self

    def one(self):
        return self[0]

    scalar = scalar_one = one


class _Session:
    """Records the statements; answers the three the build reads back."""

    def __init__(self, extract):
        self.extract, self.statements = extract, []

    def execute(self, statement):
        sql = str(statement)
        self.statements.append(sql)
        if "to_regclass" in sql:
            return _Result([self.extract])
        if "NOT _kept" in sql:
            return _Result([SimpleNamespace(label="PART-III, LINE 28", n=5, total=7),
                            SimpleNamespace(label="SCHEDULE A, PART III", n=2, total=7)])
        if "AS from_xml" in sql and "COUNT(_text)" in sql and "CREATE" not in sql:
            return _Result([SimpleNamespace(lines=21, notes=1, from_xml=1)])
        return _Result([3])


@pytest.mark.parametrize("extract", ["irs_extract.schedule_o", None])
def test_the_build_reads_staging_once_and_logs_the_rejected_labels(extract, caplog):
    session = _Session(extract)
    with caplog.at_level("INFO"):
        assert cb._build_schedule_o_part_iii(session) == 3
    scans = [s for s in session.statements if "public.schedule_o " in s and "LIMIT 0" not in s]
    assert len(scans) == 1 and "so3_candidates" in scans[0]
    assert "7 Part III-looking notes rejected by label; most common: 'PART-III, LINE 28' x5" in caplog.text
    assert "21 printed lines rejoined into 1 notes" in caplog.text
    assert any("irs_extract.schedule_o\n" in s for s in session.statements) == bool(extract)
    assert ("is missing" in caplog.text) == (extract is None)
