"""
Tiny migration framework. Each migration is a function taking the connection.
We record successful runs in `_schema_migrations` so we never re-apply them.

The app started with the complete schema in db.py, so the list is empty. When a later
version changes a table that already exists on users' PCs, append the change here (and
in db.SCHEMA, for new installs). Don't reorder or rename existing entries — the name is
the idempotency key.
"""
import sqlite3
from typing import Callable

Migration = tuple[str, Callable[[sqlite3.Connection], None]]

MIGRATIONS: list[Migration] = []


def run(conn: sqlite3.Connection) -> list[str]:
    """Apply any migrations not yet recorded as run. Returns the names that ran this call."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS _schema_migrations ("
        "  name TEXT PRIMARY KEY,"
        "  applied_at TEXT NOT NULL DEFAULT (datetime('now'))"
        ")"
    )
    applied = {r["name"] for r in conn.execute("SELECT name FROM _schema_migrations").fetchall()}
    ran: list[str] = []
    for name, fn in MIGRATIONS:
        if name in applied:
            continue
        fn(conn)
        conn.execute("INSERT INTO _schema_migrations(name) VALUES(?)", (name,))
        ran.append(name)
    return ran
