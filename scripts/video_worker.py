import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import os
import time
import socket
import requests
import psycopg2
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv

from app.higgsfield import create_video, poll_request, HiggsfieldError
from app.r2 import r2_upload_bytes


# load .env from project root
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL missing in .env")

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

IN_STATUS = "HERO_DONE"
OUT_STATUS = "READY_REVIEW"
FAIL_STATUS = "FAILED"

MAX_CONCURRENT = 2
VIDEO_DURATION = int(os.getenv("VIDEO_DURATION", "10"))  # 5 or 10


def get_db_conn():
    return psycopg2.connect(DATABASE_URL, connect_timeout=30, sslmode="require")


def claim_jobs(conn, limit: int):
    """
    Claim up to 'limit' rows in HERO_DONE, using SKIP LOCKED and your lock columns.
    Requires products.locked_at and products.locked_by to exist.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            update public.products
            set locked_at = now(),
                locked_by = %s
            where id in (
                select id
                from public.products
                where status = %s
                  and (locked_at is null or locked_at < now() - interval '30 minutes')
                order by created_at asc
                for update skip locked
                limit %s
            )
            returning id, kolodata_product_id, name, hero_image_url;
            """,
            (WORKER_ID, IN_STATUS, limit),
        )
        return cur.fetchall()


def set_failed(conn, product_id, err: str):
    with conn.cursor() as cur:
        cur.execute(
            """
            update public.products
            set status=%s,
                error=%s,
                locked_at=null,
                locked_by=null
            where id=%s;
            """,
            (FAIL_STATUS, err[:2000], product_id),
        )
    conn.commit()


def set_ready_review(conn, product_id, video_url: str):
    with conn.cursor() as cur:
        cur.execute(
            """
            update public.products
            set video_url=%s,
                status=%s,
                error=null,
                locked_at=null,
                locked_by=null
            where id=%s;
            """,
            (video_url, OUT_STATUS, product_id),
        )
    conn.commit()


def build_video_prompt(product_name: str | None, duration: int) -> str:
    """
    Higgsfield Kling 2.6 prompt.
    ONLY dynamic element: interaction second based on duration.
    """

    if duration == 10:
        interaction_second = "8"
    elif duration == 5:
        interaction_second = "3"
    else:
        raise ValueError("duration must be 5 or 10")

    return (
        "A realistic handheld POV video inside a retail store. "
        "The camera slowly walks forward towards the product display while casually recording on a phone. "
        "Natural walking motion with slight shake and subtle motion blur. "
        f"At the {interaction_second} second mark as the camera approaches the product display, "
        "a female in a trendy outfit comes in frame and reaches out close to the END of the video "
        "and touches the product. "
        "Overhead retail lighting, authentic store atmosphere, shallow depth of field, cinematic but realistic, TikTok BOF style. "
        "No on-screen text. No extra branding. "
        "Keep the writing on the product clear as the camera approaches. "
        "Don't move or change the product location. "
        "Don't zoom in too much on the product. Max 1.5x zoom from the starting frame. "
        "Make the video clarity that of an iPhone 15. "
        "Make the video look hand recorded. "
        "Make the movement non-continuous."
    )
def download_video_bytes(url: str) -> bytes:
    r = requests.get(url, timeout=300)
    r.raise_for_status()
    return r.content


def process_one(row):
    """
    Runs on a worker thread.
    Returns (product_id, public_r2_video_url)
    """
    product_id, kolodata_id, name, hero_url = row
    if not hero_url:
        raise RuntimeError("Missing hero_image_url")

    prompt = build_video_prompt(name, VIDEO_DURATION)

    # Higgsfield settings (env-configurable)
    aspect_ratio = os.getenv("VIDEO_ASPECT_RATIO", "9:16")  # 16:9 | 9:16 | 1:1
    cfg_scale = float(os.getenv("VIDEO_CFG_SCALE", "0.5"))  # 0..1
    sound = os.getenv("VIDEO_SOUND", "off")                 # on | off
    negative_prompt = os.getenv("VIDEO_NEGATIVE_PROMPT", "")

    request_id = create_video(
        image_url=hero_url,
        prompt=prompt,
        duration=VIDEO_DURATION,
        aspect_ratio=aspect_ratio,
        cfg_scale=cfg_scale,
        negative_prompt=negative_prompt,
        sound=sound,
    )
    print(f"⏳ Created Higgsfield request: {request_id} for product {product_id}")

    result_url = poll_request(request_id, timeout_s=1200, poll_every_s=5)
    print(f"✅ Higgsfield completed: {request_id} -> {result_url}")

    video_bytes = download_video_bytes(result_url)

    key = f"products/{kolodata_id}/{product_id}.mp4"
    public_url = r2_upload_bytes(key=key, data=video_bytes, content_type="video/mp4")
    return product_id, public_url

def main():
    print(f"✅ VIDEO worker started: {WORKER_ID} (concurrency={MAX_CONCURRENT}, duration={VIDEO_DURATION}s)")

    while True:
        conn = get_db_conn()
        conn.autocommit = False

        jobs = claim_jobs(conn, limit=MAX_CONCURRENT)
        conn.commit()

        if not jobs:
            conn.close()
            print("No HERO_DONE jobs. Sleeping 5s...")
            time.sleep(5)
            continue

        # Process up to 2 concurrently
        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as pool:
            futures = {pool.submit(process_one, row): row for row in jobs}

            for fut in as_completed(futures):
                row = futures[fut]
                product_id = row[0]
                try:
                    pid, video_url = fut.result()
                    set_ready_review(conn, pid, video_url)
                    print(f"✅ READY_REVIEW: {pid} {video_url}")
                except Exception as e:
                    set_failed(conn, product_id, f"video_failed: {type(e).__name__}: {e}")

        conn.close()


if __name__ == "__main__":
    main()