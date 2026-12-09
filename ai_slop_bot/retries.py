"""Retry buttons for failed generations: one short-lived DynamoDB item per failure.

When a generation request fails, the bot stores what the user asked for and
posts the error with a Retry button whose value is the item's id. Dispatch reads
the item inside Slack's 3-second trigger window and reopens the form with the
request filled in, so the user can edit it and send it again. Dispatch also
packages this module, so it depends only on the standard library and boto3.
"""

import json
import os
import time
import uuid

import boto3
from botocore.config import Config


TTL_SECONDS = 24 * 60 * 60
# Fields of a queued request that describe what the user asked for; delivery
# details such as response_url come fresh from the Retry click instead.
REQUEST_FIELDS = ("source", "prompt", "generation", "reference_images", "source_video", "conversation_id")
# Dispatch reads inside Slack's 3-second trigger window; fail fast.
_DYNAMODB_CONFIG = Config(connect_timeout=1, read_timeout=1, retries={"max_attempts": 2})


def is_enabled():
    """Errors carry no Retry button until the table is configured."""
    return bool(os.environ.get("RETRIES_TABLE_NAME"))


def _table():
    return boto3.resource("dynamodb", config=_DYNAMODB_CONFIG).Table(os.environ["RETRIES_TABLE_NAME"])


def save(message: dict) -> str:
    """Store a failed request for the user who sent it; return the Retry button's value."""
    retry_id = uuid.uuid4().hex
    request = {key: message[key] for key in REQUEST_FIELDS if message.get(key) is not None}
    _table().put_item(Item={
        "retry_id": retry_id,
        "user": message.get("user", ""),
        # A JSON string keeps numbers as ints; DynamoDB would return Decimals.
        "request": json.dumps(request),
        "expires_at": int(time.time()) + TTL_SECONDS,
    })
    return retry_id


def load(retry_id: str, user: str) -> dict | None:
    """Return the user's stored request, or None when it expired or belongs to someone else."""
    if not is_enabled() or not retry_id:
        return None
    try:
        item = _table().get_item(Key={"retry_id": retry_id}).get("Item")
    except Exception as exc:
        raise RuntimeError("Could not load your last request.") from exc
    # DynamoDB removes expired items lazily, so check the expiry here too.
    if not item or item.get("user") != user or int(item.get("expires_at", 0)) < time.time():
        return None
    return json.loads(item["request"])
