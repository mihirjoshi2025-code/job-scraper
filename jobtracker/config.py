"""Configuration loader for jobtracker.

Loads secrets from .env and user preferences from config.yaml.
Call load_config() once at startup and pass the result around — never
re-read files mid-run.
"""

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

_DEFAULT_DB_PATH = "./jobtracker.db"


def load_config(
    env_path: str | Path = ".env",
    config_path: str | Path = "config.yaml",
) -> dict[str, Any]:
    """Load and merge .env secrets and config.yaml preferences.

    Missing files are tolerated: .env not found → env vars from shell;
    config.yaml not found → all defaults.
    """
    load_dotenv(dotenv_path=str(env_path), override=False)

    cfg: dict[str, Any] = {}
    config_file = Path(config_path)
    if config_file.exists():
        with config_file.open() as f:
            cfg = yaml.safe_load(f) or {}

    cfg["secrets"] = {
        "anthropic_api_key": os.getenv("ANTHROPIC_API_KEY", ""),
        "gmail_sender": os.getenv("GMAIL_SENDER_ADDRESS", ""),
        "gmail_password": os.getenv("GMAIL_APP_PASSWORD", ""),
        "gmail_recipient": os.getenv("GMAIL_RECIPIENT_ADDRESS", ""),
        "linkedin_email": os.getenv("LINKEDIN_EMAIL", ""),
        "linkedin_password": os.getenv("LINKEDIN_PASSWORD", ""),
    }
    cfg["db_path"] = os.getenv("DB_PATH", _DEFAULT_DB_PATH)

    return cfg


def get_db_path(config: dict[str, Any]) -> str:
    """Return the resolved SQLite database path from the loaded config."""
    return str(config.get("db_path", _DEFAULT_DB_PATH))
