import os
import boto3


def _client():
    R2_ACCESS_KEY = os.getenv("R2_ACCESS_KEY")
    R2_SECRET_KEY = os.getenv("R2_SECRET_KEY")
    R2_ENDPOINT = os.getenv("R2_ENDPOINT")
    R2_BUCKET = os.getenv("R2_BUCKET")
    R2_PUBLIC_BASE = os.getenv("R2_PUBLIC_BASE")

    for k, v in {
        "R2_ACCESS_KEY": R2_ACCESS_KEY,
        "R2_SECRET_KEY": R2_SECRET_KEY,
        "R2_ENDPOINT": R2_ENDPOINT,
        "R2_BUCKET": R2_BUCKET,
        "R2_PUBLIC_BASE": R2_PUBLIC_BASE,
    }.items():
        if not v:
            raise RuntimeError(f"Missing {k} in environment")

    return boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY,
        aws_secret_access_key=R2_SECRET_KEY,
        region_name="auto",
    )


def r2_upload_bytes(*, key: str, data: bytes, content_type: str) -> str:
    R2_PUBLIC_BASE = os.getenv("R2_PUBLIC_BASE")
    R2_BUCKET = os.getenv("R2_BUCKET")

    s3 = _client()
    s3.put_object(
        Bucket=R2_BUCKET,
        Key=key,
        Body=data,
        ContentType=content_type,
    )

    return f"{R2_PUBLIC_BASE.rstrip('/')}/{key}"