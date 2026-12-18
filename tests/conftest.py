import os

for _k in (
    "X_CONSUMER_KEY",
    "X_CONSUMER_SECRET",
    "X_BEARER_TOKEN",
    "X_ACCESS_TOKEN",
    "X_ACCESS_TOKEN_SECRET",
    "ANTHROPIC_API_KEY",
):
    os.environ.setdefault(_k, "test-dummy")
