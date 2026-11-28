"""Database connection pool (psycopg 3). Plain parameterised SQL, no ORM."""
import logging
from contextlib import contextmanager

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import get_settings

log = logging.getLogger("db")
_pool: ConnectionPool | None = None


def open_pool() -> None:
    global _pool
    _pool = ConnectionPool(
        conninfo=get_settings().database_url,
        min_size=1,
        max_size=5,
        open=False,
        # prepare_threshold=None keeps us safe if a pgbouncer transaction pooler is used
        kwargs={"row_factory": dict_row, "prepare_threshold": None, "connect_timeout": 5},
    )
    # Don't block startup if the DB is down: /health will report it instead.
    _pool.open(wait=False)
    log.info("db pool opened")


def close_pool() -> None:
    if _pool is not None:
        _pool.close()


@contextmanager
def get_conn():
    """Yield a connection inside a transaction: commits on success, rolls back on error."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised")
    with _pool.connection(timeout=5) as conn:
        yield conn


def ping() -> bool:
    with get_conn() as conn:
        return conn.execute("SELECT 1 AS ok").fetchone()["ok"] == 1
