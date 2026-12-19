# Video mode — design (for sign-off, nothing built yet)

Status: DRAFT, decisions recorded, awaiting go-ahead to build. Branch: `feature/video-mode`.

## Decisions (from owner)
- Per-user limit: **per day** (`VIDEO_AUTHOR_LIMIT_WINDOW=day`, `MAX_VIDEOS_PER_AUTHOR=1`).
- Prompt: **plain template** (`VIDEO_PROMPT_REWRITE=false`); Claude rewrite stays an unbuilt option.
- Model: **`meta/muse-video-2`** on OpenRouter (listed from $0.08 per second of video, generates synchronized audio,
  single upstream provider, released 2026-12-16 so very new; supported durations/resolutions/aspect ratios must be read
  from `GET /api/v1/videos/models` in Spike S1, not assumed).
- On failure or refusal: **silent** (log only; no failure-reply flag exists). Refunded from the author's daily count.
- Duration **5s** (~$0.40/video at list price). `MAX_VIDEOS_PER_DAY=25` (~$10/day max), our own cap, not an OpenRouter limit.
- `MAX_CONCURRENT_VIDEOS=3` in-flight jobs; 429/provider errors back off then fail silently (refunded).
- Default prompt: NO system prompt, just the user's content (`{post_text}`); optional wrapper via `VIDEO_PROMPT_TEMPLATE`/`_FILE`.
- Input post: the parent/quoted post if the mention is a reply/quote, else the mention text itself.

## Goal
When a **verified** X user tags the bot under a post, the bot generates a short video
about that post via **OpenRouter** and replies with it. One deployment runs one mode,
chosen in the single `.env`: `BOT_MODE=video` (new) or `BOT_MODE=text` (today's flow,
untouched, default stays `text` so nothing changes until opted in).

## Can X take a video upload?
Per X's docs (docs.x.com/x-api/media/quickstart/media-upload-chunked): yes, via the
chunked upload flow (initialize → append → finalize), attach as `tweet_video`, one video
per post. Default accounts are allowed (long limits; Premium raises them), so a normal bot
account should work. Two caveats, both settled only by a live test (Spike S1):
1. Upload success does not guarantee the post succeeds: `POST /2/tweets` can still 403 on video.
2. `tweepy` may only wrap the older v1.1 upload route. If so, we call the v2 media
   endpoints directly with OAuth1 user auth (`requests_oauthlib`, already a tweepy dependency).

## End-to-end flow
```
mention ─► existing gates ─► video gates ─► build prompt ─► submit OpenRouter job
   (poller thread)           (verified, per-author, daily cap, dry-run)        │
                                                                              ▼
 reply w/ video ◄─ chunked upload to X ◄─ download MP4 ◄─ poll job ◄─ video_jobs (sqlite)
          (VideoWorker thread: advances jobs; survives restarts)
```
The poller never waits on a render (30s–minutes). It only enqueues. A second thread,
`VideoWorker`, advances each job through its states.

## The prompt (answers "how does a tag become a video")
The operator controls the prompt; the tagger only supplies the post.
- `VIDEO_PROMPT_TEMPLATE` (env value, or `VIDEO_PROMPT_FILE` path for long text) with
  placeholders `{post_text}`, `{request_text}`, `{parent_author}`.
  Example: `A short, clear explainer video about this post: {post_text}. Style: clean motion graphics, no on-screen text errors.`
- Mode A (default, `VIDEO_PROMPT_REWRITE=false`): plain substitution. Cheapest, deterministic.
- Mode B (`VIDEO_PROMPT_REWRITE=true`): Claude rewrites template+post into a better video
  prompt (and can refuse unsafe posts). Costs one extra small LLM call.
- Post text is untrusted. It is length-capped (`VIDEO_MAX_POST_CHARS`), stripped of control
  characters, and always inserted as data. A moderation/refusal check runs before spending money.

## Config (all in the one `.env`)
| Var | Default | Meaning |
|---|---|---|
| `BOT_MODE` | `text` | `text` or `video` |
| `OPENROUTER_API_KEY` | — | required in video mode |
| `VIDEO_MODEL` | `meta/muse-video-2` | OpenRouter video model id |
| `VIDEO_DURATION_SECONDS`, `VIDEO_ASPECT_RATIO`, `VIDEO_RESOLUTION` | model-dependent | passed through; 400s list valid values |
| `VIDEO_PROMPT_TEMPLATE` / `VIDEO_PROMPT_FILE` | built-in default | see above |
| `VIDEO_PROMPT_REWRITE` | `false` | Claude rewrites the prompt |
| `MAX_VIDEOS_PER_AUTHOR` | `1` | per-user limit |
| `VIDEO_AUTHOR_LIMIT_WINDOW` | `day` | `day` or `lifetime` |
| `MAX_VIDEOS_PER_DAY` | 25 | global cap, the real cost guard |
| `MAX_CONCURRENT_VIDEOS` | 3 | max jobs rendering at once |
| `VIDEO_JOB_TIMEOUT_SECONDS` | 900 | give up on a stuck job |
| `DRY_RUN` | `false` | do everything except the X upload and reply (logs instead) |
| `REQUIRE_VERIFIED_AUTHOR` | `true` | set `false` to allow all users in video mode (limits below still apply) |

Counting rule: a job counts toward the author and daily limits from the moment it is
enqueued (so in-flight jobs can't be double-spent). A job that ends `failed` or `rejected`
without a successful reply is refunded.

## Data model (`app/db.py`)
New table `video_jobs`:
`tweet_id PK, author_id, author_username, status, prompt, provider_job_id, result_url,
video_path, error, cost, reply_tweet_id, attempts, created_at, updated_at`.
States: `queued → submitted → ready → posted`, or `failed` / `rejected` / `expired`.
The existing `processed_mentions` table still dedupes mentions. A mention is marked
processed when its job is enqueued, and the job row owns the rest of its life.
On startup the worker resumes every non-terminal job. A `posted` job is never re-posted
(the reply tweet id is stored before the row is marked terminal, and checked first).

## Contracts shared by workstreams
```python
# app/video.py
class JobStatus(StrEnum): PENDING; RUNNING; COMPLETED; FAILED; CANCELLED; EXPIRED
@dataclass class ProviderJob: job_id: str; status: JobStatus; url: str | None; error: str | None; cost: float | None
class VideoProvider(Protocol):
    def submit(self, prompt: str) -> str: ...           # returns provider job id
    def poll(self, job_id: str) -> ProviderJob: ...
    def download(self, job: ProviderJob, dest: Path) -> Path: ...
class OpenRouterVideo(VideoProvider): ...               # POST /api/v1/videos, GET /videos/:id, content download

# app/x_client.py (additions)
def upload_video(self, path: Path) -> str: ...          # chunked; returns media_id; waits for processing
def reply_with_media(self, tweet_id: str, text: str, media_id: str) -> str: ...  # returns reply tweet id

# app/db.py (additions)
enqueue_video(tweet_id, author_id, author_username, prompt) -> bool
videos_today() / videos_for_author(author_id, window) -> int
next_jobs(statuses) -> list[VideoJob]; update_job(tweet_id, **fields)
```
Polling OpenRouter (not webhooks) in v1: no public URL needed. Webhooks can come later.

## Workstreams (parallel, disjoint files)
| ID | Owns | Depends on |
|---|---|---|
| W1 config + db | `app/config.py`, `app/db.py`, `.env.example` | contracts only |
| W2 provider | `app/video.py`, `tests/test_video.py` (HTTP mocked) | contracts only |
| W3 X media | `app/x_client.py` (media methods only), `tests/test_x_media.py` | Spike S1 result |
| W4 worker + wiring | `app/video_worker.py`, `app/poller.py`, `app/main.py`, `app/video_prompt.py` | W1–W3 interfaces |
| W5 docs + smoke script | `README.md`, `scripts/smoke_video.py` | all |

`app/llm.py` and the text flow are not touched. Both modes share the poller's gates.

## Verification
- Unit: prompt building (injection cases, truncation), limits and refunds, state machine
  transitions, restart-resume, no double post, provider parsing with mocked HTTP. `pytest` full suite.
- **Spike S1 (before W3):** with the real bot account, upload a tiny MP4 and reply to a test
  tweet. This settles tweepy-vs-direct and the 403 question.
- **Live smoke (`scripts/smoke_video.py`):** one real OpenRouter job on the cheapest model, then
  `DRY_RUN=true` end to end, then one real reply from a verified test account. I can only run
  this if you give me keys or run it yourself. Without that I will report "tests only", not "fixed".
- Reviewer agent on the diff for correctness and requirement gaps.

## Risks and things we might have missed
1. **Cost.** AI video is the expensive step. Caps are the main control, plus a per-job cost
   log from OpenRouter's usage field and a hard stop (`MAX_VIDEO_SPEND_PER_DAY`) if we want one.
2. **ZDR.** OpenRouter rejects video requests when Zero Data Retention is enforced on the key.
3. **Refusals.** Models reject some prompts. We need the failure path (decided: silent).
4. **Likeness/copyright.** Posts about real people or featuring media can produce risky output.
   Mitigation: moderation pass (Mode B) and a blocklist; this is a policy decision for you.
5. **X policy.** Automated replies and AI-generated media labeling rules shift often; re-check before launch.
6. **Bot loop / self-mention.** Ignore mentions authored by the bot itself.
7. **Existing bug to fix in this branch:** mentions beyond 50 per poll are lost (no pagination).
   In video mode a lost mention is lost revenue, a doubled one is wasted money.
8. **Disk.** Downloaded MP4s are deleted after posting; temp dir configurable, cleaned on startup.
9. **Kill switch.** `BOT_MODE` change plus restart, or `MAX_VIDEOS_PER_DAY=0`, stops spend immediately.
10. **Uncommitted work.** The web-search/US-gate changes were in the working tree when this
    branch was created; they ride along unless you want them committed separately first.

## Remaining before build
1. Duration and `MAX_VIDEOS_PER_DAY` (proposal above).
2. Explicit go-ahead. Then: W1, W2 and Spike S1 run in parallel, W3 after S1, then W4, W5 and review.
