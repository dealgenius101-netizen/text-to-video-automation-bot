import os
import boto3
from dotenv import load_dotenv

load_dotenv()

ACCESS_KEY = os.getenv("R2_ACCESS_KEY")
SECRET_KEY = os.getenv("R2_SECRET_KEY")
ENDPOINT = os.getenv("R2_ENDPOINT")
BUCKET = os.getenv("R2_BUCKET")
PUBLIC_BASE = os.getenv("R2_PUBLIC_BASE")

s3 = boto3.client(
    "s3",
    endpoint_url=ENDPOINT,
    aws_access_key_id=ACCESS_KEY,
    aws_secret_access_key=SECRET_KEY,
    region_name="auto"
)

file_path = "lebron.jpg"
object_name = "lebron.jpg"

s3.upload_file(
    file_path,
    BUCKET,
    object_name,
    ExtraArgs={"ContentType": "image/jpeg"}
)

public_url = f"{PUBLIC_BASE}/{object_name}"

print("Uploaded successfully!")
print("Public URL:", public_url)