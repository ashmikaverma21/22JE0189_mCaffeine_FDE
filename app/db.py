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
        # Back off between failed reconnects instead of retrying every second forever.
        reconnect_timeout=3600,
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


_last_diag: tuple[float, str] = (0.0, "")


def diagnose() -> str:
    """Rate-limited to one real attempt a minute: hammering a pooler with failing logins makes it
    block us (Supabase's ECIRCUITBREAKER), so we reuse the last answer in between."""
    global _last_diag
    import time
    if time.monotonic() - _last_diag[0] < 60:
        return _last_diag[1] + " (cached)"
    msg = _diagnose_once()
    _last_diag = (time.monotonic(), msg)
    return msg


def _diagnose_once() -> str:
    """When the pool can't connect it only says 'couldn't get a connection'. Open one direct connection
    to get Postgres's real reason (bad password, unknown host, timeout...). The message never contains
    the password."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    url = get_settings().database_url
    try:
        info = conninfo_to_dict(url)
        where = f"host={info.get('host')} port={info.get('port')} user={info.get('user')} db={info.get('dbname')}"
    except Exception as e:  # noqa: BLE001
        return f"DATABASE_URL could not be parsed ({type(e).__name__}). Check for brackets or special characters."
    try:
        with psycopg.connect(url, connect_timeout=5) as c:
            c.execute("SELECT 1")
        return f"direct connection OK ({where}); the pool may still be starting"
    except Exception as e:  # noqa: BLE001
        first = str(e).strip().splitlines()[0] if str(e).strip() else ""
        return f"{type(e).__name__}: {first} [{where}]"
