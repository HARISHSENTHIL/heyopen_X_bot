"""Load test: pushes many fake jobs through the REAL VideoWorker + Store with simulated
latency, rate limits and flaky errors. No network, no money. Run:
    python scripts/loadtest_video.py [--jobs 400] [--seed 1]
Checks: every job ends posted exactly once, nothing is lost or double-replied."""
import argparse, os, random, sys, tempfile, threading, time
from collections import Counter
from pathlib import Path

for k in ("X_CONSUMER_KEY", "X_CONSUMER_SECRET", "X_BEARER_TOKEN", "X_ACCESS_TOKEN",
          "X_ACCESS_TOKEN_SECRET", "ANTHROPIC_API_KEY"):
    os.environ.setdefault(k, "dummy")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import video_worker as vw  # noqa: E402
from app.db import VIDEO_POSTED, Store  # noqa: E402
from app.video import JobStatus, ProviderJob, VideoProviderError  # noqa: E402
from app.video_worker import VideoWorker  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--jobs", type=int, default=400)
ap.add_argument("--seed", type=int, default=1)
args = ap.parse_args()
rnd = random.Random(args.seed)
vw.REPLY_LOOKUP_DELAY = 0
vw.PROVIDER_PAUSE_429 = 0.3
vw.PROVIDER_PAUSE_402 = 0.3
vw.X_PAUSE_429 = 0.3
vw._backoff = lambda attempts, base=15.0, cap=300.0: min(1.0, 0.05 * (2 ** min(attempts, 4)))


class Err(Exception):
    def __init__(self, m, retryable=False, status=None):
        super().__init__(m); self.retryable = retryable; self.status = status


class FakeProvider:
    """Renders take 1-3s. 8% of submits get 429, 3% get 402, 3% get 500 (maybe started)."""
    def __init__(self):
        self.lock = threading.Lock(); self.jobs = {}; self.n = 0
        self.active = 0; self.peak = 0; self.orphan_renders = 0

    def submit(self, prompt):
        time.sleep(0.02)
        r = rnd.random()
        if r < 0.08: raise VideoProviderError("429", retryable=True, status_code=429)
        if r < 0.11: raise VideoProviderError("402 budget", retryable=False, status_code=402)
        started = True
        with self.lock:
            self.n += 1; jid = f"p{self.n}"
            self.jobs[jid] = time.time() + rnd.uniform(1, 3)
            self.active = sum(1 for t in self.jobs.values() if t > time.time())
            self.peak = max(self.peak, self.active)
        if r < 0.14:
            self.orphan_renders += 1
            raise VideoProviderError("500 after start", retryable=True, status_code=500)
        return jid

    def poll(self, jid):
        if rnd.random() < 0.03: raise VideoProviderError("blip", retryable=True, status_code=503)
        done = time.time() >= self.jobs[jid]
        return ProviderJob(jid, JobStatus.COMPLETED if done else JobStatus.RUNNING, url="u", cost=0.8)

    def download(self, job, dest):
        time.sleep(0.05); Path(dest).write_bytes(b"x" * 1000); return dest


class FakeX:
    """Uploads 0.2-0.5s; 5% 429 on reply; 4% 'ambiguous' errors where the reply DID post."""
    def __init__(self):
        self.lock = threading.Lock(); self.replies = Counter(); self.uploads = Counter()
        self.targets = set(); self.m = 0

    def upload_video(self, path):
        time.sleep(rnd.uniform(0.2, 0.5))
        if rnd.random() < 0.05: raise Err("upload 503", retryable=True, status=503)
        with self.lock:
            self.m += 1; mid = f"m{self.m}"; self.uploads[path.stem] += 1
        return mid

    def reply_with_media(self, tweet_id, text, media_id):
        time.sleep(0.05)
        r = rnd.random()
        if r < 0.05: raise Err("429", retryable=True, status=429)
        with self.lock:
            self.replies[tweet_id] += 1; self.targets.add(tweet_id)
        if r < 0.09: raise Err("timeout after send", retryable=True)
        return f"r-{tweet_id}"

    def recent_reply_targets(self):
        with self.lock: return set(self.targets)


tmp = tempfile.mkdtemp()
store = Store(os.path.join(tmp, "load.db"))
prov, x = FakeProvider(), FakeX()
w = VideoWorker(store, prov, x, tmp_dir=os.path.join(tmp, "v"), max_concurrent=40,
                job_timeout_seconds=600, dry_run=False, tick_seconds=0.05, threads=16,
                x_concurrency=8, queue_max_age_seconds=3600, poll_interval_seconds=0.2,
                replies_per_15min=0)
for i in range(args.jobs):
    store.enqueue_video(f"t{i}", f"a{i}", f"user{i}", f"prompt {i}")
t0 = time.time()
w.start()
deadline = t0 + 300
while time.time() < deadline:
    counts = store.status_counts()
    if counts.get("posted", 0) + counts.get("failed", 0) >= args.jobs:
        break
    time.sleep(0.25)
elapsed = time.time() - t0
w.stop()
counts = store.status_counts()
dupes = {k: v for k, v in x.replies.items() if v > 1}
double_upload = {k: v for k, v in x.uploads.items() if v > 1}
print(f"jobs={args.jobs} elapsed={elapsed:.1f}s final={counts}")
print(f"throughput={counts.get('posted', 0) / elapsed:.1f} videos/s, peak provider concurrency={prov.peak}")
print(f"orphaned renders (ambiguous submit retried)={prov.orphan_renders}")
print(f"duplicate public replies={len(dupes)} {list(dupes)[:5]}  duplicate uploads={len(double_upload)}")
failed = store.jobs_in_status("failed")
print(f"failed jobs: {len(failed)} errors={Counter((j.error or '')[:40] for j in failed).most_common(5)}")
ok = (counts.get("posted", 0) == args.jobs and not dupes and not double_upload)
print("RESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
