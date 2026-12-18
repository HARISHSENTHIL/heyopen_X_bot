import logging
import time
from dataclasses import dataclass
from pathlib import Path

import requests
import tweepy
from requests_oauthlib import OAuth1

from app.config import settings


log = logging.getLogger(__name__)

# 100 mentions/page x 100 pages = 10,000 per poll: a safety stop, not a practical limit.
MAX_MENTION_PAGES = 100
UPLOAD_BASE = "https://api.x.com/2/media/upload"
CHUNK_SIZE = 4 * 1024 * 1024  # docs allow up to 8 MB per segment; 4 MB is conservative
STATUS_TIMEOUT_SECS = 120
HTTP_TIMEOUT = (10, 120)


class XMediaError(Exception):
    """Media upload / post-with-media failure. retryable=True for 5xx/429/network."""

    def __init__(self, message: str, retryable: bool = False, status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


def _retryable_status(status: int) -> bool:
    return status == 429 or status >= 500


def _full_text(tweet) -> str:
    """Full post text. X clips `text` to ~280 chars for long posts; the full text is in
    `note_tweet.text` (only present when the note_tweet tweet field is requested). tweepy 4.17's
    Tweet has no note_tweet attribute, so it lives in `tweet.data`; also accept an attribute.
    Never raises; falls back to `text`."""
    try:
        for note in (
            getattr(tweet, "note_tweet", None),
            (getattr(tweet, "data", None) or {}).get("note_tweet")
            if isinstance(getattr(tweet, "data", None), dict)
            else None,
        ):
            if isinstance(note, dict):
                full = note.get("text")
                if isinstance(full, str) and full:
                    return full
    except Exception:
        pass
    try:
        return getattr(tweet, "text", None) or ""
    except Exception:
        return ""


@dataclass
class MentionContext:
    tweet_id: str
    text: str
    author_id: str
    author_username: str
    # "none" | "blue" | "business" | "government" — "none" means not X-verified.
    author_verified_type: str
    # Free-text profile location. X has no account-country field; this is all we get.
    author_location: str | None
    # Text of the post being replied-to/quoted, if any — the thing the user is actually asking about.
    parent_text: str | None
    parent_author_username: str | None


class XClient:
    def __init__(self):
        self.client = tweepy.Client(
            bearer_token=settings.x_bearer_token,
            consumer_key=settings.x_consumer_key,
            consumer_secret=settings.x_consumer_secret,
            access_token=settings.x_access_token,
            access_token_secret=settings.x_access_token_secret,
            wait_on_rate_limit=True,
        )
        self._bot_user_id: str | None = None
        self._bot_username: str | None = None
        self._oauth = OAuth1(
            settings.x_consumer_key,
            settings.x_consumer_secret,
            settings.x_access_token,
            settings.x_access_token_secret,
        )
        self._http = requests.Session()

    @property
    def bot_user_id(self) -> str:
        if self._bot_user_id is None:
            me = self.client.get_me()
            self._bot_user_id = me.data.id
            self._bot_username = getattr(me.data, "username", None)
        return self._bot_user_id

    @property
    def bot_username(self) -> str | None:
        _ = self.bot_user_id  # loads both id and username on first use
        return self._bot_username

    def fetch_mentions(self, since_id: str | None) -> list[MentionContext]:
        bot_id = str(self.bot_user_id)
        tweets: list = []
        users_by_id: dict = {}
        tweets_by_id: dict = {}
        token = None
        for page in range(MAX_MENTION_PAGES):
            kwargs = {"pagination_token": token} if token else {}
            resp = self.client.get_users_mentions(
                id=self.bot_user_id,
                since_id=since_id,
                max_results=100,
                expansions=[
                    "referenced_tweets.id",
                    "referenced_tweets.id.author_id",
                    "author_id",
                ],
                tweet_fields=[
                    "created_at", "text", "referenced_tweets", "author_id", "note_tweet",
                ],
                user_fields=["username", "verified_type", "location"],
                **kwargs,
            )
            if resp.data:
                tweets.extend(resp.data)
            includes = resp.includes or {}
            for u in includes.get("users") or []:
                users_by_id[u.id] = u
            for t in includes.get("tweets") or []:
                tweets_by_id[t.id] = t
            token = (resp.meta or {}).get("next_token")
            if not token:
                break
        else:
            log.error(
                "fetch_mentions hit the %d-page cap; older mentions were SKIPPED",
                MAX_MENTION_PAGES,
            )
        if not tweets:
            return []

        # Pages are newest-first; sort oldest-first by id (snowflake ids increase with time).
        tweets.sort(key=lambda t: int(t.id))

        out = []
        for tweet in tweets:
            if str(tweet.author_id) == bot_id:
                continue
            author = users_by_id.get(tweet.author_id)
            parent_text = None
            parent_author_username = None
            for ref in tweet.referenced_tweets or []:
                if ref.type in ("replied_to", "quoted"):
                    parent = tweets_by_id.get(ref.id)
                    if parent:
                        parent_text = _full_text(parent)
                        parent_author = users_by_id.get(parent.author_id)
                        parent_author_username = (
                            parent_author.username if parent_author else None
                        )
                    break
            out.append(
                MentionContext(
                    tweet_id=tweet.id,
                    text=_full_text(tweet),
                    author_id=tweet.author_id,
                    author_username=author.username if author else "there",
                    author_verified_type=author.verified_type if author else "none",
                    author_location=getattr(author, "location", None) if author else None,
                    parent_text=parent_text,
                    parent_author_username=parent_author_username,
                )
            )
        return out

    def recent_reply_targets(self) -> set[str]:
        """IDs of the tweets the bot account recently replied to (last ~100 tweets of its own timeline)."""
        resp = self.client.get_users_tweets(
            id=self.bot_user_id,
            max_results=100,
            tweet_fields=["referenced_tweets", "created_at"],
            exclude=["retweets"],
        )
        out: set[str] = set()
        for t in resp.data or []:
            for ref in getattr(t, "referenced_tweets", None) or []:
                if ref.type == "replied_to":
                    out.add(str(ref.id))
        return out

    def reply(self, tweet_id: str, text: str) -> None:
        self.client.create_tweet(text=text, in_reply_to_tweet_id=tweet_id)

    # ---- media ----

    def _call(self, method: str, url: str, **kw) -> dict:
        try:
            r = self._http.request(method, url, auth=self._oauth, timeout=HTTP_TIMEOUT, **kw)
        except requests.RequestException as e:
            raise XMediaError(f"network error calling {url}: {type(e).__name__}", True) from None
        if r.status_code >= 400:
            body = (r.text or "")[:500]
            raise XMediaError(
                f"X media API {method} {url} -> {r.status_code}: {body}",
                _retryable_status(r.status_code),
                r.status_code,
            )
        if not r.content:
            return {}
        try:
            return r.json()
        except ValueError:
            raise XMediaError(f"non-JSON response from {url}", True, r.status_code) from None

    def upload_video(self, path: Path) -> str:
        """Chunked v2 upload (initialize/append/finalize/status). Returns media_id (str)."""
        path = Path(path)
        total = path.stat().st_size
        if total <= 0:
            raise XMediaError("video file is empty", False)
        init = self._call(
            "POST",
            f"{UPLOAD_BASE}/initialize",
            json={"media_type": "video/mp4", "total_bytes": total, "media_category": "tweet_video"},
        )
        media_id = str((init.get("data") or {}).get("id") or "")
        if not media_id:
            raise XMediaError("initialize returned no media id", False)

        with open(path, "rb") as f:
            index = 0
            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    break
                self._call(
                    "POST",
                    f"{UPLOAD_BASE}/{media_id}/append",
                    data={"segment_index": str(index)},
                    files={"media": ("chunk", chunk, "application/octet-stream")},
                )
                index += 1

        fin = self._call("POST", f"{UPLOAD_BASE}/{media_id}/finalize")
        info = (fin.get("data") or {}).get("processing_info")
        deadline = time.monotonic() + STATUS_TIMEOUT_SECS
        while info:
            state = info.get("state")
            if state == "succeeded":
                break
            if state == "failed":
                err = info.get("error") or {}
                raise XMediaError(
                    f"X video processing failed: {err.get('message') or err or 'unknown'}", False
                )
            wait = min(max(int(info.get("check_after_secs") or 1), 1), 30)
            if time.monotonic() + wait > deadline:
                raise XMediaError("timed out waiting for X video processing", True)
            time.sleep(wait)
            st = self._call(
                "GET", UPLOAD_BASE, params={"command": "STATUS", "media_id": media_id}
            )
            info = (st.get("data") or {}).get("processing_info")
        return media_id

    def reply_with_media(self, tweet_id: str, text: str, media_id: str) -> str:
        try:
            resp = self.client.create_tweet(
                text=text, in_reply_to_tweet_id=tweet_id, media_ids=[media_id]
            )
        except tweepy.errors.HTTPException as e:
            status = getattr(e.response, "status_code", None)
            raise XMediaError(
                f"create_tweet with media failed ({status}): {e}",
                status is not None and _retryable_status(status),
                status,
            ) from None
        except (requests.RequestException, tweepy.errors.TweepyException) as e:
            raise XMediaError(f"create_tweet network error: {type(e).__name__}", True) from None
        return str(resp.data["id"])
