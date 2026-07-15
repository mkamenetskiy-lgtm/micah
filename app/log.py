"""Plain-text logging to data/edgewatch.log. No secrets, ever: any value
currently held by a secret env var is scrubbed before the line is written."""

import os
from pathlib import Path

from app.clock import utc_now_iso

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOG_PATH = REPO_ROOT / "data" / "edgewatch.log"

SECRET_ENV_VARS = ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
                   "REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET")

LEVELS = ("DEBUG", "INFO", "WARN", "ERROR")


def scrub(message: str) -> str:
    """Replace any secret env-var value that leaked into a message."""
    for var in SECRET_ENV_VARS:
        value = os.environ.get(var)
        if value and value in message:
            message = message.replace(value, f"***{var}***")
    return message


def log(message: str, level: str = "INFO", path: str | os.PathLike | None = None) -> str:
    """Append one line to the log file and return the line written."""
    if level not in LEVELS:
        raise ValueError(f"unknown log level {level!r}; use one of {LEVELS}")
    log_path = Path(path) if path else DEFAULT_LOG_PATH
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = f"{utc_now_iso()} {level:<5} {scrub(str(message))}"
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    return line
