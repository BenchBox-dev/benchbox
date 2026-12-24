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
        branches = union_branch_texts(statement, profile.dialect)
        print("database", database, "schema", schema, "branches", len(branches), flush=True)
        for index, branch in enumerate(branches):
            started = time.monotonic()
            clock = time.strftime("%H:%M:%S", time.gmtime())
            try:
                with psycopg.connect(dbname=database, autocommit=True, **login) as connection:
                    connection.execute(f'set search_path to "{schema}"')
                    connection.execute("set statement_timeout = '600s'")
                    rows = connection.execute(branch).fetchall()
                outcome = f"rows {len(rows)} test {rows[0][0] if rows else '-'}"
            except psycopg.Error as error:
                outcome = f"ERROR {str(error).splitlines()[0]} sql {' '.join(branch.split())[:160]}"
                time.sleep(30)
            print(f"branch {index} at {clock} seconds {time.monotonic() - started:.1f} {outcome}", flush=True)
