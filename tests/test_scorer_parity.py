"""The parity proof must say PASS on the same output and name what differs."""
import json

import pandas as pd
import pytest

from givingtuesday_datamart import grant_matching as gm
from givingtuesday_datamart.proofs import scorer_parity as parity

KEYS = gm._KEYS
UNIVERSE = pd.DataFrame(
    [("1", "river fund", "", "1 main st", "", "york", "pa", "17401", "basic_fields"),
     ("2", "ymca of york", "", "2 oak ave", "", "york", "pa", "17401", "eo_bmf"),
     ("3", "salem arts council", "", "9 elm st", "", "salem", "ma", "01970", "basic_fields")],
    columns=["filerein_key", *KEYS, "source"])
TUPLES = pd.DataFrame(
    [("the river fund inc", "", "1 main street", "", "york", "pa", "17401"),
     ("ymca of york", "", "po box 4", "", "york", "pa", "17405"),
     ("salem arts council", "", "9 elm st", "", "salem", "ma", "01970"),
     ("a museum no filer is named for", "", "4 elm st", "", "salem", "ma", "01970")], columns=KEYS)


@pytest.fixture
def frozen(tmp_path):
    u, g = gm.prepare(UNIVERSE.copy()), gm.prepare(TUPLES.copy())
    found = parity.replayed(u, g, gm.match_slice(u, g))
    assert found["ein"].tolist() == ["1", "2", "3", ""]
    production = TUPLES.assign(**{theirs: found[ours] for theirs, ours in parity.COMPARED.items()})[:3].copy()
    UNIVERSE.to_parquet(tmp_path / "universe.parquet")
    TUPLES.to_parquet(tmp_path / parity.GRANTS)
    stored = parity.pair_keys(gm.score_blocks(u, g, gm.FINAL_FILTER_RULES))

    def run(production, *more):
        production.to_parquet(tmp_path / "production.parquet")
        code = parity.main(["replay", "--universe", str(tmp_path / "universe.parquet"), "--production",
                            str(tmp_path / "production.parquet"), "--out", str(tmp_path / "out"), *more])
        return code, json.loads((tmp_path / "out" / "replay.json").read_text())
    return run, production, ["--grants", str(tmp_path / parity.GRANTS)], stored


@pytest.mark.parametrize("shares", ["1", "2"])
def test_the_same_winners_pass_and_a_moved_one_is_named(frozen, shares, tmp_path):
    run, production, _, _ = frozen
    assert run(production, "--shares", shares)[0] == 0
    production.loc[1, "production_ein"] = "9"
    code, summary = run(production, "--shares", shares)
    assert code == 1 and (summary["different"], summary["different_ein"], summary["added"]) == (1, 1, 0)
    assert pd.read_csv(tmp_path / "out" / "replay_differences.csv")["name1_key"].tolist() == ["ymca of york"]


def test_a_match_production_does_not_hold_is_an_added_one(frozen):
    run, production, grants, _ = frozen
    code, summary = run(production, *grants)
    assert code == 0 and (summary["grant_tuples"], summary["matched_in_replay"]) == (4, 3)
    code, summary = run(production[:2], *grants)
    assert code == 1 and (summary["different"], summary["added"]) == (1, 1)
    with pytest.raises(ValueError, match="tuples the extract lacks"):
        run(production.assign(address2_key="suite 9"), *grants)


@pytest.mark.parametrize("shares", ["1", "2"])
def test_every_stored_pair_is_compared_whatever_the_order(frozen, shares, monkeypatch):
    run, production, grants, stored = frozen
    more = [*grants, "--prefix", "p", "--shares", shares]
    monkeypatch.setattr(parity, "stored_chunks", lambda bucket, prefix: stored[::-1])
    assert run(production, *more)[0] == 0
    changed = stored.copy()
    changed[0, 2] += 10                                  # one pair scored apart: one row on either side
    monkeypatch.setattr(parity, "stored_chunks", lambda bucket, prefix: changed)
    code, summary = run(production, *more)
    assert code == 1 and (summary["pairs_apart"], summary["different"]) == (2, 0)
    monkeypatch.setattr(parity, "stored_chunks", lambda bucket, prefix: stored[1:])
    assert run(production, *more)[1]["pairs_apart"] == 1


def test_the_streamed_rows_become_the_views_tuples():
    nameless = [("", " ", "1 main st", "", "york", "pa", "17401"), ("see attached list", "", "", "", "", "", "")]
    rows = pd.concat([TUPLES, pd.DataFrame(nameless, columns=KEYS), TUPLES], ignore_index=True)
    found = parity.as_the_view_filters(parity.distinct((rows[i:i + 2] for i in range(0, len(rows), 2)), every=2))
    pd.testing.assert_frame_equal(found, TUPLES)
