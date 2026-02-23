import time
from db_queue import get_conn, claim_next_product, mark_step_success, mark_failed

def main():
    conn = get_conn()

    while True:
        job = claim_next_product(conn, status="NEW", lock_timeout_minutes=30)

        if not job:
            print("No NEW jobs. Sleeping 5s...")
            time.sleep(5)
            continue

        pid = job["id"]
        print("Claimed:", pid, job["kolodata_product_id"])

        try:
            # --- Replace this block with real work ---
            # For now, fake a "reference image uploaded" step
            fake_ref_url = "https://r2.fake-url.com/reference.jpg"

            mark_step_success(
                conn,
                pid,
                next_status="REF_UPLOADED",
                reference_image_url=fake_ref_url,
            )
            print("Updated to REF_UPLOADED:", pid)

        except Exception as e:
            mark_failed(conn, pid, f"worker_error: {e}")
            print("FAILED:", pid, e)

if __name__ == "__main__":
    main()