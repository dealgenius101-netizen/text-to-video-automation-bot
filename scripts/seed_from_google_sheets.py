import os
import json
import psycopg2
from pathlib import Path
from dotenv import load_dotenv
from datetime import datetime, timezone
from psycopg2.extras import Json
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
import pickle

load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

DATABASE_URL = os.getenv("DATABASE_URL")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID")
GOOGLE_SHEET_RANGE = os.getenv("GOOGLE_SHEET_RANGE", "Sheet1!A1:Z1000")
TABLE_NAME = "products" 
SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

def get_conn():
    
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        raise RuntimeError("DATABASE_URL is missing in .env")
    return psycopg2.connect(db_url)

def get_sheets_service():
    creds = None

    # Token file stores login session
    if os.path.exists("token.pickle"):
        with open("token.pickle", "rb") as token:
            creds = pickle.load(token)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                "credentials.json", SCOPES
            )
            creds = flow.run_local_server(port=0)

        with open("token.pickle", "wb") as token:
            pickle.dump(creds, token)

    return build("sheets", "v4", credentials=creds)
def insert_rows(rows):
    if not rows:
        print("No rows to insert.")
        return

    required = ["kolodata_product_id", "name", "product_url", "source_image_urls"]
    for k in required:
        if k not in rows[0]:
            raise RuntimeError(f"Missing required column in sheet headers: {k}")

    now_utc = datetime.now(timezone.utc)

    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                for r in rows:
                    kolodata_product_id = (r.get("kolodata_product_id") or "").strip()
                    name = (r.get("name") or "").strip()
                    product_url = (r.get("product_url") or "").strip()
                    source_image_urls = r.get("source_image_urls") or []

                    if not kolodata_product_id:
                        # skip blank rows
                        continue

                    cur.execute(
                        f"""
                        INSERT INTO {TABLE_NAME} (
                            kolodata_product_id,
                            name,
                            product_url,
                            source_image_urls,
                            status,
                            created_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (kolodata_product_id) DO NOTHING
                        """,
                        (
                            kolodata_product_id,
                            name,
                            product_url,
                            Json(source_image_urls),
                            "NEW",
                            now_utc,
                        ),
                    )

        print(f"Inserted (or skipped duplicates) for {len(rows)} row(s).")
    finally:
        conn.close()



def fetch_rows():
    service = get_sheets_service()
    meta = service.spreadsheets().get(spreadsheetId=GOOGLE_SHEET_ID).execute()
    print("Sheets in doc:", [s["properties"]["title"] for s in meta["sheets"]])
    sheet = service.spreadsheets()
    
    print("Using SHEET_ID:", GOOGLE_SHEET_ID)
    print("Using RANGE:", GOOGLE_SHEET_RANGE)

    result = sheet.values().get(
        spreadsheetId=GOOGLE_SHEET_ID,
        range=GOOGLE_SHEET_RANGE,
    ).execute()

    values = result.get("values", [])
    if not values:
        return []

    headers = values[0]
    rows = values[1:]

    data = []

    for row in rows:
        obj = {}

        for i, header in enumerate(headers):
            obj[header] = row[i] if i < len(row) else ""

        # 🔥 ADD THIS BLOCK RIGHT HERE
        if "source_image_urls" in obj and obj["source_image_urls"]:
            try:
                obj["source_image_urls"] = json.loads(obj["source_image_urls"])
            except json.JSONDecodeError:
                print("Invalid JSON in source_image_urls, defaulting to []")
                obj["source_image_urls"] = []

        data.append(obj)

    return data

def main():
    rows = fetch_rows()
    print(f"Fetched {len(rows)} rows")
    insert_rows(rows)   # or seed_db(rows) etc.

if __name__ == "__main__":
    main()