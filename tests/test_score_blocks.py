"""The run's scorer must give what the library it replaced gave: the same
pairs, the same scores, in the same order, whatever the workers and however
the blocks are cut. ``_library`` is the scoring of every run up to October
2026, kept here as the reference."""
import inspect
import io
import types

import botocore.exceptions
import numpy as np
import pandas as pd
import pytest

from givingtuesday_datamart import corrections_preflight, grant_matching as gm

NAMES = ["river fund", "the river fund", "river fund inc", "rivers fund", "st. mary's church", "st marys church",
         "first baptist church", "first baptist church of york", "centro cultural josé martí", "...", "& inc", "ymca"]
STREETS = ["", "1 main st", "1 main street", "100 n main st ste 4", "po box 12", "12 oak ave"]


def _library(universe, grants, rules):
    """``pair_scores`` and the chunk loop as they were until 2026-12. Skips
    the test that asks for it where the library is not installed."""
    recordlinkage = pytest.importorskip("recordlinkage")
    pairs = gm.candidate_pairs(universe, grants)
    compare = recordlinkage.Compare()
    compare.exact("clean_zip", "clean_zip", label="zip_score")
    compare.string("compare_name", "compare_name", method="jarowinkler", label="name_score")
    compare.string("compare_addr", "compare_addr", method="levenshtein", label="addr_score")
    compare.exact("compare_state", "compare_state", label="state_score")
    compare.exact("full_name", "full_name", label="same_name")
    features = compare.compute(pairs, universe, grants)
    named = grants["full_name"].reindex(features.index.get_level_values(1)).to_numpy() != ""
    features["name_score"] = features["name_score"].where(~((features["same_name"] == 1) & named), 1.0)
    features = features[gm.SCORE_COLS]
    if rules is not None:
        features = gm.filter_match_rules(features, **rules)
    features.index = features.index.set_names(gm.INDEX_COLS)
    return features.reset_index()


def _frames(seed, n_universe=150, n_grants=600):
    rng = np.random.default_rng(seed)

    def frame(n, first):
        bare = rng.random(n) < 0.15                      # no address at all
        df = pd.DataFrame({
            "filerein_key": [f"{i:09d}" for i in range(n)],
            "name1_key": rng.choice(NAMES, n),
            "name2_key": rng.choice(["", "", "york chapter"], n),
            "address1_key": np.where(bare, "", rng.choice(STREETS, n)),
            "address2_key": "",
            "addresscity_key": np.where(bare, "", rng.choice(["york", "salem"], n)),
            "addressstate_key": np.where(bare, "", rng.choice(["pa", "ma", ""], n)),
            "addresszip_key": np.where(bare, "", rng.choice(["17401", "01970", "", "1970", "17401-1234"], n)),
            "source": rng.choice(["basic_fields", "eo_bmf"], n),
        }, index=pd.RangeIndex(first, first + n))        # labels that are not positions, as in a slice
        return gm.prepare(df.astype(object))
    return frame(n_universe, 1000), frame(n_grants, 5000)


@pytest.mark.parametrize("rules", [gm.CHUNK_FILTER_RULES, gm.FINAL_FILTER_RULES], ids=["chunk", "final"])
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_the_blocks_give_the_librarys_pairs_and_scores(seed, rules):
    universe, grants = _frames(seed)
    expected = _library(universe, grants, rules)
    found = gm.score_blocks(universe, grants, rules)
    assert len(expected) > 1000
    pd.testing.assert_frame_equal(found, expected, check_exact=False, rtol=0, atol=1e-12)
    kept = gm.INDEX_COLS + ["match_tier", "match_name_words"]
    pd.testing.assert_frame_equal(gm.all_matches(found, universe, grants)[kept],
                                  gm.all_matches(expected, universe, grants)[kept])


def test_every_pair_of_a_slice_scores_as_the_library_scored_it():
    universe, grants = _frames(3)
    pd.testing.assert_frame_equal(gm.score_slice(universe, grants, rules=None), _library(universe, grants, None),
                                  check_exact=False, rtol=0, atol=1e-12)


def test_the_workers_and_the_cuts_change_nothing(monkeypatch):
    universe, grants = _frames(4)
    whole = gm.score_blocks(universe, grants, gm.FINAL_FILTER_RULES)
    monkeypatch.setattr(gm, "_MAX_CELLS", 700)
    monkeypatch.setattr(gm, "_BATCH_CELLS", 2000)
    for workers in (1, 2):
        pd.testing.assert_frame_equal(gm.score_blocks(universe, grants, gm.FINAL_FILTER_RULES, workers), whole)
    assert not gm._SCORING                               # nothing of a run stays behind


@pytest.mark.parametrize("floor", [.55, .6, .65, .7, .75, .8, .85, .9, .95])
def test_a_pair_at_the_name_floor_is_the_rules_to_decide(floor):
    """RapidFuzz's cutoff is not exact: 1e-9 under 0.60, 0.80 or 0.85 it drops
    the pairs that score just that."""
    rng = np.random.default_rng(0)
    names = np.unique(["".join(rng.choice(list("abcde"), n)) for n in rng.integers(3, 11, 400)]).astype(object)
    rows = pd.DataFrame({"name1_key": names, "name2_key": "", "address1_key": "1 main st", "address2_key": "",
                         "addresscity_key": "york", "addressstate_key": "pa", "addresszip_key": "17401"}).astype(object)
    universe, grants = gm.prepare(rows.copy()), gm.prepare(rows.copy())
    rules = {**gm.FINAL_FILTER_RULES, "good_enough_name_name_min": floor, "near_perfect_addr_name_min": floor}
    every = gm.pair_scores(gm.candidate_pairs(universe, grants), universe, grants)
    expected = gm.filter_match_rules(every, **rules)
    if floor in (.6, .8, .85):
        assert (expected["name_score"] == floor).any()   # the case is there to lose
    assert len(gm.score_blocks(universe, grants, rules)) == len(expected)


def test_two_rows_without_an_address_do_not_share_one():
    """RapidFuzz scores two empty strings 1. At 1 the near-perfect-name tier
    would match every grant with no address to a namesake with none."""
    row = {"name1_key": "river fund", "name2_key": "", "address1_key": "", "address2_key": "", "addresscity_key": "",
           "addressstate_key": "", "addresszip_key": "", "filerein_key": "1", "source": "basic_fields"}
    universe, grants = gm.prepare(pd.DataFrame([row])), gm.prepare(pd.DataFrame([row]))
    assert gm.score_slice(universe, grants, rules=None)["addr_score"].tolist() == [0.0]
    assert gm.score_blocks(universe, grants, gm.FINAL_FILTER_RULES).empty


def test_frames_with_nothing_in_common_score_to_an_empty_frame_the_ranking_takes():
    universe, grants = _frames(5, 20, 20)
    for u, g in ((universe.iloc[:0], grants), (universe, grants.iloc[:0])):
        scored = gm.score_blocks(u, g, gm.FINAL_FILTER_RULES)
        assert scored.empty and list(scored.columns) == gm.INDEX_COLS + gm.SCORE_COLS
        assert gm.resolve_matches(scored, u, g).empty


# --- the preflight's name family ---------------------------------------------


def test_a_name_family_is_the_names_the_matchers_score_puts_within_the_floor():
    jellyfish = pytest.importorskip("jellyfish")
    names = np.array(NAMES + ["", "city of york"], dtype=object)
    targets = ["river fund", "first baptist church"]
    floor = corrections_preflight.FAMILY_NAME_JW_MIN
    assert corrections_preflight.names_near(targets, names) == {
        n for n in names if any(jellyfish.jaro_winkler_similarity(t, n) >= floor for t in targets)}
    assert corrections_preflight.names_near([], names) == set()


# --- the saved scores ---------------------------------------------------------


def test_the_fingerprint_names_the_rows_their_order_and_the_rules():
    universe, grants = _frames(6, 40, 60)
    first = gm.scores_fingerprint(universe, grants, gm.FINAL_FILTER_RULES)
    again = _frames(6, 40, 60)
    gm.candidate_pairs(*again)                           # makes clean_zip categorical: the same values
    assert gm.scores_fingerprint(*again, gm.FINAL_FILTER_RULES) == first
    moved = grants.iloc[::-1]
    edited = grants.copy()
    edited.loc[edited.index[7], "compare_addr"] = "2 MAIN ST YORK PA"
    others = [gm.scores_fingerprint(universe, moved, gm.FINAL_FILTER_RULES),
              gm.scores_fingerprint(universe, edited, gm.FINAL_FILTER_RULES),
              gm.scores_fingerprint(universe, grants.iloc[:-1], gm.FINAL_FILTER_RULES),
              gm.scores_fingerprint(grants, universe, gm.FINAL_FILTER_RULES),
              gm.scores_fingerprint(universe, grants, gm.CHUNK_FILTER_RULES)]
    assert len({first, *others}) == 6


def test_the_fingerprint_changes_with_the_code_that_scores(monkeypatch):
    universe, grants = _frames(6, 40, 60)

    def fingerprint():
        return gm.scores_fingerprint(universe, grants, gm.FINAL_FILTER_RULES)

    first = fingerprint()
    with monkeypatch.context() as m:
        m.setattr(gm, "_similarity", lambda left, right, scorer: np.zeros(len(left)))
        assert fingerprint() != first
    with monkeypatch.context() as m:
        m.setattr(gm.rapidfuzz, "__version__", "0")
        assert fingerprint() != first
    assert fingerprint() == first


def test_every_function_the_scorer_calls_is_in_the_fingerprint():
    def names_in(code):
        yield from code.co_names
        for const in code.co_consts:
            if isinstance(const, types.CodeType):
                yield from names_in(const)

    source, seen, todo = gm._scoring_code(), set(), [gm.score_blocks]
    while todo:
        function = todo.pop()
        seen.add(function.__name__)
        assert inspect.getsource(function) in source, f"{function.__name__} is not in _scoring_code"
        called = (getattr(gm, name, None) for name in names_in(function.__code__))
        todo += [f for f in called if inspect.isfunction(f) and f.__module__ == gm.__name__ and f.__name__ not in seen]
    assert {"_similarity", "_blocks", "filter_match_rules"} <= seen


class _S3:
    """The two calls the scores make, on a dict of bytes; ``error`` is raised
    by both."""

    def __init__(self):
        self.files, self.error = {}, None

    def put_object(self, Bucket, Key, Body):
        if self.error:
            raise self.error
        self.files[f"s3://{Bucket}/{Key}"] = Body

    def get_object(self, Bucket, Key):
        if self.error:
            raise self.error
        if f"s3://{Bucket}/{Key}" not in self.files:
            raise botocore.exceptions.ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.files[f"s3://{Bucket}/{Key}"])}


@pytest.fixture
def run(monkeypatch):
    """``_do_match_records`` with the database and S3 replaced: the files
    saved (as the bytes a run writes and reads), the number of scorings, the
    matches written and what the build rows say of their scores."""
    s3 = _S3()
    state = {"s3": s3, "files": s3.files, "scored": 0, "written": [], "builds": {}}
    score = gm.score_blocks

    def scoring(*args, **kwargs):
        state["scored"] += 1
        return score(*args, **kwargs)

    monkeypatch.setattr(gm, "_load_inputs", lambda *args: _frames(state.get("seed", 7)))
    monkeypatch.setattr(gm, "score_blocks", scoring)
    monkeypatch.setattr(gm.boto3, "client", lambda name: s3)
    monkeypatch.setattr(gm, "_add_source_runs", lambda build_id, entries: state["builds"].update({build_id: entries}))
    monkeypatch.setattr(gm, "_write_outputs", lambda df, *args: state["written"].append(df) or (len(df), 0))
    state["run"] = lambda build_id="build-1", **kw: gm._do_match_records(s3_bucket="b", build_id=build_id, **kw)
    return state


def test_a_restart_on_the_same_rows_takes_the_saved_scores(run):
    run["run"]()
    (uri,) = run["files"]
    assert uri.startswith("s3://b/grant_matching_scores/")
    run["run"]("build-2")
    assert run["scored"] == 1
    pd.testing.assert_frame_equal(run["written"][0], run["written"][1])
    # Both build rows name the scores, and the build that scored them.
    assert run["builds"]["build-1"] == run["builds"]["build-2"]
    assert run["builds"]["build-2"]["matcher_scores"]["scored_by_build"] == "build-1"
    assert run["builds"]["build-2"]["matcher_scores"]["fingerprint"] in uri
    run["run"]("build-3", resume=False)
    assert run["scored"] == 2 and len(run["files"]) == 1
    assert run["builds"]["build-3"]["matcher_scores"]["scored_by_build"] == "build-3"
    run["seed"] = 8                                      # other rows: another file, scored afresh
    run["run"]()
    assert run["scored"] == 3 and len(run["files"]) == 2


def test_a_run_goes_on_when_its_scores_can_be_neither_read_nor_saved(run):
    run["s3"].error = botocore.exceptions.EndpointConnectionError(endpoint_url="s3")
    run["run"]()
    assert len(run["written"]) == 1 and not run["files"]


def test_a_damaged_file_is_scored_again_and_replaced(run):
    run["run"]()
    (uri, whole), = run["files"].items()
    run["files"][uri] = whole[:len(whole) // 2]
    run["run"]()
    assert run["scored"] == 2 and len(run["files"][uri]) == len(whole)
    pd.testing.assert_frame_equal(run["written"][0], run["written"][1])
    run["run"]()
    assert run["scored"] == 2


def test_only_a_file_that_is_there_and_unreadable_is_worth_a_warning(monkeypatch):
    s3, warnings = _S3(), []
    monkeypatch.setattr(gm.boto3, "client", lambda name: s3)
    monkeypatch.setattr(gm.logger, "warning", lambda *args, **kw: warnings.append(args))
    assert gm._read_scores("b", "k") is None and not warnings
    s3.error = botocore.exceptions.ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
    assert gm._read_scores("b", "k") is None and len(warnings) == 1
