"""Run production orchestration against PostgreSQL session-local tables only."""

from __future__ import annotations

import os
import re
import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool


class TemporaryConnection:
    def __init__(self, connection):
        self.connection = connection
        self.namespace = connection.exec_driver_sql(
            "SELECT nspname FROM pg_namespace WHERE oid=pg_my_temp_schema()"
        ).scalar_one()
        self.lock_prefix = f"rbi_recovery_test:{uuid.uuid4()}:"

    def rewrite(self, statement):
        value = str(statement)
        if re.match(r"\s*CREATE\s+SCHEMA\b", value, re.I):
            return "SELECT 1"
        value = re.sub(r'\b(?:raw_json|raw|clean|metadata)\.|"(?:raw_json|raw|clean|metadata)"\.',
                       "pg_temp.", value)
        assert not re.search(r'\b(?:raw_json|raw|clean|metadata|saved|board)\.|"(?:raw_json|raw|clean|metadata|saved|board)"\.', value)
        return value

    def parameters(self, parameters):
        if isinstance(parameters, list):
            return [self.parameters(item) for item in parameters]
        if parameters is None:
            return None
        output = dict(parameters)
        for key in ("schema", "schema_name"):
            if output.get(key) in {"raw", "raw_json", "clean", "metadata"}:
                output[key] = self.namespace
        if "relation_name" in output:
            output["relation_name"] = self.rewrite(output["relation_name"])
        if "lock_key" in output:
            output["lock_key"] = self.lock_prefix + output["lock_key"]
        return output

    def execute(self, statement, parameters=None):
        return self.connection.execute(text(self.rewrite(statement)), self.parameters(parameters))

    def exec_driver_sql(self, statement):
        return self.connection.exec_driver_sql(self.rewrite(statement))

    def execution_options(self, **kwargs):
        assert kwargs in ({"isolation_level": "AUTOCOMMIT"}, {"stream_results": True})
        if kwargs == {"stream_results": True}:
            self.connection.execution_options(**kwargs)
        return self

    def rows(self, table, *, where="TRUE"):
        assert re.fullmatch(r"[a-z_]+", table)
        return self.exec_driver_sql(
            f"SELECT row_to_json(t)::text FROM pg_temp.{table} t "
            f"WHERE {where} ORDER BY row_to_json(t)::text"
        ).scalars().all()


class TemporaryEngine:
    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def connect(self):
        yield self.connection

    @contextmanager
    def begin(self):
        self.connection.exec_driver_sql("BEGIN")
        try:
            yield self.connection
        except BaseException:
            self.connection.exec_driver_sql("ROLLBACK")
            raise
        else:
            self.connection.exec_driver_sql("COMMIT")


@pytest.fixture
def recovery_engine():
    dsn = os.getenv("RBI_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set RBI_TEST_POSTGRES_DSN for temporary PostgreSQL recovery tests")
    if dsn.startswith("postgresql://"):
        dsn = dsn.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = create_engine(dsn, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.exec_driver_sql("SET statement_timeout='45s'")
        connection.exec_driver_sql("SET lock_timeout='2s'")
        connection.exec_driver_sql("SET search_path TO pg_temp")
        connection.exec_driver_sql("CREATE TEMP TABLE recovery_test_marker (id integer)")
        temporary = TemporaryConnection(connection)
        yield TemporaryEngine(temporary)
        connection.exec_driver_sql("ROLLBACK")
        assert connection.exec_driver_sql(
            "SELECT count(*) FROM pg_class WHERE relnamespace=pg_my_temp_schema() "
            "AND relpersistence <> 't'"
        ).scalar_one() == 0
    engine.dispose()
