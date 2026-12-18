"""Smoke test: upload an MP4 to X and reply to a tweet with it.

WARNING: this posts a REAL reply from the bot account using the credentials in .env.
Use a test tweet. Nothing is generated automatically; you supply the video.

Usage:
    python scripts/smoke_x_upload.py --video path.mp4 --reply-to <tweet_id> [--text "..."]
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Upload an MP4 to X (v2 chunked) and post it as a REAL reply to a tweet."
    )
    ap.add_argument("--video", required=True, type=Path, help="path to an MP4 file")
    ap.add_argument("--reply-to", required=True, help="tweet id to reply to")
    ap.add_argument("--text", default="Smoke test video", help="reply text")
    args = ap.parse_args()
    if not args.video.is_file():
        print(f"video not found: {args.video}", file=sys.stderr)
        return 2

    from app.x_client import XClient, XMediaError  # loads .env via settings

    x = XClient()
    try:
        media_id = x.upload_video(args.video)
        print(f"uploaded media_id={media_id}")
        rid = x.reply_with_media(args.reply_to, args.text, media_id)
    except XMediaError as e:
        print(f"X error (retryable={e.retryable}, status={e.status}): {e}", file=sys.stderr)
        return 1
    print(f"reply tweet id: {rid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
