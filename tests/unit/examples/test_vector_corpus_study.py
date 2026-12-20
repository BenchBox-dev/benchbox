import gzip
import random
import struct
from hashlib import sha256

import pytest

from examples.use_cases.vector_corpus_study import (
    APPROVED,
    Corpus,
    CorpusError,
    Measurement,
    Plan,
    Spec,
    Split,
    export_study,
    load_corpus,
    load_study,
    oracles,
    run_study,
    verify_scores,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

DIMENSIONS = 4
ROWS = 40
CORPUS = 25
PROBES = 5
SECRET = "secret-token"


def good_rows() -> list[str]:
    rng = random.Random(7)
    return [
        f"{SECRET}{i} " + " ".join(f"{rng.uniform(-1, 1):.6f}" for _ in range(DIMENSIONS)) for i in range(1, ROWS + 1)
    ]


def write_archive(tmp_path, rows, header=f"{ROWS} {DIMENSIONS}", name="fixture.gz"):
    path = tmp_path / name
    path.write_bytes(gzip.compress(("\n".join([header, *rows]) + "\n").encode(), mtime=0))
    return path


def spec_for(path, rows=ROWS) -> Spec:
    return Spec(
        source_id="fixture",
        format="word2vec-text-gzip",
        sha256=sha256(path.read_bytes()).hexdigest(),
        rows=rows,
        dimensions=DIMENSIONS,
        corpus_rows=CORPUS,
        probes=PROBES,
    )


def replaced(rows, index, text):
    return [*rows[:index], text, *rows[index + 1 :]]


def test_approved_source_is_pinned():
    assert APPROVED.sha256 == "5c55f98957aa9fed8d2ac5fb1dcff57af3b23c5a3ee7af3f7945f8d49198eb24"
    assert (APPROVED.rows, APPROVED.dimensions, APPROVED.corpus_rows, APPROVED.probes) == (400000, 50, 2000, 20)


def test_split_is_first_rows_then_next_distinct_probes_in_float32(tmp_path):
    path = write_archive(tmp_path, good_rows())
    corpus = load_corpus(path, spec_for(path))
    assert len(corpus.vectors) == CORPUS
    assert corpus.split.probe_rows == tuple(range(CORPUS + 1, CORPUS + PROBES + 1))
    assert not set(corpus.split.probe_rows) & set(range(1, CORPUS + 1))
    first = [float(v) for v in good_rows()[0].split()[1:]]
    assert corpus.vectors[0] == list(struct.unpack("<4f", struct.pack("<4f", *first)))
    assert corpus.vectors[0] != first
    assert corpus.archive_bytes == path.stat().st_size


def test_probes_duplicating_the_corpus_or_each_other_are_skipped_and_recorded(tmp_path):
    rows = good_rows()
    rows[CORPUS] = f"dup-a {rows[0].split(' ', 1)[1]}"
    rows[CORPUS + 2] = f"dup-b {rows[CORPUS + 1].split(' ', 1)[1]}"
    path = write_archive(tmp_path, rows)
    split = load_corpus(path, spec_for(path)).split
    assert split.skipped_duplicate_rows == (CORPUS + 1, CORPUS + 3)
    assert split.probe_rows == (CORPUS + 2, CORPUS + 4, CORPUS + 5, CORPUS + 6, CORPUS + 7)


def test_digest_is_checked_before_any_parsing(tmp_path):
    path = write_archive(tmp_path, good_rows())
    other = spec_for(path).model_copy(update={"sha256": "0" * 64})
    with pytest.raises(CorpusError, match="SHA-256"):
        load_corpus(path, other)


@pytest.mark.parametrize(
    ("label", "rows", "header"),
    [
        ("header-rows", good_rows(), f"{ROWS + 1} {DIMENSIONS}"),
        ("header-dimensions", good_rows(), f"{ROWS} {DIMENSIONS + 1}"),
        ("short-row", replaced(good_rows(), 3, f"{SECRET}4 0.1 0.2 0.3"), f"{ROWS} {DIMENSIONS}"),
        ("missing-token", replaced(good_rows(), 3, "0.1 0.2 0.3 0.4"), f"{ROWS} {DIMENSIONS}"),
        ("garbage", replaced(good_rows(), 30, f"{SECRET}31 0.1 oops 0.3 0.4"), f"{ROWS} {DIMENSIONS}"),
        ("nan-corpus", replaced(good_rows(), 3, f"{SECRET}4 0.1 nan 0.3 0.4"), f"{ROWS} {DIMENSIONS}"),
        ("inf-tail", replaced(good_rows(), ROWS - 1, f"{SECRET}40 0.1 -inf 0.3 0.4"), f"{ROWS} {DIMENSIONS}"),
        ("float32-overflow", replaced(good_rows(), 3, f"{SECRET}4 1e39 0.2 0.3 0.4"), f"{ROWS} {DIMENSIONS}"),
        ("zero-norm", replaced(good_rows(), 3, f"{SECRET}4 0 0 0 0"), f"{ROWS} {DIMENSIONS}"),
        ("blank-row", replaced(good_rows(), 35, ""), f"{ROWS} {DIMENSIONS}"),
        ("truncated", good_rows()[:-2], f"{ROWS} {DIMENSIONS}"),
        ("duplicate-token", replaced(good_rows(), 4, f"{SECRET}1 0.9 0.8 0.7 0.6"), f"{ROWS} {DIMENSIONS}"),
        (
            "duplicate-corpus-vector",
            replaced(good_rows(), 4, f"x {good_rows()[0].split(' ', 1)[1]}"),
            f"{ROWS} {DIMENSIONS}",
        ),
    ],
)
def test_malformed_sources_are_rejected_without_leaking_tokens_or_values(tmp_path, label, rows, header):
    path = write_archive(tmp_path, rows, header)
    with pytest.raises(CorpusError) as caught:
        load_corpus(path, spec_for(path))
    text = str(caught.value)
    assert SECRET not in text and "oops" not in text and "1e39" not in text, label
    assert caught.value.__context__ is None or caught.value.__suppress_context__


def test_source_without_enough_distinct_probes_is_rejected(tmp_path):
    rows = good_rows()
    duplicate = rows[0].split(" ", 1)[1]
    rows = [*rows[: CORPUS + 1], *(f"d{i} {duplicate}" for i in range(ROWS - CORPUS - 1))]
    path = write_archive(tmp_path, rows[:ROWS])
    with pytest.raises(CorpusError, match="distinct held-out probes"):
        load_corpus(path, spec_for(path))


def test_non_gzip_archive_with_matching_digest_is_rejected(tmp_path):
    path = tmp_path / "plain.gz"
    path.write_bytes(b"not gzip")
    with pytest.raises(CorpusError, match="gzip"):
        load_corpus(path, spec_for(path))


@pytest.mark.parametrize(
    ("probe_rows", "skipped"),
    [
        ((CORPUS,), ()),
        ((CORPUS + 1, CORPUS + 3), ()),
        ((CORPUS + 2, CORPUS + 3), ()),
        ((CORPUS + 2,), (CORPUS + 1, CORPUS + 2)),
    ],
)
def test_split_rejects_overlap_and_gaps(probe_rows, skipped):
    with pytest.raises(ValueError, match="without overlap or gaps"):
        Split(
            rule="first-rows-corpus-next-distinct-probes-v1",
            corpus_rows=CORPUS,
            probe_rows=probe_rows,
            skipped_duplicate_rows=skipped,
            corpus_sha256="a" * 64,
            probe_sha256="b" * 64,
        )


def test_split_is_immutable():
    split = Split(
        rule="first-rows-corpus-next-distinct-probes-v1",
        corpus_rows=CORPUS,
        probe_rows=(CORPUS + 1,),
        skipped_duplicate_rows=(),
        corpus_sha256="a" * 64,
        probe_sha256="b" * 64,
    )
    with pytest.raises(ValueError):
        split.corpus_rows = 1


def test_plan_orders_keep_the_fixed_cohort_first_and_are_deterministic():
    plan = Plan(passes=3, seed=9)
    orders = plan.orders(PROBES)
    assert orders[0] == list(range(1, PROBES + 1))
    assert all(sorted(order) == orders[0] for order in orders)
    assert orders == Plan(passes=3, seed=9).orders(PROBES)


def test_oracle_score_check_rejects_ineligible_and_wrong_scores(tmp_path):
    path = write_archive(tmp_path, good_rows())
    corpus = load_corpus(path, spec_for(path))
    oracle = oracles(corpus)[1]
    ids = oracle.ordered[:2]
    verify_scores(oracle, [(i, oracle.scores[i]) for i in ids])
    with pytest.raises(ValueError, match="disagrees"):
        verify_scores(oracle, [(ids[0], oracle.scores[ids[0]] + 0.01)])
    with pytest.raises(ValueError, match="disagrees"):
        verify_scores(oracle, [(10_000, 0.5)])


def test_measurement_requires_exact_oracle_agreement():
    with pytest.raises(ValueError):
        Measurement(operator="HNSW_INDEX_SCAN", exact_ms=1.0, indexed_ms=1.0, recall_at_10=1.0, exact_recall_at_10=0.9)


@pytest.fixture(scope="module")
def measured(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("corpus")
    path = write_archive(tmp_path, good_rows())
    spec = spec_for(path)
    study = run_study(path, Plan(passes=2, seed=3), spec)
    if study.skipped:
        pytest.skip(study.skipped)
    return path, spec, study


def test_study_scores_every_probe_against_the_independent_oracle(measured):
    _, _, study = measured
    summary = study.summary()
    assert summary["successes"] == summary["requested"] == PROBES * 2
    assert summary["missing_probes"] == []
    assert summary["first_pass"]["exact_recall_at_10"] == 1.0
    assert 0 <= summary["first_pass"]["recall_at_10"] <= 1
    assert study.validation.rows_validated == ROWS


def test_export_reloads_strictly_and_contains_no_tokens_vectors_or_overwrites(measured, tmp_path):
    path, spec, study = measured
    output = tmp_path / "study.json"
    assert export_study(study, output) == study
    text = output.read_text(encoding="utf-8")
    assert SECRET not in text
    assert not any(row.split(" ", 1)[1].split()[0] in text for row in good_rows()[:CORPUS])
    with pytest.raises(FileExistsError):
        export_study(study, output)
    with pytest.raises(ValueError, match="approved source"):
        load_study(output)
    assert load_study(output, spec) == study


def test_reload_rejects_tampered_exports(measured):
    _, _, study = measured
    data = study.model_dump(mode="json")
    for mutate in (
        lambda d: d["passes"][0].reverse(),
        lambda d: d["split"].update(probe_rows=[1, *d["split"]["probe_rows"][1:]]),
        lambda d: d["passes"][0][0]["measurement"].update(exact_recall_at_10=0.9),
        lambda d: d["validation"].update(rows_validated=1),
        lambda d: d.update(extra=1),
    ):
        tampered = study.model_dump(mode="json")
        mutate(tampered)
        with pytest.raises(ValueError):
            type(study).model_validate_json(__import__("json").dumps(tampered))
    assert type(study).model_validate_json(__import__("json").dumps(data)) == study


def test_matched_comparison_requires_identical_workload_and_complete_runs(measured):
    _, _, study = measured
    study.require_match(study.model_copy(update={"copy_ms": 99.0}))
    with pytest.raises(ValueError, match="differ"):
        study.require_match(study.model_copy(update={"duckdb_version": "0"}))
    with pytest.raises(ValueError, match="differ"):
        study.require_match(study.model_copy(update={"plan": Plan(passes=2, seed=4)}))
    first = study.passes[0][0]
    failed = first.model_copy(update={"status": "failed", "measurement": None, "reason": "x"})
    broken = study.model_copy(update={"passes": [[failed, *study.passes[0][1:]], *study.passes[1:]]})
    with pytest.raises(ValueError, match="Incomplete"):
        study.require_match(broken)


def test_corpus_dataclass_is_not_a_token_carrier():
    assert set(Corpus.__dataclass_fields__) == {"vectors", "probes", "split", "archive_bytes"}
