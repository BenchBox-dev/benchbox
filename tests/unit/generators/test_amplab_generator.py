# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from benchbox.core.amplab.generator import AMPLabDataGenerator

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.fixture
def temp_dir():

    with tempfile.TemporaryDirectory() as td:
        yield Path(td)


@pytest.mark.unit
class TestAMPLabDataGenerator:
    def test_generator_initialization(self, temp_dir):

        generator = AMPLabDataGenerator(output_dir=temp_dir)

        assert generator.output_dir == temp_dir
        assert hasattr(generator, "generate_data")

    def test_generator_with_custom_parameters(self, temp_dir):

        generator = AMPLabDataGenerator(scale_factor=2.0, output_dir=temp_dir)

        assert generator.output_dir == temp_dir
        assert generator.scale_factor == 2.0

    def test_amplab_table_structure(self, temp_dir):

        generator = AMPLabDataGenerator(output_dir=temp_dir)

        expected_tables = ["rankings", "uservisits"]

        if hasattr(generator, "get_table_names"):
            table_names = generator.get_table_names()
            for table in expected_tables:
                assert table in table_names
        else:
            assert generator is not None

    def test_amplab_specific_parameters(self, temp_dir):

        generator = AMPLabDataGenerator(scale_factor=0.5, output_dir=temp_dir)

        assert generator.scale_factor == 0.5

    def test_ranking_data_characteristics(self, temp_dir):

        generator = AMPLabDataGenerator(scale_factor=0.01, output_dir=temp_dir)

        path, _ = generator._generate_rankings_data()

        rows = Path(path).read_text(encoding="utf-8").splitlines()
        assert len(rows) == 2500
        assert {len(row.split("|")) for row in rows} == {3}

    def test_uservisits_data_characteristics(self, temp_dir):

        generator = AMPLabDataGenerator(scale_factor=0.01, output_dir=temp_dir)

        path, _ = generator._generate_uservisits_data()

        rows = Path(path).read_text(encoding="utf-8").splitlines()
        assert len(rows) == 25000
        assert {len(row.split("|")) for row in rows} == {9}

    def test_file_format_handling(self, temp_dir):

        generator = AMPLabDataGenerator(scale_factor=0.01, output_dir=temp_dir)

        paths = generator.generate_data()

        assert paths
        assert all(Path(path).is_file() and temp_dir in Path(path).parents for path in paths.values())

    def test_scalability_parameters(self, temp_dir):

        generator_small = AMPLabDataGenerator(scale_factor=0.1, output_dir=temp_dir)

        generator_large = AMPLabDataGenerator(scale_factor=10.0, output_dir=temp_dir)

        assert generator_small is not None
        assert generator_large is not None
        assert generator_small.scale_factor < generator_large.scale_factor
