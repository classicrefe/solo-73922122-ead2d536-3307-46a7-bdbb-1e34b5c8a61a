"""SQLite persistence layer.

The database stores the original PNG blob, the mandatory keep boxes,
at most 20 forbidden (do-not-show) boxes that can only be replaced as one
whole group, and every approved/revoked crop with its public token.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

# How long a connection waits for another writer before failing. The image
# replacement validates its plan outside the write lock, then takes the lock
# only for the final, short compare-and-swap commit.
BUSY_TIMEOUT_MS = 15_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    filename         TEXT    NOT NULL,
    width            INTEGER NOT NULL,
    height           INTEGER NOT NULL,
    image            BLOB    NOT NULL,
    created_at       TEXT    NOT NULL,
    image_updated_at TEXT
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

CREATE TABLE IF NOT EXISTS image_replacements (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id        INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    old_image_sha256 TEXT    NOT NULL,
    new_image_sha256 TEXT    NOT NULL,
    old_width        INTEGER NOT NULL,
    old_height       INTEGER NOT NULL,
    new_width        INTEGER NOT NULL,
    new_height       INTEGER NOT NULL,
    offset_x         INTEGER NOT NULL,
    offset_y         INTEGER NOT NULL,
    verified_crops   INTEGER NOT NULL,
    plan_json        TEXT    NOT NULL,
    created_at       TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_keep_record      ON keep_boxes(record_id);
CREATE INDEX IF NOT EXISTS idx_forbidden_record ON forbidden_boxes(record_id);
CREATE INDEX IF NOT EXISTS idx_crops_record     ON crops(record_id);
CREATE INDEX IF NOT EXISTS idx_replace_record   ON image_replacements(record_id);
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
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection inside a ``BEGIN IMMEDIATE`` write transaction.

        The write lock is taken up front, so checks made inside the block are
        still true when the block commits. Any exception rolls everything back.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def read_transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection inside a read-only transaction (WAL snapshot).

        All reads in the block see one consistent database state.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()

    def init(self) -> None:
        conn = self.connect()
        try:
            if self.path != ":memory:":
                # WAL lets the pixel comparison read a stable snapshot while
                # archivist edits and approvals commit concurrently.
                conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            self._migrate(conn)
            conn.commit()
        finally:
            conn.close()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Bring databases created by older versions up to the current schema."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(records)")}
        if "image_updated_at" not in columns:
            conn.execute("ALTER TABLE records ADD COLUMN image_updated_at TEXT")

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
            conn.execute(
                "SELECT id, filename, width, height, created_at, image_updated_at"
                " FROM records ORDER BY id"
            )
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

    # -- image replacement -------------------------------------------------

    def update_record_image(
        self,
        conn: sqlite3.Connection,
        record_id: int,
        *,
        image: bytes,
        width: int,
        height: int,
    ) -> None:
        conn.execute(
            "UPDATE records SET image = ?, width = ?, height = ?,"
            " image_updated_at = ? WHERE id = ?",
            (image, width, height, utc_now(), record_id),
        )

    def insert_replacement(
        self,
        conn: sqlite3.Connection,
        *,
        record_id: int,
        old_image_sha256: str,
        new_image_sha256: str,
        old_width: int,
        old_height: int,
        new_width: int,
        new_height: int,
        offset_x: int,
        offset_y: int,
        verified_crops: int,
        plan_json: str,
    ) -> int:
        cur = conn.execute(
            "INSERT INTO image_replacements (record_id, old_image_sha256,"
            " new_image_sha256, old_width, old_height, new_width, new_height,"
            " offset_x, offset_y, verified_crops, plan_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record_id,
                old_image_sha256,
                new_image_sha256,
                old_width,
                old_height,
                new_width,
                new_height,
                offset_x,
                offset_y,
                verified_crops,
                plan_json,
                utc_now(),
            ),
        )
        return int(cur.lastrowid)

    def list_replacements(
        self, conn: sqlite3.Connection, record_id: int | None = None
    ) -> list[sqlite3.Row]:
        if record_id is None:
            return list(conn.execute("SELECT * FROM image_replacements ORDER BY id"))
        return list(
            conn.execute(
                "SELECT * FROM image_replacements WHERE record_id = ? ORDER BY id",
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

    def update_crop_box(
        self, conn: sqlite3.Connection, crop_id: int, box: dict[str, int]
    ) -> None:
        conn.execute(
            "UPDATE crops SET x = ?, y = ?, w = ?, h = ? WHERE id = ?",
            (box["x"], box["y"], box["w"], box["h"], crop_id),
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
