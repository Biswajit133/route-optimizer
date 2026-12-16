"""
One kept-open MySQL connection to the runner DB per worker thread (2026-12-17).

Opening a connection to the DB host took ~1.3 s per request (several network round
trips), more than every query of a runner endpoint together. The runner endpoints
(runner_task_assignment, runner_performance) and the Runner AI switch check
(runner_features) now share this connection instead of opening their own.

- autocommit on: each read sees the latest data (no REPEATABLE READ snapshot kept
  across requests on a long-lived connection).
- ping(reconnect=True) before each use: a connection the server closed (wait_timeout)
  is reopened.
- drop() after an error, so the next request starts from a fresh connection.
"""

import os
import threading

import pymysql

_local = threading.local()


def _connect():
    return pymysql.connect(
        host=os.environ['DB_HOST'],
        port=int(os.environ.get('DB_PORT', 3306)),
        user=os.environ['DB_USER'],
        password=os.environ['DB_PASSWORD'],
        database=os.environ.get('RUNNER_DB_NAME', 'hsc_runner'),
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=15,
        autocommit=True,
    )


def runner_conn():
    """The kept-open runner DB connection of this thread (reopened when needed)."""
    conn = getattr(_local, 'conn', None)
    if conn is not None:
        try:
            conn.ping(reconnect=True)
            return conn
        except Exception:  # noqa: BLE001 - reopen below
            drop()
    conn = _connect()
    _local.conn = conn
    return conn


def drop():
    """Close and forget this thread's connection (after an error)."""
    conn = getattr(_local, 'conn', None)
    _local.conn = None
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def main_db_name():
    """The main (hsc) DB name, read through the runner connection as `<name>`.customers."""
    return os.environ['DB_NAME']
