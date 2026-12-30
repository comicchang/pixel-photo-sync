from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("db")

VALID_BATCH_STATUSES = frozenset({"preparing", "staged", "pushing", "on_device", "stuck", "completed", "abandoned"})
ACTIVE_BATCH_STATUSES = ("preparing", "staged", "pushing", "on_device", "stuck")


class BatchNotActiveError(RuntimeError):
    """Raised when a batch transition or item staging races with batch abandonment/completion."""


SCHEMA_V3_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL DEFAULT 'primary',
    rel_path TEXT NOT NULL,
    item_type TEXT NOT NULL,
    has_motion INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    paired_video_rel TEXT,
    paired_video_size INTEGER DEFAULT 0,
    paired_video_mtime REAL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    batch_id TEXT,
    output_name TEXT,
    output_size INTEGER DEFAULT 0,
    error_msg TEXT,
    retry_count INTEGER DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(account, rel_path)
);

CREATE INDEX IF NOT EXISTS idx_items_acc_status ON items(account, status);
CREATE INDEX IF NOT EXISTS idx_items_batch ON items(batch_id);
CREATE INDEX IF NOT EXISTS idx_items_output ON items(output_name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_items_batch_output
    ON items(batch_id, output_name)
    WHERE batch_id IS NOT NULL AND output_name IS NOT NULL;

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    account TEXT NOT NULL DEFAULT 'primary',
    status TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    freeup_attempts INTEGER NOT NULL DEFAULT 0,
    pushed_at REAL,
    last_freeup_at REAL,
    freeup_executed_at REAL,
    completed_at REAL,
    note TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- Enforce strict single-active-batch exclusivity at the SQLite engine level (prevents cross-account races)
CREATE UNIQUE INDEX IF NOT EXISTS idx_batches_single_active
    ON batches((1))
    WHERE status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck');

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


class ProgressDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self._init_and_migrate()

    def _table_exists(self, name: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        return row is not None

    def _init_and_migrate(self) -> None:
        if self._table_exists("items"):
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(items)").fetchall()}
            if "account" not in cols:
                log.info("Migrating legacy single-account progress.db -> multi-account v3 (preserving all primary items)...")
                self.conn.executescript(
                    """
                    BEGIN IMMEDIATE;
                    ALTER TABLE items RENAME TO items_v1;
                    CREATE TABLE items (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        account TEXT NOT NULL DEFAULT 'primary',
                        rel_path TEXT NOT NULL,
                        item_type TEXT NOT NULL,
                        has_motion INTEGER NOT NULL DEFAULT 0,
                        size INTEGER NOT NULL,
                        mtime REAL NOT NULL,
                        paired_video_rel TEXT,
                        paired_video_size INTEGER DEFAULT 0,
                        paired_video_mtime REAL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'pending',
                        batch_id TEXT,
                        output_name TEXT,
                        output_size INTEGER DEFAULT 0,
                        error_msg TEXT,
                        retry_count INTEGER DEFAULT 0,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        UNIQUE(account, rel_path)
                    );
                    INSERT INTO items(
                        id, account, rel_path, item_type, has_motion, size, mtime, paired_video_rel,
                        paired_video_size, paired_video_mtime, status, batch_id, output_name,
                        output_size, error_msg, retry_count, created_at, updated_at
                    )
                    SELECT
                        id, 'primary', rel_path, item_type, CASE WHEN item_type='live_photo' THEN 1 ELSE 0 END,
                        size, mtime, paired_video_rel, paired_video_size, paired_video_mtime, status,
                        batch_id, output_name, output_size, error_msg, retry_count, created_at, updated_at
                    FROM items_v1;
                    DROP TABLE items_v1;
                    COMMIT;
                    """
                )
            elif "has_motion" not in cols:
                self.conn.execute("ALTER TABLE items ADD COLUMN has_motion INTEGER NOT NULL DEFAULT 0")
                self.conn.execute("UPDATE items SET has_motion=1 WHERE item_type='live_photo'")
                self.conn.commit()

        if self._table_exists("batches"):
            bcols = {r["name"] for r in self.conn.execute("PRAGMA table_info(batches)").fetchall()}
            if "account" not in bcols:
                self.conn.execute("ALTER TABLE batches ADD COLUMN account TEXT NOT NULL DEFAULT 'primary'")
                self.conn.commit()
            if "freeup_executed_at" not in bcols:
                self.conn.execute("ALTER TABLE batches ADD COLUMN freeup_executed_at REAL")
                self.conn.commit()
            # Ensure legacy DB with >=2 active batches never crashes CREATE UNIQUE INDEX on startup
            actives = self.conn.execute(
                "SELECT batch_id FROM batches WHERE status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck') "
                "ORDER BY created_at ASC"
            ).fetchall()
            if len(actives) > 1:
                now = time.time()
                for extra in actives[1:]:
                    bid = extra["batch_id"]
                    log.warning("Migration: abandoning duplicate legacy active batch %s before creating unique index", bid)
                    self.conn.execute(
                        "UPDATE items SET status='pending', batch_id=NULL, output_name=NULL, output_size=0, updated_at=? "
                        "WHERE batch_id=? AND status IN ('staged', 'on_device')",
                        (now, bid),
                    )
                    self.conn.execute(
                        "UPDATE batches SET status='abandoned', note='auto_abandoned_duplicate_active_on_migration', updated_at=? "
                        "WHERE batch_id=?",
                        (now, bid),
                    )
                self.conn.commit()

        if self._table_exists("kv"):
            old_scan = self.conn.execute("SELECT value FROM kv WHERE key='last_scan_at'").fetchone()
            new_scan = self.conn.execute("SELECT value FROM kv WHERE key='primary:last_scan_at'").fetchone()
            if old_scan and not new_scan:
                self.conn.execute(
                    "INSERT OR IGNORE INTO kv(key, value, updated_at) VALUES('primary:last_scan_at', ?, ?)",
                    (str(old_scan["value"]), time.time()),
                )
                self.conn.execute("DELETE FROM kv WHERE key='last_scan_at'")
                self.conn.commit()

        self.conn.executescript(SCHEMA_V3_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get_kv(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        now = time.time()
        self.conn.execute(
            "INSERT INTO kv(key, value, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, now),
        )
        self.conn.commit()

    def is_paused(self, account: str | None = None) -> bool:
        if self.get_kv("paused", "0") == "1":
            return True
        if account and self.get_kv(f"{account}:paused", "0") == "1":
            return True
        return False

    def set_paused(self, paused: bool, account: str | None = None) -> None:
        key = f"{account}:paused" if account else "paused"
        self.set_kv(key, "1" if paused else "0")

    def upsert_discovered(
        self,
        account: str,
        rel_path: str,
        item_type: str,
        size: int,
        mtime: float,
        paired_video_rel: str | None = None,
        paired_video_size: int = 0,
        paired_video_mtime: float = 0.0,
        has_motion: bool = False,
    ) -> str:
        """Atomic upsert safe against concurrent scans; re-queues changed files including skipped_cloud."""
        now = time.time()
        hm = 1 if (has_motion or item_type == "live_photo") else 0
        row = self.conn.execute(
            "SELECT id, item_type, has_motion, size, mtime, paired_video_rel, paired_video_size, paired_video_mtime, status "
            "FROM items WHERE account = ? AND rel_path = ?",
            (account, rel_path),
        ).fetchone()
        if row is None:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO items(account, rel_path, item_type, has_motion, size, mtime, paired_video_rel, "
                "paired_video_size, paired_video_mtime, status, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (account, rel_path, item_type, hm, size, mtime, paired_video_rel, paired_video_size, paired_video_mtime, now, now),
            )
            if cur.rowcount == 1:
                return "inserted"
            row = self.conn.execute(
                "SELECT id, item_type, has_motion, size, mtime, paired_video_rel, paired_video_size, paired_video_mtime, status "
                "FROM items WHERE account = ? AND rel_path = ?",
                (account, rel_path),
            ).fetchone()
            if row is None:
                return "unchanged"

        if row["status"] in ("backed_up", "skipped_cloud", "skipped_ignored"):
            # Do not re-queue already backed_up / skipped_cloud / skipped_ignored items on pure mtime drift
            # when item_type, motion flag, size, and paired video size/rel are all identical!
            unchanged = (
                row["item_type"] == item_type
                and int(row["has_motion"] or 0) == hm
                and int(row["size"]) == int(size)
                and (row["paired_video_rel"] or "") == (paired_video_rel or "")
                and int(row["paired_video_size"] or 0) == int(paired_video_size)
            )
        else:
            unchanged = (
                row["status"] not in ("missing", "nas_deleted_trashed")
                and row["item_type"] == item_type
                and int(row["has_motion"] or 0) == hm
                and int(row["size"]) == int(size)
                and abs(float(row["mtime"]) - float(mtime)) < 1.5
                and (row["paired_video_rel"] or "") == (paired_video_rel or "")
                and int(row["paired_video_size"] or 0) == int(paired_video_size)
                and abs(float(row["paired_video_mtime"] or 0.0) - float(paired_video_mtime)) < 1.5
            )
        if unchanged:
            return "unchanged"

        # Only staged/on_device are truly in-flight; skipped_cloud/skipped_ignored/nas_deleted_trashed/missing re-queue if present/changed.
        # Guard UPDATE with explicit status predicate to prevent clobbering concurrent staged/on_device transition!
        if row["status"] in ("pending", "backed_up", "failed", "skipped_cloud", "skipped_ignored", "nas_deleted_trashed", "missing"):
            cur = self.conn.execute(
                "UPDATE items SET item_type=?, has_motion=?, size=?, mtime=?, paired_video_rel=?, paired_video_size=?, "
                "paired_video_mtime=?, status='pending', batch_id=NULL, output_name=NULL, output_size=0, "
                "error_msg=NULL, updated_at=? "
                "WHERE id=? AND status IN ('pending', 'backed_up', 'failed', 'skipped_cloud', 'skipped_ignored', 'nas_deleted_trashed', 'missing')",
                (item_type, hm, size, mtime, paired_video_rel, paired_video_size, paired_video_mtime, now, row["id"]),
            )
            return "requeued" if cur.rowcount == 1 else "in_flight"
        return "in_flight"

    def clear_stale_paired_video(self, account: str, video_rel: str) -> None:
        self.conn.execute(
            "UPDATE items SET item_type='photo', has_motion=0, paired_video_rel=NULL, paired_video_size=0, paired_video_mtime=0, updated_at=? "
            "WHERE account=? AND paired_video_rel=? AND status IN ('pending', 'failed', 'missing')",
            (time.time(), account, video_rel),
        )

    def remove_orphan_paired_video(self, account: str, video_rel: str) -> None:
        self.conn.execute(
            "DELETE FROM items WHERE account = ? AND rel_path = ? AND item_type = 'video' AND status IN ('pending', 'failed', 'skipped_ignored')",
            (account, video_rel),
        )

    def abandon_batch(self, batch_id: str, reason: str = "manual_abandon") -> dict[str, int]:
        """Safely abandon an active/stuck batch and idempotently release non-backed-up items back to pending."""
        now = time.time()
        cur_batch = self.conn.execute(
            "UPDATE batches SET status='abandoned', completed_at=?, note=?, updated_at=? "
            "WHERE batch_id=? AND status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck')",
            (now, reason[:240], now, batch_id),
        )
        items_released = 0
        # Release items if batch just became abandoned OR was already abandoned (idempotent straggler recovery)
        row = self.conn.execute("SELECT status FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
        if cur_batch.rowcount == 1 or (row is not None and row["status"] == "abandoned"):
            cur_items = self.conn.execute(
                "UPDATE items SET status='pending', batch_id=NULL, output_name=NULL, output_size=0, error_msg=NULL, updated_at=? "
                "WHERE batch_id=? AND status IN ('staged', 'on_device')",
                (now, batch_id),
            )
            items_released = cur_items.rowcount
        self.conn.commit()
        return {"batches_abandoned": cur_batch.rowcount, "items_released": items_released}

    def commit(self) -> None:
        self.conn.commit()

    def get_active_batch(self) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM batches WHERE status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck') "
            "ORDER BY created_at ASC LIMIT 1"
        ).fetchone()

    def create_batch(self, batch_id: str, account: str) -> None:
        now = time.time()
        self.conn.execute(
            "INSERT INTO batches(batch_id, account, status, created_at, updated_at) VALUES(?, ?, 'preparing', ?, ?)",
            (batch_id, account, now, now),
        )
        self.conn.commit()

    ALLOWED_BATCH_COLUMNS = {
        "status",
        "item_count",
        "total_bytes",
        "freeup_attempts",
        "pushed_at",
        "last_freeup_at",
        "freeup_executed_at",
        "completed_at",
        "note",
        "updated_at",
    }

    def update_batch(self, batch_id: str, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        unknown = set(fields.keys()) - self.ALLOWED_BATCH_COLUMNS
        if unknown:
            raise ValueError(f"Disallowed batch update columns: {sorted(unknown)}")
        if "status" in fields and fields["status"] not in VALID_BATCH_STATUSES:
            raise ValueError(f"Invalid batch status: {fields['status']!r}")
        if fields.get("status") == "completed":
            leftover = self.conn.execute(
                "SELECT 1 FROM items WHERE batch_id=? AND status IN ('staged', 'on_device') LIMIT 1",
                (batch_id,),
            ).fetchone()
            if leftover is not None:
                raise BatchNotActiveError(f"Refusing to complete batch {batch_id}: staged/on_device items remain")
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [batch_id]
        # Never allow ordinary updates to revive a terminal ('completed'/'abandoned') batch!
        cur = self.conn.execute(
            f"UPDATE batches SET {cols} WHERE batch_id = ? AND status NOT IN ('completed', 'abandoned')",
            vals,
        )
        self.conn.commit()
        if cur.rowcount != 1:
            raise BatchNotActiveError(f"Batch {batch_id} is missing or already terminal (completed/abandoned)")

    def count_pending(self, account: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM items WHERE account=? AND status='pending'",
            (account,),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def select_pending_items(
        self,
        account: str,
        max_bytes: int,
        max_files: int,
        curated_test_limit: int = 0,
        hard_max_bytes: int | None = None,
    ) -> list[sqlite3.Row]:
        if curated_test_limit > 0:
            chosen: list[sqlite3.Row] = []
            lp_need = min(3, curated_test_limit)
            lps = self.conn.execute(
                "SELECT * FROM items WHERE account=? AND status='pending' AND item_type='live_photo' "
                "AND (size + COALESCE(paired_video_size, 0)) <= 25000000 ORDER BY mtime DESC LIMIT ?",
                (account, lp_need),
            ).fetchall()
            chosen.extend(lps)
            rem = curated_test_limit - len(chosen)
            if rem > 0:
                ph = self.conn.execute(
                    "SELECT * FROM items WHERE account=? AND status='pending' AND item_type='photo' "
                    "AND size <= 20000000 ORDER BY mtime DESC LIMIT 1",
                    (account,),
                ).fetchall()
                chosen.extend(ph)
                rem = curated_test_limit - len(chosen)
            if rem > 0:
                vid = self.conn.execute(
                    "SELECT * FROM items WHERE account=? AND status='pending' AND item_type='video' "
                    "AND size > 100000 AND size <= 50000000 ORDER BY mtime DESC LIMIT 1",
                    (account,),
                ).fetchall()
                chosen.extend(vid)
                rem = curated_test_limit - len(chosen)
            if rem > 0:
                chosen_ids = {r["id"] for r in chosen}
                extra = self.conn.execute(
                    "SELECT * FROM items WHERE account=? AND status='pending' ORDER BY mtime DESC LIMIT ?",
                    (account, curated_test_limit * 2),
                ).fetchall()
                for r in extra:
                    if r["id"] not in chosen_ids and len(chosen) < curated_test_limit:
                        est = int(r["size"]) + int(r["paired_video_size"] or 0)
                        if hard_max_bytes is not None and est > hard_max_bytes:
                            continue
                        chosen.append(r)
            return chosen

        if hard_max_bytes is not None:
            rows = self.conn.execute(
                "SELECT * FROM items WHERE account=? AND status='pending' "
                "AND (size + COALESCE(paired_video_size, 0)) <= ? "
                "ORDER BY mtime DESC LIMIT ?",
                (account, hard_max_bytes, max_files * 3),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM items WHERE account=? AND status='pending' ORDER BY mtime DESC LIMIT ?",
                (account, max_files * 3),
            ).fetchall()
        selected: list[sqlite3.Row] = []
        acc_bytes = 0
        for row in rows:
            est = int(row["size"]) + int(row["paired_video_size"] or 0)
            if selected and (acc_bytes + est > max_bytes or len(selected) >= max_files):
                break
            if not selected and est > max_bytes:
                selected.append(row)
                break
            selected.append(row)
            acc_bytes += est
        return selected

    def mark_item_staged(self, item_id: int, batch_id: str, output_name: str, output_size: int) -> None:
        cur = self.conn.execute(
            "UPDATE items SET status='staged', batch_id=?, output_name=?, output_size=?, error_msg=NULL, updated_at=? "
            "WHERE id=? AND status IN ('pending', 'failed') "
            "AND EXISTS (SELECT 1 FROM batches WHERE batch_id=? AND status IN ('preparing', 'staged', 'pushing', 'on_device'))",
            (batch_id, output_name, output_size, time.time(), item_id, batch_id),
        )
        self.conn.commit()
        if cur.rowcount != 1:
            b = self.conn.execute("SELECT status FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
            if b is None or b["status"] not in ("preparing", "staged", "pushing", "on_device"):
                raise BatchNotActiveError(
                    f"Batch {batch_id} is no longer active (status={b['status'] if b else 'missing'}); refusing to stage item {item_id}"
                )
            raise RuntimeError(f"Item {item_id} could not transition to staged (not in pending/failed state)")

    def mark_item_failed(
        self, item_id: int, error_msg: str, missing: bool = False, batch_id: str | None = None
    ) -> int:
        new_status = "missing" if missing else "failed"
        if batch_id is not None:
            cur = self.conn.execute(
                "UPDATE items SET status=?, batch_id=?, error_msg=?, retry_count=retry_count+1, updated_at=? "
                "WHERE id=? AND status IN ('pending', 'staged', 'on_device', 'failed') "
                "AND (batch_id IS NULL OR batch_id = ?) "
                "AND EXISTS (SELECT 1 FROM batches WHERE batch_id=? AND status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck'))",
                (new_status, batch_id, error_msg[:1000], time.time(), item_id, batch_id, batch_id),
            )
            self.conn.commit()
            if cur.rowcount != 1:
                b = self.conn.execute("SELECT status FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
                if b is None or b["status"] not in ACTIVE_BATCH_STATUSES:
                    raise BatchNotActiveError(
                        f"Batch {batch_id} is no longer active; refusing stale mark_item_failed for item {item_id}"
                    )
            return cur.rowcount
        cur = self.conn.execute(
            "UPDATE items SET status=?, error_msg=?, retry_count=retry_count+1, updated_at=? "
            "WHERE id=? AND status IN ('pending', 'failed') AND batch_id IS NULL",
            (new_status, error_msg[:1000], time.time(), item_id),
        )
        self.conn.commit()
        return cur.rowcount

    def mark_item_ignored(self, item_id: int, reason: str) -> int:
        """Silently ignore an unbackuppable item (e.g. <0.30s video fragment) without counting it as failed."""
        cur = self.conn.execute(
            "UPDATE items SET status='skipped_ignored', batch_id=NULL, output_name=NULL, output_size=0, "
            "error_msg=?, updated_at=? "
            "WHERE id=? AND status IN ('pending', 'failed')",
            (reason[:1000], time.time(), item_id),
        )
        self.conn.commit()
        return cur.rowcount

    def mark_batch_items_status(self, batch_id: str, from_status: str, to_status: str) -> int:
        cur = self.conn.execute(
            "UPDATE items SET status=?, updated_at=? "
            "WHERE batch_id=? AND status=? "
            "AND EXISTS (SELECT 1 FROM batches WHERE batch_id=? AND status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck'))",
            (to_status, time.time(), batch_id, from_status, batch_id),
        )
        self.conn.commit()
        return cur.rowcount

    def mark_batch_items_on_device_by_output(self, batch_id: str, output_names: list[str]) -> int:
        if not output_names:
            return 0
        now = time.time()
        total = 0
        for i in range(0, len(output_names), 500):
            chunk = output_names[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = self.conn.execute(
                f"UPDATE items SET status='on_device', error_msg=NULL, updated_at=? "
                f"WHERE batch_id=? AND status='staged' AND output_name IN ({placeholders}) "
                f"AND EXISTS (SELECT 1 FROM batches WHERE batch_id=? AND status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck'))",
                [now, batch_id, *chunk, batch_id],
            )
            total += cur.rowcount
        self.conn.commit()
        return total

    def mark_items_backed_up_by_output(self, batch_id: str, output_names: list[str]) -> int:
        if not output_names:
            return 0
        now = time.time()
        total = 0
        for i in range(0, len(output_names), 500):
            chunk = output_names[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = self.conn.execute(
                f"UPDATE items SET status='backed_up', error_msg=NULL, updated_at=? "
                f"WHERE batch_id=? AND status IN ('staged', 'on_device') AND output_name IN ({placeholders}) "
                f"AND EXISTS (SELECT 1 FROM batches WHERE batch_id=? AND status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck'))",
                [now, batch_id, *chunk, batch_id],
            )
            total += cur.rowcount
        self.conn.commit()
        return total

    def requeue_batch_items_by_output(self, batch_id: str, output_names: list[str], reason: str = "requeued_vanished") -> int:
        """Return vanished/unconfirmed batch items safely back to pending (NEVER backed_up)."""
        if not output_names:
            return 0
        now = time.time()
        total = 0
        for i in range(0, len(output_names), 500):
            chunk = output_names[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = self.conn.execute(
                f"UPDATE items SET status='pending', batch_id=NULL, output_name=NULL, output_size=0, error_msg=?, updated_at=? "
                f"WHERE batch_id=? AND status IN ('staged', 'on_device') AND output_name IN ({placeholders}) "
                f"AND EXISTS (SELECT 1 FROM batches WHERE batch_id=? AND status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck'))",
                [reason[:500], now, batch_id, *chunk, batch_id],
            )
            total += cur.rowcount
        self.conn.commit()
        return total

    def get_batch_items(self, batch_id: str, statuses: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
        if statuses:
            ph = ",".join("?" for _ in statuses)
            return self.conn.execute(
                f"SELECT * FROM items WHERE batch_id=? AND status IN ({ph}) ORDER BY id ASC",
                (batch_id, *statuses),
            ).fetchall()
        return self.conn.execute("SELECT * FROM items WHERE batch_id=? ORDER BY id ASC", (batch_id,)).fetchall()

    def retry_failed(self, account: str | None = None) -> int:
        active_guard = (
            "AND (batch_id IS NULL OR batch_id NOT IN ("
            "SELECT batch_id FROM batches WHERE status IN ('preparing', 'staged', 'pushing', 'on_device', 'stuck')))"
        )
        if account:
            cur = self.conn.execute(
                f"UPDATE items SET status='pending', batch_id=NULL, output_name=NULL, output_size=0, "
                f"error_msg=NULL, updated_at=? WHERE account=? AND status='failed' {active_guard}",
                (time.time(), account),
            )
        else:
            cur = self.conn.execute(
                f"UPDATE items SET status='pending', batch_id=NULL, output_name=NULL, output_size=0, "
                f"error_msg=NULL, updated_at=? WHERE status='failed' {active_guard}",
                (time.time(),),
            )
        self.conn.commit()
        return cur.rowcount

    def unskip_cloud(self, account: str | None = None) -> int:
        if account:
            cur = self.conn.execute(
                "UPDATE items SET status='pending', batch_id=NULL, output_name=NULL, output_size=0, "
                "error_msg=NULL, updated_at=? WHERE account=? AND status='skipped_cloud'",
                (time.time(), account),
            )
        else:
            cur = self.conn.execute(
                "UPDATE items SET status='pending', batch_id=NULL, output_name=NULL, output_size=0, "
                "error_msg=NULL, updated_at=? WHERE status='skipped_cloud'",
                (time.time(),),
            )
        self.conn.commit()
        return cur.rowcount

    def get_failed_items(self, account: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
        if account:
            return self.conn.execute(
                "SELECT id, account, rel_path, item_type, retry_count, error_msg, updated_at "
                "FROM items WHERE account=? AND status IN ('failed', 'missing') ORDER BY updated_at DESC LIMIT ?",
                (account, limit),
            ).fetchall()
        return self.conn.execute(
            "SELECT id, account, rel_path, item_type, retry_count, error_msg, updated_at "
            "FROM items WHERE status IN ('failed', 'missing') ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def get_account_summary(self, account: str) -> dict[str, Any]:
        counts: dict[str, dict[str, int]] = {}
        for row in self.conn.execute(
            "SELECT status, COUNT(*) AS cnt, COALESCE(SUM(size + COALESCE(paired_video_size, 0)), 0) AS src_bytes, "
            "COALESCE(SUM(output_size), 0) AS out_bytes FROM items WHERE account=? GROUP BY status",
            (account,),
        ).fetchall():
            counts[row["status"]] = {
                "count": int(row["cnt"]),
                "src_bytes": int(row["src_bytes"]),
                "out_bytes": int(row["out_bytes"]),
            }
        types: dict[str, int] = {}
        for row in self.conn.execute(
            "SELECT item_type, COUNT(*) AS cnt FROM items WHERE account=? GROUP BY item_type",
            (account,),
        ).fetchall():
            types[row["item_type"]] = int(row["cnt"])
        motion_cnt = int(
            self.conn.execute("SELECT COUNT(*) FROM items WHERE account=? AND has_motion=1", (account,)).fetchone()[0]
        )
        return {
            "account": account,
            "paused": self.is_paused(account),
            "by_status": counts,
            "by_type": types,
            "has_motion_count": motion_cnt,
            "last_scan_at": self.get_kv(f"{account}:last_scan_at", ""),
            "test_completed": self.get_kv(f"{account}:test_completed", "0") == "1",
        }
