import sys
import re
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import os
import time
import socket
import base64
import requests
import psycopg2
from dotenv import load_dotenv
from PIL import Image
from io import BytesIO

from google import genai
from google.genai import types

from app.r2 import r2_upload_bytes

# -----------------------------
# ENV
# -----------------------------
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

DATABASE_URL = os.getenv("DATABASE_URL")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

# Nano Banana Pro (best quality / "Thinking")
# Docs: Nano Banana Pro = gemini-3-pro-image-preview
MODEL = os.getenv("HERO_MODEL", "gemini-3-pro-image-preview")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL missing")
if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY missing")

client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(
        timeout=240_000,  # milliseconds (4 minutes)
        retry_options=types.HttpRetryOptions(
            attempts=1,          # IMPORTANT: disable SDK retries (you already retry outside)
            initial_delay=1.0,
            exp_base=2,
            max_delay=10.0,
            jitter=1,
            http_status_codes=[408, 429, 500, 502, 503, 504],
        ),
    ),
)

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

IN_STATUS = "REF_UPLOADED"
OUT_STATUS = "HERO_DONE"
FAIL_STATUS = "FAILED"

# -----------------------------
# DB
# -----------------------------
def get_db_conn():
    return psycopg2.connect(DATABASE_URL, connect_timeout=30, sslmode="require")


def claim_jobs(limit=1):
    conn = get_db_conn()
    conn.autocommit = False
    try:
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
                returning id, kolodata_product_id, name, reference_image_url;
                """,
                (WORKER_ID, IN_STATUS, limit),
            )
            rows = cur.fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def set_failed(product_id, err):
    conn = get_db_conn()
    try:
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
                (FAIL_STATUS, str(err)[:2000], product_id),
            )
        conn.commit()
    finally:
        conn.close()


def set_hero_done(product_id, hero_url):
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                update public.products
                set hero_image_url=%s,
                    status=%s,
                    error=null,
                    locked_at=null,
                    locked_by=null
                where id=%s;
                """,
                (hero_url, OUT_STATUS, product_id),
            )
        conn.commit()
    finally:
        conn.close()


# -----------------------------
# IMAGE / ASPECT
# -----------------------------
def force_9_16(img: Image.Image) -> Image.Image:
    """
    Enforce 9:16 by center-cropping.
    If the image is wider than 9:16, crop width.
    If it's narrower, crop height.
    """
    target_ratio = 9 / 16
    w, h = img.size
    current_ratio = w / h

    if abs(current_ratio - target_ratio) < 0.01:
        return img

    if current_ratio > target_ratio:
        new_w = int(h * target_ratio)
        left = max((w - new_w) // 2, 0)
        return img.crop((left, 0, left + new_w, h))
    else:
        new_h = int(w / target_ratio)
        top = max((h - new_h) // 2, 0)
        return img.crop((0, top, w, top + new_h))


def extract_inline_image_bytes(response) -> tuple[bytes, str]:
    """
    Extract first inline image bytes + mime from google-genai response.
    Handles bytes or base64 string in inline_data.data.
    """
    parts = getattr(response, "parts", None) or []
    for part in parts:
        inline = getattr(part, "inline_data", None)
        if not inline:
            continue
        mime = getattr(inline, "mime_type", None) or "image/png"
        data = getattr(inline, "data", None)
        if data is None:
            continue
        if isinstance(data, (bytes, bytearray)):
            return bytes(data), mime
        if isinstance(data, str):
            return base64.b64decode(data), mime

    cands = getattr(response, "candidates", None) or []
    for cand in cands:
        content = getattr(cand, "content", None)
        if not content:
            continue
        for part in getattr(content, "parts", None) or []:
            inline = getattr(part, "inline_data", None)
            if not inline:
                continue
            mime = getattr(inline, "mime_type", None) or "image/png"
            data = getattr(inline, "data", None)
            if data is None:
                continue
            if isinstance(data, (bytes, bytearray)):
                return bytes(data), mime
            if isinstance(data, str):
                return base64.b64decode(data), mime

    raise RuntimeError("No inline image returned by model")


def download_image_bytes(url: str) -> bytes:
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    return r.content


# -----------------------------
# PROMPT
# -----------------------------
def infer_category(product_name: str) -> str:
    s = (product_name or "").lower()
    rules = [
        ("beauty_tools", r"\b(eyelash|curler|tweezers|brush|beauty blender|sponge|makeup|cosmetic|skincare|serum|cream|cleanser|lotion|mask|lip|mascara|foundation|concealer|palette)\b"),
        ("haircare", r"\b(shampoo|conditioner|hair|scalp|oil|styler|curl|straighten|blowout|dryer|flat iron|dr\. groot)\b"),
        ("supplements", r"\b(vitamin|supplement|omega|collagen|protein|creatine|magnesium|probiotic)\b"),
        ("kitchen", r"\b(kitchen|pan|pot|knife|cutting|blender|air fryer|coffee|kettle|toaster|mug)\b"),
        ("home_cleaning", r"\b(vacuum|mop|cleaner|detergent|laundry|disinfect|spray|soap)\b"),
        ("electronics", r"\b(headphones|earbuds|speaker|camera|tablet|laptop|monitor|charger|usb|hdmi|bluetooth)\b"),
        ("fitness", r"\b(dumbbell|yoga|resistance|protein shaker|treadmill|fitness|massage gun)\b"),
        ("pets", r"\b(dog|cat|pet|litter|treat|leash|collar)\b"),
        ("baby", r"\b(baby|diaper|wipes|formula|stroller|pacifier)\b"),
        ("apparel", r"\b(hoodie|shirt|jeans|dress|jacket|sneaker|shoe|bra|leggings)\b"),
    ]
    for cat, pattern in rules:
        if re.search(pattern, s):
            return cat
    return "general"


def category_scene_spec(category: str) -> dict:
    specs = {
        "beauty_tools": {
            "section": "beauty tools & cosmetics accessories aisle",
            "fixture": (
                "FULL-SIZE big-box retail gondola endcap (at least 5 feet tall) with an engineered metal frame, "
                "3–5 long shelves, and a large backlit header lightbox"
            ),
            "surroundings": (
                "many boxed beauty tools and accessories stocked in quantity on every shelf (dozens of units), "
                "with cosmetics aisles behind, slightly blurred"
            ),
            "composition": (
                "Wide retail photo from several feet away showing the entire endcap fixture top-to-bottom; "
                "endcap fills most of the frame; realistic perspective"
            ),
            "avoid": (
                "Do NOT create a tiny acrylic case, pedestal, countertop display, lockbox, or single-item stand. "
                "Do NOT isolate the product alone. It must be stocked in quantity on shelves."
            ),
        },
        "general": {
            "section": "relevant product category section in a large American big-box store",
            "fixture": (
                "FULL-SIZE store-built floor endcap display fixture with engineered shelves and a tall structured back panel "
                "(at least 5 feet tall), with a backlit header"
            ),
            "surroundings": "multiple related products behind, slightly blurred",
            "composition": "Wide realistic retail photo showing the full endcap from a few meters away.",
            "avoid": "Do NOT isolate the product alone; show many units stocked neatly.",
        },
    }
    # fallback: use general but keep keys
    return specs.get(category, specs["general"])


def build_hero_prompt(product_name: str | None) -> str:
    name = (product_name or "product").strip()
    cat = infer_category(name)
    spec = category_scene_spec(cat)

    return f"""
Create a premium, photorealistic in-store retail HERO photo in 9:16 aspect ratio.

REFERENCE RULES:
- Use the provided product image as the ONLY reference for the product itself.
- Keep the product EXACTLY the same: branding, label text, proportions, color, material, and shape.
- Do NOT modify or hallucinate brand text/logos.
- Remove the original background (clean cut-out) before placing into the scene.

SCENE / MERCHANDISING (must look real):
- Location: {spec["section"]}.
- Fixture: {spec["fixture"]}.
- The fixture must be engineered/store-built (not decorative, not homemade).
- Stock the shelves FULLY with many units (dozens), perfectly front-faced and symmetrical.
- Surroundings: {spec["surroundings"]}.
- Include a large backlit header lightbox (no store logos).

COMPOSITION (critical):
- {spec.get("composition", "Wide realistic retail photo.")}
- Show the FULL fixture (top-to-bottom), multiple shelves, and quantity.
- Shallow depth of field: endcap crisp, background aisles slightly blurred.

LIGHTING / CAMERA:
- Bright overhead retail lighting with natural reflections and shadows.
- Polished concrete or neutral large-format tile floor.
- Looks like a real smartphone photo (natural exposure, mild perspective).

STRICT DO-NOTs:
- No price tags. No sale signage. No store logos. No people. No text overlays.
- No warped shelves. No floating products. No weird reflections.
- {spec.get("avoid", "")}

Product name: {name}
""".strip()


# -----------------------------
# PROCESS
# -----------------------------
def process_one(row):
    """
    row: (id, kolodata_product_id, name, reference_image_url)
    Returns (product_id, public_r2_hero_url)

    Adds:
    - step-by-step logs (so you know where it hangs)
    - retries around Gemini call
    - ensures reference download checks HTTP status
    """
    product_id, kolodata_id, name, reference_url = row

    if not reference_url:
        raise RuntimeError("Missing reference_image_url")

    print(f"[hero] start product_id={product_id} kolodata_id={kolodata_id} name={name!r}")
    print(f"[hero] downloading reference: {reference_url}")

    # --- Download reference (with error handling) ---
    r = requests.get(reference_url, timeout=120)
    r.raise_for_status()
    ref_bytes = r.content
    print(f"[hero] reference downloaded bytes={len(ref_bytes)} status={r.status_code}")

    # --- Decode reference image ---
    try:
        ref_img = Image.open(BytesIO(ref_bytes)).convert("RGB")
    except Exception as e:
        raise RuntimeError(f"Failed to open reference image: {type(e).__name__}: {e}")
    print(f"[hero] reference image loaded size={ref_img.size}")

    # --- Prompt ---
    prompt = build_hero_prompt(name)
    print(f"[hero] prompt ready chars={len(prompt)} model={MODEL}")

    # --- Gemini generate (retry) ---
    import random

    buf = BytesIO()
    ref_img.save(buf, format="PNG")
    ref_png = buf.getvalue()

    print("[hero] calling gemini generate_content...")

    response = None
    last_err = None

    for attempt in range(1, 4):  # 3 attempts
        try:
            t_attempt = time.time()
            print(f"[hero][gemini] attempt {attempt}/3")

            response = client.models.generate_content(
                model=MODEL,
                contents=[
                    prompt,
                    types.Part.from_bytes(data=ref_png, mime_type="image/png"),
                ],
                config=types.GenerateContentConfig(
                    response_modalities=["TEXT", "IMAGE"],
                    image_config=types.ImageConfig(
                        aspect_ratio="9:16",
                        image_size="2K",
                    ),
                ),
            )

            print(f"[hero][gemini] attempt {attempt} ok in {time.time() - t_attempt:.1f}s")
            break

        except Exception as e:
            last_err = e
            print(f"[hero][gemini] attempt {attempt} failed in {time.time() - t_attempt:.1f}s: {type(e).__name__}: {e}")

            # exponential backoff + jitter
            sleep_s = min(60, (2 ** (attempt - 1)) * 5) + random.uniform(0, 3)
            print(f"[hero][gemini] sleeping {sleep_s:.1f}s before retry")
            time.sleep(sleep_s)

    if response is None:
        raise RuntimeError(f"Gemini image generation failed after retries: {type(last_err).__name__}: {last_err}")

    # --- Extract inline image bytes ---
    hero_bytes, hero_mime = extract_inline_image_bytes(response)
    print(f"[hero] got hero image bytes={len(hero_bytes)} mime={hero_mime}")

    # --- Enforce 9:16 ---
    hero_img = Image.open(BytesIO(hero_bytes)).convert("RGB")
    print(f"[hero] hero image decoded size_before={hero_img.size}")
    hero_img = force_9_16(hero_img)
    print(f"[hero] hero image cropped size_after={hero_img.size}")

    out_buf = BytesIO()
    hero_img.save(out_buf, format="PNG")
    final_bytes = out_buf.getvalue()
    print(f"[hero] hero png encoded bytes={len(final_bytes)}")

    # --- Upload to R2 ---
    key = f"heroes/{kolodata_id}/{product_id}.png"
    print(f"[hero] uploading to R2 key={key}")
    public_url = r2_upload_bytes(
        key=key,
        data=final_bytes,
        content_type="image/png",
    )
    print(f"[hero] uploaded hero_url={public_url}")

    return product_id, public_url
def unlock_job(product_id: str):
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE products SET locked_at=NULL, locked_by=NULL WHERE id=%s",
                (product_id,),
            )
        conn.commit()
    finally:
        conn.close()


def requeue_job(product_id: str, error_msg: str):
    # Put it back to REF_UPLOADED so it can be retried later
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE products
                SET status='REF_UPLOADED',
                    locked_at=NULL,
                    locked_by=NULL,
                    error=%s
                WHERE id=%s
                """,
                (error_msg, product_id),
            )
        conn.commit()
    finally:
        conn.close()

# -----------------------------
# MAIN LOOP
# -----------------------------
def main():
    print(f"✅ HERO worker started: {WORKER_ID} model={MODEL}")

    while True:
        jobs = claim_jobs(limit=1)

        if not jobs:
            print("No REF_UPLOADED jobs. Sleeping 5s...")
            time.sleep(5)
            continue

        for row in jobs:
            product_id = row[0]

            try:
                pid, hero_url = process_one(row)
                set_hero_done(pid, hero_url)
                print(f"✅ HERO_DONE: {pid} {hero_url}")

            except KeyboardInterrupt:
                # Very important: don't leave locks behind when you stop the worker
                print(f"[hero] KeyboardInterrupt — unlocking {product_id} and exiting")
                unlock_job(product_id)
                raise

            except Exception as e:
                msg = f"hero_failed: {type(e).__name__}: {e}"
                print(f"❌ FAILED: {product_id} {msg}")

                # Treat Gemini transient failures as retryable
                s = str(e)
                transient = (
                    "503" in s
                    or "UNAVAILABLE" in s
                    or "Deadline expired" in s
                    or "timeout" in s.lower()
                    or "ReadTimeout" in s
                )

                if transient:
                    print(f"[hero] transient error → requeue {product_id}")
                    requeue_job(product_id, msg)
                    time.sleep(10)  # small cooldown so you don't hammer the API
                else:
                    set_failed(product_id, msg)


if __name__ == "__main__":
    main()