"""Advances queued video jobs: submit -> poll -> download -> upload to X -> reply.

All state lives in sqlite (`video_jobs`), so a restart resumes where it left off.
Failures are silent to the tagger by design (logged only); a failed job is refunded
because the daily/author counts ignore status=failed.
"""

import logging
import threading
import time
from pathlib import Path

from app.composer import compose_reply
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
TICK_SECONDS = 10
MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 30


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
    ):
        self.store = store
        self.provider = provider
        self.x = x_client
        self.tmp_dir = Path(tmp_dir)
        self.max_concurrent = max_concurrent
        self.job_timeout = job_timeout_seconds
        self.dry_run = dry_run
        self.tick_seconds = tick_seconds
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

    def _run(self):
        while not self._stop.is_set():
            try:
                self.tick()
                self.last_error = None
            except Exception as exc:  # noqa: BLE001 — worker must survive one bad cycle
                log.exception("video worker tick failed")
                self.last_error = str(exc)
            self._stop.wait(self.tick_seconds)

    def _recover(self):
        """Startup repair. States whose real-world outcome is unknown after a crash are
        failed rather than retried, because retrying could double-charge or double-post."""
        for job in self.store.jobs_in_status(VIDEO_SUBMITTING):
            self._fail(job, "crashed mid-submit; outcome unknown, not resubmitting")
        for job in self.store.jobs_in_status(VIDEO_POSTING):
            self._fail(job, "crashed mid-post; outcome unknown, not reposting")
        for job in self.store.jobs_in_status(VIDEO_READY):
            if not job.video_path or not Path(job.video_path).exists():
                log.info("job %s lost its file; will re-download", job.tweet_id)
                # Fresh clock: the video is already made, don't time it out.
                self.store.update_job(
                    job.tweet_id, status=VIDEO_SUBMITTED, video_path=None,
                    submitted_at=time.time(),
                )

    # ---- one pass ----
    def tick(self):
        # Phases are independent: one failing must not starve the others.
        for phase in (self._submit_queued, self._poll_submitted, self._post_ready):
            try:
                phase()
            except Exception:  # noqa: BLE001
                log.exception("video worker phase %s failed", phase.__name__)

    def _guard(self, job: VideoJob, exc: Exception, what: str):
        """An unexpected (non-provider) error on one job: count it, fail it after a few."""
        attempts = job.attempts + 1
        log.exception("unexpected error %s for %s", what, job.tweet_id, exc_info=exc)
        if attempts >= MAX_ATTEMPTS:
            self._fail(job, f"{what}: unexpected error {type(exc).__name__}")
        else:
            self.store.update_job(job.tweet_id, attempts=attempts)

    def _fail(self, job: VideoJob, error: str):
        log.warning("video job %s failed: %s", job.tweet_id, error)
        self.store.update_job(job.tweet_id, status=VIDEO_FAILED, error=error[:500])
        self._remove_file(job.video_path)

    @staticmethod
    def _remove_file(path: str | None):
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                log.warning("could not delete %s", path)

    def _submit_queued(self):
        in_flight = len(self.store.jobs_in_status(VIDEO_SUBMITTING, VIDEO_SUBMITTED))
        slots = self.max_concurrent - in_flight
        if slots <= 0:
            return
        for job in self.store.jobs_in_status(VIDEO_QUEUED):
            if slots <= 0:
                break
            now = time.time()
            # For queued jobs, submitted_at holds the time of the last failed attempt.
            if job.submitted_at and now - job.submitted_at < RETRY_BACKOFF_SECONDS:
                continue
            # Persist intent BEFORE the paid call: if we die after the provider accepts but
            # before we record its id, restart sees `submitting` and does not resubmit.
            self.store.update_job(job.tweet_id, status=VIDEO_SUBMITTING, submitted_at=now)
            try:
                provider_job_id = self.provider.submit(job.prompt)
            except VideoProviderError as exc:
                attempts = job.attempts + 1
                # Only a 429 proves the job was NOT started. A 5xx or timeout may have
                # started it already, and resubmitting would double-charge, so those fail.
                if exc.retryable and exc.status_code == 429 and attempts < MAX_ATTEMPTS:
                    log.warning("submit retry %s (%d): %s", job.tweet_id, attempts, exc)
                    self.store.update_job(
                        job.tweet_id, status=VIDEO_QUEUED, attempts=attempts, submitted_at=now
                    )
                else:
                    self._fail(job, f"submit failed: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001 — outcome unknown, never retry a paid call
                log.exception("unexpected submit error for %s", job.tweet_id)
                self._fail(job, f"submit error: {type(exc).__name__}")
                continue
            self.store.update_job(
                job.tweet_id,
                status=VIDEO_SUBMITTED,
                provider_job_id=provider_job_id,
                attempts=0,
            )
            slots -= 1
            log.info("submitted video job %s -> %s", job.tweet_id, provider_job_id)

    def _poll_submitted(self):
        now = time.time()
        for job in self.store.jobs_in_status(VIDEO_SUBMITTED):
            try:
                self._poll_one(job, now)
            except Exception as exc:  # noqa: BLE001 — one bad job must not stall the rest
                self._guard(job, exc, "poll")

    def _poll_one(self, job: VideoJob, now: float):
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
        log.info("video ready for %s (cost=%s)", job.tweet_id, result.cost)

    def _post_ready(self):
        for job in self.store.jobs_in_status(VIDEO_READY):
            try:
                self._post_one(job)
            except Exception as exc:  # noqa: BLE001
                self._guard(job, exc, "post")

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
                media_id = self.x.upload_video(Path(job.video_path))
            except Exception as exc:  # noqa: BLE001 — XMediaError or network
                attempts = job.attempts + 1
                if getattr(exc, "retryable", False) and attempts < MAX_ATTEMPTS:
                    log.warning("upload retry %s (%d): %s", job.tweet_id, attempts, exc)
                    self.store.update_job(job.tweet_id, attempts=attempts)
                else:
                    self._fail(job, f"upload failed: {exc}")
                return
            self.store.update_job(job.tweet_id, media_id=media_id)

        # Step 2: the public reply. Mark `posting` BEFORE the call. After that, the only
        # safe retry is a 429 (X rejected it outright); any other error may mean the reply
        # was created, so we fail rather than risk a duplicate public post.
        self.store.update_job(job.tweet_id, status=VIDEO_POSTING)
        text = compose_reply(job.author_username, VIDEO_REPLY_TEXT)
        try:
            reply_id = self.x.reply_with_media(job.tweet_id, text, media_id)
        except Exception as exc:  # noqa: BLE001
            attempts = job.attempts + 1
            if getattr(exc, "status", None) == 429 and attempts < MAX_ATTEMPTS:
                log.warning("reply rate-limited %s (%d): %s", job.tweet_id, attempts, exc)
                self.store.update_job(job.tweet_id, status=VIDEO_READY, attempts=attempts)
            else:
                self._fail(job, f"reply failed (outcome may be unknown): {exc}")
            return
        self.store.update_job(job.tweet_id, status=VIDEO_POSTED, reply_tweet_id=str(reply_id))
        self._remove_file(job.video_path)
        log.info("posted video reply %s for mention %s", reply_id, job.tweet_id)
