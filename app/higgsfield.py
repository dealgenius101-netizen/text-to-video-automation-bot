import os
import time
from typing import Any, Dict, Optional, Tuple

import requests


class HiggsfieldError(RuntimeError):
    pass


BASE_URL = "https://platform.higgsfield.ai"


def _auth_header() -> Dict[str, str]:
    """
    Supports:
      - HF_CREDENTIALS="KEY_ID:KEY_SECRET"  -> Authorization: Key KEY_ID:KEY_SECRET  (recommended by Higgsfield SDK docs)
      - HF_API_KEY + HF_API_SECRET          -> same as above
      - HIGGSFIELD_API_KEY                  -> Authorization: Bearer <token> (fallback used by some docs/tools)
    """
    creds = os.getenv("HF_CREDENTIALS")
    if not creds:
        k = os.getenv("HF_API_KEY")
        s = os.getenv("HF_API_SECRET")
        if k and s:
            creds = f"{k}:{s}"

    if creds:
        return {"Authorization": f"Key {creds}"}  # per Higgsfield SDK docs :contentReference[oaicite:4]{index=4}

    bearer = os.getenv("HIGGSFIELD_API_KEY")
    if bearer:
        return {"Authorization": f"Bearer {bearer}"}  # common REST-style bearer :contentReference[oaicite:5]{index=5}

    raise HiggsfieldError(
        "Missing auth. Set HF_CREDENTIALS='KEY_ID:KEY_SECRET' (preferred) or HIGGSFIELD_API_KEY."
    )


def create_video(
    image_url: str,
    prompt: str,
    duration: int = 5,
    aspect_ratio: str = "9:16",
    cfg_scale: float = 0.5,
    negative_prompt: str = "",
    sound: str = "off",
) -> str:
    """
    Calls Kling 2.6 Pro Image-to-Video.
    Returns request_id (uuid string).
    """
    if duration not in (5, 10):
        raise HiggsfieldError("duration must be 5 or 10")

    if aspect_ratio not in ("16:9", "9:16", "1:1"):
        raise HiggsfieldError("aspect_ratio must be one of: 16:9, 9:16, 1:1")

    # cfg_scale per docs is 0..1
    if not (0.0 <= cfg_scale <= 1.0):
        raise HiggsfieldError("cfg_scale must be between 0 and 1")

    if sound not in ("on", "off"):
        raise HiggsfieldError("sound must be 'on' or 'off'")

    payload: Dict[str, Any] = {
        "image_url": image_url,
        "prompt": prompt,
        "duration": duration,
        "aspect_ratio": aspect_ratio,
        "cfg_scale": round(float(cfg_scale), 2),
        "negative_prompt": negative_prompt or "",
        "sound": sound,
    }

    r = requests.post(
        f"{BASE_URL}/kling-video/v2.6/pro/image-to-video",
        headers={
            **_auth_header(),
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=60,
    )

    if r.status_code != 200:
        raise HiggsfieldError(f"create_video failed HTTP {r.status_code}: {(r.text or '')[:2000]}")

    j = r.json()
    request_id = j.get("request_id")
    status = j.get("status")
    if not request_id or not status:
        raise HiggsfieldError(f"create_video missing fields: {j}")

    return str(request_id)


def poll_request(request_id: str, timeout_s: int = 1800, poll_every_s: int = 5) -> str:
    """
    Polls /requests/{request_id}/status until completed.
    Returns video URL (video.url) on success.
    """
    deadline = time.time() + timeout_s
    start = time.time()
    last_status: Optional[str] = None
    n = 0

    while time.time() < deadline:
        n += 1
        r = requests.get(
            f"{BASE_URL}/requests/{request_id}/status",
            headers=_auth_header(),
            timeout=60,
        )
        if r.status_code != 200:
            raise HiggsfieldError(f"poll_request failed HTTP {r.status_code}: {(r.text or '')[:2000]}")

        j = r.json()
        status = (j.get("status") or "").strip().lower()

        if status != last_status or (n % max(1, int(30 / poll_every_s)) == 0):
            elapsed = time.time() - start
            print(f"[higgsfield poll] request={request_id} status={status!r} elapsed={elapsed:.1f}s")
            last_status = status

        if status in ("queued", "in_progress"):
            time.sleep(poll_every_s)
            continue

        if status == "completed":
            # Per Higgsfield status response format: video.url is returned on completed :contentReference[oaicite:6]{index=6}
            video = j.get("video") or {}
            url = video.get("url")
            if isinstance(url, str) and url:
                return url
            # Sometimes arrays exist too; be robust:
            videos = j.get("videos")
            if isinstance(videos, list) and videos:
                v0 = videos[0]
                if isinstance(v0, dict) and isinstance(v0.get("url"), str) and v0["url"]:
                    return v0["url"]
                if isinstance(v0, str) and v0:
                    return v0
            raise HiggsfieldError(f"completed but no video url found: {j}")

        if status in ("nsfw", "failed", "canceled"):
            raise HiggsfieldError(f"request {status}: {j}")

        # unknown status, keep polling but don’t be silent
        print(f"[higgsfield poll] request={request_id} unknown status={status!r} keys={list(j.keys())}")
        time.sleep(poll_every_s)

    raise HiggsfieldError(f"timeout waiting for request {request_id}")