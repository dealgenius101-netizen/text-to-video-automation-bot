from dotenv import load_dotenv
from pathlib import Path
import os
import time
import json
import requests
from typing import Dict, Any

# Load .env from project root
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

KIE_API_KEY = os.getenv("KIE_API_KEY")
BASE_URL = "https://api.kie.ai/api/v1"


class KIEError(RuntimeError):
    pass


def _headers() -> Dict[str, str]:
    if not KIE_API_KEY:
        raise KIEError("KIE_API_KEY missing in .env")
    return {
        "Authorization": f"Bearer {KIE_API_KEY}",
        "Content-Type": "application/json",
    }


def create_video(hero_image_url: str, prompt: str, duration: int = 5, sound: bool = False) -> str:
    """
    KIE Market API:
      POST /jobs/createTask
    Returns: data.taskId
    Duration must be 5 or 10.  (Kling 2.6 constraint)
    """
    if duration not in (5, 10):
        raise KIEError("Kling 2.6 supports only duration=5 or 10")

    payload: Dict[str, Any] = {
        "model": "kling-2.6/image-to-video",
        "input": {
            "prompt": prompt,
            "image_urls": [hero_image_url],
            "sound": bool(sound),
            "duration": str(duration),
        },
        # Optional: add callback later instead of polling
        # "callBackUrl": "https://your-domain.com/api/callback",
    }

    r = requests.post(f"{BASE_URL}/jobs/createTask", headers=_headers(), json=payload, timeout=60)
    if r.status_code != 200:
        raise KIEError(f"create_video failed {r.status_code}: {r.text}")

    j = r.json()
    if j.get("code") != 200:
        raise KIEError(f"create_video error: {j}")

    task_id = (j.get("data") or {}).get("taskId")
    if not task_id:
        raise KIEError(f"create_video: missing data.taskId: {j}")

    return task_id


def poll_job(task_id: str, timeout_s: int = 1200, poll_every_s: int = 5) -> str:
    """
    KIE Market API:
      GET /jobs/recordInfo?taskId=...
    When state == 'success', parse resultJson -> resultUrls[0]
    """
    deadline = time.time() + timeout_s
    url = f"{BASE_URL}/jobs/recordInfo"

    while time.time() < deadline:
        r = requests.get(url, headers={"Authorization": f"Bearer {KIE_API_KEY}"}, params={"taskId": task_id}, timeout=60)
        if r.status_code != 200:
            raise KIEError(f"poll_job failed {r.status_code}: {r.text}")

        j = r.json()
        if j.get("code") != 200:
            raise KIEError(f"poll_job error: {j}")

        data = j.get("data") or {}
        state = (data.get("state") or "").lower()

        if state == "success":
            result_json_str = data.get("resultJson") or ""
            try:
                result_obj = json.loads(result_json_str)
            except Exception as e:
                raise KIEError(f"success but resultJson not parseable: {e} :: {result_json_str}")

            urls = result_obj.get("resultUrls") or []
            if not urls:
                raise KIEError(f"success but no resultUrls: {result_obj}")

            return urls[0]

        if state == "fail":
            fail_msg = data.get("failMsg") or "unknown failure"
            fail_code = data.get("failCode") or ""
            raise KIEError(f"task failed ({fail_code}): {fail_msg}")

        # waiting / queuing / generating
        time.sleep(poll_every_s)

    raise KIEError(f"timeout waiting for task {task_id}")