import threading
import time
from pathlib import Path

import pytest

from app import video_worker as vw
from app.db import (
    VIDEO_FAILED, VIDEO_POSTED, VIDEO_POSTING, VIDEO_QUEUED, VIDEO_READY,
    VIDEO_SUBMITTED, VIDEO_SUBMITTING, Store,
)
from app.video import JobStatus, ProviderJob, VideoProviderError
from app.video_worker import VideoWorker


class FakeProvider:
    def __init__(self):
        self.submits = []
        self.result = ProviderJob("p1", JobStatus.RUNNING)
        self.submit_error = None
        self.download_error = None
        self.submit_delay = 0.0
        self.active = 0
        self.peak = 0
        self._lock = threading.Lock()

    def submit(self, prompt):
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.submit_delay)
            if self.submit_error:
                raise self.submit_error
            with self._lock:
                self.submits.append(prompt)
                return f"p{len(self.submits)}"
        finally:
            with self._lock:
                self.active -= 1

    def poll(self, job_id):
        return self.result

    def download(self, job, dest):
        if self.download_error:
            raise self.download_error
        Path(dest).write_bytes(b"mp4")
        return dest


class FakeX:
    def __init__(self):
        self.uploads, self.replies = [], []
        self.fail = None
        self.upload_fail = None
        self.replied_targets = set()
        self.lookup_error = None

    def upload_video(self, path):
        if self.upload_fail:
            raise self.upload_fail
        self.uploads.append(path)
        return "m1"

    def reply_with_media(self, tweet_id, text, media_id):
        if self.fail:
            raise self.fail
        self.replies.append((tweet_id, text, media_id))
        return "r1"

    def recent_reply_targets(self):
        if self.lookup_error:
            raise self.lookup_error
        return set(self.replied_targets)


class XErr(Exception):
    def __init__(self, msg, retryable=False, status=None):
        super().__init__(msg)
        self.retryable = retryable
        self.status = status


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(vw, "REPLY_LOOKUP_DELAY", 0)
    monkeypatch.setattr(vw, "STRANDED_MIN_AGE", -1)
    store = Store(str(tmp_path / "t.db"))
    prov, x = FakeProvider(), FakeX()
    made = []

    def make(**kw):
        args = dict(
            tmp_dir=str(tmp_path / "v"), max_concurrent=2, job_timeout_seconds=900,
            dry_run=False, poll_interval_seconds=0, replies_per_15min=0,
        )
        args.update(kw)
        w = VideoWorker(store, prov, x, **args)
        w.tmp_dir.mkdir(parents=True, exist_ok=True)
        made.append(w)
        return w

    yield store, prov, x, make
    for w in made:
        w._pool.shutdown(wait=False, cancel_futures=True)


def complete(prov):
    prov.result = ProviderJob("p1", JobStatus.COMPLETED, url="u", cost=0.4)


def clear_waits(w):
    w._not_before.clear()
    w._x_pause_until = 0.0
    w._submit_pause_until = 0.0


def test_happy_path_posts_once_and_cleans_file(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "alice", "prompt")
    w = make()
    w.tick()
    assert store.get_job("t1").status == VIDEO_SUBMITTED
    complete(prov)
    w.tick()
    job = store.get_job("t1")
    assert job.status == VIDEO_POSTED and job.reply_tweet_id == "r1" and job.cost == 0.4
    # No @prefix: X adds the reply mention itself.
    assert x.replies == [("t1", "Here's your video.", "m1")]
    assert not Path(w.tmp_dir / "t1.mp4").exists()
    w.tick()
    assert len(x.replies) == 1


def test_concurrency_limit(env):
    store, prov, x, make = env
    for i in range(5):
        store.enqueue_video(f"t{i}", "a", "u", "p")
    make(max_concurrent=2).tick()
    assert len(store.jobs_in_status(VIDEO_SUBMITTED)) == 2
    assert len(store.jobs_in_status(VIDEO_QUEUED)) == 3


def test_submits_run_in_parallel(env):
    store, prov, x, make = env
    prov.submit_delay = 0.3
    for i in range(6):
        store.enqueue_video(f"t{i}", "a", "u", "p")
    t0 = time.time()
    make(max_concurrent=6, threads=6).tick()
    assert time.time() - t0 < 1.0  # serial would be ~1.8s
    assert prov.peak >= 4


def test_provider_failure_is_failed_and_refunded(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    prov.result = ProviderJob("p1", JobStatus.FAILED, error="refused")
    w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED
    assert store.videos_for_author("a1", "day") == 0
    assert x.replies == []


@pytest.mark.parametrize("code", [429, 402])
def test_rate_limit_requeues_and_pauses_never_drops(env, code):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.enqueue_video("t2", "a2", "u", "p")
    prov.submit_error = VideoProviderError("limit", retryable=(code == 429), status_code=code)
    w = make()
    w.tick()
    assert store.get_job("t1").status == VIDEO_QUEUED and store.get_job("t1").attempts >= 1
    assert w.stats()["submit_paused"] is True
    # many more rate-limit rounds: the job must NOT be failed
    for _ in range(10):
        clear_waits(w)
        store.update_job("t1", submitted_at=time.time() - 9999)
        w.tick()
    assert store.get_job("t1").status == VIDEO_QUEUED
    # provider recovers -> served
    prov.submit_error = None
    clear_waits(w)
    store.update_job("t1", submitted_at=time.time() - 9999)
    w.tick()
    assert store.get_job("t1").status == VIDEO_SUBMITTED


def test_paused_provider_blocks_submits(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w._submit_pause_until = time.time() + 60
    w.tick()
    assert store.get_job("t1").status == VIDEO_QUEUED and prov.submits == []


@pytest.mark.parametrize("code", [500, 503, None])
def test_ambiguous_submit_error_is_retried_not_dropped(env, code):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    prov.submit_error = VideoProviderError("maybe started", retryable=True, status_code=code)
    w = make()
    w.tick()
    assert store.get_job("t1").status == VIDEO_QUEUED  # money is no object; losing the user is
    prov.submit_error = None
    clear_waits(w)
    store.update_job("t1", submitted_at=time.time() - 9999)
    w.tick()
    assert store.get_job("t1").status == VIDEO_SUBMITTED


def test_ambiguous_submit_gives_up_after_max_attempts(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    prov.submit_error = VideoProviderError("boom", retryable=True, status_code=500)
    w = make()
    for _ in range(vw.MAX_SUBMIT_ATTEMPTS + 1):
        clear_waits(w)
        store.update_job("t1", submitted_at=time.time() - 9999) if store.get_job("t1").status == VIDEO_QUEUED else None
        w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED


def test_nonretryable_submit_fails_immediately(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    prov.submit_error = VideoProviderError("400 bad prompt", retryable=False, status_code=400)
    make().tick()
    assert store.get_job("t1").status == VIDEO_FAILED


def test_queue_max_age_drops_silently(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make(queue_max_age_seconds=1)
    store.update_job("t1", created_at="2020-01-01 00:00:00")
    w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED and prov.submits == []


def test_timeout(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make(job_timeout_seconds=10)
    w.tick()
    store.update_job("t1", submitted_at=time.time() - 100)
    clear_waits(w)
    w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED


def test_dry_run_never_touches_x(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make(dry_run=True)
    w.tick()
    complete(prov)
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED
    assert x.uploads == [] and x.replies == []


def test_upload_retry_then_success_no_double_upload(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    x.upload_fail = XErr("503", retryable=True)
    w.tick()
    assert store.get_job("t1").status == VIDEO_READY and store.get_job("t1").media_id is None
    x.upload_fail = None
    clear_waits(w)
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED and len(x.uploads) == 1


def test_ambiguous_reply_that_actually_posted_is_not_reposted(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    x.fail = XErr("timeout after send", retryable=True)
    x.replied_targets = {"t1"}  # X says the reply exists
    w.tick()
    job = store.get_job("t1")
    assert job.status == VIDEO_POSTED and x.replies == []


def test_ambiguous_reply_not_on_x_is_retried(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    x.fail = XErr("503", retryable=True)
    w.tick()
    assert store.get_job("t1").status == VIDEO_READY  # will retry, media_id kept
    assert store.get_job("t1").media_id == "m1"
    x.fail = None
    clear_waits(w)
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED and len(x.uploads) == 1 and len(x.replies) == 1


def test_ambiguous_reply_unverifiable_stays_posting_never_dropped_never_reposted(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    x.fail = XErr("503", retryable=True)
    x.lookup_error = RuntimeError("x down")
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTING and x.replies == []
    # X recovers; the reply never existed -> it is posted exactly once
    x.fail = None
    x.lookup_error = None
    clear_waits(w)
    w.tick()
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED and len(x.replies) == 1

def test_reply_429_is_retried_safely_and_pauses_x(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    x.fail = XErr("429", retryable=True, status=429)
    w.tick()
    assert store.get_job("t1").status == VIDEO_READY and w.stats()["x_paused"] is True
    x.fail = None
    clear_waits(w)
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED and len(x.uploads) == 1


def test_nonretryable_reply_failure_is_silent_failed(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    x.fail = XErr("403 video not allowed", retryable=False, status=403)
    w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED


def test_reply_pacing_queues_the_rest(env):
    store, prov, x, make = env
    for i in range(5):
        store.enqueue_video(f"t{i}", f"a{i}", "u", "p")
    w = make(max_concurrent=5, replies_per_15min=2)
    w.tick()
    complete(prov)
    w.tick()
    assert len(store.jobs_in_status(VIDEO_POSTED)) == 2
    assert len(store.jobs_in_status(VIDEO_READY)) == 3  # waiting in line, not dropped
    w.tick()
    assert len(store.jobs_in_status(VIDEO_POSTED)) == 2  # window still full
    w._reply_times.clear()  # window passes
    w.tick()
    assert len(store.jobs_in_status(VIDEO_POSTED)) == 4


def test_crash_while_submitting_is_requeued(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.update_job("t1", status=VIDEO_SUBMITTING, submitted_at=time.time())
    make()._recover()
    assert store.get_job("t1").status == VIDEO_QUEUED

def test_crash_while_posting_already_on_x_is_marked_posted(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.update_job("t1", status=VIDEO_POSTING, media_id="m1")
    x.replied_targets = {"t1"}
    make()._recover()
    assert store.get_job("t1").status == VIDEO_POSTED and x.replies == []

def test_crash_while_posting_not_on_x_is_reposted(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    f = w.tmp_dir / "t1.mp4"
    f.write_bytes(b"mp4")
    store.update_job("t1", status=VIDEO_POSTING, media_id="m1", video_path=str(f))
    w._recover()
    assert store.get_job("t1").status == VIDEO_READY

def test_crash_while_posting_unverifiable_waits(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.update_job("t1", status=VIDEO_POSTING, media_id="m1")
    x.lookup_error = RuntimeError("down")
    make()._recover()
    assert store.get_job("t1").status == VIDEO_POSTING  # not failed, not reposted

def test_status_is_submitting_during_the_paid_call(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    seen = {}
    orig = prov.submit

    def spy(prompt):
        seen["status"] = store.get_job("t1").status
        return orig(prompt)

    prov.submit = spy
    make().tick()
    assert seen["status"] == VIDEO_SUBMITTING


def test_unexpected_error_in_one_job_does_not_stall_others(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.enqueue_video("t2", "a2", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    real = prov.download

    def flaky(job, dest):
        if "t1" in str(dest):
            raise OSError("disk full")
        return real(job, dest)

    prov.download = flaky
    w.tick()
    assert store.get_job("t2").status == VIDEO_POSTED


def test_recovered_file_loss_is_not_timed_out(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.update_job("t1", status=VIDEO_READY, video_path="/gone.mp4", provider_job_id="p1",
                     submitted_at=time.time() - 99999)
    w = make(job_timeout_seconds=10)
    w._recover()
    complete(prov)
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED


def test_same_job_never_runs_twice_concurrently(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    job = store.get_job("t1")
    gate = threading.Event()
    ran = []

    def slow(j):
        ran.append(1)
        gate.wait(2)

    assert w._dispatch(job, slow) is True
    assert w._dispatch(job, slow) is False  # still busy
    gate.set()
    import concurrent.futures as cf
    cf.wait(w._futures)
    assert len(ran) == 1


# ---- regressions for the independent review ----

def test_stale_snapshot_cannot_post_twice(env):
    """A task from an old READY snapshot must not act once the job has moved on."""
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED and len(x.replies) == 1
    stale = store.get_job("t1")
    stale.status = VIDEO_READY  # the snapshot the phase would have dispatched from
    w._dispatch(stale, w._post_one, expect=VIDEO_READY)
    import concurrent.futures as cf
    cf.wait(w._futures)
    assert len(x.replies) == 1 and len(x.uploads) == 1


def test_stale_poll_cannot_overwrite_posted(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    w.tick()
    stale = store.get_job("t1")
    stale.status = VIDEO_SUBMITTED
    w._dispatch(stale, w._poll_one, expect=VIDEO_SUBMITTED)
    import concurrent.futures as cf
    cf.wait(w._futures)
    assert store.get_job("t1").status == VIDEO_POSTED


def test_unexpected_error_during_submit_does_not_leak_a_slot(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    prov.submit_error = RuntimeError("sqlite exploded")  # not a VideoProviderError
    w = make(max_concurrent=1)
    w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED or store.get_job("t1").status == VIDEO_QUEUED
    assert len(store.jobs_in_status(VIDEO_SUBMITTING)) == 0
    prov.submit_error = None
    clear_waits(w)
    store.update_job("t1", status=VIDEO_QUEUED, submitted_at=None)
    w.tick()
    assert store.get_job("t1").status == VIDEO_SUBMITTED


def test_sweep_requeues_stranded_submitting_but_not_busy_ones(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.enqueue_video("t2", "a2", "u", "p")
    store.update_job("t1", status=VIDEO_SUBMITTING)
    store.update_job("t2", status=VIDEO_SUBMITTING)
    w = make()
    w._busy.add("t2")  # a live task owns t2
    w._sweep_stuck()
    assert store.get_job("t1").status == VIDEO_QUEUED
    assert store.get_job("t2").status == VIDEO_SUBMITTING


def test_sweep_leaves_recent_posting_rows_alone(env, monkeypatch):
    store, prov, x, make = env
    monkeypatch.setattr(vw, "STRANDED_MIN_AGE", 30.0)  # a fresh row may still be in flight
    store.enqueue_video("t1", "a1", "u", "p")
    store.update_job("t1", status=VIDEO_POSTING, media_id="m1")
    make()._sweep_stuck()
    assert store.get_job("t1").status == VIDEO_POSTING


def test_failed_uploads_do_not_consume_reply_pacing(env):
    store, prov, x, make = env
    for i in range(3):
        store.enqueue_video(f"t{i}", f"a{i}", "u", "p")
    w = make(max_concurrent=3, replies_per_15min=3)
    w.tick()
    complete(prov)
    x.upload_fail = XErr("503", retryable=True)
    for _ in range(4):
        clear_waits(w)
        w.tick()
    assert len(w._reply_times) == 0  # no reply was ever attempted, nothing reserved
    x.upload_fail = None
    clear_waits(w)
    w.tick()
    assert len(store.jobs_in_status(VIDEO_POSTED)) == 3


def test_429_reply_releases_its_reservation(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make(replies_per_15min=5)
    w.tick()
    complete(prov)
    x.fail = XErr("429", retryable=True, status=429)
    w.tick()
    assert len(w._reply_times) == 0


def test_rate_limit_retries_are_not_counted_against_the_job(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    complete(prov)
    x.fail = XErr("429", retryable=True, status=429)
    for _ in range(vw.MAX_POST_ATTEMPTS + 5):
        clear_waits(w)
        w.tick()
    assert store.get_job("t1").status == VIDEO_READY  # waited out, never failed for 429s
    x.fail = None
    clear_waits(w)
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED


def test_stats_is_safe_while_replies_change(env):
    store, prov, x, make = env
    w = make()
    stop = threading.Event()
    errors = []

    def churn():
        while not stop.is_set():
            w._reserve_reply("x")
            w._release_reply("x")

    t = threading.Thread(target=churn)
    t.start()
    try:
        for _ in range(2000):
            try:
                w.stats()
            except Exception as e:  # noqa: BLE001
                errors.append(e)
    finally:
        stop.set()
        t.join()
    assert not errors


class FakeEnhancer:
    def __init__(self, fn=None):
        self.calls = []
        self.fn = fn or (lambda t: "ENHANCED: " + t)

    def enhance(self, text):
        self.calls.append(text)
        return self.fn(text)


def test_enhanced_prompt_is_what_the_provider_gets(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "dragon in NYC")
    enh = FakeEnhancer()
    make(enhancer=enh).tick()
    assert prov.submits == ["ENHANCED: dragon in NYC"] and enh.calls == ["dragon in NYC"]
    assert store.get_job("t1").prompt == "dragon in NYC"  # the user's text is kept as recorded


def test_enhancer_failure_path_still_submits_original(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "dragon in NYC")
    make(enhancer=FakeEnhancer(lambda t: t)).tick()  # real enhancer returns the original on failure
    assert prov.submits == ["dragon in NYC"]


def test_retry_after_429_does_not_enhance_twice(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "dragon")
    enh = FakeEnhancer()
    w = make(enhancer=enh)
    prov.submit_error = VideoProviderError("limit", retryable=True, status_code=429)
    w.tick()
    prov.submit_error = None
    clear_waits(w)
    store.update_job("t1", submitted_at=time.time() - 9999)
    w.tick()
    assert len(enh.calls) == 1 and prov.submits == ["ENHANCED: dragon"]


def test_no_enhancer_sends_prompt_as_is(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "raw text")
    make().tick()
    assert prov.submits == ["raw text"]


def test_slow_enhancer_runs_in_parallel_not_serially(env):
    store, prov, x, make = env
    for i in range(6):
        store.enqueue_video(f"t{i}", f"a{i}", "u", "p")

    def slow(t):
        time.sleep(0.3)
        return t

    t0 = time.time()
    make(max_concurrent=6, threads=6, enhancer=FakeEnhancer(slow)).tick()
    assert time.time() - t0 < 1.0  # serial would be 1.8s
