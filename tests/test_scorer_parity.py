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
     ("salem arts council", "", "9 elm st", "", "salem", "ma", "01970")], columns=KEYS)


@pytest.fixture
def frozen(tmp_path):
    u, g = gm.prepare(UNIVERSE.copy()), gm.prepare(TUPLES.copy())
    found = parity.replay(u, g, gm.match_slice(u, g))
    assert found["ein"].tolist() == ["1", "2", "3"]
    production = TUPLES.assign(**{theirs: found[ours] for theirs, ours in parity.COMPARED.items()})
    UNIVERSE.to_parquet(tmp_path / parity.UNIVERSE)
    TUPLES.to_parquet(tmp_path / parity.GRANTS)
    return tmp_path, production


@pytest.mark.parametrize("shares", [1, 2])
def test_the_same_winners_pass_and_a_moved_one_is_named(frozen, shares):
    path, production = frozen
    production.to_parquet(path / "production.parquet")
    args = ["winners", "--universe", str(path / parity.UNIVERSE), "--production", str(path / "production.parquet"),
            "--out", str(path / "out"), "--shares", str(shares)]
    assert parity.main(args) == 0
    production.loc[1, "production_ein"] = "9"
    production.to_parquet(path / "production.parquet")
    assert parity.main(args) == 1
    summary = json.loads((path / "out" / "winners.json").read_text())
    assert (summary["different"], summary["different_ein"], summary["grant_tuples"]) == (1, 1, 3)
    assert pd.read_csv(path / "out" / "winners_differences.csv")["name1_key"].tolist() == ["ymca of york"]


@pytest.mark.parametrize("shares", [1, 2])
def test_the_stored_pairs_are_compared_both_ways(frozen, shares, monkeypatch):
    path, _ = frozen
    u, g = gm.prepare(UNIVERSE.copy()), gm.prepare(TUPLES.copy())
    stored = gm.score_blocks(u, g, gm.FINAL_FILTER_RULES)
    args = ["chunks", "--frozen", str(path), "--prefix", "p", "--out", str(path / "out"), "--shares", str(shares)]
    monkeypatch.setattr(parity, "stored_chunks", lambda bucket, prefix: stored)
    assert parity.main(args) == 0
    changed = stored.copy()
    changed.loc[0, "addr_score"] += 0.01                                                  # scored apart
    changed.loc[1, gm.INDEX_COLS[0]] = 0                                                   # one on either side
    monkeypatch.setattr(parity, "stored_chunks", lambda bucket, prefix: changed)
    assert parity.main(args) == 1
    summary = json.loads((path / "out" / "chunks.json").read_text())
    assert (summary["stored_only"], summary["scored_only"], summary["different"]) == (1, 1, 3)
