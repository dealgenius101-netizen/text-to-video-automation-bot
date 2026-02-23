import os
import json
import psycopg2
from dotenv import load_dotenv

from pathlib import Path

load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

print("DATABASE_URL loaded:", os.getenv("DATABASE_URL") is not None)

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise Exception("DATABASE_URL not found in .env")

# Connect to Supabase Postgres
conn = psycopg2.connect(DATABASE_URL, connect_timeout=10, sslmode="require")
conn.autocommit = True
cur = conn.cursor()

print("✅ Connected to Supabase")

# -----------------------------
# 1️⃣ Insert NEW product
# -----------------------------
kolodata_id = "test_product_123"

insert_query = """
insert into public.products (
    kolodata_product_id,
    name,
    product_url,
    source_image_urls,
    status
)
values (%s, %s, %s, %s, %s)
on conflict (kolodata_product_id)
do nothing
returning id;
"""

cur.execute(
    insert_query,
    (
        kolodata_id,
        "Test Product",
        "https://example.com/product",
        json.dumps(["https://example.com/img1.jpg"]),
        "NEW",
    ),
)

result = cur.fetchone()

if result:
    product_id = result[0]
    print(f"✅ Inserted NEW product with id: {product_id}")
else:
    print("⚠️ Product already exists, fetching id...")
    cur.execute(
        "select id from public.products where kolodata_product_id = %s",
        (kolodata_id,),
    )
    product_id = cur.fetchone()[0]
    print(f"ℹ️ Existing product id: {product_id}")

# -----------------------------
# 2️⃣ Update status → REF_UPLOADED
# -----------------------------
update_query = """
update public.products
set reference_image_url = %s,
    status = %s
where id = %s;
"""

cur.execute(
    update_query,
    (
        "https://r2.fake-url.com/reference.jpg",
        "REF_UPLOADED",
        product_id,
    ),
)

print("✅ Updated status to REF_UPLOADED")

cur.close()
conn.close()

print("🎉 DB test complete")