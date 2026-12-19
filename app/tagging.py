"""Decide whether a tweet in the bot's mentions timeline actually tagged the bot.

X's mentions timeline also returns replies where the bot's handle was only auto-added to the
reply prefix (e.g. a comment under a post that tagged the bot). The v2 API has no flag for
"typed vs auto-added", so we infer it:

- If the bot is NOT part of the parent post (not its author, not mentioned in its text), a
  handle for the bot in the reply can only have been typed -> explicit tag.
- If the bot IS part of the parent post, X auto-adds it to the reply prefix, so it only
  counts if the bot's handle appears again in the body after the leading @handle run.
"""
import re


def _has(text: str, username: str) -> bool:
    return re.search(rf"(?<!\w)@{re.escape(username)}(?!\w)", text, re.I) is not None


def is_explicit_tag(text, parent_text, parent_author, bot_username) -> bool:
    if not bot_username or not _has(text or "", bot_username):
        return False
    bot_in_parent = (parent_author or "").lower() == bot_username.lower() or _has(
        parent_text or "", bot_username
    )
    if not bot_in_parent:
        return True
    # Auto-prefix lists the bot once; a second occurrence anywhere means the user typed it.
    pat = rf"(?<!\w)@{re.escape(bot_username)}(?!\w)"
    return len(re.findall(pat, text or "", re.I)) >= 2
