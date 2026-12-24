import time

import psycopg

from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.utils.dialect_utils import union_branch_texts

profile = profile_for("postgresql")
(statement,) = load_appendix_sql("audit", profile=profile).statements()
login = {"host": "localhost", "port": 5432, "user": "benchbox", "password": "benchbox"}
with psycopg.connect(dbname="postgres", **login) as server:
    databases = [row[0] for row in server.execute("select datname from pg_database where not datistemplate")]
for database in databases:
    with psycopg.connect(dbname=database, autocommit=True, **login) as connection:
        schemas = connection.execute(
            "select table_schema from information_schema.tables where lower(table_name) = 'dimaccount'"
        ).fetchall()
        for (schema,) in schemas:
            connection.execute(f'set search_path to "{schema}"')
            branches = union_branch_texts(statement, profile.dialect)
            print("database", database, "schema", schema, "branches", len(branches), flush=True)
            for index, branch in enumerate(branches):
                started = time.monotonic()
                rows = connection.execute(branch).fetchall()
                seconds = time.monotonic() - started
                label = rows[0][0] if rows else "-"
                print(f"branch {index} seconds {seconds:.1f} rows {len(rows)} test {label}", flush=True)
