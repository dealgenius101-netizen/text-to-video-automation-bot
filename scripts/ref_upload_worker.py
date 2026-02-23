import os
import time
import mimetypes
from urllib.parse import urlparse

import requests
import boto3
import psycopg2
from dotenv import load_dotenv
from pathlib import Path

# ---- load env from project root ----
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

DATABASE_URL = os.getenv("DATABASE_URL")
R2_ACCESS_KEY = os.getenv("R2_ACCESS_KEY")
R2_SECRET_KEY = os.getenv("R2_SECRET_KEY")
R2_ENDPOINT = os.getenv("R2_ENDPOINT")
R2_BUCKET = os.getenv("R2_BUCKET")
R2_PUBLIC_BASE = os.getenv("R2_PUBLIC_BASE")

for k, v in {
    "DATABASE_URL": DATABASE_URL,
    "R2_ACCESS_KEY": R2_ACCESS_KEY,
    "R2_SECRET_KEY": R2_SECRET_KEY,
    "R2_ENDPOINT": R2_ENDPOINT,
    "R2_BUCKET": R2_BUCKET,
    "R2_PUBLIC_BASE": R2_PUBLIC_BASE,
}.items():
    if not v:
        raise RuntimeError(f"Missing {k} in .env")

WORKER_ID = f"{os.getenv('COMPUTERNAME','worker')}:{os.getpid()}"

def get_db_conn():
    return psycopg2.connect(DATABASE_URL, connect_timeout=10, sslmode="require")

def get_r2_client():
    return boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY,
        aws_secret_access_key=R2_SECRET_KEY,
        region_name="auto",
    )

def claim_next_product(conn, status: str = "NEW", lock_timeout_minutes: int = 30):
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                with candidate as (
                    select id
                    from public.products
                    where status = %s
                      and (
                        locked_at is null
                        or locked_at < now() - (%s || ' minutes')::interval
                      )
                    order by created_at asc
                    for update skip locked
                    limit 1
                )
                update public.products p
                set locked_at = now(),
                    locked_by = %s
                from candidate
                where p.id = candidate.id
                returning
                    p.id, p.kolodata_product_id, p.source_image_urls, p.status;
                """,
                (status, lock_timeout_minutes, WORKER_ID),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "id": str(row[0]),
                "kolodata_product_id": row[1],
                "source_image_urls": row[2],
                "status": row[3],
            }

def mark_step_success(conn, product_id: str, *, reference_image_url: str):
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                update public.products
                set reference_image_url = %s,
                    status = 'REF_UPLOADED',
                    error = null,
                    locked_at = null,
                    locked_by = null
                where id = %s;
                """,
                (reference_image_url, product_id),
            )

def mark_failed(conn, product_id: str, error: str):
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                update public.products
                set status = 'FAILED',
                    error = %s,
                    locked_at = null,
                    locked_by = null
                where id = %s;
                """,
                (error[:1000], product_id),
            )

def pick_best_source_image(source_image_urls):
    """
    Best simple rule: take the first image.
    Later you can score by resolution / filetype / aspect ratio.
    """
    if not source_image_urls:
        return None
    # source_image_urls is jsonb; psycopg2 often returns it as Python list already.
    # If it comes back as a string, you can json.loads it, but usually it's already a list.
    return source_image_urls[0]

def download_image(url: str) -> tuple[bytes, str]:
    headers = {"User-Agent": "content-pipeline/1.0"}
    r = requests.get(url, headers=headers, timeout=30)
    r.raise_for_status()

    content_type = r.headers.get("Content-Type", "").split(";")[0].strip()
    data = r.content

    # Fallback content-type detection if server doesn't send it correctly
    if not content_type:
        path = urlparse(url).path
        guessed, _ = mimetypes.guess_type(path)
        content_type = guessed or "application/octet-stream"

    return data, content_type

def upload_to_r2(r2, key: str, data: bytes, content_type: str) -> str:
    r2.put_object(
        Bucket=R2_BUCKET,
        Key=key,
        Body=data,
        ContentType=content_type,
        # If you rely on R2_PUBLIC_BASE (public bucket / public domain), no ACL needed.
        # Cloudflare R2 generally ignores ACLs anyway.
    )
    return f"{R2_PUBLIC_BASE.rstrip('/')}/{key}"

def main():
    conn = get_db_conn()
    r2 = get_r2_client()

    print("✅ REF worker started:", WORKER_ID)

    while True:
        job = claim_next_product(conn, status="NEW", lock_timeout_minutes=30)

        if not job:
            print("No NEW jobs. Sleeping 5s...")
            time.sleep(5)
            continue

        pid = job["id"]
        try:
            src = pick_best_source_image(job["source_image_urls"])
            if not src:
                raise RuntimeError("no_source_images")

            print(f"Downloading source image for {pid}:", src)
            data, content_type = download_image(src)

            # Build a stable key. Keep extension if possible.
            path = urlparse(src).path
            ext = os.path.splitext(path)[1].lower()
            if ext not in [".jpg", ".jpeg", ".png", ".webp"]:
                # fallback extension based on content type
                ext = {
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/webp": ".webp",
                }.get(content_type, ".img")

            key = f"refs/{job['kolodata_product_id']}/{pid}{ext}"

            print(f"Uploading to R2 key={key} content_type={content_type} bytes={len(data)}")
            public_url = upload_to_r2(r2, key, data, content_type)

            mark_step_success(conn, pid, reference_image_url=public_url)
            print("✅ Updated REF_UPLOADED:", pid, public_url)

        except Exception as e:
            err = f"ref_upload_failed: {type(e).__name__}: {e}"
            mark_failed(conn, pid, err)
            print("❌ FAILED:", pid, err)

if __name__ == "__main__":
    main()