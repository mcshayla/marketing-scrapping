"""
SQLite persistence layer.  All writes go through a single WAL-mode connection
so the scraper and collector can run from different processes without locking.
"""

import sqlite3
import contextlib
from typing import Optional

from config import DB_FILE


@contextlib.contextmanager
def _conn():
    con = sqlite3.connect(DB_FILE, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db() -> None:
    with _conn() as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS queries (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                query       TEXT    NOT NULL UNIQUE,
                status      TEXT    NOT NULL DEFAULT 'pending',
                max_results INTEGER,
                created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
                updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS urls (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                url        TEXT    NOT NULL UNIQUE,
                query_id   INTEGER NOT NULL,
                status     TEXT    NOT NULL DEFAULT 'pending',
                created_at TEXT    NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT    NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (query_id) REFERENCES queries(id)
            );

            CREATE TABLE IF NOT EXISTS contacts (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                email        TEXT    NOT NULL UNIQUE,
                name         TEXT,
                title        TEXT,
                organization TEXT,
                source_url   TEXT,
                query_source TEXT,
                created_at   TEXT    NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_urls_status    ON urls(status);
            CREATE INDEX IF NOT EXISTS idx_queries_status ON queries(status);
        """)


# ── queries ──────────────────────────────────────────────────────────────────

def add_query(query: str, max_results: Optional[int] = None) -> int:
    """Insert query if new; return its id either way. Does NOT change status of existing rows."""
    with _conn() as con:
        con.execute(
            "INSERT OR IGNORE INTO queries (query, max_results) VALUES (?, ?)",
            (query.strip(), max_results),
        )
        row = con.execute("SELECT id FROM queries WHERE query = ?", (query.strip(),)).fetchone()
        return row["id"]


def ensure_pending(query: str, max_results: Optional[int] = None) -> int:
    """Insert or reset a query to pending status; return its id.

    Use this when a query is explicitly requested — it re-queues a previously
    completed or failed query instead of silently skipping it.
    """
    with _conn() as con:
        con.execute(
            """INSERT INTO queries (query, max_results, status)
               VALUES (?, ?, 'pending')
               ON CONFLICT(query) DO UPDATE SET
                   status      = 'pending',
                   max_results = COALESCE(excluded.max_results, queries.max_results),
                   updated_at  = datetime('now')""",
            (query.strip(), max_results),
        )
        row = con.execute("SELECT id FROM queries WHERE query = ?", (query.strip(),)).fetchone()
        return row["id"]


def get_pending_queries() -> list:
    with _conn() as con:
        return con.execute(
            "SELECT id, query, max_results FROM queries WHERE status = 'pending' ORDER BY id"
        ).fetchall()


def mark_query_done(query_id: int) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE queries SET status = 'done', updated_at = datetime('now') WHERE id = ?",
            (query_id,),
        )


def get_query_text(query_id: int) -> Optional[str]:
    with _conn() as con:
        row = con.execute("SELECT query FROM queries WHERE id = ?", (query_id,)).fetchone()
        return row["query"] if row else None


# ── urls ─────────────────────────────────────────────────────────────────────

def add_url(url: str, query_id: int) -> bool:
    """Insert url if not already present.  Returns True if a new row was added."""
    with _conn() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO urls (url, query_id) VALUES (?, ?)",
            (url, query_id),
        )
        return cur.rowcount > 0


def get_pending_url() -> Optional[sqlite3.Row]:
    with _conn() as con:
        return con.execute(
            "SELECT id, url, query_id FROM urls WHERE status = 'pending' ORDER BY id LIMIT 1"
        ).fetchone()


def mark_url_done(url_id: int) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE urls SET status = 'done', updated_at = datetime('now') WHERE id = ?",
            (url_id,),
        )


def mark_url_failed(url_id: int) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE urls SET status = 'failed', updated_at = datetime('now') WHERE id = ?",
            (url_id,),
        )


# ── contacts ─────────────────────────────────────────────────────────────────

def save_contact(
    email: str,
    name: Optional[str] = None,
    title: Optional[str] = None,
    organization: Optional[str] = None,
    source_url: Optional[str] = None,
    query_source: Optional[str] = None,
) -> bool:
    """Insert contact keyed on email (lowercase).  Returns True if new."""
    with _conn() as con:
        cur = con.execute(
            """INSERT OR IGNORE INTO contacts
               (email, name, title, organization, source_url, query_source)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (email.lower().strip(), name, title, organization, source_url, query_source),
        )
        return cur.rowcount > 0


# ── stats ─────────────────────────────────────────────────────────────────────

def get_stats() -> dict:
    with _conn() as con:
        url_stats: dict[str, int] = {}
        for row in con.execute("SELECT status, COUNT(*) AS n FROM urls GROUP BY status"):
            url_stats[row["status"]] = row["n"]

        query_stats: dict[str, int] = {}
        for row in con.execute("SELECT status, COUNT(*) AS n FROM queries GROUP BY status"):
            query_stats[row["status"]] = row["n"]

        contact_count: int = con.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]

    return {"urls": url_stats, "queries": query_stats, "contacts": contact_count}


if __name__ == "__main__":
    init_db()
    print("Database initialised:", DB_FILE)
