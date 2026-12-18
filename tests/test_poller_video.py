"""Poller in video mode with fakes: gates, enqueue, caps, silent refusals."""
import pytest

from app import poller as poller_mod
from app.db import VIDEO_QUEUED, Store
from app.x_client import MentionContext


def mention(i, author="a1", verified="blue", text="@bot make video", parent="the post text"):
    return MentionContext(
        tweet_id=str(i), text=text, author_id=author, author_username=f"user{author}",
        author_verified_type=verified, author_location=None,
        parent_text=parent, parent_author_username="orig",
    )


class FakeX:
    def __init__(self, mentions):
        self.mentions = mentions
        self.replies = []

    def fetch_mentions(self, since_id):
        return self.mentions

    def reply(self, *a):
        self.replies.append(a)


@pytest.fixture
def make(tmp_path, monkeypatch):
    s = poller_mod.settings
    monkeypatch.setattr(s, "bot_mode", "video")
    monkeypatch.setattr(s, "openrouter_api_key", "k")
    monkeypatch.setattr(s, "db_path", str(tmp_path / "p.db"))
    monkeypatch.setattr(s, "video_tmp_dir", str(tmp_path / "v"))
    monkeypatch.setattr(s, "require_us_author", False)
    monkeypatch.setattr(s, "require_verified_author", True)
    monkeypatch.setattr(s, "max_videos_per_author", 1)
    monkeypatch.setattr(s, "video_author_limit_window", "day")
    monkeypatch.setattr(s, "max_videos_per_day", 25)
    monkeypatch.setattr("app.video.build_provider", lambda: object())

    def _make(mentions):
        monkeypatch.setattr(poller_mod, "XClient", lambda: FakeX(mentions))
        return poller_mod.Poller()

    return _make


def test_verified_mention_is_queued_with_prompt_from_parent(make):
    p = make([mention(1)])
    p.process_once()
    job = p.store.get_job("1")
    assert job.status == VIDEO_QUEUED and "the post text" in job.prompt
    assert p.x.replies == []  # poller never replies in video mode


def test_bare_tag_uses_mention_text(make):
    p = make([mention(1, parent=None, text="@bot cats are great")])
    p.process_once()
    assert "cats are great" in p.store.get_job("1").prompt


def test_unverified_silently_skipped(make):
    p = make([mention(1, verified="none")])
    p.process_once()
    assert p.store.get_job("1") is None and p.status["skipped_unverified"] == 1


def test_second_video_same_author_same_poll_blocked(make):
    p = make([mention(1), mention(2)])
    p.process_once()
    assert p.store.get_job("1") is not None and p.store.get_job("2") is None
    assert p.status["skipped_video_cap"] == 1


def test_daily_cap(make, monkeypatch):
    monkeypatch.setattr(poller_mod.settings, "max_videos_per_day", 2)
    p = make([mention(1, "a1"), mention(2, "a2"), mention(3, "a3")])
    p.process_once()
    assert [p.store.get_job(str(i)) is not None for i in (1, 2, 3)] == [True, True, False]


def test_empty_post_text_skipped(make):
    p = make([mention(1, parent="   ", text="   ")])
    p.process_once()
    assert p.store.get_job("1") is None and p.status["skipped_no_text"] == 1


def test_duplicate_mention_not_requeued(make):
    p = make([mention(1)])
    p.process_once()
    p.process_once()
    assert len(p.store.jobs_in_status(VIDEO_QUEUED)) == 1


def test_failed_job_refunds_author_for_next_tag(make):
    from app.db import VIDEO_FAILED
    p = make([mention(1)])
    p.process_once()
    p.store.update_job("1", status=VIDEO_FAILED)
    p.x.mentions = [mention(2)]
    p.process_once()
    assert p.store.get_job("2") is not None


def test_users_own_comment_beats_the_post_they_replied_under(make):
    p = make([mention(1, text="@AskHeyOpen a cat surfing a huge wave", parent="the post text")])
    p.process_once()
    prompt = p.store.get_job("1").prompt
    assert "a cat surfing a huge wave" in prompt and "the post text" not in prompt


def test_make_a_video_of_this_uses_the_parent_post(make):
    p = make([mention(1, text="@AskHeyOpen make a video of this", parent="the post text")])
    p.process_once()
    assert p.store.get_job("1").prompt == "the post text"


def test_comment_referring_to_post_gets_post_as_context(make):
    p = make([mention(1, text="@AskHeyOpen make this but in anime style", parent="the post text")])
    p.process_once()
    prompt = p.store.get_job("1").prompt
    assert prompt.startswith("make this but in anime style") and "the post text" in prompt
