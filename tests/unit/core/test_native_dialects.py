import pytest

from benchbox.core.manifest_utils import write_delimited_manifest
from benchbox.core.native_dialects import native_entry_metadata

pytestmark = [pytest.mark.unit, pytest.mark.fast]

HEADERED = ("vector_search", "tsbs_devops", "nyctaxi", "flightdata")
HEADERLESS = ("amplab", "clickbench", "coffeeshop")


@pytest.mark.parametrize("key", HEADERED)
def test_header_is_declared_for_the_first_part_only(key):
    assert native_entry_metadata(key, 1)["csv_has_header"] is True
    assert native_entry_metadata(key, 2)["csv_has_header"] is False
    assert native_entry_metadata(key, 9)["csv_has_header"] is False


@pytest.mark.parametrize("key", HEADERLESS)
def test_headerless_benchmarks_never_declare_a_header(key):
    assert native_entry_metadata(key, 1)["csv_has_header"] is False
    assert native_entry_metadata(key, 3)["csv_has_header"] is False


def test_joinorder_declares_no_header_key():
    assert native_entry_metadata("joinorder_synthetic", 1) == {
        "csv_delimiter": ",",
        "csv_null_marker": "",
        "csv_quote": '"',
    }


def test_parts_differ_only_in_header_flag():
    first, later = native_entry_metadata("vector_search", 1), native_entry_metadata("vector_search", 2)
    assert {**first, "csv_has_header": False} == later


@pytest.mark.parametrize(
    ("key", "kwargs"),
    [("amplab", {"null_marker": ""}), ("clickbench", {"null_marker": "__NULL__", "quote": '"'})],
)
def test_matches_ordinary_delimited_manifest_dialect(key, kwargs, tmp_path, monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "benchbox.core.manifest_utils.write_generator_manifest",
        lambda *args, metadata=None, **options: captured.update(metadata=metadata),
    )
    write_delimited_manifest(object(), key, {}, {}, **kwargs)
    assert captured["metadata"] == native_entry_metadata(key, 1)


def test_unknown_benchmark_has_no_dialect():
    assert native_entry_metadata("tpch", 1) is None


def test_result_is_not_shared_between_calls():
    native_entry_metadata("amplab", 1)["csv_delimiter"] = "x"
    assert native_entry_metadata("amplab", 1)["csv_delimiter"] == "|"


def test_part_is_one_based():
    with pytest.raises(ValueError):
        native_entry_metadata("vector_search", 0)
