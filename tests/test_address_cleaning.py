"""An address must clean to what it always cleaned to. ``_by_pattern`` is the
cleaning of every run up to December 2026, kept here as the reference."""
import random
import re

import pandas as pd
import pytest

pytest.importorskip("rapidfuzz")

from givingtuesday_datamart import grant_matching as gm  # noqa: E402
from givingtuesday_datamart._internal.address_cleaning import USPS_MAP, clean_address  # noqa: E402

PATTERN = re.compile(r"\b(" + "|".join(re.escape(k) for k in sorted(USPS_MAP, key=len, reverse=True)) + r")\b\.?",
                     re.IGNORECASE)
PARTS = ["address1_key", "address2_key", "addresscity_key", "addressstate_key"]


def _by_pattern(value: str) -> str:
    value = PATTERN.sub(lambda m: USPS_MAP[m.group().upper().replace(".", "")], value.upper().strip())
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", value)).strip()


def test_every_abbreviation_is_keyed_by_one_upper_case_word():
    """What lets a word be looked up whole: a key of two words, or one with
    a mark in it, would never be found."""
    assert all(re.fullmatch(r"\w+", key) and key == key.upper() for key in USPS_MAP)


@pytest.mark.parametrize("value, cleaned", [
    ("100 north main street, suite 4", "100 N MAIN ST STE 4"),
    ("12 st. mary's avenue", "12 ST MARYS AVE"),
    ("12 st.mary street-west", "12 STMARY STW"),          # marks go last, and leave no space
    ("streetcar rd.", "STREETCAR RD"),                     # a word, not the start of one
    ("p.o. box 12", "PO BOX 12"),
    ("calle josé martí", "CALLE JOSÉ MARTÍ"),
    ("  ", ""),
])
def test_an_address_line_cleans_word_by_word(value, cleaned):
    assert clean_address(value) == cleaned == _by_pattern(value)


def test_made_up_addresses_clean_as_the_pattern_cleaned_them():
    rng = random.Random(0)
    words = [key.lower() for key in USPS_MAP] + ["main", "o'neil", "5th", "12", "é", "é", "ß", "st_paul", "#4", "ı"]
    joins = [" ", "  ", ". ", ".", "-", ", ", "/", "_", "\t", "&", ""]
    for _ in range(20_000):
        value = "".join(rng.choice(words) + rng.choice(joins) for _ in range(rng.randint(1, 8)))
        assert clean_address(value) == _by_pattern(value), repr(value)


def test_the_column_is_the_rows_parts_cleaned_on_the_frames_index():
    df = pd.DataFrame([("1 Main Street", " ", "york", "pa"), ("", "", "", ""), ("", "suite 9", "fort wayne ", "in")],
                      columns=PARTS, index=[7, 3, 5])
    gm.add_compare_addr(df)
    assert df["compare_addr"].to_dict() == {7: "1 MAIN ST YORK PA", 3: "", 5: "STE 9 FT WAYNE IN"}
    empty = gm.add_compare_addr(df.iloc[:0][PARTS].copy())
    assert list(empty.columns) == [*PARTS, "compare_addr"] and empty["compare_addr"].dtype == object
