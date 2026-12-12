import hashlib
import json
import random
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.datavault.queries import DataVaultQueryManager
from benchbox.core.nyctaxi.queries import NYCTaxiQueryManager
from benchbox.core.tpcds.streams import PermutationMode, TPCDSPermutationGenerator
from benchbox.core.tpcds_obt.queries import TPCDSOBTQueryManager
from benchbox.core.tsbs_devops.queries import QUERIES, TSBSDevOpsQueryManager
from benchbox.utils.native_datagen import bind_datagen_backend

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_FIXTURES = Path(__file__).parents[2] / "fixtures"
_REPLAY = json.loads((_FIXTURES / "dynamic_query_replay.json").read_text(encoding="utf-8"))
_DERIVED = json.loads((_FIXTURES / "derived_query_replay.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("group", _REPLAY["tsbs_devops"])
def test_tsbs_draw_and_source_sql_replay(group: dict[str, Any]) -> None:
    config = group["config"].copy()
    if "start_time" in config:
        config["start_time"] = datetime.fromisoformat(config["start_time"])
    manager = TSBSDevOpsQueryManager(**config)
    for query_id, (expected_draw, expected_hash) in group["cases"].items():
        assert manager._generate_params(QUERIES[query_id], group["overrides"], query_id) == expected_draw, query_id
        assert hashlib.sha256(manager.get_query(query_id, group["overrides"]).encode()).hexdigest() == expected_hash, (
            query_id
        )


@pytest.mark.parametrize("group", _REPLAY["nyctaxi"])
def test_taxi_draw_and_source_sql_replay(group: dict[str, Any]) -> None:
    config = group["config"].copy()
    for key in ("start_date", "end_date"):
        if key in config:
            config[key] = datetime.fromisoformat(config[key])
    manager = NYCTaxiQueryManager(**config)
    for query_id, (expected_draw, expected_hash) in group["cases"].items():
        definition = manager.get_query_info(query_id)
        assert manager._generate_params(definition, group["overrides"], query_id) == expected_draw, query_id
        assert hashlib.sha256(manager.get_query(query_id, group["overrides"]).encode()).hexdigest() == expected_hash, (
            query_id
        )


@pytest.mark.parametrize("case", _REPLAY["tpcds_order"])
def test_tpcds_benchbox_permutation_replay(case: dict[str, Any]) -> None:
    rng_state = random.getstate()
    try:
        generator = TPCDSPermutationGenerator(case["seed"])
        assert generator.generate_permutation(case["input"], PermutationMode(case["mode"])) == case["expected"]
    finally:
        random.setstate(rng_state)


@pytest.mark.parametrize("case", _DERIVED["datavault"])
def test_datavault_replays_parameterized_and_default_sql(case: dict[str, Any]) -> None:
    native = pytest.importorskip("benchbox_datagen")
    manager = DataVaultQueryManager(seed=case["seed"], scale_factor=case["scale_factor"])
    bind_datagen_backend(manager._param_generator, "native", native.__version__)
    sql, draw = manager.get_parameterized_query(case["query_id"], case["stream_id"])
    assert draw.as_dict() == case["params"]
    assert hashlib.sha256(sql.encode()).hexdigest() == case["sha256"]
    assert hashlib.sha256(manager.get_query(case["query_id"]).encode()).hexdigest() == case["default_sha256"]


@pytest.mark.parametrize("case", _DERIVED["tpcds_obt"])
def test_obt_replays_draw_and_statement_projection(case: dict[str, Any]) -> None:
    native = pytest.importorskip("benchbox_datagen")
    manager = TPCDSOBTQueryManager()
    bind_datagen_backend(manager, "native", native.__version__)
    args = {key: case[key] for key in ("seed", "scale_factor", "stream_id")}
    assert manager.drawn_parameters(case["query_id"], **args) == case["params"]
    for query_id, expected_hash in case["sha256"].items():
        sql = manager.get_query(query_id, case["overrides"], **args)
        assert hashlib.sha256(sql.encode()).hexdigest() == expected_hash, query_id


def test_tsbs_rejects_malformed_timestamp_override() -> None:
    with pytest.raises(ValueError):
        TSBSDevOpsQueryManager(seed=42).get_query("double-groupby-5-min", {"end_time": "2024-01-01"})


def test_tsbs_rejects_an_empty_host_population_even_with_override() -> None:
    with pytest.raises(ValueError):
        TSBSDevOpsQueryManager(num_hosts=0, seed=42).get_query("single-host-1-hr", {"hostname": "host_manual"})


@pytest.mark.parametrize(
    ("manager", "query_id"),
    [(TSBSDevOpsQueryManager, "single-host-1-hr"), (NYCTaxiQueryManager, "zone-detail")],
)
def test_window_draws_reject_negative_seeds(
    manager: type[TSBSDevOpsQueryManager] | type[NYCTaxiQueryManager], query_id: str
) -> None:
    with pytest.raises(ValueError):
        manager(seed=-1).get_query(query_id)


def test_taxi_rejects_queries_from_disabled_catalogs() -> None:
    with pytest.raises(ValueError, match="green-borough-trips"):
        NYCTaxiQueryManager(seed=42).get_query("green-borough-trips")
