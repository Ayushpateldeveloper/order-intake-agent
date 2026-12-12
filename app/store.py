"""Storage: jobs, attempts, traces, drafts, human queue, dead letters.

One SQL dialect is written (``?`` placeholders, ``RETURNING``) and run on either
PostgreSQL (psycopg 3, production) or SQLite (tests and local runs). The
Postgres claim uses ``FOR UPDATE SKIP LOCKED`` so several workers can share the
queue; SQLite runs a single worker and drops that clause.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _json(value: Any) -> str:
    return json.dumps(value, default=lambda o: str(o) if isinstance(o, Decimal) else o.isoformat(),
                      sort_keys=True)


class Store:
    def __init__(self, url: str):
        self.url = url
        self.lock = threading.RLock()
        if url.startswith("postgres"):
            import psycopg  # imported lazily so tests do not need it
            from psycopg.rows import dict_row

            self.dialect = "postgres"
            self.conn = psycopg.connect(url, autocommit=True, row_factory=dict_row)
        else:
            path = url.removeprefix("sqlite:///") if url.startswith("sqlite:///") else ":memory:"
            self.dialect = "sqlite"
            self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys = ON")

    # ------------------------------------------------------------ plumbing

    def _sql(self, sql: str) -> str:
        if self.dialect == "postgres":
            return sql.replace("?", "%s")
        return sql.replace(" FOR UPDATE SKIP LOCKED", "")

    def execute(self, sql: str, params: tuple = ()) -> list[dict]:
        with self.lock:
            cur = self.conn.execute(self._sql(sql), params)
            try:
                rows = cur.fetchall()
            except Exception:  # statements without a result set
                rows = []
            return [dict(r) for r in rows]

    def one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self.execute(sql, params)
        return rows[0] if rows else None

    def migrate(self) -> None:
        sql = (MIGRATIONS / "001_init.sql").read_text(encoding="utf-8")
        if self.dialect == "sqlite":
            sql = (sql.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
                      .replace("JSONB", "TEXT").replace("NUMERIC(12,6)", "TEXT"))
            with self.lock:
                self.conn.executescript(sql)
        else:
            with self.lock:
                self.conn.execute(sql)

    # ------------------------------------------------------------ jobs

    def enqueue(self, message_id: str, payload: dict) -> tuple[int, bool]:
        """Insert a job. Returns (job_id, created). Duplicate message ids are not re-queued."""
        existing = self.one("SELECT id FROM jobs WHERE message_id = ?", (message_id,))
        if existing:
            return existing["id"], False
        try:
            row = self.one(
                "INSERT INTO jobs (message_id, payload, status, attempts, created_at, updated_at) "
                "VALUES (?, ?, 'queued', 0, ?, ?) RETURNING id",
                (message_id, _json(payload), _now(), _now()),
            )
        except Exception:  # lost a race with a concurrent duplicate delivery
            existing = self.one("SELECT id FROM jobs WHERE message_id = ?", (message_id,))
            if existing:
                return existing["id"], False
            raise
        assert row is not None
        return row["id"], True

    def claim(self) -> dict | None:
        row = self.one(
            "UPDATE jobs SET status = 'running', attempts = attempts + 1, updated_at = ? "
            "WHERE id = (SELECT id FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1"
            " FOR UPDATE SKIP LOCKED) RETURNING id, message_id, payload, attempts",
            (_now(),),
        )
        if row and isinstance(row["payload"], str):
            row["payload"] = json.loads(row["payload"])
        return row

    def requeue_stale(self, older_than_iso: str) -> int:
        """Put jobs whose worker died back on the queue (crash recovery)."""
        rows = self.execute(
            "UPDATE jobs SET status = 'queued', updated_at = ? "
            "WHERE status = 'running' AND updated_at < ? RETURNING id",
            (_now(), older_than_iso),
        )
        return len(rows)

    def finish(self, job_id: int, status: str) -> None:
        self.execute("UPDATE jobs SET status = ?, updated_at = ? WHERE id = ?", (status, _now(), job_id))

    def job(self, job_id: int) -> dict | None:
        return self.one("SELECT * FROM jobs WHERE id = ?", (job_id,))

    # ------------------------------------------------------------ results

    def record_attempt(self, job_id: int, attempt: int, result: Any, latency_ms: int) -> None:
        self.execute(
            "INSERT INTO attempts (job_id, attempt, outcome, reason_category, reason, model_calls, "
            "tool_calls, input_tokens, output_tokens, cost_usd, models_used, latency_ms, trace, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, attempt, result.outcome, result.reason_category, result.reason, result.model_calls,
             result.tool_calls, result.input_tokens, result.output_tokens, str(result.cost_usd),
             _json(result.models_used), latency_ms, _json(result.trace), _now()),
        )

    def save_draft(self, job_id: int, draft: Any, warnings: list[str]) -> int:
        row = self.one(
            "INSERT INTO drafts (job_id, customer_id, customer_po_ref, body, warnings, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?) RETURNING id",
            (job_id, draft.customer_id, draft.customer_po_ref, _json(draft.model_dump(mode="json")),
             _json(warnings), _now()),
        )
        assert row is not None
        return row["id"]

    def po_ref_exists(self, customer_id: str, po_ref: str) -> bool:
        return self.one(
            "SELECT id FROM drafts WHERE customer_id = ? AND customer_po_ref = ? AND status <> 'rejected'",
            (customer_id, po_ref),
        ) is not None

    def draft(self, draft_id: int) -> dict | None:
        row = self.one("SELECT * FROM drafts WHERE id = ?", (draft_id,))
        if row:
            for k in ("body", "warnings"):
                if isinstance(row[k], str):
                    row[k] = json.loads(row[k])
        return row

    def set_draft_status(self, draft_id: int, status: str, erp_order_id: str | None = None) -> None:
        self.execute("UPDATE drafts SET status = ?, erp_order_id = ? WHERE id = ?",
                     (status, erp_order_id, draft_id))

    def to_human(self, job_id: int, category: str, reason: str) -> None:
        self.execute(
            "INSERT INTO human_queue (job_id, reason_category, reason, created_at) VALUES (?, ?, ?, ?)",
            (job_id, category, reason, _now()),
        )

    def dead_letter(self, job_id: int, reason: str, trace: list[dict]) -> int:
        row = self.one(
            "INSERT INTO dead_letters (job_id, reason, trace, created_at) VALUES (?, ?, ?, ?) RETURNING id",
            (job_id, reason, _json(trace), _now()),
        )
        assert row is not None
        return row["id"]

    def retry_dead_letter(self, dl_id: int) -> int | None:
        row = self.one("SELECT job_id, retried_at FROM dead_letters WHERE id = ?", (dl_id,))
        if not row or row["retried_at"]:
            return None
        self.execute("UPDATE dead_letters SET retried_at = ? WHERE id = ?", (_now(), dl_id))
        self.execute("UPDATE jobs SET status = 'queued', updated_at = ? WHERE id = ?", (_now(), row["job_id"]))
        return row["job_id"]

    def attempts_for(self, job_id: int) -> list[dict]:
        rows = self.execute("SELECT * FROM attempts WHERE job_id = ? ORDER BY attempt", (job_id,))
        for r in rows:
            for k in ("trace", "models_used"):
                if isinstance(r[k], str):
                    r[k] = json.loads(r[k])
        return rows

    def count(self, table: str, where: str = "1=1", params: tuple = ()) -> int:
        assert table in {"jobs", "attempts", "drafts", "human_queue", "dead_letters"}
        row = self.one(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", params)
        return int(row["n"]) if row else 0
