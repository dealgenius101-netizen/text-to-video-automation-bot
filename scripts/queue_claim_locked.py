import os
import socket
import psycopg2
from dotenv import load_dotenv
from pathlib import Path

load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL missing")

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

def claim_next_product(conn, status: str = "NEW", lock_timeout_minutes: int = 30):
    """
    Claims 1 job in a safe way for concurrent workers.
    - Uses FOR UPDATE SKIP LOCKED to avoid double-claim.
    - Writes locked_at/locked_by for observability.
    - Reclaims stale locks older than lock_timeout_minutes.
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
                    p.id, p.kolodata_product_id, p.name, p.product_url, p.source_image_urls, p.status, p.locked_at, p.locked_by;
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
                "status": row[5],
                "locked_at": str(row[6]),
                "locked_by": row[7],
            }

def release_lock(conn, product_id: str):
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                update public.products
                set locked_at = null,
                    locked_by = null
                where id = %s;
                """,
                (product_id,),
            )

if __name__ == "__main__":
    conn = psycopg2.connect(DATABASE_URL, connect_timeout=10, sslmode="require")
    job = claim_next_product(conn, status="NEW")
    if not job:
        print("No NEW jobs.")
    else:
        print("Claimed job:", job["id"], job["kolodata_product_id"], "locked_by:", job["locked_by"])
        # If you want, release lock immediately for testing:
        # release_lock(conn, job["id"])
    conn.close()