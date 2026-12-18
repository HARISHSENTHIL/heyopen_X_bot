from app.video_prompt import (
    choose_subject,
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


def test_default_has_no_system_prompt_just_the_post():
    assert DEFAULT_TEMPLATE == "{post_text}"
    assert build_video_prompt(DEFAULT_TEMPLATE, "a cat surfing a wave") == "a cat surfing a wave"


def test_leading_reply_chain_mentions_stripped():
    assert clean_text("@AskHeyOpen @bob a cat surfing", 100) == "a cat surfing"
    assert clean_text("hello @bob how are you", 100) == "hello @bob how are you"  # only leading


def test_mention_only_text_is_empty():
    assert build_video_prompt(DEFAULT_TEMPLATE, "@AskHeyOpen") is None


def test_placeholder_text_inside_post_is_not_rescanned():
    out = build_video_prompt("{post_text} | {request_text}", "see {request_text}", "REQ")
    assert out == "see {request_text} | REQ"


def test_no_cap_by_default():
    for n in (5000, 20000):
        text = "word " * (n // 5)
        out = build_video_prompt(DEFAULT_TEMPLATE, text)
        assert out == text.strip() and not out.endswith("…")
        assert clean_text(text) == text.strip()


def test_zero_and_none_mean_unlimited():
    text = "a" * 3000
    assert clean_text(text, 0) == text
    assert clean_text(text, None) == text
    assert build_video_prompt(DEFAULT_TEMPLATE, text, max_chars=None) == text


def test_positive_cap_via_build():
    out = build_video_prompt(DEFAULT_TEMPLATE, "a" * 1000, max_chars=50)
    assert len(out) == 50 and out.endswith("…")



# ---- who the video is about: the user's words vs the post they replied under ----

POST = "Scientists found octopuses have three hearts and blue blood."


def test_comment_with_content_wins_over_the_post():
    assert choose_subject("@AskHeyOpen a cat surfing a huge wave", POST) == "a cat surfing a huge wave"


def test_comment_that_only_points_at_the_post_uses_the_post():
    for c in ("@AskHeyOpen make a video of this", "@AskHeyOpen create video about this post please",
              "@AskHeyOpen generate it", "@AskHeyOpen"):
        assert choose_subject(c, POST) == POST, c


def test_comment_with_content_and_reference_keeps_both_comment_first():
    out = choose_subject("@AskHeyOpen make this but in anime style", POST)
    assert out.startswith("make this but in anime style")
    assert POST in out


def test_plain_tag_without_a_parent_uses_the_comment():
    assert choose_subject("@AskHeyOpen a dog riding a skateboard", None) == "a dog riding a skateboard"
    assert choose_subject("@AskHeyOpen", None) is None


def test_bot_handle_removed_anywhere_in_the_comment():
    assert choose_subject("a cat on a wave @AskHeyOpen", None, "AskHeyOpen") == "a cat on a wave"
    assert choose_subject("@x @AskHeyOpen a cat", POST, "@AskHeyOpen") == "a cat"


def test_long_comment_is_never_truncated():
    long = "a very detailed scene " * 300
    out = choose_subject("@AskHeyOpen " + long, POST)
    assert out == long.strip() and "…" not in out
