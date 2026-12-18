from app.video_prompt import (
    DEFAULT_TEMPLATE,
    build_video_prompt,
    clean_text,
    load_template,
)


def test_substitutes_post_text():
    out = build_video_prompt("Explain: {post_text}", "hello world")
    assert out == "Explain: hello world"


def test_braces_in_post_do_not_break_or_inject():
    out = build_video_prompt("A: {post_text} B: {request_text}", "{request_text} {0} {x}", "req")
    assert out is not None
    assert "{0}" in out and "{x}" in out  # left as data, no KeyError/format


def test_empty_or_whitespace_post_returns_none():
    assert build_video_prompt(DEFAULT_TEMPLATE, "   \n ") is None
    assert build_video_prompt(DEFAULT_TEMPLATE, None) is None


def test_urls_and_control_chars_removed_and_whitespace_collapsed():
    assert clean_text("hi\x00 there\x07  https://t.co/abc\n\nfriend", 100) == "hi there friend"


def test_length_cap():
    out = clean_text("a" * 1000, 50)
    assert len(out) == 50 and out.endswith("…")


def test_template_precedence(tmp_path):
    f = tmp_path / "t.txt"
    f.write_text("from file {post_text}")
    assert load_template("inline", str(f)) == "from file {post_text}"
    assert load_template("inline {post_text}", None) == "inline {post_text}"
    assert load_template(None, None) == DEFAULT_TEMPLATE
    assert load_template("   ", None) == DEFAULT_TEMPLATE


def test_default_template_has_post_placeholder():
    assert "{post_text}" in DEFAULT_TEMPLATE


def test_placeholder_text_inside_post_is_not_rescanned():
    out = build_video_prompt("{post_text} | {request_text}", "see {request_text}", "REQ")
    assert out == "see {request_text} | REQ"
