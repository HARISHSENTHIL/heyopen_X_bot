"""Video generation provider (OpenRouter).

Endpoints and field names follow https://openrouter.ai/docs/api/api-reference/videos
and https://openrouter.ai/docs/features/video-generation :

  POST {base}/videos            body: model, prompt, duration, resolution, aspect_ratio -> 202 {id, status, polling_url}
  GET  {base}/videos/{id}       -> {status, unsigned_urls, urls, error, usage:{cost}}
  GET  {unsigned_urls[0]}       streams video/mp4, needs Authorization: Bearer
  GET  {base}/videos/models     -> {data: [...]}

This module must not import app.config at import time.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

import requests

log = logging.getLogger("video")

USER_AGENT = "heyopen-x-bot/1.0 (video)"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


@dataclass
class ProviderJob:
    job_id: str
    status: JobStatus
    url: str | None = None
    error: str | None = None
    cost: float | None = None


class VideoProviderError(Exception):
    def __init__(self, message: str, retryable: bool = False, status_code: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


class VideoProvider(Protocol):
    def submit(self, prompt: str) -> str: ...

    def poll(self, job_id: str) -> ProviderJob: ...

    def download(self, job: ProviderJob, dest: Path) -> Path: ...


_STATUS_MAP = {
    "pending": JobStatus.PENDING,
    "in_progress": JobStatus.RUNNING,
    "completed": JobStatus.COMPLETED,
    "failed": JobStatus.FAILED,
    "cancelled": JobStatus.CANCELLED,
    "expired": JobStatus.EXPIRED,
}


class OpenRouterVideo:
    def __init__(
        self,
        api_key: str,
        model: str,
        duration_seconds: int | None,
        aspect_ratio: str | None = None,
        resolution: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30,
        session=None,
    ):
        self._api_key = api_key
        self.model = model
        self.duration_seconds = duration_seconds
        self.aspect_ratio = aspect_ratio or None
        self.resolution = resolution or None
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = session if session is not None else requests.Session()

    # -- helpers -----------------------------------------------------------
    def _headers(self, auth: bool = True, json_body: bool = False) -> dict:
        h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if auth:
            h["Authorization"] = f"Bearer {self._api_key}"
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _scrub(self, text: str) -> str:
        if self._api_key:
            text = text.replace(self._api_key, "***")
        return text

    def _error_message(self, resp) -> str:
        msg = ""
        try:
            data = resp.json()
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
            elif err:
                msg = str(err)
        except Exception:
            pass
        if not msg:
            try:
                msg = (resp.text or "")[:200]
            except Exception:
                msg = ""
        return self._scrub(msg)

    def _raise_for_status(self, resp, what: str) -> None:
        code = resp.status_code
        if code < 400:
            return
        msg = self._error_message(resp)
        retryable = code == 429 or code >= 500
        raise VideoProviderError(
            f"{what} failed: HTTP {code}" + (f": {msg}" if msg else ""),
            retryable=retryable,
            status_code=code,
        )

    def _request(self, method: str, url: str, what: str, **kw):
        kw.setdefault("timeout", self.timeout)
        try:
            return self._session.request(method, url, **kw)
        except requests.RequestException as e:
            raise VideoProviderError(
                self._scrub(f"{what} network error: {type(e).__name__}: {e}"), retryable=True
            ) from None

    def _same_origin(self, url: str) -> bool:
        return urlparse(url).netloc == urlparse(self.base_url).netloc

    # -- API ---------------------------------------------------------------
    def submit(self, prompt: str) -> str:
        body: dict = {"model": self.model, "prompt": prompt}
        if self.duration_seconds:
            body["duration"] = int(self.duration_seconds)
        if self.resolution:
            body["resolution"] = self.resolution
        if self.aspect_ratio:
            body["aspect_ratio"] = self.aspect_ratio
        resp = self._request(
            "POST", f"{self.base_url}/videos", "submit",
            json=body, headers=self._headers(json_body=True),
        )
        self._raise_for_status(resp, "submit")
        try:
            job_id = resp.json().get("id")
        except Exception:
            job_id = None
        if not job_id:
            raise VideoProviderError("submit returned no job id", retryable=False, status_code=resp.status_code)
        log.info("video job submitted id=%s model=%s", job_id, self.model)
        return str(job_id)

    def poll(self, job_id: str) -> ProviderJob:
        resp = self._request("GET", f"{self.base_url}/videos/{job_id}", "poll", headers=self._headers())
        self._raise_for_status(resp, "poll")
        try:
            data = resp.json()
        except Exception:
            raise VideoProviderError("poll returned invalid JSON", retryable=True, status_code=resp.status_code) from None
        raw = str(data.get("status", "")).lower()
        status = _STATUS_MAP.get(raw)
        if status is None:
            log.warning("unknown video status %r for job %s; treating as running", raw, job_id)
            status = JobStatus.RUNNING
        url = None
        cost = None
        if status == JobStatus.COMPLETED:
            urls = data.get("unsigned_urls") or data.get("urls") or []
            url = urls[0] if urls else None
            usage = data.get("usage")
            if isinstance(usage, dict) and usage.get("cost") is not None:
                try:
                    cost = float(usage["cost"])
                except (TypeError, ValueError):
                    cost = None
        err = data.get("error")
        if isinstance(err, dict):
            err = err.get("message")
        err = self._scrub(str(err)) if err else None
        log.info("video job %s status=%s cost=%s", job_id, status.value, cost)
        return ProviderJob(job_id=job_id, status=status, url=url, error=err, cost=cost)

    def download(self, job: ProviderJob, dest: Path) -> Path:
        if not job.url:
            raise VideoProviderError("job has no download url", retryable=False)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        # Send the key only to our own origin (unsigned_urls); signed urls need none.
        auth = self._same_origin(job.url) and "/videos/media/" not in job.url
        resp = self._request(
            "GET", job.url, "download", headers=self._headers(auth=auth),
            stream=True, allow_redirects=not auth,
        )
        try:
            self._raise_for_status(resp, "download")
            if 300 <= resp.status_code < 400:
                raise VideoProviderError(
                    f"download returned redirect {resp.status_code}", retryable=False,
                    status_code=resp.status_code,
                )
            total = 0
            try:
                with open(tmp, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1024 * 256):
                        if chunk:
                            f.write(chunk)
                            total += len(chunk)
            except requests.RequestException as e:
                raise VideoProviderError(
                    self._scrub(f"download network error: {type(e).__name__}: {e}"), retryable=True
                ) from None
            if total == 0:
                raise VideoProviderError("downloaded video is empty", retryable=True)
            os.replace(tmp, dest)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        finally:
            close = getattr(resp, "close", None)
            if close:
                close()
        log.info("video downloaded job=%s bytes=%d", job.job_id, total)
        return dest

    def list_models(self) -> list[dict]:
        resp = self._request("GET", f"{self.base_url}/videos/models", "list_models", headers=self._headers())
        self._raise_for_status(resp, "list_models")
        try:
            data = resp.json().get("data", [])
        except Exception:
            raise VideoProviderError("list_models returned invalid JSON", retryable=True) from None
        return list(data) if isinstance(data, list) else []


def build_provider() -> VideoProvider:
    from app.config import settings  # lazy: config needs env vars

    return OpenRouterVideo(
        api_key=settings.openrouter_api_key,
        model=settings.video_model,
        duration_seconds=settings.video_duration_seconds,
        aspect_ratio=settings.video_aspect_ratio,
        resolution=settings.video_resolution,
    )
