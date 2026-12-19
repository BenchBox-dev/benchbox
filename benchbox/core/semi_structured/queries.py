from __future__ import annotations

from benchbox.utils.dialect_utils import translate_sql_query

_DOMAIN_PATHS = {
    "read": "request.cache.hits",
    "write": "batch.ingest.bytes",
    "telemetry": "device.reading.value",
    "clickstream": "page.engagement.duration_ms",
    "metadata": "schema.revision.version",
    "ai": "model.usage.tokens",
}
_NATIVE_LAYOUTS = {"unshredded", "envelope", "deep", "mixed"}
_STRUCT_OMISSIONS = {"SS15", "SS16", "SS17"}
_REGIONS = {"apac": "Asia Pacific", "eu": "Europe", "us": "United States"}
_EPOCH_HOUR_US = 3_600_000_000


def _field(layout: str, path: str, sql_type: str | None = None, root: str = "data") -> str:
    if layout == "struct":
        return f"{root}.{path}"
    if layout == "json":
        fn = "json_extract_string" if sql_type == "VARCHAR" else "json_extract"
        expr = f"{fn}({root}, '$.{path}')"
    else:
        expr = root
        for key in path.split("."):
            expr = f"variant_extract({expr}, '{key}')"
    return f"CAST({expr} AS {sql_type})" if sql_type else expr


def common_queries(kind: str = "kind", user: str = "user_id", time: str = "time_us") -> dict[str, str]:
    return {
        "SS01": f"SELECT {kind}, COUNT(*) FROM events GROUP BY 1 ORDER BY 1",
        "SS02": f"SELECT {kind}, COUNT(DISTINCT {user}) FROM events GROUP BY 1 ORDER BY 1",
        "SS03": (
            f"SELECT CAST(({time} - {time} % {_EPOCH_HOUR_US}) / {_EPOCH_HOUR_US} AS BIGINT), COUNT(*) "
            "FROM events GROUP BY 1 ORDER BY 1"
        ),
    }


def external_queries() -> dict[str, str]:
    def get(path: str, sql_type: str, function: str = "variant_get") -> str:
        return f"{function}(data, '$.{path}', '{sql_type}')"

    kind, user, time = get("kind", "STRING"), get("user_id", "BIGINT"), get("time_us", "BIGINT")
    region, bucket = get("region", "STRING"), get("bucket", "BIGINT")
    cid, mirror = get("payload.cid", "STRING"), get("payload.mirror", "BIGINT")
    text, code = get("payload.text", "STRING"), get("payload.nested.code", "BIGINT")
    amount = get("payload.amount", "BIGINT", "try_variant_get")
    coupon = get("payload.coupon", "VARIANT")
    coupon_text = get("payload.coupon", "STRING", "try_variant_get")
    region_values = ", ".join(f"('{key}', '{label}')" for key, label in _REGIONS.items())
    return {
        **common_queries(kind, user, time),
        "SS04": f"SELECT {user}, MIN({time}) FROM events GROUP BY 1 ORDER BY 2, 1 LIMIT 3",
        "SS05": f"SELECT {user}, MAX({time}) - MIN({time}) AS span FROM events GROUP BY 1 ORDER BY span DESC, 1 LIMIT 3",
        "SS06": f"SELECT COUNT({text}), COALESCE(SUM(LENGTH({text})), 0) FROM events",
        "SS07": f"SELECT COUNT(*), MAX({cid}) FROM events WHERE {bucket} = 0",
        "SS08": f"WITH hot AS (SELECT event_id, {kind} AS kind, {user} AS user_id, {time} AS time_us, "
        f"{region} AS region, {bucket} AS bucket FROM events) SELECT * FROM hot ORDER BY event_id LIMIT 3",
        "SS09": f"SELECT COUNT(*), COUNT(DISTINCT {user}) FROM events WHERE {bucket} = 0",
        "SS10": f"SELECT COUNT(*), COUNT(DISTINCT {user}) FROM events WHERE {mirror} = 0",
        "SS11": f"SELECT COUNT({cid}), COALESCE(SUM({mirror}), 0) FROM events",
        "SS12": f"SELECT COUNT({code}), COALESCE(SUM({code}), 0) FROM events",
        "SS13": "SELECT COUNT(*), COALESCE(SUM(variant_get(x.value, '$.qty', 'BIGINT')), 0) FROM events "
        f"CROSS JOIN LATERAL variant_explode({get('payload.items', 'VARIANT')}) AS x",
        "SS14": f"SELECT d.label, COUNT(*) FROM events JOIN (VALUES {region_values}) AS d(code, label) "
        f"ON {region} = d.code GROUP BY 1 ORDER BY 1",
        "SS15": f"SELECT COUNT({amount}), COUNT(*) - COUNT({amount}), COALESCE(SUM({amount}), 0) FROM events",
        "SS16": f"SELECT CASE WHEN is_variant_null({coupon}) THEN 'null' WHEN {coupon_text} IS NULL THEN 'missing' "
        "ELSE 'value' END, COUNT(*) FROM events GROUP BY 1 ORDER BY 1",
        "SS17": "WITH docs AS (SELECT event_id, to_json(variant_get(data, '$', 'VARIANT')) AS document FROM events) "
        "SELECT event_id, document FROM docs ORDER BY event_id LIMIT 3",
        "SS18": "SELECT a.key, COUNT(*), SUM(variant_get(a.value, '$', 'BIGINT')) FROM events "
        f"CROSS JOIN LATERAL variant_explode({get('attributes', 'VARIANT')}) AS a GROUP BY 1 ORDER BY 1",
        "SS19": f"SELECT COUNT(*), COUNT(DISTINCT {user}) FROM events",
        "SS20": f"WITH users AS (SELECT {user} AS user_id FROM events) "
        "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM users",
    }


def queries(layout: str, profile: str = "events", *, platform_version: str | None = None) -> dict[str, str]:
    if layout not in _NATIVE_LAYOUTS | {"json", "struct"}:
        raise ValueError(f"Unknown semi-structured layout: {layout}")
    if profile != "events" and profile not in _DOMAIN_PATHS:
        raise ValueError(f"Unknown semi-structured profile: {profile}")

    kind = _field(layout, "kind", "VARCHAR")
    user = _field(layout, "user_id", "BIGINT")
    time = _field(layout, "time_us", "BIGINT")
    region = _field(layout, "region", "VARCHAR")
    bucket = _field(layout, "bucket", "BIGINT")
    payload = _field(layout, "payload")
    cid = _field(layout, "payload.cid", "VARCHAR")
    mirror = _field(layout, "payload.mirror", "BIGINT")
    text = _field(layout, "payload.text", "VARCHAR")
    code = _field(layout, "payload.nested.code", "BIGINT")
    items = _field(layout, "payload.items")
    attrs = _field(layout, "attributes")
    if layout == "struct":
        item_rows = f"UNNEST({items}) AS x(item)"
        attr_rows = f"UNNEST(MAP_ENTRIES({attrs})) AS a(entry)"
        attr_key, attr_value = "entry.key", "entry.value"
    else:
        element_type = "JSON" if layout == "json" else "VARIANT"
        item_rows = f"UNNEST(CAST({items} AS {element_type}[])) AS x(item)"
        attr_rows = f"JSON_EACH(CAST({attrs} AS JSON)) AS a"
        attr_key, attr_value = "a.key", "CAST(a.value AS BIGINT)"
    qty = _field(layout, "qty", "BIGINT", "item")
    region_values = ", ".join(f"('{key}', '{label}')" for key, label in _REGIONS.items())
    amount = _field(layout, "payload.amount", "VARCHAR")
    amount_num = f"TRY_CAST({amount} AS BIGINT)"
    coupon = (
        f"CASE WHEN NOT JSON_EXISTS(CAST({payload} AS JSON), '$.coupon') THEN 'missing' "
        f"WHEN JSON_TYPE(CAST({payload} AS JSON), '$.coupon') = 'NULL' THEN 'null' ELSE 'value' END"
    )

    if layout in _NATIVE_LAYOUTS and not (platform_version or "").lstrip("v").startswith("1."):
        coupon_type = f"variant_type({payload}, 'coupon')"
        coupon = (
            f"CASE WHEN {coupon_type} IS NULL THEN 'missing' "
            f"WHEN {coupon_type} = 'VARIANT_NULL' THEN 'null' ELSE 'value' END"
        )
    sql = {
        **common_queries(kind, user, time),
        "SS04": f"SELECT {user}, MIN({time}) FROM events GROUP BY 1 ORDER BY 2, 1 LIMIT 3",
        "SS05": f"SELECT {user}, MAX({time}) - MIN({time}) FROM events GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 3",
        "SS06": f"SELECT COUNT({text}), COALESCE(SUM(LENGTH({text})), 0) FROM events",
        "SS07": f"SELECT COUNT(*), MAX({cid}) FROM events WHERE {bucket} = 0",
        "SS08": f"WITH hot AS MATERIALIZED (SELECT event_id, {kind} AS kind, {user} AS user_id, "
        f"{time} AS time_us, {region} AS region, {bucket} AS bucket FROM events) "
        "SELECT * FROM hot ORDER BY event_id LIMIT 3",
        "SS09": f"SELECT COUNT(*), COUNT(DISTINCT {user}) FROM events WHERE {bucket} = 0",
        "SS10": f"SELECT COUNT(*), COUNT(DISTINCT {user}) FROM events WHERE {mirror} = 0",
        "SS11": f"SELECT COUNT({cid}), COALESCE(SUM({mirror}), 0) FROM events",
        "SS12": f"SELECT COUNT({code}), COALESCE(SUM({code}), 0) FROM events",
        "SS13": f"SELECT COUNT(*), COALESCE(SUM({qty}), 0) FROM events CROSS JOIN {item_rows}",
        "SS14": f"SELECT d.label, COUNT(*) FROM events JOIN (VALUES {region_values}) AS d(code, label) "
        f"ON {region} = d.code GROUP BY 1 ORDER BY 1",
        "SS15": f"SELECT COUNT({amount_num}), COUNT(*) - COUNT({amount_num}), "
        f"COALESCE(SUM({amount_num}), 0) FROM events",
        "SS16": f"SELECT {coupon}, COUNT(*) FROM events GROUP BY 1 ORDER BY 1",
        "SS17": "WITH docs AS MATERIALIZED (SELECT event_id, CAST(CAST(data AS JSON) AS VARCHAR) AS document "
        "FROM events) SELECT event_id, document FROM docs ORDER BY event_id LIMIT 3",
        "SS18": f"SELECT {attr_key}, COUNT(*), SUM({attr_value}) FROM events "
        f"CROSS JOIN {attr_rows} GROUP BY 1 ORDER BY 1",
        "SS19": f"SELECT COUNT(*), COUNT(DISTINCT {user}) FROM events",
        "SS20": f"WITH users AS MATERIALIZED (SELECT {user} AS user_id FROM events) "
        "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM users",
    }
    if profile != "events":
        value = _field(layout, f"payload.{_DOMAIN_PATHS[profile]}", "BIGINT")
        sql["SS21"] = f"SELECT {kind}, SUM({value}) FROM events GROUP BY 1 ORDER BY 1"
    return {
        query_id: translate_sql_query(statement, "duckdb", source_dialect="duckdb")
        for query_id, statement in sql.items()
        if layout != "struct" or query_id not in _STRUCT_OMISSIONS
    }
