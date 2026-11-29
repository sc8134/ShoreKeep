from __future__ import annotations

"""Post-download automation: move-to-folder, extract-audio, webhook delivery."""

import hashlib
import hmac
import json
import logging
import shutil
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import settings

logger = logging.getLogger(__name__)

VALID_POST_ACTIONS = {"none", "move", "open_folder", "extract_audio"}


# ---------------------------------------------------------------------------
# Post-download file actions
# ---------------------------------------------------------------------------

def _safe_dest(dest_folder: str, filename: str) -> Path:
    """Return a unique path inside dest_folder for filename."""
    folder = Path(dest_folder)
    folder.mkdir(parents=True, exist_ok=True)
    candidate = folder / filename
    if not candidate.exists():
        return candidate
    stem, suffix = Path(filename).stem, Path(filename).suffix
    for i in range(1, 1000):
        candidate = folder / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
    return folder / filename  # give up deduplicating


def run_post_action(
    action: str,
    output_path: str | None,
    dest: str | None,
    job_id: str,
) -> str | None:
    """Execute the post-download action. Returns the new output_path if the file moved."""
    if not action or action == "none" or not output_path:
        return None

    src = Path(output_path)
    if not src.exists():
        logger.warning("post-action: source file not found: %s", output_path)
        return None

    if action == "move":
        if not dest:
            logger.warning("post-action move: no destination for job %s", job_id)
            return None
        target = _safe_dest(dest, src.name)
        try:
            shutil.move(str(src), str(target))
            logger.info("post-action move: %s -> %s", src, target)
            return str(target)
        except OSError as exc:
            logger.error("post-action move failed for job %s: %s", job_id, exc)
            return None

    if action == "open_folder":
        # Only meaningful on the desktop agent; server-side this is a no-op.
        return None

    if action == "extract_audio":
        from .engine.remux import resolve_ffmpeg, to_mp3
        if not resolve_ffmpeg():
            logger.warning("post-action extract_audio: ffmpeg not available for job %s", job_id)
            return None
        mp3_path = src.with_suffix(".mp3")
        try:
            to_mp3(src, mp3_path)
            logger.info("post-action extract_audio: %s -> %s", src, mp3_path)
            return str(mp3_path)
        except Exception as exc:
            logger.error("post-action extract_audio failed for job %s: %s", job_id, exc)
            return None

    logger.warning("unknown post-action '%s' for job %s", action, job_id)
    return None


# ---------------------------------------------------------------------------
# Webhook delivery
# ---------------------------------------------------------------------------

def _sign_payload(secret: str, body: bytes) -> str:
    return hmac.HMAC(secret.encode(), body, hashlib.sha256).hexdigest()


def fire_webhook(
    url: str,
    secret: str | None,
    payload: dict[str, Any],
    timeout: float = 10.0,
) -> bool:
    """POST the payload to url. Returns True on 2xx, False otherwise."""
    body = json.dumps(payload, default=str).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "Shorekeep-Webhook/1.0"}
    if secret:
        headers["X-Shorekeep-Signature"] = f"sha256={_sign_payload(secret, body)}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ok = 200 <= resp.status < 300
            if not ok:
                logger.warning("webhook %s returned HTTP %s", url, resp.status)
            return ok
    except (urllib.error.URLError, OSError) as exc:
        logger.warning("webhook delivery to %s failed: %s", url, exc)
        return False


def build_webhook_payload(job_id: str, status: str, job_data: dict[str, Any]) -> dict[str, Any]:
    return {
        "event": f"job.{status}",
        "job_id": job_id,
        "status": status,
        "title": job_data.get("title"),
        "preset": job_data.get("preset"),
        "output_name": job_data.get("output_name"),
        "output_size": job_data.get("output_size"),
        "error": job_data.get("error"),
        "error_code": job_data.get("error_code"),
        "finished_at": job_data.get("finished_at"),
    }


# ---------------------------------------------------------------------------
# Scheduled bandwidth
# ---------------------------------------------------------------------------

def scheduled_limit_kbps_now(schedules: list[dict[str, Any]]) -> float | None:
    """Return the most restrictive limit that applies at the current UTC hour.

    Returns None when no schedule covers the current hour (meaning no change).
    Returns 0.0 explicitly when a schedule says unlimited.
    """
    from datetime import datetime, timezone
    hour = datetime.now(timezone.utc).hour
    candidates: list[float] = []
    for s in schedules:
        if not s.get("enabled", True):
            continue
        start = int(s.get("start_hour", 0))
        end = int(s.get("end_hour", 0))
        if start == end:
            continue
        if start < end:
            active = start <= hour < end
        else:  # wraps midnight
            active = hour >= start or hour < end
        if active:
            candidates.append(float(s.get("limit_kbps", 0)))

    if not candidates:
        return None
    # Most restrictive = smallest non-zero limit; if any says 0 (unlimited), skip those
    non_zero = [c for c in candidates if c > 0]
    return min(non_zero) if non_zero else 0.0
