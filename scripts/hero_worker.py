# scripts/hero_worker.py
# REF_UPLOADED -> HERO_DONE
# - Claims rows safely (FOR UPDATE SKIP LOCKED) with locked_at/locked_by
# - Downloads reference_image_url from R2
# - Calls Gemini image model (Nano Banana) using text+image -> image
# - Uploads returned image bytes to R2
# - Updates DB hero_image_url + status HERO_DONE
#
# Requirements:
#   pip install google-genai pillow requests boto3 psycopg2-binary python-dotenv
#
# .env required:
#   DATABASE_URL=postgres://...
#   GEMINI_API_KEY=...
#   R2_ACCESS_KEY=...
#   R2_SECRET_KEY=...
#   R2_ENDPOINT=https://<acct>.r2.cloudflarestorage.com
#   R2_BUCKET=...
#   R2_PUBLIC_BASE=https://<public-domain>.r2.dev

import os
import time
import base64
import mimetypes
import re
from io import BytesIO
from urllib.parse import urlparse

import requests
import boto3
import psycopg2
from dotenv import load_dotenv
from pathlib import Path
from PIL import Image

from google import genai
from google.genai import types


# -------- env --------
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

DATABASE_URL = os.getenv("DATABASE_URL")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

R2_ACCESS_KEY = os.getenv("R2_ACCESS_KEY")
R2_SECRET_KEY = os.getenv("R2_SECRET_KEY")
R2_ENDPOINT = os.getenv("R2_ENDPOINT")
R2_BUCKET = os.getenv("R2_BUCKET")
R2_PUBLIC_BASE = os.getenv("R2_PUBLIC_BASE")

for k, v in {
    "DATABASE_URL": DATABASE_URL,
    "GEMINI_API_KEY": GEMINI_API_KEY,
    "R2_ACCESS_KEY": R2_ACCESS_KEY,
    "R2_SECRET_KEY": R2_SECRET_KEY,
    "R2_ENDPOINT": R2_ENDPOINT,
    "R2_BUCKET": R2_BUCKET,
    "R2_PUBLIC_BASE": R2_PUBLIC_BASE,
}.items():
    if not v:
        raise RuntimeError(f"Missing {k} in .env")

WORKER_ID = f"{os.getenv('COMPUTERNAME', 'worker')}:{os.getpid()}"

# Recommended default for automation (faster/cheaper).
# If you prefer the higher-fidelity one, set:
#   MODEL = "gemini-3-pro-image-preview"
MODEL = os.getenv("HERO_MODEL", "gemini-2.5-flash-image")


# -------- clients --------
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


def get_gemini_client():
    return genai.Client(api_key=GEMINI_API_KEY)


# -------- db helpers (locking version B) --------
def claim_next_product(conn, status: str = "REF_UPLOADED", lock_timeout_minutes: int = 30):
    """
    Claims 1 row safely for concurrent workers.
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
                    p.id, p.kolodata_product_id, p.name, p.reference_image_url, p.status, p.locked_at, p.locked_by;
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
                "reference_image_url": row[3],
                "status": row[4],
                "locked_at": str(row[5]),
                "locked_by": row[6],
            }


def mark_hero_done(conn, product_id: str, hero_image_url: str):
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                update public.products
                set hero_image_url = %s,
                    status = 'HERO_DONE',
                    error = null,
                    locked_at = null,
                    locked_by = null
                where id = %s;
                """,
                (hero_image_url, product_id),
            )


def unlock_with_error(conn, product_id: str, error: str):
    """
    Keep current status (so it can retry), just clear lock and store error.
    """
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                update public.products
                set error = %s,
                    locked_at = null,
                    locked_by = null
                where id = %s;
                """,
                (error[:1000], product_id),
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


# -------- utilities --------
def is_transient_error(e: Exception) -> bool:
    msg = str(e)
    return any(s in msg for s in [
        "429", "RESOURCE_EXHAUSTED",     # quota/rate limit
        "timeout", "Timed out",
        "ConnectionError", "NameResolutionError",
        "502", "503", "504"
    ])


def download_image_bytes(url: str) -> tuple[bytes, str]:
    headers = {"User-Agent": "content-pipeline/1.0"}
    r = requests.get(url, headers=headers, timeout=45)
    r.raise_for_status()

    content_type = (r.headers.get("Content-Type") or "").split(";")[0].strip()
    if not content_type:
        path = urlparse(url).path
        guessed, _ = mimetypes.guess_type(path)
        content_type = guessed or "application/octet-stream"

    return r.content, content_type


import re

def infer_category(product_name: str) -> str:
    """
    Lightweight heuristic classifier from product name.
    Extend freely. If Kolodata gives a category, prefer that instead.
    """
    s = (product_name or "").lower()

    rules = [
        ("beauty_tools", r"\b(eyelash|curler|tweezers|brush|beauty blender|sponge|makeup|cosmetic|skincare|serum|cream|cleanser|lotion|mask|lip|mascara|foundation|concealer|palette|tarte)\b"),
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
    """
    Defines the 'section', fixture style, and surrounding products per category.
    The goal: consistent store-built endcap look, tuned to category.
    """
    specs = {
        "beauty_tools": {
            "section": "beauty tools & cosmetics accessories aisle",
            "fixture": (
                "FULL-SIZE branded endcap display (gondola endcap) with a brushed metal frame, "
                "three long glass or acrylic shelves, and a large backlit header lightbox panel"
            ),
            "surroundings": (
                "multiple rows of boxed beauty tools and cosmetics accessories stocked on the endcap shelves "
                "(dozens of units), with additional cosmetics aisles behind, slightly blurred"
            ),
            "composition": (
                "WIDE retail photo showing the entire endcap fixture from a few meters away; "
                "the endcap fills most of the frame; shallow depth of field; cinematic but realistic"
            ),
            "avoid": (
                "Do NOT create a small acrylic lockbox, pedestal stand, countertop display, or single-item case. "
                "Do NOT isolate the product alone; it must be stocked in quantity on shelves."
            )
        },
        "haircare": {
            "section": "hair care aisle",
            "fixture": "store-built haircare endcap with tiered shelves and a tall backlit header panel",
            "surroundings": "haircare bottles and boxed styling tools behind (shampoo, conditioner, hair masks, oils), slightly blurred",
        },
        "supplements": {
            "section": "vitamins & supplements aisle",
            "fixture": "pharmacy-style endcap fixture with clean tiered shelves and a structured back panel",
            "surroundings": "supplement bottles and wellness products behind (vitamins, protein, electrolytes), slightly blurred",
        },
        "kitchen": {
            "section": "kitchen & small appliances aisle",
            "fixture": "store-built demo endcap with sturdy shelves and a tall back panel, like a premium appliance display",
            "surroundings": "other kitchen items behind (utensils, containers, small appliances), slightly blurred",
        },
        "home_cleaning": {
            "section": "home cleaning aisle",
            "fixture": "warehouse-retail endcap with heavy-duty shelving and a tall back panel",
            "surroundings": "cleaning sprays, detergents, paper goods behind, slightly blurred",
        },
        "electronics": {
            "section": "electronics accessories aisle",
            "fixture": "modern electronics endcap with clean shelves and a backlit header panel, premium retail fixture",
            "surroundings": "boxed electronics accessories behind (cables, chargers, audio gear), slightly blurred",
        },
        "fitness": {
            "section": "fitness & recovery aisle",
            "fixture": "sporting-goods endcap fixture with sturdy shelves and a tall back panel",
            "surroundings": "fitness accessories behind (bands, bottles, recovery tools), slightly blurred",
        },
        "pets": {
            "section": "pet supplies aisle",
            "fixture": "pet-supplies endcap fixture with tiered shelves and a structured back panel",
            "surroundings": "pet products behind (treats, toys, grooming items), slightly blurred",
        },
        "baby": {
            "section": "baby care aisle",
            "fixture": "baby-care endcap fixture with clean shelving and a tall back panel",
            "surroundings": "baby essentials behind (wipes, lotions, small accessories), slightly blurred",
        },
        "apparel": {
            "section": "apparel & accessories area",
            "fixture": "store-built display fixture with folded stack shelves and a structured back panel",
            "surroundings": "other apparel items behind, slightly blurred",
        },
        "general": {
            "section": "relevant product category section in a large American big-box store",
            "fixture": "professionally manufactured standalone floor display with engineered shelves and a tall structured back panel",
            "surroundings": "multiple related products behind, slightly blurred",
        },
    }
    return specs.get(category, specs["general"])

def build_hero_prompt(product_name: str | None) -> str:
    name = (product_name or "product").strip()
    cat = infer_category(name)
    spec = category_scene_spec(cat)

    composition = spec.get("composition", "Wide realistic retail photo with shallow depth of field.")
    avoid = spec.get("avoid", "")

    return f"""
Create a premium in-store retail hero photograph using the provided product image as the ONLY reference for the product itself.

PRODUCT (must remain identical):
- Keep the product EXACTLY the same: branding, label text, proportions, color, material, and shape.
- Do NOT change any packaging text or logo.
- Cut out the product from its original background.

DISPLAY + ENVIRONMENT (must match real merchandising):
- Place the product on a {spec["fixture"]}.
- Set it in the {spec["section"]}.
- The fixture must be REALISTIC store-built and engineered (not decorative, not homemade).
- Shelves must be symmetrical, neatly stocked, fully front-faced.
- Include {spec["surroundings"]}.
- Large backlit header panel/lightbox above shelves (no store logos).

COMPOSITION (critical):
- {composition}
- Show multiple shelves with many boxed units (not a single product).
- Shallow depth of field: endcap is crisp; surrounding aisles/products slightly blurred.

LIGHTING + CAMERA REALISM:
- Bright overhead retail lighting with natural highlights and reflections.
- Polished concrete or neutral large-format tile floor.
- Looks like a real iPhone 14 photo (natural exposure, mild perspective).

STRICT DO-NOTs:
- No price tags. No sale signage. No store logos. No people. No text overlays.
- {avoid}

Product: {name}
"""

def extract_inline_image_bytes(response) -> tuple[bytes, str]:
    """
    Robust extraction across SDK variations:
    - response.parts[*].inline_data.data may be bytes or base64 string
    - inline_data.mime_type is the mime type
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

    # Some SDK builds store parts in response.candidates[0].content.parts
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

    raise RuntimeError("No image inline_data returned by model")


def generate_hero_bytes(input_pil: Image.Image, prompt: str) -> tuple[bytes, str]:
    client = get_gemini_client()
    response = client.models.generate_content(
        model=MODEL,
        contents=[prompt, input_pil],
        config=types.GenerateContentConfig(
            response_modalities=["IMAGE"],
        ),
    )
    return extract_inline_image_bytes(response)


def upload_image_to_r2(r2, key: str, img_bytes: bytes, mime_type: str) -> str:
    r2.put_object(
        Bucket=R2_BUCKET,
        Key=key,
        Body=img_bytes,
        ContentType=mime_type,
    )
    return f"{R2_PUBLIC_BASE.rstrip('/')}/{key}"


def ext_from_mime(mime_type: str) -> str:
    return {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/webp": ".webp",
    }.get(mime_type.lower(), ".png")


# -------- main loop --------
def main():
    print(f"✅ HERO worker started: {WORKER_ID} model: {MODEL}")

    conn = get_db_conn()
    r2 = get_r2_client()

    backoff = 10  # seconds (for transient errors)

    while True:
        job = claim_next_product(conn, status="REF_UPLOADED", lock_timeout_minutes=30)
        if not job:
            print("No REF_UPLOADED jobs. Sleeping 5s...")
            time.sleep(5)
            continue

        pid = job["id"]
        kpid = job["kolodata_product_id"]
        ref_url = job["reference_image_url"]

        try:
            if not ref_url:
                raise RuntimeError("missing_reference_image_url")

            print("Downloading reference:", ref_url)
            img_bytes, _ = download_image_bytes(ref_url)
            input_img = Image.open(BytesIO(img_bytes)).convert("RGB")

            prompt = build_hero_prompt(job["name"])
            print("Generating hero via Nano Banana...")
            hero_bytes, hero_mime = generate_hero_bytes(input_img, prompt)

            key = f"heroes/{kpid}/{pid}{ext_from_mime(hero_mime)}"
            print(f"Uploading hero to R2: {key} ({hero_mime}, {len(hero_bytes)} bytes)")
            hero_url = upload_image_to_r2(r2, key, hero_bytes, hero_mime)

            mark_hero_done(conn, pid, hero_url)
            print("✅ HERO_DONE:", pid, hero_url)

            # reset backoff after success
            backoff = 10

        except Exception as e:
            msg = f"{type(e).__name__}: {e}"

            # Transient errors (quota/rate-limit/network): don't poison the row as FAILED.
            if is_transient_error(e):
                unlock_with_error(conn, pid, f"hero_retryable: {msg}")
                print(f"⏳ RETRYABLE error. Unlocked job {pid}. Sleeping {backoff}s. ({msg})")
                time.sleep(backoff)
                backoff = min(backoff * 2, 300)
                continue

            # Hard errors: mark FAILED so you can inspect and fix data.
            mark_failed(conn, pid, f"hero_failed: {msg}")
            print("❌ FAILED:", pid, f"hero_failed: {msg}")


if __name__ == "__main__":
    main()