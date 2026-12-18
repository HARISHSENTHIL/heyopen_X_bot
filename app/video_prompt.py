"""Turns a tagged post into the text prompt sent to the video model.

The operator may supply a template (env `VIDEO_PROMPT_TEMPLATE` or file `VIDEO_PROMPT_FILE`);
the tagger only supplies the post text. Post text is untrusted, so it is cleaned,
substituted (uncapped by default) as plain data — never with str.format, so braces in a
post can't break or hijack the template.
"""

import re
import unicodedata
from pathlib import Path

# No added system prompt: by default the prompt is exactly the user's content.
# Set VIDEO_PROMPT_TEMPLATE / VIDEO_PROMPT_FILE to wrap it with your own text.
DEFAULT_TEMPLATE = "{post_text}"

_LEADING_MENTIONS_RE = re.compile(r"^(?:@\w+(?:\s+|$))+")

_PLACEHOLDER_RE = re.compile(r"\{(post_text|request_text|parent_author)\}")


def clean_text(text: str | None, max_chars: int | None = 0) -> str:
    """Strip control chars, URLs and leading @mentions, collapse whitespace.

    max_chars falsy (0/None, the default) means no length cap; a positive value is an
    optional safety cap.
    """
    if not text:
        return ""
    text = "".join(
        ch for ch in text if ch in "\n\t " or unicodedata.category(ch)[0] != "C"
    )
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    # Drop the reply-chain @handles (including the bot's own tag) at the start.
    text = _LEADING_MENTIONS_RE.sub("", text)
    if max_chars and max_chars > 0 and len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def load_template(template: str | None, template_file: str | None) -> str:
    """File wins over inline env, inline wins over the built-in default."""
    if template_file:
        content = Path(template_file).read_text(encoding="utf-8").strip()
        if content:
            return content
    if template and template.strip():
        return template.strip()
    return DEFAULT_TEMPLATE


def build_video_prompt(
    template: str,
    post_text: str | None,
    request_text: str | None = None,
    parent_author: str | None = None,
    max_chars: int | None = 0,
) -> str | None:
    """Return the prompt, or None when there is no usable post text (nothing to render)."""
    post = clean_text(post_text, max_chars)
    if not post:
        return None
    values = {
        "post_text": post,
        "request_text": clean_text(request_text, max_chars),
        "parent_author": clean_text(parent_author, 50),
    }
    # One pass, so text inserted for one placeholder is never re-scanned for another.
    return _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], template)


# Words that only issue a command or point at the post. If a comment contains nothing
# else ("make a video of this"), the user means the post they replied under.
_FILLER = frozenset(
    "make create generate do show give me a an the video clip of about on for this that it "
    "these those post tweet thread please pls plz can could would you explain turn into from "
    "here now above below new short quick one and".split()
)
_POINTS_AT_POST_RE = re.compile(r"\b(this|that|it|these|those|above|post|tweet|thread)\b", re.IGNORECASE)
_WORD_RE = re.compile(r"[\w']+", re.UNICODE)


def choose_subject(
    comment: str | None,
    parent: str | None,
    bot_handle: str | None = None,
    max_chars: int | None = 0,
) -> str | None:
    """Decide what the video is about when someone tags the bot.

    - The user's own words win. A comment with real content ("a cat surfing") is used
      as written, never replaced by the post they happened to reply under.
    - A comment that only points at the post ("make a video of this") uses the post.
    - A comment with content that also refers to the post ("make this but in anime
      style") keeps the comment first and adds the post as context.
    - No post (a plain tag): the comment alone. Nothing usable: None.
    """
    if comment and bot_handle:
        comment = re.sub(rf"@{re.escape(bot_handle.lstrip('@'))}\b", " ", comment, flags=re.IGNORECASE)
    mine = clean_text(comment, max_chars)
    theirs = clean_text(parent, max_chars)
    if not theirs:
        return mine or None
    if not mine:
        return theirs
    words = [w.lower() for w in _WORD_RE.findall(mine)]
    if all(w in _FILLER for w in words):
        return theirs
    if _POINTS_AT_POST_RE.search(mine):
        return f"{mine} (about this post: {theirs})"
    return mine

