from __future__ import annotations

import sys

import duckdb
import pytest
from pydantic import ValidationError

from examples.use_cases import vector_filter_study as study_module
from examples.use_cases.vector_filter_study import (
    LEVELS,
    RELATIVE_SELECTIVITY_TOLERANCE,
    Cell,
    Filter,
    Geometry,
    K,
    Plan,
    Study,
    edge_corpus,
    generate,
    load_corpus,
    load_study,
    measure_edges,
    plan_selections,
    read_corpus,
    require_digest,
    run_lookup,
    run_study,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROWS = 300
UNIFORM = {"clusters": 4, "separation": 1.0, "categories": 10, "correlation": 0.0, "skew": 0.0}


def geometry(rows=ROWS, **overrides):
    return Geometry(rows=rows, dimensions=64, **{**study_module.PRESETS["clustered"], **overrides})


def synthetic_stand_in(conn):
    corpus, _ = generate(geometry(**UNIFORM), 42, "stand-in")
    load_corpus(conn, corpus)
    return "stand-in-identity"


@pytest.fixture(scope="module")
def study():
    return run_study(Plan(probes=2, passes=1, seed=42, dimensions=64, scale=0.001), synthetic_stand_in)


def test_generator_is_reproducible_unit_norm_and_seed_sensitive():
    first, observed = generate(geometry(), 42, "clustered")
    again, observed_again = generate(geometry(), 42, "clustered")
    other, _ = generate(geometry(), 43, "clustered")
    assert first.digest() == again.digest() and observed == observed_again
    assert first.digest() != other.digest()
    assert len(first.probes) == 100 and len(first.vectors) == ROWS
    norms = [sum(x * x for x in vector) ** 0.5 for _, vector, _ in first.vectors]
    assert max(abs(n - 1) for n in norms) < study_module.NORM_TOLERANCE


def test_geometry_parameters_drive_separation_correlation_and_skew():
    clustered, tight = generate(geometry(rows=1000), 42, "clustered")
    _, skewed = generate(geometry(rows=1000, skew=1.2), 42, "skewed")
    _, loose = generate(geometry(rows=1000, separation=0.5, correlation=0.0), 42, "loose")
    assert tight.within_cosine_mean > loose.within_cosine_mean + 0.4
    assert tight.category_agreement > 0.9 > loose.category_agreement
    assert max(skewed.cluster_sizes) > 2 * max(tight.cluster_sizes) * 0.9
    assert max(skewed.cluster_sizes) / 1000 > 0.2 > max(tight.cluster_sizes) / 1000
    assert {name for _, _, name in clustered.vectors} <= {f"category_{i:02d}" for i in range(1, 17)}


@pytest.mark.parametrize(
    "categories",
    [
        [""],
        ["category_01' OR '1'='1"],
        ["category_01", "category_01"],
        ["category_02", "category_01"],
        ["c" * 51],
        ["Category_01"],
        [f"c{i:02d}" for i in range(33)],
    ],
)
def test_invalid_filters_never_reach_sql(categories):
    with pytest.raises(ValidationError):
        Filter(categories=categories)


def test_selectivity_bands_are_disjoint_and_ordered():
    bands = [(t * (1 - RELATIVE_SELECTIVITY_TOLERANCE), t * (1 + RELATIVE_SELECTIVITY_TOLERANCE)) for _, t in LEVELS]
    assert all(a[1] < b[0] for a, b in zip(bands, bands[1:], strict=False))


def test_selection_pairs_each_target_with_multi_and_collapsed_cells_within_tolerance():
    counts = {f"category_{i:02d}": 10 for i in range(1, 11)}
    picked = {(s.kind, s.level): (s.categories, s.count) for s in plan_selections(counts, 100)}
    assert picked[("unfiltered", None)] == ([], 100)
    for level, target in LEVELS:
        categories, count = picked[("multi", level)]
        assert len(categories) >= 2 and picked[("collapsed", level)] == (categories, count)
        assert abs(count / 100 - target) <= RELATIVE_SELECTIVITY_TOLERANCE * target
    assert picked[("multi", "sparse")][1] == 20 and picked[("multi", "broad")][1] == 80


def test_selection_fails_instead_of_widening_tolerance():
    with pytest.raises(ValueError, match="within tolerance"):
        plan_selections({"category_01": 50, "category_02": 50, "category_03": 100}, 200)
    with pytest.raises(ValueError, match="at least three"):
        plan_selections({"category_01": 50, "category_02": 50}, 100)


def test_study_measures_matched_probes_with_requested_and_actual_counts(study):
    cohort = study.plan.orders()[0]
    for regime in study.regimes:
        assert [c.kind for c in regime.cells] == ["unfiltered"] + ["multi", "collapsed"] * 3
        for cell in regime.cells:
            assert cell.k == K and [x.probe for x in cell.lookups] == cohort
            for lookup in cell.lookups:
                assert len(lookup.ids) == min(K, lookup.eligible) and lookup.eligible == cell.actual_count
            if cell.level:
                assert abs(cell.actual_fraction - cell.requested_fraction) <= cell.tolerance
        for multi, collapsed in zip(regime.cells[1::2], regime.cells[2::2], strict=True):
            assert multi.filter == collapsed.filter
            for a, b in zip(multi.lookups, collapsed.lookups, strict=True):
                assert a.scores == pytest.approx(b.scores, abs=2e-6)


def test_regimes_have_distinct_corpora_and_statistics(study):
    digests = {r.content_digest for r in study.regimes}
    assert len(digests) == 3
    clustered = study.regimes[1].stats
    uniform = study.regimes[0].stats
    assert clustered.neighbor_category_agreement > uniform.neighbor_category_agreement
    assert study.regimes[2].stats.top_share > clustered.top_share


def test_edges_cover_empty_few_boundary_and_ties(study):
    cases = {c.name: c for c in study.edges.cases}
    assert cases["empty"].eligible == 0 and all(not x.ids for x in cases["empty"].lookups)
    assert 0 < cases["few"].eligible < cases["few"].k
    assert cases["boundary"].eligible == cases["boundary"].k
    assert all(x.tied_cutoff and len(set(x.scores)) == 1 for x in cases["ties"].lookups)
    assert len(study.edges.invalid_filters) == len(study_module.INVALID_FILTERS)


def test_filtered_ann_is_declared_unsupported_and_cannot_be_flipped(study):
    assert study.filtered_ann == "unsupported"
    payload = study.model_dump_json().replace('"unsupported"', '"supported"')
    with pytest.raises(ValidationError):
        Study.model_validate_json(payload)
    with pytest.raises(ValueError, match="explicitly unsupported"):
        Study.model_validate(study.model_copy(update={"filtered_ann_reason": "supported"}).model_dump(), strict=False)


def test_reload_is_strict_and_regenerates_identity(study):
    restored = load_study(study.model_dump_json(indent=2))
    assert restored == study
    tampered = study.model_dump_json().replace(study.regimes[1].content_digest, "0" * 64)
    with pytest.raises(ValueError, match="no longer matches"):
        load_study(tampered)
    with pytest.raises(ValidationError):
        Study.model_validate_json(study.model_dump_json().replace('"probes":2', '"probes":2,"extra":1', 1))


def test_reload_rejects_inconsistent_eligible_counts_and_order(study):
    regime = study.regimes[1].model_copy(deep=True)
    cell = next(c for c in regime.cells if c.kind == "multi")
    broken = cell.model_dump()
    broken["lookups"][0]["scores"] = sorted(broken["lookups"][0]["scores"])
    with pytest.raises(ValidationError, match="descending"):
        Cell.model_validate(broken)
    broken = cell.model_dump()
    broken["actual_fraction"] = min(1.0, cell.actual_fraction + 0.5)
    with pytest.raises(ValidationError):
        Cell.model_validate(broken)


def test_cross_regime_and_cross_identity_comparisons_fail(study):
    baseline, clustered, _ = study.regimes
    with pytest.raises(ValueError, match="across regimes"):
        baseline.require_match(clustered)
    study.require_match(study)
    mutated = study.model_copy(deep=True)
    mutated.regimes[0] = mutated.regimes[0].model_copy(update={"data_identity": "different"})
    with pytest.raises(ValueError, match="differ"):
        study.require_match(mutated)


def test_oracle_rejects_a_corpus_that_disagrees_with_the_database():
    corpus, _ = generate(geometry(), 42, "clustered")
    with duckdb.connect() as conn:
        load_corpus(conn, corpus)
        stale = read_corpus(conn)
        conn.execute("UPDATE vectors SET category = 'category_99' WHERE id = 1")
        with pytest.raises(ValueError, match="Corpus changed"):
            require_digest(conn, corpus.digest())
        selection = Filter(categories=["category_99"])
        with pytest.raises(ValueError, match="Incorrect number"):
            run_lookup(conn, stale, selection, 1, K)


def test_oracle_rejects_wrong_ordering_from_the_database():
    corpus, _ = generate(geometry(), 42, "clustered")
    with duckdb.connect() as conn:
        load_corpus(conn, corpus)
        stale = read_corpus(conn)
        top = run_lookup(conn, stale, Filter(categories=[]), 1, K)[0].ids[0]
        conn.execute(
            "UPDATE vectors SET embedding = CAST(list_transform(embedding, lambda x: -x) AS REAL[64]) WHERE id = ?",
            [top],
        )
        with pytest.raises(ValueError):
            run_lookup(conn, stale, Filter(categories=[]), 1, K)


def test_study_plan_must_match_the_synthetic_input_contract():
    with pytest.raises(ValueError, match="scale 0.001"):
        run_study(Plan(probes=1, passes=2, seed=42, dimensions=64, scale=0.001), synthetic_stand_in)


def test_edge_corpus_is_reproducible():
    assert edge_corpus(42).digest() == edge_corpus(42).digest() != edge_corpus(7).digest()
    assert measure_edges(42).content_digest == edge_corpus(42).digest()


def test_cli_refuses_to_overwrite_output(tmp_path, monkeypatch):
    output = tmp_path / "study.json"
    output.write_text("keep")
    monkeypatch.setattr(sys, "argv", ["vector_filter_study", str(output)])
    with pytest.raises(SystemExit) as raised:
        study_module.main()
    assert raised.value.code == 2 and output.read_text(encoding="utf-8") == "keep"
