"""
CapTax AI — Database Persistence Layer (Supabase Postgres + Local SQLite Fallback)

Uses PostgreSQL via psycopg when DATABASE_URL is configured (Render + Supabase),
and falls back to local SQLite for zero-config local development.
Never erases or replaces existing data during startup.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # Local dev without psycopg installed
    psycopg = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]


def get_database_url() -> str:
    return os.environ.get("DATABASE_URL", "").strip()


def is_postgres() -> bool:
    return bool(get_database_url())


def get_data_dir() -> Path:
    """Return local data directory (used only for SQLite fallback in local dev)."""
    env_dir = os.environ.get("CAPTAX_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return Path(__file__).resolve().parent / "data"


def get_db_path() -> Path:
    return get_data_dir() / "captax.db"


DB_PATH = get_db_path()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _q(sql: str) -> str:
    """Convert '?' placeholders to '%s' when executing against PostgreSQL."""
    return sql.replace("?", "%s") if is_postgres() else sql


@contextmanager
def get_conn(db_path: Path | None = None) -> Iterator[Any]:
    if is_postgres():
        if psycopg is None:
            raise RuntimeError("DATABASE_URL is set, but psycopg is not installed.")
        db_url = get_database_url()
        # Disable server-side prepared statements for Supabase PgBouncer transaction pooler
        conn = psycopg.connect(db_url, row_factory=dict_row, prepare_threshold=None)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        target = db_path or get_db_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(target)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _exec(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> Any:
    return conn.execute(_q(sql), params)


def _fetchone(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    row = conn.execute(_q(sql), params).fetchone()
    return dict(row) if row is not None else None


def _fetchall(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    rows = conn.execute(_q(sql), params).fetchall()
    return [dict(r) for r in rows]


_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT,
        google_sub TEXT UNIQUE,
        full_name TEXT NOT NULL DEFAULT '',
        phone TEXT NOT NULL DEFAULT '',
        city TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT '',
        country TEXT NOT NULL DEFAULT 'India',
        tax_residency TEXT NOT NULL DEFAULT 'Resident (India)',
        preferred_fy TEXT NOT NULL DEFAULT 'ALL',
        preferred_currency TEXT NOT NULL DEFAULT 'INR',
        theme TEXT NOT NULL DEFAULT 'system',
        email_verified INTEGER NOT NULL DEFAULT 1,
        pending_email TEXT,
        dataset_mode TEXT NOT NULL DEFAULT 'empty',
        active_batch_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_tokens (
        token TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        purpose TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '',
        expires_at TEXT NOT NULL,
        used INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS import_batches (
        batch_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        status TEXT NOT NULL DEFAULT 'draft',
        row_count INTEGER NOT NULL DEFAULT 0,
        file_names TEXT NOT NULL DEFAULT '[]',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        confirmed_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_trades (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        batch_id TEXT,
        trade_date TEXT NOT NULL DEFAULT '',
        symbol TEXT NOT NULL DEFAULT '',
        broker TEXT NOT NULL DEFAULT '',
        transaction_type TEXT NOT NULL DEFAULT '',
        quantity DOUBLE PRECISION NOT NULL DEFAULT 0,
        price_inr DOUBLE PRECISION NOT NULL DEFAULT 0,
        gross_amount_inr DOUBLE PRECISION NOT NULL DEFAULT 0,
        row_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS calculation_runs (
        run_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        batch_id TEXT,
        dataset_mode TEXT NOT NULL,
        status TEXT NOT NULL,
        summary_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_reports (
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        report_key TEXT NOT NULL,
        content_text TEXT NOT NULL DEFAULT '',
        content_json TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, report_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)",
    "CREATE INDEX IF NOT EXISTS idx_batches_user ON import_batches(user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_trades_user ON user_trades(user_id, trade_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_trades_user_symbol ON user_trades(user_id, symbol)",
    "CREATE INDEX IF NOT EXISTS idx_runs_user ON calculation_runs(user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_reports_user ON user_reports(user_id, report_key)",
]


def init_db(db_path: Path | None = None) -> None:
    """Create tables and indexes if they do not exist (safe, non-destructive)."""
    with get_conn(db_path) as conn:
        if not is_postgres():
            conn.execute("PRAGMA journal_mode=WAL;")
        for stmt in _SCHEMA_STATEMENTS:
            conn.execute(stmt)
        # Safe column migration for existing SQLite databases created before metadata_json
        if is_postgres():
            conn.execute("ALTER TABLE import_batches ADD COLUMN IF NOT EXISTS metadata_json TEXT NOT NULL DEFAULT '{}'")
        else:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(import_batches)").fetchall()}
            if "metadata_json" not in cols:
                conn.execute("ALTER TABLE import_batches ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'")


def get_user_by_id(user_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        return _fetchone(conn, "SELECT * FROM users WHERE id = ?", (user_id,))


def get_user_by_email(email: str) -> dict[str, Any] | None:
    norm = email.strip().lower()
    with get_conn() as conn:
        return _fetchone(conn, "SELECT * FROM users WHERE email = ?", (norm,))


def get_user_by_google_sub(sub: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        return _fetchone(conn, "SELECT * FROM users WHERE google_sub = ?", (sub,))


def create_user(
    *,
    email: str,
    password_hash: str | None = None,
    google_sub: str | None = None,
    full_name: str = "",
    email_verified: bool = True,
) -> dict[str, Any]:
    now = _utc_now()
    user_id = f"usr_{uuid.uuid4().hex[:16]}"
    norm_email = email.strip().lower()
    with get_conn() as conn:
        _exec(
            conn,
            """
            INSERT INTO users (
                id, email, password_hash, google_sub, full_name,
                email_verified, dataset_mode, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'empty', ?, ?)
            """,
            (
                user_id,
                norm_email,
                password_hash,
                google_sub,
                full_name.strip(),
                1 if email_verified else 0,
                now,
                now,
            ),
        )
    return get_user_by_id(user_id)  # type: ignore[return-value]


def update_user_fields(user_id: str, **fields: Any) -> dict[str, Any] | None:
    allowed = {
        "email", "password_hash", "google_sub", "full_name", "phone",
        "city", "state", "country", "tax_residency", "preferred_fy",
        "preferred_currency", "theme", "email_verified", "pending_email",
        "dataset_mode", "active_batch_id",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return get_user_by_id(user_id)
    if "email" in updates and updates["email"] is not None:
        updates["email"] = str(updates["email"]).strip().lower()
    updates["updated_at"] = _utc_now()
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = tuple(updates.values()) + (user_id,)
    with get_conn() as conn:
        _exec(conn, f"UPDATE users SET {cols} WHERE id = ?", vals)
    return get_user_by_id(user_id)


def delete_user(user_id: str) -> None:
    with get_conn() as conn:
        _exec(conn, "DELETE FROM users WHERE id = ?", (user_id,))


def create_auth_token(user_id: str, purpose: str, payload: str = "", ttl_minutes: int = 30) -> str:
    token = uuid.uuid4().hex + uuid.uuid4().hex[:16]
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(minutes=ttl_minutes)).isoformat()
    with get_conn() as conn:
        _exec(
            conn,
            """
            INSERT INTO auth_tokens (token, user_id, purpose, payload, expires_at, used, created_at)
            VALUES (?, ?, ?, ?, ?, 0, ?)
            """,
            (token, user_id, purpose, payload, expires, now.isoformat()),
        )
    return token


def consume_auth_token(token: str, purpose: str) -> dict[str, Any] | None:
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        row = _fetchone(
            conn,
            """
            SELECT * FROM auth_tokens
            WHERE token = ? AND purpose = ? AND used = 0 AND expires_at > ?
            """,
            (token, purpose, now),
        )
        if row is None:
            return None
        _exec(conn, "UPDATE auth_tokens SET used = 1 WHERE token = ?", (token,))
        return row


def upsert_import_batch(
    *,
    batch_id: str,
    user_id: str,
    status: str,
    row_count: int = 0,
    file_names: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    created_at: str | None = None,
    confirmed_at: str | None = None,
) -> None:
    now = _utc_now()
    meta_str = json.dumps(metadata or {})
    with get_conn() as conn:
        _exec(
            conn,
            """
            INSERT INTO import_batches (batch_id, user_id, status, row_count, file_names, metadata_json, created_at, confirmed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(batch_id) DO UPDATE SET
                status = excluded.status,
                row_count = excluded.row_count,
                file_names = excluded.file_names,
                metadata_json = CASE WHEN excluded.metadata_json = '{}' THEN import_batches.metadata_json ELSE excluded.metadata_json END,
                confirmed_at = COALESCE(excluded.confirmed_at, import_batches.confirmed_at)
            """,
            (
                batch_id,
                user_id,
                status,
                row_count,
                json.dumps(file_names or []),
                meta_str,
                created_at or now,
                confirmed_at,
            ),
        )


def get_import_batch_for_user(batch_id: str, user_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = _fetchone(
            conn,
            "SELECT * FROM import_batches WHERE batch_id = ? AND user_id = ?",
            (batch_id, user_id),
        )
        if not row:
            return None
        try:
            meta = json.loads(row.get("metadata_json") or "{}")
        except json.JSONDecodeError:
            meta = {}
        if meta and meta.get("id"):
            return meta
        return {
            "id": row["batch_id"],
            "user_id": row["user_id"],
            "status": row["status"],
            "created_at": row["created_at"],
            "confirmed_at": row.get("confirmed_at"),
            "files": [],
        }


def list_user_batches(user_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = _fetchall(
            conn,
            "SELECT * FROM import_batches WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,),
        )
        out = []
        for d in rows:
            try:
                d["file_names"] = json.loads(d.get("file_names") or "[]")
            except json.JSONDecodeError:
                d["file_names"] = []
            try:
                d["metadata"] = json.loads(d.pop("metadata_json", "{}") or "{}")
            except json.JSONDecodeError:
                d["metadata"] = {}
            out.append(d)
        return out


def delete_user_batches(user_id: str) -> None:
    with get_conn() as conn:
        _exec(conn, "DELETE FROM import_batches WHERE user_id = ?", (user_id,))


def replace_user_trades(user_id: str, batch_id: str | None, records: list[dict[str, Any]]) -> None:
    now = _utc_now()
    with get_conn() as conn:
        _exec(conn, "DELETE FROM user_trades WHERE user_id = ?", (user_id,))
        for rec in records:
            tid = f"trd_{uuid.uuid4().hex[:16]}"
            _exec(
                conn,
                """
                INSERT INTO user_trades (
                    id, user_id, batch_id, trade_date, symbol, broker,
                    transaction_type, quantity, price_inr, gross_amount_inr,
                    row_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    user_id,
                    batch_id,
                    str(rec.get("trade_date", "") or "")[:10],
                    str(rec.get("symbol", "") or ""),
                    str(rec.get("broker", "") or ""),
                    str(rec.get("transaction_type", "") or ""),
                    float(rec.get("quantity") or 0),
                    float(rec.get("price_inr") or 0),
                    float(rec.get("gross_amount_inr") or 0),
                    json.dumps(rec, default=lambda v: v.strftime("%Y-%m-%d") if hasattr(v, "strftime") else str(v)),
                    now,
                ),
            )


def get_user_trades(user_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = _fetchall(
            conn,
            "SELECT row_json FROM user_trades WHERE user_id = ? ORDER BY trade_date ASC, id ASC",
            (user_id,),
        )
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["row_json"]))
            except json.JSONDecodeError:
                continue
        return out


def save_user_report(
    user_id: str,
    report_key: str,
    *,
    records: list[dict[str, Any]] | None = None,
    text: str | None = None,
) -> None:
    now = _utc_now()
    with get_conn() as conn:
        _exec(
            conn,
            """
            INSERT INTO user_reports (user_id, report_key, content_text, content_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, report_key) DO UPDATE SET
                content_text = excluded.content_text,
                content_json = excluded.content_json,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                report_key,
                text or "",
                json.dumps(records if records is not None else [], default=str),
                now,
            ),
        )


def get_user_report_records(user_id: str, report_key: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        row = _fetchone(
            conn,
            "SELECT content_json FROM user_reports WHERE user_id = ? AND report_key = ?",
            (user_id, report_key),
        )
        if not row:
            return []
        try:
            data = json.loads(row.get("content_json") or "[]")
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []


def get_user_report_text(user_id: str, report_key: str) -> str:
    with get_conn() as conn:
        row = _fetchone(
            conn,
            "SELECT content_text FROM user_reports WHERE user_id = ? AND report_key = ?",
            (user_id, report_key),
        )
        return (row.get("content_text") or "") if row else ""


def list_user_reports(user_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _fetchall(
            conn,
            "SELECT report_key, content_text, content_json, updated_at FROM user_reports WHERE user_id = ?",
            (user_id,),
        )


def record_calculation_run(
    *,
    user_id: str,
    batch_id: str | None,
    dataset_mode: str,
    status: str,
    summary: dict[str, Any] | None = None,
) -> str:
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    with get_conn() as conn:
        _exec(
            conn,
            """
            INSERT INTO calculation_runs (run_id, user_id, batch_id, dataset_mode, status, summary_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                user_id,
                batch_id,
                dataset_mode,
                status,
                json.dumps(summary or {}),
                _utc_now(),
            ),
        )
    return run_id


def list_user_runs(user_id: str, limit: int = 20) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = _fetchall(
            conn,
            "SELECT * FROM calculation_runs WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        )
        out = []
        for d in rows:
            try:
                d["summary"] = json.loads(d.pop("summary_json", "{}") or "{}")
            except json.JSONDecodeError:
                d["summary"] = {}
            out.append(d)
        return out


def delete_user_data(user_id: str) -> None:
    with get_conn() as conn:
        _exec(conn, "DELETE FROM user_trades WHERE user_id = ?", (user_id,))
        _exec(conn, "DELETE FROM user_reports WHERE user_id = ?", (user_id,))
        _exec(conn, "DELETE FROM calculation_runs WHERE user_id = ?", (user_id,))
        _exec(conn, "DELETE FROM import_batches WHERE user_id = ?", (user_id,))


def delete_user_runs(user_id: str) -> None:
    with get_conn() as conn:
        _exec(conn, "DELETE FROM calculation_runs WHERE user_id = ?", (user_id,))
