import logging

import pytest

from benchbox.core.joinorder_synthetic.benchmark import JoinOrderSyntheticBenchmark

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_core_verbose_logs_info(caplog):
    caplog.set_level(logging.INFO, logger="benchbox.core.joinorderbenchmark")
    b = JoinOrderSyntheticBenchmark(scale_factor=0.01, output_dir="/tmp/joinorder_synthetic", verbose=1)
    with caplog.at_level(logging.INFO, logger=b.logger.name):
        b.data_generator.generate_data = list
        b.generate_data()

        assert any("Generating synthetic Join Order data" in r.message for r in caplog.records)


def test_core_very_verbose_logs_debug(caplog):
    caplog.set_level(logging.DEBUG, logger="benchbox.core.joinorderbenchmark")
    b = JoinOrderSyntheticBenchmark(scale_factor=0.01, output_dir="/tmp/joinorder_synthetic", verbose=2)
    with caplog.at_level(logging.DEBUG, logger=b.logger.name):
        b.data_generator.generate_data = list
        b.generate_data()

        assert b.very_verbose
        assert any("Generating synthetic Join Order data" in r.message for r in caplog.records)
        assert any("Generated 0 data files" in r.message for r in caplog.records)
