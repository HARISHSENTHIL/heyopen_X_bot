import time
from pathlib import Path

import pytest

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

    def submit(self, prompt):
        if self.submit_error:
            raise self.submit_error
        self.submits.append(prompt)
        return f"p{len(self.submits)}"

    def poll(self, job_id):
        return self.result

    def download(self, job, dest):
        if self.download_error:
            raise self.download_error
        Path(dest).write_bytes(b"mp4")
        return dest


class FakeX:
    def __init__(self):
        self.uploads, self.replies, self.fail = [], [], None

    def upload_video(self, path):
        if getattr(self, "upload_fail", None):
            raise self.upload_fail
        self.uploads.append(path)
        return "m1"

    def reply_with_media(self, tweet_id, text, media_id):
        if self.fail:
            raise self.fail
        self.replies.append((tweet_id, text, media_id))
        return "r1"


class Retryable(Exception):
    retryable = True


@pytest.fixture
def env(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    prov, x = FakeProvider(), FakeX()

    def make(**kw):
        args = dict(tmp_dir=str(tmp_path / "v"), max_concurrent=2, job_timeout_seconds=900, dry_run=False)
        args.update(kw)
        w = VideoWorker(store, prov, x, **args)
        w.tmp_dir.mkdir(parents=True, exist_ok=True)
        return w

    return store, prov, x, make


def test_happy_path_posts_once_and_cleans_file(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "alice", "prompt")
    w = make()
    w.tick()  # submit
    assert store.get_job("t1").status == VIDEO_SUBMITTED
    prov.result = ProviderJob("p1", JobStatus.COMPLETED, url="u", cost=0.4)
    w.tick()  # poll+download+post in the same tick
    job = store.get_job("t1")
    assert job.status == VIDEO_POSTED and job.reply_tweet_id == "r1" and job.cost == 0.4
    assert x.replies == [("t1", "@alice Here's your video.", "m1")]
    assert not Path(w.tmp_dir / "t1.mp4").exists()
    w.tick()
    assert len(x.replies) == 1  # never posts twice


def test_concurrency_limit(env):
    store, prov, x, make = env
    for i in range(4):
        store.enqueue_video(f"t{i}", "a", "u", "p")
    make(max_concurrent=2).tick()
    assert len(store.jobs_in_status(VIDEO_SUBMITTED)) == 2
    assert len(store.jobs_in_status(VIDEO_QUEUED)) == 2


def test_provider_failure_is_failed_and_refunded(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    prov.result = ProviderJob("p1", JobStatus.FAILED, error="refused")
    w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED
    assert store.videos_for_author("a1", "day") == 0
    assert x.replies == []  # silent


def test_retryable_submit_stays_queued_then_fails_after_max(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    prov.submit_error = VideoProviderError("429", retryable=True, status_code=429)
    w = make()
    w.tick()
    assert store.get_job("t1").status == VIDEO_QUEUED and store.get_job("t1").attempts == 1
    for _ in range(3):  # bypass backoff
        store.update_job("t1", submitted_at=time.time() - 999)
        w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED


def test_nonretryable_submit_fails_immediately(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    prov.submit_error = VideoProviderError("402 no credits", retryable=False)
    make().tick()
    assert store.get_job("t1").status == VIDEO_FAILED


def test_timeout(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make(job_timeout_seconds=10)
    w.tick()
    store.update_job("t1", submitted_at=time.time() - 100)
    w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED


def test_dry_run_never_touches_x(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make(dry_run=True)
    w.tick()
    prov.result = ProviderJob("p1", JobStatus.COMPLETED, url="u")
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED
    assert x.uploads == [] and x.replies == []


def test_upload_retry_then_success_no_double_upload(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    prov.result = ProviderJob("p1", JobStatus.COMPLETED, url="u")
    x.upload_fail = Retryable("503")
    w.tick()
    assert store.get_job("t1").status == VIDEO_READY and store.get_job("t1").media_id is None
    x.upload_fail = None
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED and len(x.uploads) == 1


def test_ambiguous_reply_error_never_reposts(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    prov.result = ProviderJob("p1", JobStatus.COMPLETED, url="u")
    x.fail = Retryable("timeout after send")  # retryable=True but not a 429
    w.tick()
    w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED
    assert x.replies == [] and len(x.uploads) == 1


def test_reply_429_is_retried_safely(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    prov.result = ProviderJob("p1", JobStatus.COMPLETED, url="u")
    err = Retryable("429")
    err.status = 429
    x.fail = err
    w.tick()
    assert store.get_job("t1").status == VIDEO_READY
    x.fail = None
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED and len(x.uploads) == 1


def test_crash_while_submitting_is_failed_not_resubmitted(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.update_job("t1", status=VIDEO_SUBMITTING, submitted_at=time.time())
    make().start()  # runs _recover
    assert store.get_job("t1").status == VIDEO_FAILED and prov.submits == []


def test_crash_while_posting_is_failed_not_reposted(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.update_job("t1", status=VIDEO_POSTING, media_id="m1")
    w = make()
    w._recover()
    assert store.get_job("t1").status == VIDEO_FAILED and x.replies == []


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
    prov.result = ProviderJob("p1", JobStatus.COMPLETED, url="u")
    real = prov.download

    def flaky(job, dest):
        if "t1" in str(dest):
            raise OSError("disk full")
        return real(job, dest)

    prov.download = flaky
    w.tick()
    assert store.get_job("t2").status == VIDEO_POSTED  # t1's OSError didn't block t2


def test_recovered_file_loss_is_not_timed_out(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.update_job("t1", status=VIDEO_READY, video_path="/gone.mp4", provider_job_id="p1",
                     submitted_at=time.time() - 99999)
    w = make(job_timeout_seconds=10)
    w._recover()
    prov.result = ProviderJob("p1", JobStatus.COMPLETED, url="u")
    w.tick()
    assert store.get_job("t1").status == VIDEO_POSTED


def test_nonretryable_post_failure_is_silent_failed(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    w = make()
    w.tick()
    prov.result = ProviderJob("p1", JobStatus.COMPLETED, url="u")
    x.fail = RuntimeError("403 video not allowed")
    w.tick()
    assert store.get_job("t1").status == VIDEO_FAILED


def test_recover_ready_job_with_missing_file(env):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    store.update_job("t1", status=VIDEO_READY, video_path="/nonexistent.mp4", provider_job_id="p1",
                     submitted_at=time.time())
    make()._recover()
    assert store.get_job("t1").status == VIDEO_SUBMITTED


@pytest.mark.parametrize("code", [500, 503, None])
def test_ambiguous_submit_error_not_resubmitted(env, code):
    store, prov, x, make = env
    store.enqueue_video("t1", "a1", "u", "p")
    prov.submit_error = VideoProviderError("maybe started", retryable=True, status_code=code)
    make().tick()
    assert store.get_job("t1").status == VIDEO_FAILED
    assert prov.submits == []
