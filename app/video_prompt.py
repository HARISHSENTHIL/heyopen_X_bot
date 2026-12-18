"""Turns a tagged post into the text prompt sent to the video model.

The operator owns the template (env `VIDEO_PROMPT_TEMPLATE` or file `VIDEO_PROMPT_FILE`);
the tagger only supplies the post text. Post text is untrusted, so it is cleaned,
length-capped and substituted as plain data — never with str.format, so braces in a
post can't break or hijack the template.
"""

import re
import unicodedata
from pathlib import Path

# Placeholder default (UGC-style). The owner will supply the real template later.
DEFAULT_TEMPLATE = (
    "A short, authentic UGC-style vertical video, shot handheld on a phone by a real "
    "creator talking to camera in natural light, casual and energetic, reacting to and "
    "explaining this post in simple words: {post_text}. Natural lighting, slight camera "
    "shake, no logos, no watermarks, no on-screen text, no real public figures."
)

_PLACEHOLDER_RE = re.compile(r"\{(post_text|request_text|parent_author)\}")


def clean_text(text: str | None, max_chars: int) -> str:
    """Strip control chars and URLs-noise, collapse whitespace, cap length."""
    if not text:
        return ""
    text = "".join(
        ch for ch in text if ch in "\n\t " or unicodedata.category(ch)[0] != "C"
    )
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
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
    max_chars: int = 500,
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
