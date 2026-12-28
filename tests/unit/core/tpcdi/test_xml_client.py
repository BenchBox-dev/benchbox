from __future__ import annotations

import pytest

from benchbox.core.tpcdi import xml_client
from benchbox.core.tpcdi.etl.staging import STEPS_BY_NAME

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]

CUSTOMER_MGMT_SQL = STEPS_BY_NAME["customer_mgmt"].path.read_text(encoding="utf-8")

DOCUMENT = """<?xml version="1.0" encoding="UTF-8"?>
<TPCDI:Actions xmlns:TPCDI="http://www.tpc.org/tpc-di">
  <TPCDI:Action ActionType="NEW" ActionTS="2020-01-01T10:00:00">
    <Customer C_ID="11" C_TAX_ID="123" C_GNDR="M" C_TIER="1" C_DOB="1980-02-03">
      <Name><C_L_NAME>Doe</C_L_NAME><C_F_NAME>Jane</C_F_NAME><C_M_NAME></C_M_NAME></Name>
      <Address><C_ADLINE1>1 Main</C_ADLINE1><C_CITY>Town</C_CITY></Address>
      <ContactInfo><C_PRIM_EMAIL>a@b.c</C_PRIM_EMAIL><C_PHONE_1><C_AREA_CODE>212</C_AREA_CODE></C_PHONE_1></ContactInfo>
      <Account CA_ID="5" CA_TAX_ST="1"><CA_B_ID>9</CA_B_ID><CA_NAME>Main</CA_NAME></Account>
    </Customer>
  </TPCDI:Action>
  <TPCDI:Action ActionType="UPDACC" ActionTS="2020-01-02T10:00:00">
    <Customer C_ID="11"><Account CA_ID="5"/></Customer>
  </TPCDI:Action>
</TPCDI:Actions>
"""


@pytest.fixture(scope="module")
def spec() -> xml_client.XmlFieldSpec:
    return xml_client.field_spec(CUSTOMER_MGMT_SQL)


@pytest.fixture
def rows(spec, tmp_path):
    path = tmp_path / "CustomerMgmt.xml"
    path.write_text(DOCUMENT, encoding="utf-8")
    return [dict(zip(spec.columns, row, strict=True)) for row in xml_client.parse_rows(spec, path)]


def test_the_field_list_is_read_from_the_canonical_sql(spec):
    assert spec.action == "Action"
    assert len(spec.columns) == CUSTOMER_MGMT_SQL.count("xml_extract_text(") == 36
    assert spec.columns[:5] == ("actiontype", "actionts", "customerid", "taxid", "gender")
    assert spec.columns[-1] == "nat_tx_id"


def test_each_action_yields_one_row_of_attributes_and_child_text(rows):
    assert len(rows) == 2
    first = rows[0]
    assert (first["actiontype"], first["actionts"]) == ("NEW", "2020-01-01T10:00:00")
    assert (first["customerid"], first["taxid"], first["gender"], first["tier"], first["dob"]) == (
        "11",
        "123",
        "M",
        "1",
        "1980-02-03",
    )
    assert (first["accountid"], first["taxstatus"], first["brokerid"], first["accountdesc"]) == (
        "5",
        "1",
        "9",
        "Main",
    )
    assert (first["lastname"], first["firstname"], first["city"], first["email1"]) == ("Doe", "Jane", "Town", "a@b.c")
    assert first["phone1_area"] == "212"


def test_an_empty_element_is_an_empty_string_and_an_absent_one_is_null(rows):
    assert rows[0]["middleinitial"] == ""
    assert rows[0]["addressline2"] is None
    assert rows[0]["phone2_area"] is None
    assert rows[1]["lastname"] is None
    assert rows[1]["accountid"] == "5"


def test_the_arrow_table_keeps_every_column_as_nullable_text(tmp_path):
    pa = pytest.importorskip("pyarrow")
    path = tmp_path / "CustomerMgmt.xml"
    path.write_text(DOCUMENT, encoding="utf-8")

    table = xml_client.parse(CUSTOMER_MGMT_SQL, path)

    assert table.num_rows == 2 and table.num_columns == 36
    assert set(table.schema.types) == {pa.string()}
    assert table.column("middleinitial").to_pylist() == ["", None]


def test_a_document_without_actions_gives_an_empty_table(tmp_path):
    pytest.importorskip("pyarrow")
    path = tmp_path / "empty.xml"
    path.write_text("<TPCDI:Actions xmlns:TPCDI='x'/>", encoding="utf-8")

    table = xml_client.parse(CUSTOMER_MGMT_SQL, path)

    assert table.num_rows == 0 and table.num_columns == 36


def test_only_the_roots_children_are_actions_when_the_path_says_so(spec, tmp_path):
    assert spec.root_children_only
    path = tmp_path / "nested.xml"
    path.write_text(
        "<Actions><Action ActionType='NEW'><Action ActionType='NESTED'/></Action></Actions>",
        encoding="utf-8",
    )

    assert [row[0] for row in xml_client.parse_rows(spec, path)] == ["NEW"]


@pytest.mark.parametrize("path", ["//Customer[@C_ID='1']/@C_ID", "//Customer//C_ID", "/Actions/Action", "count(//a)"])
def test_xpath_forms_outside_the_allowed_set_are_refused(path):
    with pytest.raises(xml_client.XmlPathError, match="unsupported XPath"):
        xml_client.compile_selector(path)


def test_sql_without_the_extraction_functions_is_refused():
    with pytest.raises(xml_client.XmlPathError):
        xml_client.field_spec("SELECT 1")
