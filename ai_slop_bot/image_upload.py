"""S3/CloudFront upload with Pillow compression."""

import io
import json
import random
import string
import urllib.parse

import boto3
from PIL import Image

import video_thumbnails

BUCKET = "dallepics"
DEFAULT_PREFIX = "dalle"
SOURCE_VIDEO_PREFIX = "source-videos"
MANIFEST_KEY = "dalle/manifest.json"
CONTENT_TYPES = {
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "mp4": "video/mp4",
    "mov": "video/quicktime",
    "webm": "video/webm",
}


def _update_manifest(s3_client, key: str, user: str, channel: str, model: str):
    """Read the manifest, add an entry, and write it back."""
    try:
        resp = s3_client.get_object(Bucket=BUCKET, Key=MANIFEST_KEY)
        manifest = json.loads(resp["Body"].read())
    except s3_client.exceptions.NoSuchKey:
        manifest = {}
    except Exception as exc:  # pylint: disable=broad-except
        print(f"MANIFEST READ ERROR: {exc}")
        manifest = {}

    manifest[key] = {"user": user, "channel": channel, "model": model}

    s3_client.put_object(
        Bucket=BUCKET, Key=MANIFEST_KEY,
        Body=json.dumps(manifest),
        ContentType="application/json",
    )


def upload_to_s3(
    prompt: str,
    file_bytes: bytes,
    extension: str = "jpeg",
    user: str = "",
    channel: str = "",
    model: str = "",
    s3_prefix: str = DEFAULT_PREFIX,
    add_to_manifest: bool = True,
) -> str:
    """Compress (if image) and upload to S3, returning the CloudFront URL."""
    s3_client = boto3.client("s3")
    extension = extension.lower().lstrip(".")
    prefix = s3_prefix.strip("/")
    if not prefix:
        raise ValueError("S3 prefix must not be empty.")

    if extension == "jpeg":
        image = Image.open(io.BytesIO(file_bytes))
        compressed = io.BytesIO()
        image.save(compressed, "JPEG", optimize=True, quality=50)
        compressed.seek(0)
        content_type = CONTENT_TYPES[extension]
    else:
        compressed = io.BytesIO(file_bytes)
        content_type = CONTENT_TYPES.get(extension, f"application/{extension}")

    rand_tag = "".join(random.choices(string.ascii_uppercase + string.digits, k=10))
    slug = prompt[:512].replace(" ", "_")
    final_file = f'{slug}_{rand_tag}.{extension}'
    s3_key = f"{prefix}/{final_file}"
    encoded = urllib.parse.quote(final_file)
    print(f"Final file {final_file}, Encoded url: {encoded}")

    metadata = {}
    if user:
        metadata["user"] = user
    if channel:
        metadata["channel"] = channel

    s3_client.upload_fileobj(compressed, BUCKET, s3_key,
                             ExtraArgs={"ContentType": content_type,
                                        "Metadata": metadata})

    if prefix == DEFAULT_PREFIX and extension in ("mp4", "mov", "webm"):
        video_thumbnails.try_upload_thumbnail(s3_client, s3_key, file_bytes)

    if add_to_manifest and (user or channel or model):
        try:
            _update_manifest(s3_client, s3_key, user, channel, model)
        except Exception as exc:  # pylint: disable=broad-except
            print(f"MANIFEST WRITE ERROR: {exc}")

    uploaded_url = f"https://d2jagmvo7k5q5j.cloudfront.net/{prefix}/{encoded}"
    return uploaded_url
