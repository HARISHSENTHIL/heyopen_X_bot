"""Advances queued video jobs: submit -> poll -> download -> upload to X -> reply.

Built to serve many people at once:
- A thread pool runs the slow parts (provider calls, download, X upload) in parallel,
  so one slow upload never holds up everyone else.
- A rate-limit answer (429/402) from the provider or X never drops a user: the job
  goes back to the queue and the whole worker backs off. Jobs only give up after
  `queue_max_age_seconds`.
- X allows ~100 posts per 15 minutes per account, so replies are paced under that and
  anything beyond it simply waits in line.
- A paid render is never wasted: ambiguous submit failures are retried (worst case one
  orphaned render is paid for), and ambiguous *reply* failures check X for an existing
  reply first, so we never post twice.
All state lives in sqlite (`video_jobs`), so a restart resumes where it left off.
Failures are silent to the tagger by design (logged only); a failed job is refunded
because the daily/author counts ignore status=failed.
"""

import concurrent.futures as cf
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from app.db import (
    VIDEO_FAILED,
    VIDEO_POSTED,
    VIDEO_POSTING,
    VIDEO_QUEUED,
    VIDEO_READY,
    VIDEO_SUBMITTED,
    VIDEO_SUBMITTING,
    Store,
    VideoJob,
)
from app.video import JobStatus, VideoProvider, VideoProviderError

log = logging.getLogger("video_worker")

VIDEO_REPLY_TEXT = "Here's your video."
TICK_SECONDS = 1.0
MAX_ATTEMPTS = 3  # poll/download hiccups
MAX_SUBMIT_ATTEMPTS = 10  # ambiguous (5xx/timeout) submit failures; each retry may orphan a paid render
MAX_POST_ATTEMPTS = 20  # upload / reply failures that are NOT rate limits (429s are not counted)
PROVIDER_PAUSE_429 = 30.0
PROVIDER_PAUSE_402 = 60.0
X_PAUSE_429 = 60.0
REPLY_WINDOW_SECONDS = 900.0  # X's posting limit window (15 min)
REPLY_LOOKUP_DELAY = 5.0  # let X's timeline catch up before checking for our reply
STRANDED_MIN_AGE = 30.0  # a `posting` job must be this old before a sweep may judge it


def _backoff(attempts: int, base: float = 15.0, cap: float = 300.0) -> float:
    return min(cap, base * (2 ** min(attempts, 5)))


def _age_seconds(created_at: str | None) -> float:
    """sqlite datetime('now') is UTC 'YYYY-MM-DD HH:MM:SS'."""
    if not created_at:
        return 0.0
    try:
        dt = datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return 0.0
    return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())


class VideoWorker:
    def __init__(
        self,
        store: Store,
        provider: VideoProvider,
        x_client,
        *,
        tmp_dir: str,
        max_concurrent: int,
        job_timeout_seconds: int,
        dry_run: bool,
        tick_seconds: float = TICK_SECONDS,
        threads: int = 8,
        x_concurrency: int = 4,
        queue_max_age_seconds: int = 21600,
        poll_interval_seconds: float = 8.0,
        replies_per_15min: int = 80,
        enhancer=None,
    ):
        self.store = store
        self.provider = provider
        self.x = x_client
        self.tmp_dir = Path(tmp_dir)
        self.max_concurrent = max_concurrent
        self.job_timeout = job_timeout_seconds
        self.dry_run = dry_run
        self.tick_seconds = tick_seconds
        self.queue_max_age = queue_max_age_seconds
        self.poll_interval = poll_interval_seconds
        self.replies_per_15min = replies_per_15min  # 0 = no pacing
        self.enhancer = enhancer  # object with .enhance(text) -> str that never raises, or None
        self._enhanced: dict[str, str] = {}  # tweet_id -> final prompt, so retries don't re-enhance
        self._pool = cf.ThreadPoolExecutor(max_workers=max(1, threads), thread_name_prefix="video")
        self._x_slots = threading.BoundedSemaphore(max(1, x_concurrency))
        self._busy: set[str] = set()
        self._busy_lock = threading.Lock()
        self._futures: list[cf.Future] = []
        self._state_lock = threading.Lock()  # guards _not_before, _reply_times, _post_busy
        self._not_before: dict[str, float] = {}  # tweet_id -> earliest next action (in memory)
        self._reply_times: list[tuple[float, str]] = []  # (time, tweet_id) reply reservations, last 15 min
        self._post_busy: set[str] = set()  # post tasks dispatched and not yet finished
        self._submit_pause_until = 0.0
        self._x_pause_until = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: str | None = None

    # ---- lifecycle ----
    def start(self):
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        for part in self.tmp_dir.glob("*.part"):
            part.unlink(missing_ok=True)
        self._recover()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.tick(wait=False)
                self.last_error = None
            except Exception as exc:  # noqa: BLE001 — worker must survive one bad cycle
                log.exception("video worker tick failed")
                self.last_error = str(exc)
            self._stop.wait(self.tick_seconds)

    def stats(self) -> dict:
        now = time.time()
        with self._busy_lock:
            busy = len(self._busy)
        with self._state_lock:
            replies = len([1 for t, _ in self._reply_times if now - t < REPLY_WINDOW_SECONDS])
        return {
            "busy_tasks": busy,
            "submit_paused": now < self._submit_pause_until,
            "x_paused": now < self._x_pause_until,
            "replies_last_15min": replies,
        }

    # ---- small thread-safe helpers ----
    def _set_not_before(self, tweet_id: str, when: float):
        with self._state_lock:
            self._not_before[tweet_id] = when

    def _not_before_of(self, tweet_id: str) -> float:
        with self._state_lock:
            return self._not_before.get(tweet_id, 0.0)

    def _clear_not_before(self, tweet_id: str):
        with self._state_lock:
            self._not_before.pop(tweet_id, None)

    def _is_busy(self, tweet_id: str) -> bool:
        with self._busy_lock:
            return tweet_id in self._busy

    def _recover(self):
        """Startup repair after a crash. `submitting` and `posting` rows are resolved by
        `_sweep_stuck` (it also covers rows stranded by an unexpected error at runtime).
        A `ready` job whose file vanished is re-downloaded via a fresh poll."""
        for job in self.store.jobs_in_status(VIDEO_READY):
            if not job.video_path or not Path(job.video_path).exists():
                log.info("job %s lost its file; will re-download", job.tweet_id)
                # Fresh clock: the video is already made, don't time it out.
                self.store.update_job(
                    job.tweet_id, status=VIDEO_SUBMITTED, video_path=None,
                    submitted_at=time.time(),
                )
        self._sweep_stuck()

    def _sweep_stuck(self):
        """Resolve rows no task is working on.
        - submitting: the provider may or may not have accepted it. Money is not the
          constraint, a lost user is, so requeue (worst case: one orphan render).
        - posting: ask X whether our reply exists before touching it. If X cannot be
          asked, leave it as is and try again next tick; never guess."""
        for job in self.store.jobs_in_status(VIDEO_SUBMITTING):
            if not self._is_busy(job.tweet_id):
                log.info("job %s was stranded mid-submit; requeueing", job.tweet_id)
                self.store.update_job(
                    job.tweet_id, status=VIDEO_QUEUED, submitted_at=None, attempts=job.attempts + 1
                )
        posting = [
            j for j in self.store.jobs_in_status(VIDEO_POSTING)
            if not self._is_busy(j.tweet_id) and _age_seconds(j.updated_at) >= STRANDED_MIN_AGE
        ]
        if not posting:
            return
        try:
            replied = self.x.recent_reply_targets()
        except Exception as exc:  # noqa: BLE001
            log.warning("cannot check X for existing replies yet (%s); %d job(s) stay posting",
                        exc, len(posting))
            return
        for job in posting:
            if job.tweet_id in replied:
                log.info("job %s was already posted; marking done", job.tweet_id)
                self.store.update_job(job.tweet_id, status=VIDEO_POSTED, reply_tweet_id="unknown")
                self._remove_file(job.video_path)
            else:
                log.info("job %s never posted; will post again", job.tweet_id)
                self.store.update_job(job.tweet_id, status=VIDEO_READY)

    # ---- scheduling ----
    def tick(self, wait: bool = True):
        """One scheduling pass. wait=True (tests) blocks between phases so a job can move
        through several states in one call; the real loop uses wait=False."""
        self._futures = [f for f in self._futures if not f.done()]
        now = time.time()
        with self._state_lock:
            for k in [k for k, v in self._not_before.items() if v <= now]:
                del self._not_before[k]
        try:
            self._sweep_stuck()
        except Exception:  # noqa: BLE001
            log.exception("video worker sweep failed")
        for phase in (self._submit_queued, self._poll_submitted, self._post_ready):
            try:
                phase()
            except Exception:  # noqa: BLE001 — one phase failing must not starve the others
                log.exception("video worker phase %s failed", phase.__name__)
            if wait:
                cf.wait(self._futures)
                self._futures = []

    def _dispatch(self, job: VideoJob, fn, expect: str | None = None) -> bool:
        with self._busy_lock:
            if job.tweet_id in self._busy:
                return False
            self._busy.add(job.tweet_id)
        self._futures.append(self._pool.submit(self._task, job, fn, expect))
        return True

    def _task(self, job: VideoJob, fn, expect: str | None):
        try:
            if expect is not None:
                # The phase worked from a snapshot. Re-read: if the job moved on (e.g. it was
                # just posted by another task), do nothing rather than act on stale state.
                fresh = self.store.get_job(job.tweet_id)
                if fresh is None or fresh.status != expect:
                    return
                job = fresh
            fn(job)
        except Exception as exc:  # noqa: BLE001
            self._guard(job, exc, fn.__name__)
        finally:
            with self._busy_lock:
                self._busy.discard(job.tweet_id)
            with self._state_lock:
                self._post_busy.discard(job.tweet_id)

    def _guard(self, job: VideoJob, exc: Exception, what: str):
        """Unexpected (non-provider) error on one job. Never leave it stranded."""
        attempts = job.attempts + 1
        log.error("unexpected error in %s for %s: %r", what, job.tweet_id, exc)
        try:
            fresh = self.store.get_job(job.tweet_id)
            if fresh is not None and fresh.status == VIDEO_SUBMITTING:
                # Don't leak the slot; resubmitting at worst orphans one render.
                self.store.update_job(
                    job.tweet_id, status=VIDEO_QUEUED, attempts=attempts, submitted_at=time.time()
                )
                return
            if fresh is not None and fresh.status == VIDEO_POSTING:
                return  # the sweep asks X before deciding; never retry blindly
            if attempts >= MAX_ATTEMPTS:
                self._fail(job, f"{what}: unexpected error {type(exc).__name__}")
            else:
                self.store.update_job(job.tweet_id, attempts=attempts)
        except Exception:  # noqa: BLE001
            log.exception("could not record unexpected error for %s", job.tweet_id)

    def _fail(self, job: VideoJob, error: str):
        log.warning("video job %s failed: %s", job.tweet_id, error)
        self.store.update_job(job.tweet_id, status=VIDEO_FAILED, error=error[:500])
        self._remove_file(job.video_path)
        self._clear_not_before(job.tweet_id)
        with self._state_lock:
            self._enhanced.pop(job.tweet_id, None)

    @staticmethod
    def _remove_file(path: str | None):
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                log.warning("could not delete %s", path)

    # ---- phase 1: submit ----
    def _submit_queued(self):
        now = time.time()
        if now < self._submit_pause_until:
            return
        in_flight = len(self.store.jobs_in_status(VIDEO_SUBMITTING, VIDEO_SUBMITTED))
        slots = self.max_concurrent - in_flight
        if slots <= 0:
            return
        for job in self.store.jobs_in_status(VIDEO_QUEUED):
            if slots <= 0:
                break
            if self.queue_max_age and _age_seconds(job.created_at) > self.queue_max_age:
                self._fail(job, "waited too long in the queue")
                continue
            # For queued jobs, submitted_at holds the time of the last failed attempt.
            if job.submitted_at and now - job.submitted_at < _backoff(job.attempts):
                continue
            # Persist intent BEFORE the paid call, synchronously, so the slot is counted
            # immediately and a crash leaves a visible `submitting` row.
            self.store.update_job(job.tweet_id, status=VIDEO_SUBMITTING, submitted_at=now)
            slots -= 1
            self._dispatch(job, self._submit_one, expect=VIDEO_SUBMITTING)

    def _prompt_for(self, job: VideoJob) -> str:
        """The text actually sent to the video model: enhanced when enabled, else as written."""
        if not self.enhancer:
            return job.prompt
        with self._state_lock:
            cached = self._enhanced.get(job.tweet_id)
        if cached:
            return cached
        final = self.enhancer.enhance(job.prompt)  # never raises; returns the original on any problem
        with self._state_lock:
            self._enhanced[job.tweet_id] = final
        if final != job.prompt:
            log.info("prompt for %s enhanced: %r -> %r", job.tweet_id, job.prompt[:120], final[:160])
        return final

    def _submit_one(self, job: VideoJob):
        try:
            provider_job_id = self.provider.submit(self._prompt_for(job))
        except VideoProviderError as exc:
            attempts = job.attempts + 1
            code = exc.status_code
            if code in (429, 402):
                # Rejected outright: no job id came back. Requeue and slow everyone down.
                pause = PROVIDER_PAUSE_402 if code == 402 else PROVIDER_PAUSE_429
                self._submit_pause_until = max(self._submit_pause_until, time.time() + pause)
                log.warning("provider said %s (%s); pausing submits %.0fs", code, exc, pause)
                self.store.update_job(
                    job.tweet_id, status=VIDEO_QUEUED, attempts=attempts, submitted_at=time.time()
                )
            elif exc.retryable and attempts < MAX_SUBMIT_ATTEMPTS:
                # 5xx/timeout: may have started. A retry can at worst orphan one render
                # (a cost); not retrying loses the user. Retry.
                log.warning("submit retry %s (%d): %s", job.tweet_id, attempts, exc)
                self.store.update_job(
                    job.tweet_id, status=VIDEO_QUEUED, attempts=attempts, submitted_at=time.time()
                )
            else:
                self._fail(job, f"submit failed: {exc}")
            return
        self.store.update_job(
            job.tweet_id, status=VIDEO_SUBMITTED, provider_job_id=provider_job_id, attempts=0
        )
        with self._state_lock:
            self._enhanced.pop(job.tweet_id, None)
        log.info("submitted video job %s -> %s", job.tweet_id, provider_job_id)

    # ---- phase 2: poll + download ----
    def _poll_submitted(self):
        now = time.time()
        for job in self.store.jobs_in_status(VIDEO_SUBMITTED):
            if self._not_before_of(job.tweet_id) > now:
                continue
            self._set_not_before(job.tweet_id, now + self.poll_interval)
            self._dispatch(job, self._poll_one, expect=VIDEO_SUBMITTED)

    def _poll_one(self, job: VideoJob):
        now = time.time()
        if job.submitted_at and now - job.submitted_at > self.job_timeout:
            self._fail(job, "timed out waiting for provider")
            return
        try:
            result = self.provider.poll(job.provider_job_id)
        except VideoProviderError as exc:
            if exc.retryable:
                log.warning("poll error for %s (will retry): %s", job.tweet_id, exc)
            else:
                self._fail(job, f"poll failed: {exc}")
            return

        if result.status in (JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.EXPIRED):
            self._fail(job, f"provider status {result.status.value}: {result.error}")
            return
        if result.status != JobStatus.COMPLETED:
            return

        # Download promptly: OpenRouter publishes no retention period for finished videos.
        dest = self.tmp_dir / f"{job.tweet_id}.mp4"
        try:
            self.provider.download(result, dest)
        except VideoProviderError as exc:
            attempts = job.attempts + 1
            if exc.retryable and attempts < MAX_ATTEMPTS:
                log.warning("download retry %s (%d): %s", job.tweet_id, attempts, exc)
                self.store.update_job(job.tweet_id, attempts=attempts)
            else:
                self._fail(job, f"download failed: {exc}")
            return
        self.store.update_job(
            job.tweet_id,
            status=VIDEO_READY,
            video_path=str(dest),
            result_url=result.url,
            cost=result.cost,
            attempts=0,
        )
        self._clear_not_before(job.tweet_id)
        log.info("video ready for %s (cost=%s)", job.tweet_id, result.cost)

    # ---- phase 3: upload + reply ----
    def _reply_slots(self, now: float) -> int:
        """How many more post attempts fit under the pacing limit right now."""
        if not self.replies_per_15min:
            return 10**9
        with self._state_lock:
            self._reply_times = [(t, i) for t, i in self._reply_times if now - t < REPLY_WINDOW_SECONDS]
            used = len(self._reply_times) + len(self._post_busy)
        return max(0, self.replies_per_15min - used)

    def _reserve_reply(self, tweet_id: str):
        with self._state_lock:
            self._reply_times.append((time.time(), tweet_id))

    def _release_reply(self, tweet_id: str):
        """The reply was rejected outright, so it did not count against X's limit."""
        with self._state_lock:
            self._reply_times = [(t, i) for t, i in self._reply_times if i != tweet_id]

    def _post_ready(self):
        now = time.time()
        if now < self._x_pause_until:
            return
        slots = self._reply_slots(now)
        for job in self.store.jobs_in_status(VIDEO_READY):
            if slots <= 0:
                break  # the rest wait in line (oldest first) until the window frees up
            if self._not_before_of(job.tweet_id) > now:
                continue
            with self._state_lock:
                self._post_busy.add(job.tweet_id)
            if self._dispatch(job, self._post_one, expect=VIDEO_READY):
                slots -= 1
            else:
                with self._state_lock:
                    self._post_busy.discard(job.tweet_id)

    def _retry_post_later(self, job: VideoJob, why: str, count: bool = True):
        """count=False for rate limits: waiting out a 429 is not a failure of the job."""
        attempts = job.attempts + (1 if count else 0)
        too_old = _age_seconds(job.created_at) > max(self.queue_max_age or 0, 3600)
        if attempts >= MAX_POST_ATTEMPTS or too_old:
            self._fail(job, f"gave up posting after {attempts} tries: {why}")
            return
        delay = _backoff(attempts, base=10.0)
        log.warning("post retry %s in %.0fs (%d): %s", job.tweet_id, delay, attempts, why)
        self._set_not_before(job.tweet_id, time.time() + delay)
        self.store.update_job(job.tweet_id, status=VIDEO_READY, attempts=attempts)

    def _post_one(self, job: VideoJob):
        if self.dry_run:
            log.info("DRY_RUN: would reply to %s with %s", job.tweet_id, job.video_path)
            self.store.update_job(job.tweet_id, status=VIDEO_POSTED, reply_tweet_id="dry-run")
            self._remove_file(job.video_path)
            return

        # Step 1: upload. Safe to retry (an orphaned upload is harmless); media_id is
        # persisted immediately so a retry or restart never uploads twice.
        media_id = job.media_id
        if not media_id:
            try:
                with self._x_slots:
                    media_id = self.x.upload_video(Path(job.video_path))
            except Exception as exc:  # noqa: BLE001 — XMediaError or network
                rate_limited = getattr(exc, "status", None) == 429
                if rate_limited:
                    self._x_pause_until = max(self._x_pause_until, time.time() + X_PAUSE_429)
                if getattr(exc, "retryable", False):
                    self._retry_post_later(job, f"upload: {exc}", count=not rate_limited)
                else:
                    self._fail(job, f"upload failed: {exc}")
                return
            self.store.update_job(job.tweet_id, media_id=media_id)

        # Step 2: the public reply. Mark `posting` BEFORE the call, and reserve the pacing
        # slot only now (failed uploads must not eat reply capacity). On an ambiguous error
        # we ask X whether the reply exists before doing anything else.
        self.store.update_job(job.tweet_id, status=VIDEO_POSTING)
        self._reserve_reply(job.tweet_id)
        try:
            with self._x_slots:
                # No @prefix: X adds the reply mention itself (a manual one showed up doubled live).
                reply_id = self.x.reply_with_media(job.tweet_id, VIDEO_REPLY_TEXT, media_id)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 429:
                # Rejected outright: nothing was posted and it did not count against X's limit.
                self._release_reply(job.tweet_id)
                self._x_pause_until = max(self._x_pause_until, time.time() + X_PAUSE_429)
                self._retry_post_later(job, f"reply rate-limited: {exc}", count=False)
                return
            self._resolve_ambiguous_reply(job, exc)
            return
        self.store.update_job(job.tweet_id, status=VIDEO_POSTED, reply_tweet_id=str(reply_id))
        self._remove_file(job.video_path)
        log.info("posted video reply %s for mention %s", reply_id, job.tweet_id)

    def _resolve_ambiguous_reply(self, job: VideoJob, exc: Exception):
        time.sleep(REPLY_LOOKUP_DELAY)
        try:
            replied = self.x.recent_reply_targets()
        except Exception as lookup_exc:  # noqa: BLE001
            # Can't tell. Leave it `posting`: the sweep keeps asking X until it can answer.
            log.warning("reply for %s unresolved (%s); will verify later", job.tweet_id, lookup_exc)
            return
        if job.tweet_id in replied:
            log.info("reply for %s actually went through despite: %s", job.tweet_id, exc)
            self.store.update_job(job.tweet_id, status=VIDEO_POSTED, reply_tweet_id="unknown")
            self._remove_file(job.video_path)
        elif getattr(exc, "retryable", False):
            self._release_reply(job.tweet_id)
            self._retry_post_later(job, f"reply: {exc}")
        else:
            self._fail(job, f"reply failed: {exc}")
