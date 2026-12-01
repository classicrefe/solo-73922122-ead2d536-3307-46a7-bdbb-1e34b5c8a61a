"""SQLite persistence layer.

The database stores the original PNG blob, the mandatory keep boxes,
at most 20 forbidden (do-not-show) boxes that can only be replaced as one
whole group, and every approved/revoked crop with its public token.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    filename   TEXT    NOT NULL,
    width      INTEGER NOT NULL,
    height     INTEGER NOT NULL,
    image      BLOB    NOT NULL,
    created_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS keep_boxes (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    x         INTEGER NOT NULL,
    y         INTEGER NOT NULL,
    w         INTEGER NOT NULL,
    h         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS forbidden_boxes (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    x         INTEGER NOT NULL,
    y         INTEGER NOT NULL,
    w         INTEGER NOT NULL,
    h         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS crops (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id     INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    x             INTEGER NOT NULL,
    y             INTEGER NOT NULL,
    w             INTEGER NOT NULL,
    h             INTEGER NOT NULL,
    token         TEXT    NOT NULL UNIQUE,
    status        TEXT    NOT NULL DEFAULT 'approved'
                  CHECK (status IN ('approved', 'revoked')),
    approved_at   TEXT    NOT NULL,
    revoked_at    TEXT,
    revoke_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_keep_record      ON keep_boxes(record_id);
CREATE INDEX IF NOT EXISTS idx_forbidden_record ON forbidden_boxes(record_id);
CREATE INDEX IF NOT EXISTS idx_crops_record     ON crops(record_id);
"""

MAX_FORBIDDEN_BOXES = 20


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Thin wrapper around a single SQLite file."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.init()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def init(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    # -- records -----------------------------------------------------------

    def insert_record(
        self,
        conn: sqlite3.Connection,
        *,
        filename: str,
        width: int,
        height: int,
        image: bytes,
        keep_boxes: Iterable[dict[str, int]],
        forbidden_boxes: Iterable[dict[str, int]],
    ) -> int:
        cur = conn.execute(
            "INSERT INTO records (filename, width, height, image, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (filename, width, height, image, utc_now()),
        )
        record_id = int(cur.lastrowid)
        self._replace_boxes(conn, record_id, "keep_boxes", keep_boxes)
        self._replace_boxes(conn, record_id, "forbidden_boxes", forbidden_boxes)
        return record_id

    def get_record(self, conn: sqlite3.Connection, record_id: int) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM records WHERE id = ?", (record_id,)
        ).fetchone()

    def list_records(self, conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return list(
            conn.execute("SELECT id, filename, width, height, created_at FROM records ORDER BY id")
        )

    # -- boxes -------------------------------------------------------------

    def _replace_boxes(
        self,
        conn: sqlite3.Connection,
        record_id: int,
        table: str,
        boxes: Iterable[dict[str, int]],
    ) -> None:
        if table not in ("keep_boxes", "forbidden_boxes"):
            raise ValueError(table)
        conn.execute(f"DELETE FROM {table} WHERE record_id = ?", (record_id,))
        conn.executemany(
            f"INSERT INTO {table} (record_id, x, y, w, h) VALUES (?, ?, ?, ?, ?)",
            [(record_id, b["x"], b["y"], b["w"], b["h"]) for b in boxes],
        )

    def replace_boxes(
        self,
        conn: sqlite3.Connection,
        record_id: int,
        kind: str,
        boxes: Iterable[dict[str, int]],
    ) -> None:
        """Replace a whole box group in one transaction."""
        table = "keep_boxes" if kind == "keep" else "forbidden_boxes"
        self._replace_boxes(conn, record_id, table, boxes)

    def list_boxes(self, conn: sqlite3.Connection, record_id: int, kind: str) -> list[sqlite3.Row]:
        table = "keep_boxes" if kind == "keep" else "forbidden_boxes"
        return list(
            conn.execute(
                f"SELECT x, y, w, h FROM {table} WHERE record_id = ? ORDER BY id",
                (record_id,),
            )
        )

    # -- crops -------------------------------------------------------------

    def insert_crop(
        self, conn: sqlite3.Connection, record_id: int, box: dict[str, int], token: str
    ) -> int:
        cur = conn.execute(
            "INSERT INTO crops (record_id, x, y, w, h, token, status, approved_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'approved', ?)",
            (record_id, box["x"], box["y"], box["w"], box["h"], token, utc_now()),
        )
        return int(cur.lastrowid)

    def find_crop_by_box(
        self, conn: sqlite3.Connection, record_id: int, box: dict[str, int]
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM crops WHERE record_id = ? AND x = ? AND y = ? AND w = ? AND h = ?",
            (record_id, box["x"], box["y"], box["w"], box["h"]),
        ).fetchone()

    def get_crop_by_token(self, conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM crops WHERE token = ?", (token,)).fetchone()

    def list_crops(
        self, conn: sqlite3.Connection, record_id: int | None = None
    ) -> list[sqlite3.Row]:
        if record_id is None:
            return list(conn.execute("SELECT * FROM crops ORDER BY id"))
        return list(
            conn.execute(
                "SELECT * FROM crops WHERE record_id = ? ORDER BY id", (record_id,)
            )
        )

    def revoke_crop(
        self, conn: sqlite3.Connection, crop_id: int, reason: str
    ) -> None:
        conn.execute(
            "UPDATE crops SET status = 'revoked', revoked_at = ?, revoke_reason = ?"
            " WHERE id = ? AND status = 'approved'",
            (utc_now(), reason, crop_id),
        )

    def reactivate_crop(self, conn: sqlite3.Connection, crop_id: int) -> None:
        """Re-approval of a previously revoked crop restores the same link."""
        conn.execute(
            "UPDATE crops SET status = 'approved', approved_at = ?, revoked_at = NULL,"
            " revoke_reason = NULL WHERE id = ?",
            (utc_now(), crop_id),
        )


def box_dicts(rows: Iterable[sqlite3.Row]) -> list[dict[str, int]]:
    return [{"x": r["x"], "y": r["y"], "w": r["w"], "h": r["h"]} for r in rows]


def crop_box(row: sqlite3.Row | dict[str, Any]) -> dict[str, int]:
    return {"x": row["x"], "y": row["y"], "w": row["w"], "h": row["h"]}
