from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    x_consumer_key: str
    x_consumer_secret: str
    x_bearer_token: str
    x_access_token: str
    x_access_token_secret: str

    anthropic_api_key: str
    anthropic_model: str = "claude-sonnet-5-5"

    poll_interval_seconds: int = 10
    max_replies_per_day: int = 200
    max_replies_per_author_per_day: int = 5
    require_verified_author: bool = True
    require_us_author: bool = False
    enable_web_search: bool = True
    web_search_max_uses: int = 3
    db_path: str = "./data/bot.db"

    # Video mode
    bot_mode: Literal["text", "video"] = "text"
    openrouter_api_key: str | None = None
    video_model: str = "meta/muse-video-2"
    video_duration_seconds: int = 5
    video_aspect_ratio: str | None = None
    video_resolution: str | None = None
    video_prompt_template: str | None = None
    video_prompt_file: str | None = None
    video_max_post_chars: int = 0  # 0 = never truncate
    max_videos_per_author: int = 1  # 0 = unlimited
    video_author_limit_window: Literal["day", "lifetime"] = "day"
    max_videos_per_day: int = 25  # 0 = unlimited
    max_concurrent_videos: int = 10
    video_job_timeout_seconds: int = 900
    video_worker_threads: int = 8
    video_x_concurrency: int = 4
    video_queue_max_age_seconds: int = 21600
    video_poll_interval_seconds: float = 3.0  # seconds between status checks of one render
    video_enhance: bool = True  # rewrite the user's text into a richer video prompt (fast model)
    video_enhancer_model: str = "google/gemini-2.5-flash-lite"  # any OpenRouter chat model id
    video_enhancer_timeout_seconds: float = 4.0  # on timeout the original text is used
    video_enhancer_max_input_chars: int = 600  # longer texts are sent as written; 0 = enhance any length
    video_enhancer_prompt_file: str | None = None  # optional file replacing the built-in instructions
    video_replies_per_15min: int = 80  # X allows ~100 posts/15min per account; 0 = no pacing
    dry_run: bool = False
    video_tmp_dir: str = "./data/videos"

    @model_validator(mode="after")
    def _check_video_mode(self) -> "Settings":
        if self.bot_mode == "video":
            if not (self.openrouter_api_key or "").strip():
                raise ValueError("BOT_MODE=video requires OPENROUTER_API_KEY to be set")
            if not self.require_verified_author:
                raise ValueError(
                    "BOT_MODE=video requires REQUIRE_VERIFIED_AUTHOR=true "
                    "(video generation costs money; only verified authors allowed)"
                )
        return self


settings = Settings()
