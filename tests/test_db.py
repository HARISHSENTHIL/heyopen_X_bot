import sqlite3
from datetime import date, timedelta

import pytest

from app.config import Settings
from app.db import (
    VIDEO_FAILED,
    VIDEO_POSTED,
    VIDEO_QUEUED,
    VIDEO_READY,
    VIDEO_SUBMITTED,
    Store,
)


@pytest.fixture
def db_file(tmp_path):
    return str(tmp_path / "bot.db")


@pytest.fixture
def store(db_file):
    return Store(db_file)


def test_enqueue_idempotent(store):
    assert store.enqueue_video("1", "a", "alice", "p") is True
    assert store.enqueue_video("1", "a", "alice", "other") is False
    job = store.get_job("1")
    assert job.status == VIDEO_QUEUED
    assert job.prompt == "p"
    assert job.day == date.today().isoformat()
    assert job.attempts == 0
    assert job.submitted_at is None
    assert store.get_job("nope") is None


def test_counting_and_refund(store):
    store.enqueue_video("1", "a", "alice", "p")
    store.enqueue_video("2", "a", "alice", "p")
    store.enqueue_video("3", "b", "bob", "p")
    assert store.videos_today() == 3
    assert store.videos_for_author("a", "day") == 2
    store.update_job("1", status=VIDEO_FAILED)
    assert store.videos_today() == 2
    assert store.videos_for_author("a", "day") == 1
    for st in (VIDEO_SUBMITTED, VIDEO_READY, VIDEO_POSTED):
        store.update_job("2", status=st)
        assert store.videos_for_author("a", "lifetime") == 1


def test_window_day_vs_lifetime(store, db_file):
    store.enqueue_video("old", "a", "alice", "p")
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    store.update_job("old", day=yesterday)
    assert store.videos_for_author("a", "day") == 0
    assert store.videos_for_author("a", "lifetime") == 1
    assert store.videos_today() == 0
    store.enqueue_video("new", "a", "alice", "p")
    assert store.videos_for_author("a", "day") == 1
    assert store.videos_for_author("a", "lifetime") == 2
    with pytest.raises(ValueError):
        store.videos_for_author("a", "week")


def test_active_video_count(store):
    for i in range(5):
        store.enqueue_video(str(i), "a", "alice", "p")
    assert store.active_video_count() == 0
    store.update_job("0", status=VIDEO_SUBMITTED)
    store.update_job("1", status=VIDEO_READY)
    store.update_job("2", status=VIDEO_POSTED)
    store.update_job("3", status=VIDEO_FAILED)
    assert store.active_video_count() == 2


def test_jobs_in_status_ordering(store, db_file):
    store.enqueue_video("b", "a", "alice", "p")
    store.enqueue_video("a", "a", "alice", "p")
    store.enqueue_video("c", "a", "alice", "p")
    store.update_job("c", created_at="2000-01-01 00:00:00")
    ids = [j.tweet_id for j in store.jobs_in_status(VIDEO_QUEUED)]
    assert ids[0] == "c"
    assert ids[1:] == ["a", "b"]  # same created_at second -> tweet_id tiebreak
    store.update_job("a", status=VIDEO_READY)
    assert [j.tweet_id for j in store.jobs_in_status(VIDEO_READY, VIDEO_SUBMITTED)] == ["a"]
    assert store.jobs_in_status() == []


def test_update_job_whitelist_and_persistence(store, db_file):
    store.enqueue_video("1", "a", "alice", "p")
    with pytest.raises(ValueError):
        store.update_job("1", bogus="x")
    with pytest.raises(ValueError):
        store.update_job("1", **{"status = 'x' --": "y"})
    store.update_job(
        "1", status=VIDEO_SUBMITTED, provider_job_id="pj", cost=0.5,
        submitted_at=123.5, attempts=2, error="it's 'quoted'; DROP TABLE video_jobs",
    )
    store2 = Store(db_file)
    job = store2.get_job("1")
    assert (job.status, job.provider_job_id, job.cost, job.submitted_at, job.attempts) == (
        VIDEO_SUBMITTED, "pj", 0.5, 123.5, 2,
    )
    assert "DROP TABLE" in job.error
    assert [j.tweet_id for j in store2.jobs_in_status(VIDEO_SUBMITTED)] == ["1"]
    assert store2.enqueue_video("1", "a", "alice", "p") is False


def test_existing_behavior_unchanged(store, db_file):
    assert store.get_since_id() is None
    store.set_since_id("5")
    store.set_since_id("9")
    assert Store(db_file).get_since_id() == "9"
    assert not store.already_processed("t")
    store.mark_processed("t", "a", True)
    store.mark_processed("t", "a", False)  # ignored
    store.mark_processed("u", "a", False)
    assert store.already_processed("t")
    assert store.replies_today() == 1
    assert store.replies_today_for_author("a") == 1


# ---- Settings validator ----

def _s(**kw):
    return Settings(_env_file=None, **kw)


def test_settings_text_default(monkeypatch):
    monkeypatch.delenv("BOT_MODE", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    s = _s()
    assert s.bot_mode == "text"
    assert s.video_model == "meta/muse-video-2"
    assert s.openrouter_api_key is None


def test_settings_video_requires_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        _s(bot_mode="video")
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        _s(bot_mode="video", openrouter_api_key="  ")


def test_settings_video_requires_verified(monkeypatch):
    with pytest.raises(ValueError, match="REQUIRE_VERIFIED_AUTHOR"):
        _s(bot_mode="video", openrouter_api_key="k", require_verified_author=False)


def test_settings_video_valid():
    s = _s(bot_mode="video", openrouter_api_key="k")
    assert s.bot_mode == "video" and s.require_verified_author is True
    assert s.video_author_limit_window == "day"


def test_settings_text_mode_unvalidated():
    assert _s(require_verified_author=False).bot_mode == "text"


# ---- Scaling additions ----

def test_settings_scaling_defaults(monkeypatch):
    for k in ("VIDEO_MAX_POST_CHARS", "MAX_CONCURRENT_VIDEOS", "VIDEO_WORKER_THREADS"):
        monkeypatch.delenv(k, raising=False)
    s = _s()
    assert s.video_max_post_chars == 0
    assert s.max_concurrent_videos == 10
    assert s.video_worker_threads == 8
    assert s.video_x_concurrency == 4
    assert s.video_queue_max_age_seconds == 21600
    assert s.video_poll_interval_seconds == 3.0


def test_wal_and_pragmas(store):
    cur = store._conn
    assert cur.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert cur.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert cur.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL


def test_memory_db_works():
    s = Store(":memory:")
    assert s.enqueue_video("1", "a", "alice", "p") is True
    assert s.get_job("1").status == VIDEO_QUEUED


def test_indexes_exist(store):
    names = {
        r[0] for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='video_jobs'"
        )
    }
    assert {"idx_video_jobs_status_created", "idx_video_jobs_author_day"} <= names
    cols = [r[2] for r in store._conn.execute("PRAGMA index_info(idx_video_jobs_author_day)")]
    assert cols == ["author_id", "day"]


def test_queue_stats(store):
    assert store.queue_stats() == {"queued": 0, "oldest_queued_age_seconds": None}
    store.enqueue_video("1", "a", "alice", "p")
    store.enqueue_video("2", "a", "alice", "p")
    st = store.queue_stats()
    assert st["queued"] == 2 and 0 <= st["oldest_queued_age_seconds"] < 5
    store.update_job("1", created_at="2000-01-01 00:00:00")
    st = store.queue_stats()
    assert st["queued"] == 2 and st["oldest_queued_age_seconds"] > 86400 * 365
    store.update_job("1", status=VIDEO_READY)
    assert store.queue_stats()["queued"] == 1
    store.update_job("2", status=VIDEO_READY)
    assert store.queue_stats() == {"queued": 0, "oldest_queued_age_seconds": None}


def test_status_counts(store):
    assert store.status_counts() == {}
    for i in range(4):
        store.enqueue_video(str(i), "a", "alice", "p")
    store.update_job("0", status=VIDEO_READY)
    store.update_job("1", status=VIDEO_READY)
    store.update_job("2", status=VIDEO_FAILED)
    assert store.status_counts() == {VIDEO_READY: 2, VIDEO_FAILED: 1, VIDEO_QUEUED: 1}


def test_update_job_sets_null(store):
    store.enqueue_video("1", "a", "alice", "p")
    store.update_job("1", status=VIDEO_SUBMITTED, submitted_at=5.0, error="x")
    assert store.get_job("1").submitted_at == 5.0
    store.update_job("1", status=VIDEO_QUEUED, submitted_at=None, error=None)
    job = store.get_job("1")
    assert job.status == VIDEO_QUEUED and job.submitted_at is None and job.error is None


def test_thread_safety(store):
    import threading

    n_threads, n_ops = 8, 200
    errors: list[BaseException] = []

    def work(t):
        try:
            for i in range(n_ops):
                tid = f"{t}-{i}"
                assert store.enqueue_video(tid, f"a{t}", "u", "p") is True
                store.update_job(tid, status=VIDEO_READY if i % 2 else VIDEO_SUBMITTED)
                store.jobs_in_status(VIDEO_QUEUED, VIDEO_READY)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work, args=(t,)) for t in range(n_threads)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert errors == []
    total = n_threads * n_ops
    assert store.status_counts() == {VIDEO_READY: total // 2, VIDEO_SUBMITTED: total // 2}
    assert store.videos_today() == total
    assert len(store.jobs_in_status(VIDEO_READY)) == total // 2
