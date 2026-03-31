"""SQLite database for tracking download tasks and state machine."""
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional

from .config import DB_PATH

# ── state machine ─────────────────────────────────────────────────────────────
# pending → downloading → completed
#                        → failed  (retry_count >= max_retries)
#                        → skipped (manually skipped at any point)
# On restart: process pending + failed; skip completed + skipped.

_STATE_TRANSITIONS = {
    "pending":    {"downloading", "skipped"},
    "downloading": {"completed", "failed", "skipped"},
}


def validate_transition(cur: str, nxt: str) -> bool:
    return nxt in _STATE_TRANSITIONS.get(cur, set())


# ── connection ───────────────────────────────────────────────────────────────

def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Create tables if they don't exist."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = get_conn()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                book_title      TEXT NOT NULL,
                author          TEXT,
                category        TEXT,
                ctfile_url      TEXT NOT NULL UNIQUE,
                format          TEXT NOT NULL DEFAULT 'epub',
                status          TEXT NOT NULL DEFAULT 'pending',
                cdn_url         TEXT,
                local_path      TEXT,
                file_size       INTEGER,
                retry_count     INTEGER NOT NULL DEFAULT 0,
                max_retries     INTEGER NOT NULL DEFAULT 3,
                error_msg       TEXT,
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL,
                completed_at    TEXT
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_status ON tasks(status)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_category ON tasks(category)
        """)
        # Migration: convert old cdn_acquired → pending
        conn.execute("""
            UPDATE tasks SET status='pending', cdn_url=NULL
             WHERE status='cdn_acquired'
        """)
        # Migration: drop old composite unique index if present
        try:
            conn.execute("DROP INDEX IF EXISTS sqlite_autoindex_tasks_1")
        except Exception:
            pass
        conn.commit()
    finally:
        conn.close()
    # 重置上次进程崩溃/kill 遗留的孤儿 downloading 任务
    reset_stale_downloading()



def reset_stale_downloading():
    """
    把上次进程未正常退出遗留的 downloading 任务归还为 pending。
    同时清掉 cdn_url（CDN 链接有时效，过期后会 403），确保重试时重新获取。
    """
    import logging
    logger = logging.getLogger(__name__)
    conn = get_conn()
    try:
        cur = conn.execute("""
            UPDATE tasks
               SET status='pending', cdn_url=NULL, updated_at=datetime('now')
             WHERE status='downloading'
        """)
        conn.commit()
        if cur.rowcount:
            logger.warning(
                "reset_stale_downloading: %d orphaned 'downloading' task(s) "
                "reset to pending (cdn_url cleared).",
                cur.rowcount,
            )
    finally:
        conn.close()


def row_to_task(row: sqlite3.Row) -> dict:
    return dict(row)


# ── write helpers ──────────────────────────────────────────────────────────────

def upsert_task(conn: sqlite3.Connection, book_title: str,
                author: Optional[str], category: Optional[str],
                ctfile_url: str, format: str = "epub",
                max_retries: int = 3) -> int:
    """Insert or update a task. Existing completed/skipped tasks are NOT re-processed."""
    now = datetime.now().isoformat()
    cur = conn.execute(
        "SELECT id, status FROM tasks WHERE ctfile_url=?",
        (ctfile_url,)
    )
    row = cur.fetchone()
    if row:
        # Don't overwrite completed or skipped tasks on restart
        if row["status"] in ("completed", "skipped"):
            return row["id"]
        conn.execute("""
            UPDATE tasks
               SET status='pending', error_msg=NULL,
                   cdn_url=NULL, local_path=NULL, file_size=NULL,
                   updated_at=?
             WHERE id=?
        """, (now, row["id"]))
        conn.commit()
        return row["id"]
    else:
        cur = conn.execute("""
            INSERT INTO tasks
                (book_title,author,category,ctfile_url,format,status,
                 retry_count,max_retries,created_at,updated_at)
            VALUES (?,?,?,?,?,'pending',0,?,?,?)
        """, (book_title, author, category, ctfile_url, format,
              max_retries, now, now))
        conn.commit()
        return cur.lastrowid


def transition(conn: sqlite3.Connection, task_id: int, new_status: str,
               log_msg: str = ""):
    """Change status with validation and a log message."""
    row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        return
    cur_status = row["status"]
    if not validate_transition(cur_status, new_status):
        # Allow skipping from any non-terminal state
        if new_status == "skipped" and cur_status not in ("completed",):
            pass
        else:
            return
    now = datetime.now().isoformat()
    conn.execute(
        "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
        (new_status, now, task_id)
    )
    conn.commit()
    _log_state_change(task_id, cur_status, new_status, log_msg)


def _log_state_change(task_id: int, old: str, new: str, msg: str = ""):
    import logging
    logger = logging.getLogger(__name__)
    tail = f": {msg}" if msg else ""
    logger.info("[%d] %s → %s%s", task_id, old, new, tail)


def update_cdn(conn: sqlite3.Connection, task_id: int, cdn_url: str):
    """Store CDN URL (no status change)."""
    now = datetime.now().isoformat()
    conn.execute(
        "UPDATE tasks SET cdn_url=?, updated_at=? WHERE id=?",
        (cdn_url, now, task_id)
    )
    conn.commit()


def update_downloading(conn: sqlite3.Connection, task_id: int, local_path: str = ""):
    """Mark task as downloading."""
    now = datetime.now().isoformat()
    row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row and row["status"] == "downloading":
        return  # already in downloading
    conn.execute("""
        UPDATE tasks SET local_path=?, status='downloading', updated_at=?
         WHERE id=? AND status IN ('pending','failed')
    """, (local_path, now, task_id))
    conn.commit()
    _log_state_change(task_id, row["status"] if row else "?", "downloading")


def update_completed(conn: sqlite3.Connection, task_id: int,
                     local_path: str, file_size: int):
    now = datetime.now().isoformat()
    conn.execute("""
        UPDATE tasks
           SET local_path=?, file_size=?, status='completed',
               completed_at=?, updated_at=?
         WHERE id=?
    """, (local_path, file_size, now, now, task_id))
    conn.commit()
    _log_state_change(task_id, "downloading", "completed",
                      f"{file_size} bytes → {local_path}")


def update_failed(conn: sqlite3.Connection, task_id: int, error_msg: str):
    now = datetime.now().isoformat()
    row = conn.execute(
        "SELECT retry_count, max_retries, status FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    if not row:
        return
    new_count = row["retry_count"] + 1
    conn.execute(
        "UPDATE tasks SET error_msg=?, retry_count=?, updated_at=? WHERE id=?",
        (error_msg, new_count, now, task_id)
    )
    if new_count >= row["max_retries"]:
        conn.execute(
            "UPDATE tasks SET status='failed', updated_at=? WHERE id=?",
            (now, task_id)
        )
        conn.commit()
        _log_state_change(task_id, row["status"], "failed",
                          f"retries exhausted ({new_count}): {error_msg}")
    else:
        # Back to pending for retry; clear cdn_url so we re-fetch a fresh one
        # (CDN URLs are time-limited and may 403 if reused after expiry)
        conn.execute(
            "UPDATE tasks SET status='pending', cdn_url=NULL, updated_at=? WHERE id=?",
            (now, task_id)
        )
        conn.commit()
        _log_state_change(task_id, row["status"], "pending",
                          f"retry {new_count}/{row['max_retries']}: {error_msg}")


def skip_task(conn: sqlite3.Connection, task_id: int, reason: str = ""):
    """Manually skip a task."""
    now = datetime.now().isoformat()
    row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row and row["status"] in ("completed",):
        return
    conn.execute(
        "UPDATE tasks SET status='skipped', error_msg=?, updated_at=? WHERE id=?",
        (reason, now, task_id)
    )
    conn.commit()
    _log_state_change(task_id, row["status"] if row else "?", "skipped", reason)


# ── query helpers ─────────────────────────────────────────────────────────────

def get_pending(conn: sqlite3.Connection,
                category: Optional[str] = None,
                limit: int = 200) -> list[dict]:
    """Tasks that still need CDN URL + download (pending or failed with retries left)."""
    sql = "SELECT * FROM tasks WHERE status IN ('pending','failed')"
    params: list = []
    if category:
        sql += " AND category=?"
        params.append(category)
    sql += " ORDER BY id LIMIT ?"
    params.append(limit)
    cur = conn.execute(sql, params)
    return [row_to_task(r) for r in cur.fetchall()]


def get_all_for_download(conn: sqlite3.Connection,
                         category: Optional[str] = None) -> list[dict]:
    """All tasks ready for download attempt (pending/failed, have CDN or will fetch)."""
    sql = "SELECT * FROM tasks WHERE status IN ('pending','failed')"
    params: list = []
    if category:
        sql += " AND category=?"
        params.append(category)
    sql += " ORDER BY id"
    cur = conn.execute(sql, params)
    return [row_to_task(r) for r in cur.fetchall()]


def stats(conn: sqlite3.Connection) -> dict:
    cur = conn.execute(
        "SELECT status, COUNT(*) as cnt FROM tasks GROUP BY status"
    )
    rows = {r["status"]: r["cnt"] for r in cur.fetchall()}
    cur = conn.execute("SELECT COUNT(*) as total FROM tasks")
    rows["total"] = cur.fetchone()["total"]
    return rows


# ── CLI commands ───────────────────────────────────────────────────────────────

def cmd_init(_args):
    """Initialise the SQLite database."""
    init_db()
    print(f"Database initialized at {DB_PATH}")


def cmd_status(_args):
    """Show task statistics."""
    init_db()
    conn = get_conn()
    s = stats(conn)
    conn.close()
    print("=== ebook-treasure-chest status ===")
    for k, v in s.items():
        print(f"  {k}: {v}")


def cmd_retry(_args):
    """Reset failed tasks back to pending (CDN URL will be re-acquired)."""
    init_db()
    conn = get_conn()
    cur = conn.execute(
        "UPDATE tasks SET status='pending', cdn_url=NULL, retry_count=0 "
        "WHERE status='failed'"
    )
    conn.commit()
    print(f"Reset {cur.rowcount} failed task(s) to pending.")
    conn.close()


def cmd_reset(_args):
    """Reset all tasks to pending (full restart)."""
    init_db()
    conn = get_conn()
    cur = conn.execute("UPDATE tasks SET status='pending', cdn_url=NULL")
    conn.commit()
    print(f"Reset {cur.rowcount} task(s) to pending.")
    conn.close()


def cmd_fix_stale(_args):
    """Reset orphaned 'downloading' tasks to pending (use after crash/kill)."""
    init_db()
    conn = get_conn()
    cur = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE status='downloading'")
    stale = cur.fetchone()["cnt"]
    if stale == 0:
        print("No stale 'downloading' tasks found.")
    else:
        reset_stale_downloading()
        print(f"Reset {stale} stale 'downloading' task(s) to pending (cdn_url cleared).")
    s = stats(conn)
    conn.close()
    print("\n=== current status ===")
    for k, v in s.items():
        print(f"  {k}: {v}")
