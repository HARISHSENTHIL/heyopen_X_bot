import logging
import threading
import time

from app.composer import compose_reply
from app.config import settings
from app.db import Store
from app.geo import is_us_location
from app.llm import explain_post
from app.tagging import is_explicit_tag
from app.video_prompt import build_video_prompt, choose_subject, load_template
from app.x_client import XClient

log = logging.getLogger("poller")


class Poller:
    def __init__(self):
        self.store = Store(settings.db_path)
        self.x = XClient()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.status_lock = threading.Lock()
        self.status = {
            "last_poll_at": None,
            "last_error": None,
            "replies_today": 0,
            "skipped_unverified": 0,
            "skipped_not_tagged": 0,
            "skipped_non_us": 0,
            "videos_today": 0,
            "skipped_video_cap": 0,
            "skipped_no_text": 0,
        }
        self.video_worker = None
        self._video_template = None
        if settings.bot_mode == "video":
            # Imported lazily so text mode never needs the video stack.
            from app.video import build_provider
            from app.video_enhancer import build_enhancer
            from app.video_worker import VideoWorker

            self._video_template = load_template(
                settings.video_prompt_template, settings.video_prompt_file
            )
            self.video_worker = VideoWorker(
                self.store,
                build_provider(),
                self.x,
                tmp_dir=settings.video_tmp_dir,
                max_concurrent=settings.max_concurrent_videos,
                job_timeout_seconds=settings.video_job_timeout_seconds,
                dry_run=settings.dry_run,
                threads=settings.video_worker_threads,
                x_concurrency=settings.video_x_concurrency,
                queue_max_age_seconds=settings.video_queue_max_age_seconds,
                poll_interval_seconds=settings.video_poll_interval_seconds,
                replies_per_15min=settings.video_replies_per_15min,
                enhancer=build_enhancer(),
            )

    def start(self):
        if self.video_worker:
            self.video_worker.start()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self.video_worker:
            self.video_worker.stop()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.process_once()
                with self.status_lock:
                    self.status["last_error"] = None
            except Exception as exc:  # noqa: BLE001 — poller must survive one bad cycle
                log.exception("poll cycle failed")
                with self.status_lock:
                    self.status["last_error"] = str(exc)
            with self.status_lock:
                self.status["last_poll_at"] = time.time()
                self.status["replies_today"] = self.store.replies_today()
                if self.video_worker:
                    self.status["videos_today"] = self.store.videos_today()
            self._stop.wait(settings.poll_interval_seconds)

    def _enqueue_video(self, mention):
        """Video mode: gates, build the prompt, queue a job. The worker does the rest.
        Every refusal is silent (logged only) and the mention is marked processed."""
        cap_hit = None
        # 0 means unlimited for both caps.
        if settings.max_videos_per_day and self.store.videos_today() >= settings.max_videos_per_day:
            cap_hit = "daily video cap"
        elif (
            settings.max_videos_per_author
            and self.store.videos_for_author(mention.author_id, settings.video_author_limit_window)
            >= settings.max_videos_per_author
        ):
            cap_hit = "per-author video limit"
        if cap_hit:
            log.info("skipping %s from %s: %s", mention.tweet_id, mention.author_username, cap_hit)
            with self.status_lock:
                self.status["skipped_video_cap"] += 1
            self.store.mark_processed(mention.tweet_id, mention.author_id, replied=False)
            return

        # The user's own words win over the post they replied under (see choose_subject).
        try:
            bot_handle = self.x.bot_username
        except Exception:  # noqa: BLE001 — only used to tidy the prompt
            bot_handle = None
        subject = choose_subject(
            mention.text, mention.parent_text, bot_handle, settings.video_max_post_chars
        )
        prompt = build_video_prompt(
            self._video_template,
            subject,
            request_text=mention.text,
            parent_author=mention.parent_author_username,
            max_chars=settings.video_max_post_chars,
        )
        if prompt is None:
            log.info("no usable text for video from %s", mention.tweet_id)
            with self.status_lock:
                self.status["skipped_no_text"] += 1
            self.store.mark_processed(mention.tweet_id, mention.author_id, replied=False)
            return

        self.store.enqueue_video(
            mention.tweet_id, mention.author_id, mention.author_username, prompt
        )
        self.store.mark_processed(mention.tweet_id, mention.author_id, replied=False)
        log.info("queued video job for %s (@%s)", mention.tweet_id, mention.author_username)

    def process_once(self):
        since_id = self.store.get_since_id()
        mentions = self.x.fetch_mentions(since_id)

        for mention in mentions:
            # Always advance since_id, even on skip, so a bad mention can't wedge the poller.
            self.store.set_since_id(mention.tweet_id)

            if self.store.already_processed(mention.tweet_id):
                continue

            bot_name = getattr(self.x, "bot_username", None)
            if bot_name and not is_explicit_tag(
                mention.text, mention.parent_text, mention.parent_author_username, bot_name
            ):
                log.info("skipping %s: bot not explicitly tagged (auto-added reply prefix); text=%r", mention.tweet_id, mention.text[:120])
                with self.status_lock:
                    self.status["skipped_not_tagged"] += 1
                self.store.mark_processed(mention.tweet_id, mention.author_id, replied=False)
                continue

            if settings.require_verified_author and mention.author_verified_type == "none":
                log.info("skipping unverified author %s", mention.author_username)
                with self.status_lock:
                    self.status["skipped_unverified"] += 1
                self.store.mark_processed(mention.tweet_id, mention.author_id, replied=False)
                continue

            if settings.require_us_author and not is_us_location(mention.author_location):
                log.info(
                    "skipping non-US author %s (location=%r)",
                    mention.author_username,
                    mention.author_location,
                )
                with self.status_lock:
                    self.status["skipped_non_us"] += 1
                self.store.mark_processed(mention.tweet_id, mention.author_id, replied=False)
                continue

            if settings.bot_mode == "video":
                self._enqueue_video(mention)
                continue

            if self.store.replies_today() >= settings.max_replies_per_day:
                log.warning("daily reply budget hit, skipping %s", mention.tweet_id)
                self.store.mark_processed(mention.tweet_id, mention.author_id, replied=False)
                continue

            if (
                self.store.replies_today_for_author(mention.author_id)
                >= settings.max_replies_per_author_per_day
            ):
                log.info("per-author budget hit for %s", mention.author_id)
                self.store.mark_processed(mention.tweet_id, mention.author_id, replied=False)
                continue

            try:
                body = explain_post(
                    mention.text, mention.parent_text, mention.parent_author_username
                )
                reply_text = compose_reply(mention.author_username, body)
                self.x.reply(mention.tweet_id, reply_text)
                self.store.mark_processed(mention.tweet_id, mention.author_id, replied=True)
            except Exception:
                log.exception("failed to answer mention %s", mention.tweet_id)
                self.store.mark_processed(mention.tweet_id, mention.author_id, replied=False)
