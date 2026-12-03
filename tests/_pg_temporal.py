"""Schema temporal del Postgres de pruebas con las tablas del motor de config ya creadas."""

import os
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg

from core.configuracion.migracion import SQL_MOTOR_CONFIG


def url_o_skip(que_se_prueba: str) -> str:
    """Nunca usa POSTGRES_URL (puede ser una BD real); sin TEST_POSTGRES_URL se salta."""
    url = os.environ.get("TEST_POSTGRES_URL")
    if not url:
        print(f"SKIP: define TEST_POSTGRES_URL para probar {que_se_prueba}")
        sys.exit(0)
    return url


@contextmanager
def schema_temporal(url: str) -> Iterator[str]:
    """Crea un schema con las tablas y regresa la URL que apunta a el (search_path)."""
    schema = f"test_motor_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            with psycopg.connect(url, autocommit=True, options=f"-c search_path={schema}") as c:
                c.execute(SQL_MOTOR_CONFIG)
            yield schema
        finally:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def conectar(url: str, schema: str) -> psycopg.Connection:
    """Conexion nueva al schema temporal (las pruebas de concurrencia usan varias)."""
    return psycopg.connect(url, autocommit=True, options=f"-c search_path={schema}")
