from app.tagging import is_explicit_tag as t

B = "askheyopen"


def test_tag_on_normal_post_reply():
    assert t("@op @askheyopen make video", "some post", "op", B)


def test_tag_in_original_post_no_parent():
    assert t("@askheyopen cool", None, None, B)


def test_plain_comment_under_tagged_post_ignored():
    assert not t("@op @askheyopen nice one", "look @askheyopen make this", "op", B)


def test_comment_under_bot_reply_ignored():
    assert not t("@askheyopen thanks!", "here is your video", B, B)


def test_retag_in_body_under_tagged_post_counts():
    assert t("@op @askheyopen @askheyopen make video", "yo @askheyopen", "op", B)
    assert t("@op @askheyopen hey @askheyopen do it", "yo @askheyopen", "op", B)


def test_no_tag_at_all():
    assert not t("@op nice", "post", "op", B)


def test_case_and_boundaries():
    assert t("@op @AskHeyOpen go", "post", "op", B)
    assert not t("@op @askheyopen2 go", "post", "op", B)
