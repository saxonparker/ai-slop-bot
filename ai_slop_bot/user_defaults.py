"""Per-user generation defaults, shared by dispatch and the bot.

Every generation setting resolves in one order: an option chosen in the request,
then the user's saved default, then the service default. Dispatch prefills the
generation form with saved defaults; the bot fills options a command left unset
(see parsing.apply_defaults). Dispatch also packages this module, so it depends
only on the standard library and boto3.
"""

import os
from datetime import datetime, timezone

import boto3
from botocore.config import Config


# Saved setting -> accepted values. Backends list the service fallback first.
OPTIONS = {
    "text_backend": ("openai", "grok", "anthropic", "gemini"),
    "text_search": ("auto", "required", "off"),
    "image_backend": ("grok", "gemini", "openai"),
    "gif_duration": tuple(str(seconds) for seconds in range(1, 7)),
    "video_backend": ("grok", "gemini"),
    "grok_video_duration": tuple(str(seconds) for seconds in range(1, 16)),
    "gemini_video_duration": ("4", "6", "8"),
    "video_resolution": ("480p", "720p", "1080p"),
}
# Dispatch reads defaults inside Slack's 3-second trigger window; fail fast.
_DYNAMODB_CONFIG = Config(connect_timeout=1, read_timeout=1, retries={"max_attempts": 2})


def is_enabled():
    """Keep existing deployments functional until the table is configured."""
    return bool(os.environ.get("USER_DEFAULTS_TABLE_NAME"))


def _table():
    return boto3.resource("dynamodb", config=_DYNAMODB_CONFIG).Table(os.environ["USER_DEFAULTS_TABLE_NAME"])


def clean(values: dict | None) -> dict:
    """Keep supported settings only, so a retired provider or bad value is ignored."""
    return {key: str(value) for key, value in (values or {}).items()
            if key in OPTIONS and str(value) in OPTIONS[key]}


def load(user: str) -> dict:
    """Return the user's saved defaults, or {} when none are saved or the table is unset."""
    if not is_enabled() or not user:
        return {}
    try:
        item = _table().get_item(Key={"user": user}, ConsistentRead=True).get("Item") or {}
    except Exception as exc:
        # Guessing would bill at the wrong provider, length, or resolution.
        raise RuntimeError("Could not load your saved defaults. Please try again shortly.") from exc
    return clean(item.get("defaults"))


def save(user: str, values: dict):
    """Replace the user's saved defaults; omitted settings fall back to the service."""
    _table().put_item(Item={
        "user": user,
        "defaults": clean(values),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })


def service_default(key: str) -> str:
    """The deployment's value for a setting that neither the request nor the user chose."""
    choices = OPTIONS[key]
    if key == "text_search":
        return "auto"
    if key == "gif_duration":
        return "4"
    if key == "video_resolution":
        value = os.environ.get("VIDEO_RESOLUTION", "").strip().lower()
        value = value if value.endswith("p") else f"{value}p"
        return value if value in choices else "1080p"
    if key.endswith("_video_duration"):
        fallback = 8 if key.startswith("gemini") else 10
        requested = int(os.environ.get("VIDEO_DURATION") or fallback)
        return str(min((int(value) for value in choices), key=lambda seconds: abs(seconds - requested)))
    value = os.environ.get(f"{key.removesuffix('_backend').upper()}_BACKEND", "")
    return value if value in choices else choices[0]


def resolve(key: str, saved: dict) -> str:
    """The user's saved default for a setting, else the service default."""
    return saved.get(key) or service_default(key)
