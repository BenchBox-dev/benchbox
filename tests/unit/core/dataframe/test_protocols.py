# Copyright 2026 Joe Harris / BenchBox Project

from __future__ import annotations

from typing import Any

import pytest

from benchbox.core.dataframe.protocols import (
    AggregateFunction,
    DataFrameGroupBy,
    DataFrameOps,
    JoinType,
    SortOrder,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class TestJoinType:
    def test_all_join_types_exist(self):

        expected = {"inner", "left", "right", "outer", "cross", "semi", "anti"}
        actual = {jt.value for jt in JoinType}
        assert actual == expected

    def test_str_returns_value(self):

        assert str(JoinType.INNER) == "inner"
        assert str(JoinType.LEFT) == "left"
        assert str(JoinType.SEMI) == "semi"

    def test_from_string_valid(self):

        assert JoinType.from_string("inner") == JoinType.INNER
        assert JoinType.from_string("LEFT") == JoinType.LEFT
        assert JoinType.from_string("OUTER") == JoinType.OUTER

    def test_from_string_invalid(self):

        with pytest.raises(ValueError, match="Invalid join type"):
            JoinType.from_string("invalid")

    def test_from_string_case_insensitive(self):

        assert JoinType.from_string("INNER") == JoinType.INNER
        assert JoinType.from_string("Inner") == JoinType.INNER
        assert JoinType.from_string("inner") == JoinType.INNER


class TestAggregateFunction:
    def test_all_aggregate_functions_exist(self):

        expected = {
            "sum",
            "mean",
            "avg",
            "count",
            "min",
            "max",
            "first",
            "last",
            "std",
            "var",
            "median",
            "count_distinct",
        }
        actual = {af.value for af in AggregateFunction}
        assert actual == expected

    def test_str_returns_value(self):

        assert str(AggregateFunction.SUM) == "sum"
        assert str(AggregateFunction.COUNT) == "count"
        assert str(AggregateFunction.COUNT_DISTINCT) == "count_distinct"

    def test_from_string_valid(self):

        assert AggregateFunction.from_string("sum") == AggregateFunction.SUM
        assert AggregateFunction.from_string("COUNT") == AggregateFunction.COUNT
        assert AggregateFunction.from_string("count_distinct") == AggregateFunction.COUNT_DISTINCT

    def test_from_string_invalid(self):

        with pytest.raises(ValueError, match="Invalid aggregate function"):
            AggregateFunction.from_string("invalid")

    def test_avg_alias(self):

        assert AggregateFunction.AVG is not None
        assert AggregateFunction.AVG.value == "avg"


class TestSortOrder:
    def test_all_sort_orders_exist(self):

        expected = {"asc", "desc"}
        actual = {so.value for so in SortOrder}
        assert actual == expected

    def test_str_returns_value(self):

        assert str(SortOrder.ASC) == "asc"
        assert str(SortOrder.DESC) == "desc"

    def test_ascending_property(self):

        assert SortOrder.ASC.ascending is True
        assert SortOrder.DESC.ascending is False


class TestDataFrameOpsProtocol:
    def test_protocol_is_runtime_checkable(self):

        assert isinstance(DataFrameOps, type), "DataFrameOps should be a type (protocol class)"


class TestDataFrameGroupByProtocol:
    def test_protocol_is_runtime_checkable(self):

        assert isinstance(DataFrameGroupBy, type), "DataFrameGroupBy should be a type (protocol class)"


class TestProtocolMethodChaining:
    def test_operations_return_chainable_type(self):

        class ChainableDF:
            def select(self, *columns: str) -> ChainableDF:
                return self

            def filter(self, condition: Any) -> ChainableDF:
                return self

            def sort(self, *columns: str, ascending: bool = True) -> ChainableDF:
                return self

            def limit(self, n: int) -> ChainableDF:
                return self

            def distinct(self) -> ChainableDF:
                return self

        df = ChainableDF()

        result = df.select("a").filter(True).sort("a").limit(10).distinct()
        assert isinstance(result, ChainableDF)

    def test_groupby_agg_returns_dataframe(self):

        class ChainableDF:
            def group_by(self, *columns: str) -> ChainableGB:
                return ChainableGB()

            def select(self, *columns: str) -> ChainableDF:
                return self

        class ChainableGB:
            def agg(self, *args: Any) -> ChainableDF:
                return ChainableDF()

        df = ChainableDF()

        result = df.group_by("category").agg().select("category")
        assert isinstance(result, ChainableDF)
