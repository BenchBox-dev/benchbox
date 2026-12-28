import benchbox_datagen
import pytest

from benchbox.core.flightdata.benchmark import FlightDataBenchmark
from benchbox.core.part_source import skew_settings, source_metadata
from benchbox.core.tpch_skew.benchmark import TPCHSkewBenchmark
from benchbox.utils.datagen_contract import new_output_stamp
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

VERSION = str(benchbox_datagen.__version__)


def test_flightdata_metadata_matches_ordinary_manifest(tmp_path):
    benchmark = FlightDataBenchmark(scale_factor=0.01, output_dir=tmp_path, seed=11)
    benchmark.generate_data()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)

    metadata = source_metadata("flightdata", 0.01, 11, VERSION, new_output_stamp("flightdata", 0.01))

    assert metadata == {"source_provenance": manifest["source_provenance"]}


def test_skew_metadata_matches_ordinary_manifest(tmp_path):
    benchmark = TPCHSkewBenchmark(scale_factor=0.01, output_dir=tmp_path, datagen_backend="native")
    benchmark.generate_data()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    seed, options = skew_settings(1234)

    metadata = source_metadata("tpch_skew", 0.01, seed, VERSION, new_output_stamp("tpch_skew", 0.01))

    assert options == manifest["native_options"]
    assert seed == manifest.get("native_seed")
    assert {key: manifest.get(key) for key in metadata} == metadata


def test_other_benchmarks_contribute_nothing():
    assert source_metadata("tpch", 1.0, None, VERSION, {}) == {}
