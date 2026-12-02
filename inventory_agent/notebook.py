"""Operator utilities for trusted notebooks, outside the model tool allowlist."""
import os
from datetime import date
from uuid import UUID

import psycopg


def _connect(database_uri: str | None = None) -> psycopg.Connection:
    name = "INVENTORY_ADMIN_DATABASE_URL"
    dsn = database_uri or os.getenv(name)
    if not dsn:
        try:
            from google.colab import userdata
            dsn = userdata.get(name)
        except Exception:
            raise RuntimeError(f"Configure {name} in the environment or Colab Secrets") from None
    if not dsn:
        raise RuntimeError(f"Configure {name} in the environment or Colab Secrets")
    try:
        return psycopg.connect(dsn)
    except psycopg.Error:
        raise RuntimeError("Could not connect to the configured inventory operator database") from None


def reset_scenario(scenario: str, *, database_uri: str | None = None) -> UUID:
    with _connect(database_uri) as connection:
        return connection.execute("select inventory.reset_demo(%s)", (scenario,)).fetchone()[0]


def advance_clock(run_id: UUID, days: int, *, database_uri: str | None = None) -> date:
    with _connect(database_uri) as connection:
        return connection.execute("select inventory.advance_clock(%s,%s)", (run_id, days)).fetchone()[0]


def receive_due(run_id: UUID, *, database_uri: str | None = None) -> int:
    with _connect(database_uri) as connection:
        return connection.execute("select inventory.receive_due(%s)", (run_id,)).fetchone()[0]
