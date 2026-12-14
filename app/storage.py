"""Receipt and vote-option photo files in S3 (Supabase Storage, S3 protocol). Same S3_* env vars as badminton-rank.

The bucket is private: the app proxies reads (GET .../expenses/{id}/receipt, .../options/{id}/photo) so only
people in the trip see them. Without S3_BUCKET uploads are off and the UI hides the attach/photo buttons.
"""

import logging
import os

log = logging.getLogger(__name__)
_client = None


def enabled() -> bool:
    return bool(os.environ.get("S3_BUCKET") and os.environ.get("S3_ENDPOINT_URL"))


def _s3():
    global _client
    if _client is None:
        import boto3
        from botocore.client import Config

        _client = boto3.client(
            "s3",
            endpoint_url=os.environ["S3_ENDPOINT_URL"],
            aws_access_key_id=os.environ["S3_ACCESS_KEY"],
            aws_secret_access_key=os.environ["S3_SECRET_KEY"],
            region_name=os.environ.get("S3_REGION", "ap-southeast-1"),
            # short timeouts: photos are on the vote page, a hung S3 must not tie up the app's threads
            config=Config(signature_version="s3v4", connect_timeout=3, read_timeout=10,
                          retries={"max_attempts": 2}),
        )
    return _client


def put(key: str, data: bytes, mime: str) -> None:
    _s3().put_object(Bucket=os.environ["S3_BUCKET"], Key=key, Body=data, ContentType=mime)


def get(key: str) -> bytes | None:
    """The file, or None if it isn't in the bucket."""
    try:
        return _s3().get_object(Bucket=os.environ["S3_BUCKET"], Key=key)["Body"].read()
    except _s3().exceptions.NoSuchKey:
        return None


def delete(keys: list[str]) -> None:
    """Best effort: a leftover file is harmless, a failed request must not undo the DB change."""
    keys = [k for k in keys if k]
    if not keys or not enabled():
        return
    # one by one: Supabase's S3 endpoint rejects DeleteObjects ("must have required property 'Body'")
    for k in keys:
        try:
            _s3().delete_object(Bucket=os.environ["S3_BUCKET"], Key=k)
        except Exception:
            log.exception("S3 delete failed for %s", k)
