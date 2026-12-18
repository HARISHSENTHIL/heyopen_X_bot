import pytest
import requests

from app.video import (
    JobStatus,
    OpenRouterVideo,
    ProviderJob,
    VideoProviderError,
)

KEY = "sk-or-SECRET123"
BASE = "https://openrouter.ai/api/v1"


class FakeResp:
    def __init__(self, status=200, json_data=None, chunks=None, text="", raise_mid=False):
        self.status_code = status
        self._json = json_data
        self._chunks = chunks or []
        self.text = text
        self.raise_mid = raise_mid
        self.closed = False

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json

    def iter_content(self, chunk_size=None):
        for c in self._chunks:
            yield c
        if self.raise_mid:
            raise requests.ConnectionError("boom " + KEY)

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, resp=None, exc=None):
        self.resp = resp
        self.exc = exc
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if self.exc:
            raise self.exc
        return self.resp


def make(session, **kw):
    args = dict(api_key=KEY, model="meta/muse-video-2", duration_seconds=5, session=session)
    args.update(kw)
    return OpenRouterVideo(**args)


def test_submit_request():
    s = FakeSession(FakeResp(202, {"id": "abc", "status": "pending", "polling_url": "x"}))
    v = make(s, aspect_ratio="9:16", resolution="720p")
    assert v.submit("a cat") == "abc"
    method, url, kw = s.calls[0]
    assert (method, url) == ("POST", f"{BASE}/videos")
    assert kw["json"] == {
        "model": "meta/muse-video-2", "prompt": "a cat",
        "duration": 5, "resolution": "720p", "aspect_ratio": "9:16",
    }
    assert kw["headers"]["Authorization"] == f"Bearer {KEY}"
    assert "heyopen" in kw["headers"]["User-Agent"]
    assert kw["timeout"] == 30


def test_submit_omits_unset_fields():
    s = FakeSession(FakeResp(202, {"id": "abc"}))
    make(s, duration_seconds=None).submit("p")
    assert s.calls[0][2]["json"] == {"model": "meta/muse-video-2", "prompt": "p"}


def test_submit_no_id():
    s = FakeSession(FakeResp(202, {"status": "pending"}))
    with pytest.raises(VideoProviderError) as e:
        make(s).submit("p")
    assert not e.value.retryable


@pytest.mark.parametrize("raw,expected", [
    ("pending", JobStatus.PENDING),
    ("in_progress", JobStatus.RUNNING),
    ("completed", JobStatus.COMPLETED),
    ("failed", JobStatus.FAILED),
    ("cancelled", JobStatus.CANCELLED),
    ("expired", JobStatus.EXPIRED),
    ("weird", JobStatus.RUNNING),
])
def test_status_mapping(raw, expected):
    s = FakeSession(FakeResp(200, {"id": "j", "status": raw}))
    job = make(s).poll("j")
    assert job.status == expected
    assert s.calls[0][1] == f"{BASE}/videos/j"
    assert s.calls[0][2]["headers"]["Authorization"] == f"Bearer {KEY}"


def test_completed_with_cost():
    body = {"id": "j", "status": "completed",
            "unsigned_urls": [f"{BASE}/videos/j/content?index=0"],
            "usage": {"cost": 0.4, "is_byok": False}}
    job = make(FakeSession(FakeResp(200, body))).poll("j")
    assert job.url.endswith("/content?index=0")
    assert job.cost == 0.4


def test_completed_without_cost():
    body = {"id": "j", "status": "completed", "unsigned_urls": ["u"], "usage": {"cost": None}}
    assert make(FakeSession(FakeResp(200, body))).poll("j").cost is None
    body = {"id": "j", "status": "completed", "unsigned_urls": ["u"]}
    assert make(FakeSession(FakeResp(200, body))).poll("j").cost is None


def test_failed_has_error():
    job = make(FakeSession(FakeResp(200, {"status": "failed", "error": "moderated"}))).poll("j")
    assert job.status == JobStatus.FAILED and job.error == "moderated"


@pytest.mark.parametrize("code", [429, 500, 502, 503])
def test_retryable_http(code):
    s = FakeSession(FakeResp(code, {"error": {"code": code, "message": "later"}}))
    with pytest.raises(VideoProviderError) as e:
        make(s).submit("p")
    assert e.value.retryable and e.value.status_code == code


@pytest.mark.parametrize("code", [400, 401, 402, 403, 404])
def test_non_retryable_http(code):
    s = FakeSession(FakeResp(code, {"error": {"code": code, "message": "bad duration"}}))
    with pytest.raises(VideoProviderError) as e:
        make(s).submit("p")
    assert not e.value.retryable
    assert e.value.status_code == code
    assert "bad duration" in str(e.value)


def test_timeout_and_connection_retryable():
    for exc in (requests.Timeout("t " + KEY), requests.ConnectionError("c")):
        for fn in (lambda v: v.submit("p"), lambda v: v.poll("j")):
            with pytest.raises(VideoProviderError) as e:
                fn(make(FakeSession(exc=exc)))
            assert e.value.retryable
            assert KEY not in str(e.value)


def test_key_never_in_error_text():
    s = FakeSession(FakeResp(400, {"error": {"message": f"bad key {KEY}"}}))
    with pytest.raises(VideoProviderError) as e:
        make(s).submit("p")
    assert KEY not in str(e.value)
    s = FakeSession(FakeResp(500, None, text=f"oops {KEY}"))
    with pytest.raises(VideoProviderError) as e:
        make(s).poll("j")
    assert KEY not in str(e.value)


def test_download_streams_and_renames(tmp_path):
    resp = FakeResp(200, chunks=[b"abc", b"", b"def"])
    s = FakeSession(resp)
    url = f"{BASE}/videos/j/content?index=0"
    dest = tmp_path / "sub" / "dir" / "v.mp4"
    out = make(s).download(ProviderJob("j", JobStatus.COMPLETED, url=url), dest)
    assert out == dest and dest.read_bytes() == b"abcdef"
    assert not list(dest.parent.glob("*.part"))
    _, called_url, kw = s.calls[0]
    assert called_url == url and kw["stream"] is True
    assert kw["headers"]["Authorization"] == f"Bearer {KEY}"
    assert resp.closed


def test_download_empty_rejected(tmp_path):
    dest = tmp_path / "v.mp4"
    s = FakeSession(FakeResp(200, chunks=[]))
    with pytest.raises(VideoProviderError):
        make(s).download(ProviderJob("j", JobStatus.COMPLETED, url=f"{BASE}/videos/j/content?index=0"), dest)
    assert not dest.exists() and not list(tmp_path.glob("*.part"))


def test_download_midstream_error_cleans_up(tmp_path):
    dest = tmp_path / "v.mp4"
    s = FakeSession(FakeResp(200, chunks=[b"abc"], raise_mid=True))
    with pytest.raises(VideoProviderError) as e:
        make(s).download(ProviderJob("j", JobStatus.COMPLETED, url=f"{BASE}/videos/j/content?index=0"), dest)
    assert e.value.retryable and KEY not in str(e.value)
    assert not dest.exists() and not list(tmp_path.glob("*.part"))


def test_download_http_error_and_no_url(tmp_path):
    s = FakeSession(FakeResp(404, {"error": {"message": "not ready"}}))
    with pytest.raises(VideoProviderError) as e:
        make(s).download(ProviderJob("j", JobStatus.COMPLETED, url=f"{BASE}/videos/j/content"), tmp_path / "v.mp4")
    assert not e.value.retryable and "not ready" in str(e.value)
    with pytest.raises(VideoProviderError):
        make(s).download(ProviderJob("j", JobStatus.COMPLETED), tmp_path / "v.mp4")


def test_download_foreign_host_gets_no_auth(tmp_path):
    s = FakeSession(FakeResp(200, chunks=[b"x"]))
    make(s).download(ProviderJob("j", JobStatus.COMPLETED, url="https://evil.example/v.mp4"), tmp_path / "v.mp4")
    assert "Authorization" not in s.calls[0][2]["headers"]


def test_download_signed_url_no_auth(tmp_path):
    s = FakeSession(FakeResp(200, chunks=[b"x"]))
    make(s).download(ProviderJob("j", JobStatus.COMPLETED, url=f"{BASE}/videos/media/tok"), tmp_path / "v.mp4")
    kw = s.calls[0][2]
    assert "Authorization" not in kw["headers"] and kw["allow_redirects"] is True


def test_list_models():
    data = {"data": [{"id": "meta/muse-video-2", "supported_durations": [4, 5],
                      "supported_resolutions": ["720p"]}]}
    s = FakeSession(FakeResp(200, data))
    models = make(s).list_models()
    assert models[0]["id"] == "meta/muse-video-2"
    assert s.calls[0][1] == f"{BASE}/videos/models"
    assert make(FakeSession(FakeResp(200, {}))).list_models() == []
