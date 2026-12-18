import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.poller import Poller

logging.basicConfig(level=logging.INFO)

poller = Poller()


@asynccontextmanager
async def lifespan(app: FastAPI):
    poller.start()
    yield
    poller.stop()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/status")
def status():
    with poller.status_lock:
        out = dict(poller.status)
    if poller.video_worker:
        from app.db import VIDEO_FAILED, VIDEO_POSTED, VIDEO_QUEUED, VIDEO_READY, VIDEO_SUBMITTED

        out["video_jobs"] = {
            s: len(poller.store.jobs_in_status(s))
            for s in (VIDEO_QUEUED, VIDEO_SUBMITTED, VIDEO_READY, VIDEO_POSTED, VIDEO_FAILED)
        }
        out["video_worker_error"] = poller.video_worker.last_error
    return out
