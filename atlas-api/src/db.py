"""
Postgres access for atlas-api. Same pattern as API-IPL/db.py (module-level
connection reused across warm invocations, autocommit), with a configurable
statement timeout so long admin jobs (CPC stats refresh) can run.
"""
import os
import psycopg2
import psycopg2.extras
from psycopg2.extras import execute_values, Json

DEFAULT_STATEMENT_TIMEOUT_MS = int(os.environ.get("DB_STATEMENT_TIMEOUT_MS", "60000"))

_conn = None


def get_conn():
    global _conn
    try:
        if _conn is None or _conn.closed:
            raise Exception("reconnect")
        with _conn.cursor() as cur:
            cur.execute("SELECT 1")
    except Exception:
        try:
            if _conn is not None:
                _conn.close()
        except Exception:
            pass
        _conn = psycopg2.connect(
            host=os.environ["DB_HOST"],
            port=int(os.environ.get("DB_PORT", 5432)),
            dbname=os.environ.get("DB_NAME", "ipl"),
            user=os.environ["DB_USER"],
            password=os.environ["DB_PASS"],
            connect_timeout=5,
            options=f"-c statement_timeout={DEFAULT_STATEMENT_TIMEOUT_MS}",
        )
        _conn.autocommit = True
    return _conn


def set_statement_timeout(ms: int):
    """Raise/lower the statement timeout for the current connection (session-level)."""
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(f"SET statement_timeout = {int(ms)}")


def query(sql, params=None):
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params if params else None)
        return [dict(r) for r in cur.fetchall()]


def query_one(sql, params=None):
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql, params=None):
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(sql, params if params else None)
        return cur.rowcount


def execute_script(sql_text: str):
    """Run a multi-statement DDL script (migrations). Autocommit per statement."""
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(sql_text)


def insert_many(sql, rows, page_size=2000):
    if not rows:
        return 0
    conn = get_conn()
    with conn.cursor() as cur:
        execute_values(cur, sql, rows, page_size=page_size)
        return cur.rowcount


def jsonb(value):
    """Wrap a Python object for insertion into a jsonb column."""
    return Json(value) if value is not None else None
