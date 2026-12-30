from datetime import datetime

import benchbox_datagen
import pytest

from benchbox.core.flightdata.benchmark import FlightDataBenchmark
from benchbox.core.native_table_parts import PartUsageError
from benchbox.core.part_source import check_generator_settings, resolve_generator_settings, source_metadata
from benchbox.core.tpch_skew.benchmark import TPCHSkewBenchmark
from benchbox.core.tpch_skew.skew_config import SkewPreset
from benchbox.utils.datagen_contract import new_output_stamp
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

VERSION = str(benchbox_datagen.__version__)


def test_flightdata_metadata_matches_ordinary_manifest(tmp_path):
    benchmark = FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=11)
    benchmark.generate_data()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)

    metadata = source_metadata("flightdata", 0.01, {}, VERSION, new_output_stamp("flightdata", 0.01))

    assert metadata == {"source_provenance": manifest["source_provenance"]}


@pytest.mark.parametrize("preset", [None, *(preset.value for preset in SkewPreset)])
def test_skew_metadata_matches_ordinary_manifest(tmp_path, preset):
    benchmark = TPCHSkewBenchmark(scale_factor=0.01, output_dir=tmp_path, datagen_backend="native", skew_preset=preset)
    benchmark.generate_data()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    seed, options = resolve_generator_settings(
        "tpch_skew", 0.01, None, {} if preset is None else {"skew_preset": preset}
    )

    metadata = source_metadata("tpch_skew", 0.01, options, VERSION, new_output_stamp("tpch_skew", 0.01))

    assert options == manifest["native_options"]
    assert seed == manifest.get("native_seed")
    assert {key: manifest.get(key) for key in metadata} == metadata


def test_other_benchmarks_contribute_nothing():
    assert source_metadata("tpch", 1.0, {}, VERSION, {}) == {}


def test_defaults_keep_the_identity_of_existing_part_sets():
    start = datetime(2024, 1, 1)
    defaults = {"num_hosts": 10, "duration_days": 2, "interval_seconds": 10, "start_time": start}
    assert resolve_generator_settings("tsbs_devops", 0.01, 7, {}) == (7, {})
    assert resolve_generator_settings("tsbs_devops", 0.01, None, defaults) == (None, {})
    assert resolve_generator_settings("vector_search", 0.01, None, {}) == (None, {"dimensions": 128})
    assert resolve_generator_settings("tpch", 0.01, None, {}) == (None, {})


@pytest.mark.parametrize(
    ("suite", "seed", "requested", "message"),
    [
        ("tpch", None, {"tpch_refresh_functions": True}, "supported: none"),
        ("tsbs_devops", None, {"force_regenerate": True}, "force_regenerate is not supported"),
        ("tsbs_devops", None, {"num_hosts": 0}, "num_hosts must be at least 1"),
        ("tsbs_devops", 1, {"seed": 2}, "Conflicting seeds"),
        ("tsbs_devops", -1, {}, "Seed -1 is outside"),
        ("vector_search", None, {"dimensions": 0}, "dimensions, got 0"),
        ("tpch_skew", None, {"skew_preset": "sideways"}, "sideways"),
        ("tpch_skew", 3, {}, "not seeded"),
    ],
)
def test_settings_the_writer_cannot_honor_are_refused(suite, seed, requested, message):
    with pytest.raises(PartUsageError, match=message):
        resolve_generator_settings(suite, 0.01, seed, requested)


@pytest.mark.parametrize(
    ("suite", "options"),
    [("tpch_skew", {"skew_factor": 0.123}), ("vector_search", {}), ("vector_search", {"x": 1})],
)
def test_recorded_options_must_be_ones_this_release_can_reproduce(suite, options):
    with pytest.raises(PartUsageError):
        check_generator_settings(suite, None, options)
