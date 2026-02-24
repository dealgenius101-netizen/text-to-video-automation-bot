import os
import time
from typing import Any, Dict, Optional, Tuple, Union, List

import requests


class ShortAPIError(RuntimeError):
    pass


BASE_URL = "https://api.shortapi.ai/api/v1"


def _key() -> str:
    k = os.getenv("SHORTAPI_KEY")
    if not k:
        raise ShortAPIError("SHORTAPI_KEY missing in .env")
    return k


def _auth_headers() -> Dict[str, str]:
    return {"Authorization": f"Bearer {_key()}"}


def _json_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {_key()}",
        "Content-Type": "application/json",
    }


def _raise_for_bad_http(r: requests.Response, context: str) -> None:
    if r.status_code != 200:
        body = (r.text or "")[:2000]
        raise ShortAPIError(f"{context} failed HTTP {r.status_code}: {body}")


def _raise_for_bad_code(j: Dict[str, Any], context: str) -> None:
    # ShortAPI uses code=0 for OK; sometimes code may be absent.
    code = j.get("code", None)
    if code not in (0, "0", None):
        raise ShortAPIError(f"{context} error: {j}")


def _normalize_status(raw_status: Any) -> Tuple[str, str]:
    """
    Returns (normalized_status, raw_status_as_string)

    Observed from your API responses:
      status: 1 -> running/processing
      status: 2 -> success
    We'll best-effort map the rest.
    """
    raw_str = "" if raw_status is None else str(raw_status).strip().lower()

    num_map = {
        "0": "queued",
        "1": "processing",
        "2": "success",
        "3": "failed",
        "4": "canceled",
    }
    return num_map.get(raw_str, raw_str), raw_str


def create_video(
    hero_image_url: str,
    prompt: str,
    duration: int = 10,
    callback_url: Optional[str] = None,
) -> str:
    """
    Create a ShortAPI job. Returns the job_id (string).
    """
    if duration not in (5, 10):
        raise ShortAPIError("duration must be 5 or 10 for Kling 2.6")

    payload: Dict[str, Any] = {
        "model": "kwaivgi/kling-2.6/image-to-video",
        "args": {
            # Send common image field variants (ShortAPI has required `image`)
            "image": hero_image_url,
            "image_url": hero_image_url,
            "image_urls": [hero_image_url],
            "prompt": prompt,
            "duration": str(duration),
        },
    }
    if callback_url:
        payload["callback_url"] = callback_url

    r = requests.post(
        f"{BASE_URL}/job/create",
        headers=_json_headers(),
        json=payload,
        timeout=60,
    )
    _raise_for_bad_http(r, "create_video")

    j = r.json()
    _raise_for_bad_code(j, "create_video")

    data = j.get("data") or j
    job_id = data.get("job_id") or data.get("id") or j.get("job_id") or j.get("id")
    if not job_id:
        # Try a few legacy shapes too
        job_id = (
            (j.get("result") or {}).get("job_id")
            or (j.get("result") or {}).get("id")
        )

    if not job_id:
        raise ShortAPIError(f"create_video: missing job_id in response: {j}")

    return str(job_id)


def _extract_video_url(data: Dict[str, Any]) -> Optional[str]:
    """
    Extract final video URL from known ShortAPI shapes.
    Your observed success response:
      data["result"]["videos"][0]["url"]
    """
    # Most common direct fields
    for k in ("video_url", "url", "output_url", "result_url"):
        v = data.get(k)
        if isinstance(v, str) and v:
            return v

    # Common containers
    out = data.get("output") or data.get("result") or data.get("outputs")
    if isinstance(out, str) and out:
        return out

    if isinstance(out, list) and out:
        first = out[0]
        if isinstance(first, str) and first:
            return first
        if isinstance(first, dict):
            for k in ("video_url", "url", "output_url", "result_url"):
                v = first.get(k)
                if isinstance(v, str) and v:
                    return v

    if isinstance(out, dict):
        # direct url fields inside dict
        for k in ("video_url", "url", "output_url", "result_url"):
            v = out.get(k)
            if isinstance(v, str) and v:
                return v

        # ✅ Your exact observed format: result.videos[0].url
        videos = out.get("videos")
        if isinstance(videos, list) and videos:
            v0 = videos[0]
            if isinstance(v0, dict):
                url = v0.get("url") or v0.get("video_url")
                if isinstance(url, str) and url:
                    return url
            if isinstance(v0, str) and v0:
                return v0

        # Sometimes nested again
        data2 = out.get("data")
        if isinstance(data2, dict):
            # Try again recursively-ish
            for k in ("video_url", "url", "output_url", "result_url"):
                v = data2.get(k)
                if isinstance(v, str) and v:
                    return v
            vids2 = data2.get("videos")
            if isinstance(vids2, list) and vids2:
                v0 = vids2[0]
                if isinstance(v0, dict):
                    url = v0.get("url") or v0.get("video_url")
                    if isinstance(url, str) and url:
                        return url
                if isinstance(v0, str) and v0:
                    return v0

    return None


def poll_job(job_id: str, timeout_s: int = 1800, poll_every_s: int = 5) -> str:
    """
    Poll job status until success/failure/timeout. Returns final video URL.
    """
    deadline = time.time() + timeout_s
    start = time.time()
    last_status: Optional[str] = None
    n = 0

    while time.time() < deadline:
        n += 1
        r = requests.get(
            f"{BASE_URL}/job/query",
            headers=_auth_headers(),
            params={"id": job_id},
            timeout=60,
        )
        _raise_for_bad_http(r, "poll_job")

        j = r.json()
        _raise_for_bad_code(j, "poll_job")

        data = j.get("data") or j
        raw_status = data.get("status") or data.get("state") or data.get("job_status")
        status, raw_status_str = _normalize_status(raw_status)

        # Heartbeat when status changes OR every ~30s
        if status != last_status or (n % max(1, int(30 / poll_every_s)) == 0):
            elapsed = time.time() - start
            updated_at = data.get("updated_at")
            finished_at = data.get("finished_at")
            print(
                f"[shortapi poll] job={job_id} status={status!r} raw={raw_status_str!r} "
                f"updated_at={updated_at} finished_at={finished_at} elapsed={elapsed:.1f}s"
            )
            last_status = status

        if status in ("queued", "pending", "processing", "running", "in_progress", "started", "start", ""):
            time.sleep(poll_every_s)
            continue

        if status in ("success", "succeeded", "completed", "done", "finish", "finished"):
            url = _extract_video_url(data)
            if url:
                return url
            raise ShortAPIError(
                f"job succeeded but no output url found. keys={list(data.keys())} full={j}"
            )

        if status in ("failed", "fail", "error", "canceled", "cancelled"):
            raise ShortAPIError(f"job failed: {j}")

        # Unknown status: keep polling, but show keys
        print(
            f"[shortapi poll] job={job_id} unknown status={status!r} raw={raw_status_str!r} keys={list(data.keys())}"
        )
        time.sleep(poll_every_s)

    raise ShortAPIError(f"timeout waiting for job {job_id}")