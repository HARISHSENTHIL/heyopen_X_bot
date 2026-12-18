import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path

VIDEO_QUEUED = "queued"
VIDEO_SUBMITTING = "submitting"  # intent persisted BEFORE the paid call; unknown outcome after a crash
VIDEO_SUBMITTED = "submitted"
VIDEO_READY = "ready"
VIDEO_POSTING = "posting"  # set BEFORE create_tweet; unknown outcome after a crash
VIDEO_POSTED = "posted"
VIDEO_FAILED = "failed"

_JOB_COLUMNS = (
    "tweet_id", "author_id", "author_username", "status", "prompt",
    "provider_job_id", "result_url", "video_path", "media_id", "error", "cost",
    "reply_tweet_id", "attempts", "day", "created_at", "updated_at", "submitted_at",
)
_UPDATABLE = frozenset(_JOB_COLUMNS) - {"tweet_id"}


@dataclass
class VideoJob:
    tweet_id: str
    author_id: str
    author_username: str
    status: str
    prompt: str
    provider_job_id: str | None
    result_url: str | None
    video_path: str | None
    media_id: str | None
    error: str | None
    cost: float | None
    reply_tweet_id: str | None
    attempts: int
    day: str
    created_at: str
    updated_at: str
    submitted_at: float | None


class Store:
    """Sqlite-backed dedupe log + daily reply budget. One writer thread (the poller),
    so a single connection with a lock is enough — no pool needed at this volume."""

    def __init__(self, db_path: str):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            db_path, check_same_thread=False, timeout=5.0
        )
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA journal_mode=WAL")  # no-op (returns 'memory') for :memory:
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS processed_mentions (
                tweet_id TEXT PRIMARY KEY,
                author_id TEXT NOT NULL,
                day TEXT NOT NULL,
                replied INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )"""
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)"
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS video_jobs (
                tweet_id TEXT PRIMARY KEY,
                author_id TEXT NOT NULL,
                author_username TEXT NOT NULL,
                status TEXT NOT NULL,
                prompt TEXT NOT NULL,
                provider_job_id TEXT,
                result_url TEXT,
                video_path TEXT,
                media_id TEXT,
                error TEXT,
                cost REAL,
                reply_tweet_id TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                day TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                submitted_at REAL
            )"""
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_video_jobs_status_created "
            "ON video_jobs (status, created_at)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_video_jobs_author_day "
            "ON video_jobs (author_id, day)"
        )
        self._conn.commit()

    @contextmanager
    def _cursor(self):
        with self._lock:
            cur = self._conn.cursor()
            try:
                yield cur
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
            finally:
                cur.close()

    def get_since_id(self) -> str | None:
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT value FROM state WHERE key = 'since_id'"
            ).fetchone()
            return row[0] if row else None

    def set_since_id(self, tweet_id: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO state (key, value) VALUES ('since_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (tweet_id,),
            )

    def already_processed(self, tweet_id: str) -> bool:
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT 1 FROM processed_mentions WHERE tweet_id = ?", (tweet_id,)
            ).fetchone()
            return row is not None

    def replies_today(self) -> int:
        today = date.today().isoformat()
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT COUNT(*) FROM processed_mentions WHERE day = ? AND replied = 1",
                (today,),
            ).fetchone()
            return row[0]

    def replies_today_for_author(self, author_id: str) -> int:
        today = date.today().isoformat()
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT COUNT(*) FROM processed_mentions "
                "WHERE day = ? AND author_id = ? AND replied = 1",
                (today, author_id),
            ).fetchone()
            return row[0]

    def mark_processed(self, tweet_id: str, author_id: str, replied: bool) -> None:
        today = date.today().isoformat()
        with self._cursor() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO processed_mentions "
                "(tweet_id, author_id, day, replied) VALUES (?, ?, ?, ?)",
                (tweet_id, author_id, today, int(replied)),
            )

    # ---- video jobs ----

    def enqueue_video(
        self, tweet_id: str, author_id: str, author_username: str, prompt: str
    ) -> bool:
        today = date.today().isoformat()
        with self._cursor() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO video_jobs "
                "(tweet_id, author_id, author_username, status, prompt, day) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (tweet_id, author_id, author_username, VIDEO_QUEUED, prompt, today),
            )
            return cur.rowcount == 1

    def videos_today(self) -> int:
        today = date.today().isoformat()
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT COUNT(*) FROM video_jobs WHERE day = ? AND status != ?",
                (today, VIDEO_FAILED),
            ).fetchone()
            return row[0]

    def videos_for_author(self, author_id: str, window: str) -> int:
        if window not in ("day", "lifetime"):
            raise ValueError(f"unknown window: {window!r}")
        sql = "SELECT COUNT(*) FROM video_jobs WHERE author_id = ? AND status != ?"
        params: list = [author_id, VIDEO_FAILED]
        if window == "day":
            sql += " AND day = ?"
            params.append(date.today().isoformat())
        with self._cursor() as cur:
            return cur.execute(sql, params).fetchone()[0]

    def active_video_count(self) -> int:
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT COUNT(*) FROM video_jobs WHERE status IN (?, ?)",
                (VIDEO_SUBMITTED, VIDEO_READY),
            ).fetchone()
            return row[0]

    def jobs_in_status(self, *statuses: str) -> list[VideoJob]:
        if not statuses:
            return []
        marks = ",".join("?" * len(statuses))
        with self._cursor() as cur:
            rows = cur.execute(
                f"SELECT {', '.join(_JOB_COLUMNS)} FROM video_jobs "
                f"WHERE status IN ({marks}) ORDER BY created_at, tweet_id",
                statuses,
            ).fetchall()
        return [VideoJob(*r) for r in rows]

    def queue_stats(self) -> dict:
        with self._cursor() as cur:
            n, oldest = cur.execute(
                "SELECT COUNT(*), MIN(CAST(strftime('%s', created_at) AS INTEGER)) "
                "FROM video_jobs WHERE status = ?",
                (VIDEO_QUEUED,),
            ).fetchone()
            now = cur.execute("SELECT CAST(strftime('%s','now') AS INTEGER)").fetchone()[0]
        if not n or oldest is None:
            return {"queued": 0, "oldest_queued_age_seconds": None}
        return {"queued": n, "oldest_queued_age_seconds": float(max(0, now - oldest))}

    def status_counts(self) -> dict[str, int]:
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT status, COUNT(*) FROM video_jobs GROUP BY status"
            ).fetchall()
        return {s: c for s, c in rows}

    def get_job(self, tweet_id: str) -> VideoJob | None:
        with self._cursor() as cur:
            row = cur.execute(
                f"SELECT {', '.join(_JOB_COLUMNS)} FROM video_jobs WHERE tweet_id = ?",
                (tweet_id,),
            ).fetchone()
        return VideoJob(*row) if row else None

    def update_job(self, tweet_id: str, **fields) -> None:
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"cannot update column(s): {sorted(unknown)}")
        sets = [f"{k} = ?" for k in fields] + ["updated_at = datetime('now')"]
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE video_jobs SET {', '.join(sets)} WHERE tweet_id = ?",
                (*fields.values(), tweet_id),
            )
