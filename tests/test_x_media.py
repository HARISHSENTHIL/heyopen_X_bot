import os

for _k in (
    "X_CONSUMER_KEY", "X_CONSUMER_SECRET", "X_BEARER_TOKEN",
    "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET", "ANTHROPIC_API_KEY",
):
    os.environ.setdefault(_k, "dummy-" + _k.lower())

import logging
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest
import requests

from app import x_client
from app.x_client import XClient, XMediaError


def resp(status=200, body=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body or {}
    r.content = b"x" if body is not None else b""
    r.text = str(body)
    return r


@pytest.fixture
def xc(monkeypatch):
    monkeypatch.setattr(x_client.tweepy, "Client", MagicMock())
    monkeypatch.setattr(x_client.time, "sleep", lambda s: None)
    c = XClient()
    c._http = MagicMock()
    c._bot_user_id = "999"
    return c


def video(tmp_path, n):
    p = tmp_path / "v.mp4"
    p.write_bytes(b"a" * n)
    return p


def test_chunked_flow_order_and_split(xc, tmp_path, monkeypatch):
    monkeypatch.setattr(x_client, "CHUNK_SIZE", 10)
    xc._http.request.side_effect = [
        resp(200, {"data": {"id": 77}}),
        resp(204), resp(204), resp(204),
        resp(200, {"data": {"id": 77}}),
    ]
    assert xc.upload_video(video(tmp_path, 25)) == "77"
    calls = xc._http.request.call_args_list
    urls = [c.args[1] for c in calls]
    assert urls == [
        f"{x_client.UPLOAD_BASE}/initialize",
        f"{x_client.UPLOAD_BASE}/77/append",
        f"{x_client.UPLOAD_BASE}/77/append",
        f"{x_client.UPLOAD_BASE}/77/append",
        f"{x_client.UPLOAD_BASE}/77/finalize",
    ]
    assert calls[0].kwargs["json"] == {
        "media_type": "video/mp4", "total_bytes": 25, "media_category": "tweet_video",
    }
    assert [c.kwargs["data"]["segment_index"] for c in calls[1:4]] == ["0", "1", "2"]
    sizes = [len(c.kwargs["files"]["media"][1]) for c in calls[1:4]]
    assert sizes == [10, 10, 5]


def test_status_polling_succeeds(xc, tmp_path):
    xc._http.request.side_effect = [
        resp(200, {"data": {"id": 5}}),
        resp(204),
        resp(200, {"data": {"processing_info": {"state": "pending", "check_after_secs": 1}}}),
        resp(200, {"data": {"processing_info": {"state": "in_progress", "check_after_secs": 1}}}),
        resp(200, {"data": {"processing_info": {"state": "succeeded"}}}),
    ]
    assert xc.upload_video(video(tmp_path, 5)) == "5"
    last = xc._http.request.call_args_list[-1]
    assert last.args[0] == "GET"
    assert last.kwargs["params"] == {"command": "STATUS", "media_id": "5"}


def test_status_failed(xc, tmp_path):
    xc._http.request.side_effect = [
        resp(200, {"data": {"id": 5}}),
        resp(204),
        resp(200, {"data": {"processing_info": {"state": "pending", "check_after_secs": 1}}}),
        resp(200, {"data": {"processing_info": {"state": "failed", "error": {"message": "bad codec"}}}}),
    ]
    with pytest.raises(XMediaError) as e:
        xc.upload_video(video(tmp_path, 5))
    assert not e.value.retryable and "bad codec" in str(e.value)


def test_status_timeout_retryable(xc, tmp_path, monkeypatch):
    t = iter(range(0, 10000, 50))
    monkeypatch.setattr(x_client.time, "monotonic", lambda: next(t))
    pend = {"data": {"processing_info": {"state": "pending", "check_after_secs": 5}}}
    xc._http.request.side_effect = [resp(200, {"data": {"id": 5}}), resp(204), resp(200, pend)] + [
        resp(200, pend)
    ] * 5
    with pytest.raises(XMediaError) as e:
        xc.upload_video(video(tmp_path, 5))
    assert e.value.retryable


@pytest.mark.parametrize("status,retry", [(500, True), (503, True), (429, True), (400, False), (403, False)])
def test_http_classification(xc, tmp_path, status, retry):
    xc._http.request.side_effect = [resp(status, {"error": "x"})]
    with pytest.raises(XMediaError) as e:
        xc.upload_video(video(tmp_path, 5))
    assert e.value.retryable is retry and e.value.status == status


def test_network_error_retryable_and_no_secrets(xc, tmp_path):
    xc._http.request.side_effect = requests.ConnectionError("boom Authorization: OAuth secret")
    with pytest.raises(XMediaError) as e:
        xc.upload_video(video(tmp_path, 5))
    assert e.value.retryable
    for s in ("dummy-x_", "secret", "Authorization"):
        assert s not in str(e.value)


def test_reply_with_media_payload(xc):
    xc.client.create_tweet.return_value = NS(data={"id": 123})
    assert xc.reply_with_media("10", "hi", "77") == "123"
    xc.client.create_tweet.assert_called_once_with(
        text="hi", in_reply_to_tweet_id="10", media_ids=["77"]
    )


def _http_exc(status):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = {"detail": "nope"}
    r.text = "nope"
    return x_client.tweepy.errors.HTTPException(r)


@pytest.mark.parametrize("status,retry", [(403, False), (400, False), (500, True), (429, True)])
def test_reply_errors(xc, status, retry):
    xc.client.create_tweet.side_effect = _http_exc(status)
    with pytest.raises(XMediaError) as e:
        xc.reply_with_media("10", "hi", "77")
    assert e.value.retryable is retry


# ---- mentions ----

def tw(i, author="1", refs=None):
    return NS(id=str(i), text=f"t{i}", author_id=author, referenced_tweets=refs)


def page(tweets, users=(), ptweets=(), next_token=None):
    return NS(
        data=tweets or None,
        includes={"users": list(users), "tweets": list(ptweets)},
        meta={"next_token": next_token} if next_token else {},
    )


USER = NS(id="1", username="alice", verified_type="blue", location="NL")


def test_pagination_merges_oldest_first(xc):
    parent = NS(id="1", text="parent", author_id="2")
    bob = NS(id="2", username="bob", verified_type="none")
    ref = [NS(type="replied_to", id="1")]
    xc.client.get_users_mentions.side_effect = [
        page([tw(300), tw(299)], [USER], next_token="a"),
        page([tw(200, refs=ref), tw(199)], [bob], [parent], next_token="b"),
        page([tw(100)], []),
    ]
    out = xc.fetch_mentions("50")
    assert [m.tweet_id for m in out] == ["100", "199", "200", "299", "300"]
    assert xc.client.get_users_mentions.call_count == 3
    kws = [c.kwargs.get("pagination_token") for c in xc.client.get_users_mentions.call_args_list]
    assert kws == [None, "a", "b"]
    m200 = out[2]
    assert m200.parent_text == "parent" and m200.parent_author_username == "bob"
    assert m200.author_username == "alice" and m200.author_verified_type == "blue"


def test_page_cap_warns(xc, caplog):
    xc.client.get_users_mentions.side_effect = lambda **kw: page([tw(1000 - kw.get("n", 0))], [USER], next_token="more")
    with caplog.at_level(logging.WARNING):
        out = xc.fetch_mentions(None)
    assert xc.client.get_users_mentions.call_count == x_client.MAX_MENTION_PAGES
    assert "cap" in caplog.text
    assert len(out) == x_client.MAX_MENTION_PAGES


def test_self_mention_dropped_and_missing_author_default(xc):
    xc.client.get_users_mentions.return_value = page([tw(5, author="999"), tw(6, author="42")], [])
    out = xc.fetch_mentions(None)
    assert [m.tweet_id for m in out] == ["6"]
    assert out[0].author_verified_type == "none" and out[0].author_username == "there"


def test_empty(xc):
    xc.client.get_users_mentions.return_value = page([])
    assert xc.fetch_mentions(None) == []


# ---- note_tweet / full text ----

LONG = "L" * 600


def test_full_text_shapes():
    ft = x_client._full_text
    assert ft(NS(text="short")) == "short"
    assert ft(NS(text="clip", data={"note_tweet": {"text": LONG, "entities": {}}})) == LONG
    assert ft(NS(text="clip", note_tweet={"text": LONG})) == LONG
    for bad in (None, "str", [], {}, {"text": None}, {"text": ""}, {"text": 5}):
        assert ft(NS(text="clip", data={"note_tweet": bad})) == "clip"
        assert ft(NS(text="clip", note_tweet=bad)) == "clip"
    assert ft(NS(text="clip", data="notadict")) == "clip"
    assert ft(NS()) == ""


def test_fetch_requests_note_tweet(xc):
    xc.client.get_users_mentions.return_value = page([])
    xc.fetch_mentions(None)
    assert "note_tweet" in xc.client.get_users_mentions.call_args.kwargs["tweet_fields"]


def test_mention_and_parent_note_tweet(xc):
    parent = NS(id="1", text="pclip", author_id="2", data={"note_tweet": {"text": "P" * 400}})
    m = NS(id="9", text="mclip", author_id="1", data={"note_tweet": {"text": LONG}},
           referenced_tweets=[NS(type="quoted", id="1")])
    xc.client.get_users_mentions.return_value = page([m], [USER], [parent])
    out = xc.fetch_mentions(None)
    assert out[0].text == LONG and out[0].parent_text == "P" * 400


def test_plain_and_malformed_note_tweet(xc):
    parent = NS(id="1", text="parent", author_id="2", data={"note_tweet": "junk"})
    m = NS(id="9", text="plain", author_id="1", referenced_tweets=[NS(type="replied_to", id="1")])
    xc.client.get_users_mentions.return_value = page([m], [USER], [parent])
    out = xc.fetch_mentions(None)
    assert out[0].text == "plain" and out[0].parent_text == "parent"


# ---- recent_reply_targets ----

def _t(refs):
    return NS(referenced_tweets=refs)


def test_recent_reply_targets_normal(xc):
    xc.client.get_users_tweets.return_value = NS(data=[
        _t([NS(type="replied_to", id=11)]),
        _t([NS(type="replied_to", id="12")]),
        _t([NS(type="quoted", id=13)]),
        _t(None),
    ])
    assert xc.recent_reply_targets() == {"11", "12"}
    xc.client.get_users_tweets.assert_called_once_with(
        id="999", max_results=100, tweet_fields=["referenced_tweets", "created_at"],
        exclude=["retweets"],
    )


def test_recent_reply_targets_empty_and_non_reply(xc):
    xc.client.get_users_tweets.return_value = NS(data=None)
    assert xc.recent_reply_targets() == set()
    xc.client.get_users_tweets.return_value = NS(data=[_t([NS(type="quoted", id=1)]), _t(None)])
    assert xc.recent_reply_targets() == set()


def test_recent_reply_targets_ids_are_str(xc):
    xc.client.get_users_tweets.return_value = NS(data=[_t([NS(type="replied_to", id=5)])])
    assert all(isinstance(i, str) for i in xc.recent_reply_targets())


def test_recent_reply_targets_propagates(xc):
    xc.client.get_users_tweets.side_effect = RuntimeError("x")
    with pytest.raises(RuntimeError):
        xc.recent_reply_targets()
