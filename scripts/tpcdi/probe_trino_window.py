from __future__ import annotations

import trino

connection = trino.dbapi.connect(host="localhost", port=18080, user="benchbox", catalog="memory", schema="default")
ROWS = "(VALUES (DATE '2000-01-01', 5), (DATE '2000-07-01', 3), (DATE '2001-01-02', 1)) AS t(d, x)"
FRAMES = {
    "as-rendered": "INTERVAL '1 year -1 day'",
    "year-minus-day": "(INTERVAL '1' YEAR - INTERVAL '1' DAY)",
    "year-only": "INTERVAL '1' YEAR",
    "days": "INTERVAL '364' DAY",
}
for label, frame in FRAMES.items():
    sql = f"SELECT d, max(x) OVER (ORDER BY d RANGE BETWEEN {frame} PRECEDING AND CURRENT ROW) FROM {ROWS} ORDER BY d"
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        print(f"WINDOW {label}: ok {cursor.fetchall()}")
    except Exception as error:
        print(f"WINDOW {label}: ERROR {str(error)[:300]}")
