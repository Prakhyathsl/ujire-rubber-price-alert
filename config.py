"""Configuration settings for the Ujire Rubber Price Monitor."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

TARGET_URL = "https://thecanarapost.com/todays-rubber-price-ujire/"
PINGWA_API_BASE_URL = "https://pingwa.dev"
PINGWA_NOTIFY_URL = f"{PINGWA_API_BASE_URL}/v1/notify"
PINGWA_ME_URL = f"{PINGWA_API_BASE_URL}/v1/me"
PINGWA_MAX_TEXT_LENGTH = 1024

RUBBER_GRADES: tuple[str, ...] = ("1X", "4", "5", "Lot", "S-I", "S-II")

MAX_MONTHLY_LIMIT = 30
DEFAULT_MONTHLY_LIMIT = 30
DEFAULT_REQUEST_TIMEOUT = 20

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_STATE_FILE = BASE_DIR / "data" / "state.json"
DEFAULT_HISTORY_FILE = BASE_DIR / "data" / "history.json"

DEFAULT_USER_AGENT = (
    "UjireRubberPriceMonitor/1.0 (+https://github.com/ujire-rubber-alert)"
)

logger = logging.getLogger(__name__)


def _parse_positive_int(
    raw_value: str | None,
    default: int,
    *,
    max_value: int | None = None,
    min_value: int = 1,
    name: str = "value",
) -> int:
    """Parse an integer environment variable with safe bounds."""
    if raw_value is None or not raw_value.strip():
        return default
    try:
        parsed = int(raw_value.strip())
    except ValueError:
        logger.warning("Invalid integer for %s; using default %d.", name, default)
        return default

    if parsed < min_value:
        logger.warning(
            "%s=%d is below minimum %d; clamping to %d.",
            name,
            parsed,
            min_value,
            min_value,
        )
        return min_value

    if max_value is not None and parsed > max_value:
        logger.warning(
            "%s=%d exceeds cap %d; clamping to %d.",
            name,
            parsed,
            max_value,
            max_value,
        )
        return max_value

    return parsed


@dataclass(frozen=True)
class Settings:
    """Runtime settings loaded from environment variables."""

    target_url: str = TARGET_URL
    pingwa_notify_url: str = PINGWA_NOTIFY_URL
    pingwa_me_url: str = PINGWA_ME_URL
    pingwa_api_key: str = ""
    monthly_limit: int = DEFAULT_MONTHLY_LIMIT
    request_timeout: int = DEFAULT_REQUEST_TIMEOUT
    user_agent: str = DEFAULT_USER_AGENT
    state_file: Path = DEFAULT_STATE_FILE
    history_file: Path = DEFAULT_HISTORY_FILE

    @classmethod
    def from_env(
        cls,
        *,
        state_file: Path | None = None,
        history_file: Path | None = None,
    ) -> "Settings":
        """Build Settings from environment variables."""
        api_key = os.environ.get("PINGWA_API_KEY", "").strip()
        monthly_limit = _parse_positive_int(
            os.environ.get("MONTHLY_NOTIFICATION_LIMIT"),
            DEFAULT_MONTHLY_LIMIT,
            min_value=1,
            max_value=MAX_MONTHLY_LIMIT,
            name="MONTHLY_NOTIFICATION_LIMIT",
        )
        timeout = _parse_positive_int(
            os.environ.get("REQUEST_TIMEOUT_SECONDS"),
            DEFAULT_REQUEST_TIMEOUT,
            min_value=5,
            max_value=60,
            name="REQUEST_TIMEOUT_SECONDS",
        )
        env_state = os.environ.get("STATE_FILE", "").strip()
        env_history = os.environ.get("HISTORY_FILE", "").strip()
        resolved_state = state_file or (Path(env_state) if env_state else DEFAULT_STATE_FILE)
        resolved_history = history_file or (
            Path(env_history) if env_history else DEFAULT_HISTORY_FILE
        )
        return cls(
            target_url=os.environ.get("TARGET_URL", TARGET_URL).strip() or TARGET_URL,
            pingwa_notify_url=PINGWA_NOTIFY_URL,
            pingwa_me_url=PINGWA_ME_URL,
            pingwa_api_key=api_key,
            monthly_limit=monthly_limit,
            request_timeout=timeout,
            user_agent=os.environ.get("USER_AGENT", DEFAULT_USER_AGENT).strip()
            or DEFAULT_USER_AGENT,
            state_file=resolved_state,
            history_file=resolved_history,
        )
