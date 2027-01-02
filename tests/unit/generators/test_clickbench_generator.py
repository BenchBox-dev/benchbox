# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import csv
import tempfile
from pathlib import Path

import pytest

from benchbox.core.clickbench.generator import ClickBenchDataGenerator
from benchbox.core.clickbench.schema import HITS_TABLE
from benchbox.utils.data_validation import BenchmarkDataValidator

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.fixture
def temp_dir():

    with tempfile.TemporaryDirectory() as td:
        yield Path(td)


@pytest.mark.unit
class TestClickBenchDataGenerator:
    def test_generator_initialization(self, temp_dir):

        generator = ClickBenchDataGenerator(output_dir=temp_dir)

        assert generator.output_dir == temp_dir
        assert hasattr(generator, "generate_data")

    def test_generator_with_custom_parameters(self, temp_dir):

        generator = ClickBenchDataGenerator(scale_factor=2.0, output_dir=temp_dir)

        assert generator.output_dir == temp_dir
        assert generator.scale_factor == 2.0

    def test_data_validation(self, temp_dir):

        generator = ClickBenchDataGenerator(scale_factor=0.0001, output_dir=temp_dir)

        hits_file = Path(generator.generate_data()["hits"])

        with hits_file.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle, delimiter="|"))
        assert len(rows) == 100
        assert {len(row) for row in rows} == {len(HITS_TABLE["columns"])}

        validator = BenchmarkDataValidator("clickbench", 0.0001)
        assert validator.validate_data_directory(temp_dir).valid

        hits_file.write_text("", encoding="utf-8")
        assert not validator.validate_data_directory(temp_dir).valid


@pytest.mark.unit
class TestGeneratorExtended:
    def test_quote_clickbench_field_matches_minimal_except_empties(self, temp_dir):

        import csv as csv_module
        import io

        from benchbox.core.clickbench.generator import format_clickbench_row, quote_clickbench_field

        assert quote_clickbench_field("") == '""'
        assert quote_clickbench_field(None) == '""'
        assert quote_clickbench_field(0) == "0"
        assert quote_clickbench_field(42) == "42"
        assert quote_clickbench_field("plain") == "plain"
        assert quote_clickbench_field("a|b") == '"a|b"'
        assert quote_clickbench_field('say "hi"') == '"say ""hi"""'
        assert quote_clickbench_field("l1\nl2") == '"l1\nl2"'

        tricky = ["", "x", 7, "a|b", 'q"q', "l1\nl2", "trail ", "  lead", "__NULL__"]
        mine = [quote_clickbench_field(v) for v in tricky]
        parsed = next(csv_module.reader(io.StringIO("|".join(mine)), delimiter="|"))
        assert parsed == ["", "x", "7", "a|b", 'q"q', "l1\nl2", "trail ", "  lead", "__NULL__"]

        assert format_clickbench_row(["a", "", 3]) == 'a|""|3\r\n'

    def test_manifest_records_null_sentinel(self, temp_dir):

        import json

        generator = ClickBenchDataGenerator(output_dir=temp_dir)
        data_file = temp_dir / "hits.csv.gz"
        data_file.write_bytes(b"placeholder")
        generator._table_row_counts = {"hits": 1}

        generator._write_manifest({"hits": data_file})

        manifest = json.loads((temp_dir / "_datagen_manifest.json").read_text())
        metadata = manifest["tables"]["hits"]["formats"]["tbl"][0]["metadata"]
        assert metadata["csv_delimiter"] == "|"
        assert metadata["csv_null_marker"] == "__NULL__"
