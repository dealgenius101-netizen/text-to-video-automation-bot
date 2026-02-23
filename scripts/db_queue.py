import os
import socket
import psycopg2
from dotenv import load_dotenv
from pathlib import Path
from typing import Optional, Dict, Any

load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL missing from .env")

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

def get_conn():
    # Session pooler + SSL
    return psycopg2.connect(DATABASE_URL, connect_timeout=10, sslmode="require")

def claim_next_product(conn, status: str = "NEW", lock_timeout_minutes: int = 30) -> Optional[Dict[str, Any]]:
    """
    Claim 1 row safely for concurrent workers.
    Reclaims stale locks older than lock_timeout_minutes.
    """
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
                    p.id, p.kolodata_product_id, p.name, p.product_url,
                    p.source_image_urls, p.reference_image_url, p.hero_image_url,
                    p.video_url, p.caption, p.status, p.locked_at, p.locked_by;
                """,
                (status, lock_timeout_minutes, WORKER_ID),
            )
            row = cur.fetchone()
            if not row:
                return None

            return {
                "id": str(row[0]),
                "kolodata_product_id": row[1],
                "name": row[2],
                "product_url": row[3],
                "source_image_urls": row[4],
                "reference_image_url": row[5],
                "hero_image_url": row[6],
                "video_url": row[7],
                "caption": row[8],
                "status": row[9],
                "locked_at": str(row[10]),
                "locked_by": row[11],
            }

def mark_step_success(
    conn,
    product_id: str,
    *,
    next_status: str,
    reference_image_url: Optional[str] = None,
    hero_image_url: Optional[str] = None,
    video_url: Optional[str] = None,
    caption: Optional[str] = None,
    clear_error: bool = True,
):
    """
    Update fields + advance status + clear lock.
    """
    sets = ["status = %s", "locked_at = null", "locked_by = null"]
    params = [next_status]

    if reference_image_url is not None:
        sets.append("reference_image_url = %s")
        params.append(reference_image_url)

    if hero_image_url is not None:
        sets.append("hero_image_url = %s")
        params.append(hero_image_url)

    if video_url is not None:
        sets.append("video_url = %s")
        params.append(video_url)

    if caption is not None:
        sets.append("caption = %s")
        params.append(caption)

    if clear_error:
        sets.append("error = null")

    params.append(product_id)

    q = f"""
    update public.products
    set {", ".join(sets)}
    where id = %s;
    """

    with conn:
        with conn.cursor() as cur:
            cur.execute(q, tuple(params))

def mark_failed(conn, product_id: str, error: str):
    """
    Mark FAILED + store error + clear lock.
    """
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

def reset_stuck_locks(conn, minutes: int = 60) -> int:
    """
    Optional: clear locks that are older than `minutes`.
    Returns number of rows unlocked.
    """
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                update public.products
                set locked_at = null,
                    locked_by = null
                where locked_at is not null
                  and locked_at < now() - (%s || ' minutes')::interval
                returning id;
                """,
                (minutes,),
            )
            rows = cur.fetchall()
            return len(rows)