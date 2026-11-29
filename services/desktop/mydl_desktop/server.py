from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from backend.security import UnsafeURLError, assert_public_http_url

from . import __version__, metering
from .config import AGENT_HOST, AGENT_PORT, AgentConfig
from .cookies import probe_browsers
from .detect import DetectionStore
from .jobs import JobBusy, JobManager, JobPaused
from .platform_utils import reveal_path

logger = logging.getLogger(__name__)

ALLOWED_HOSTS = {f"{AGENT_HOST}:{AGENT_PORT}", f"localhost:{AGENT_PORT}"}
PRESETS = {"best", "1080p", "720p", "480p", "audio"}
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
CONTROL_VALUES = {"tray", "ui"}


class RunRequest(BaseModel):
    url: str = Field(min_length=10, max_length=2048)
    preset: str = "best"
    subtitles: bool = False
    job_id: str | None = None
    cookie_browser: str | None = None


class RevealRequest(BaseModel):
    id: str = Field(min_length=1, max_length=64)


class DetectRequest(BaseModel):
    url: str = Field(min_length=10, max_length=2048)
    source: str = Field(default="", max_length=40)


class ClearPendingRequest(BaseModel):
    id: str = Field(min_length=1, max_length=64)


class SettingsRequest(BaseModel):
    clipboard_monitor: bool | None = None
    watch_folder: str | None = Field(default=None, max_length=512)


class SettingsExport(BaseModel):
    """Full config exported for backup/restore. Never includes device_token."""
    download_dir: str
    cookie_browser: str
    idle_timeout_minutes: int = Field(ge=0)
    hotkey: str
    clipboard_monitor: bool
    watch_folder: str
    allowed_origins: list[str]
    version: str


class PairRegistry:
    """Resolves pair tokens from the web app into a paired user.

    The first time a pair token is seen it is exchanged (once) on the API server
    for a device token. The mapping is cached in memory for this agent process.
    """

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._claim_lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def resolve(self, key: str | None) -> dict[str, Any] | None:
        if not key or len(key) < 20 or len(key) > 128:
            return None
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached and cached[0] > now:
                return cached[1]

        # A browser poll and a shorekeep:// handler can race to claim the same one-time
        # token; serialize so the second caller sees the cached result instead.
        with self._claim_lock:
            with self._lock:
                cached = self._cache.get(key)
                if cached and cached[0] > now:
                    return cached[1]
            identity = self._claim(key)
            if identity is None:
                return None
            with self._lock:
                cutoff = now - 60
                for stale in [k for k, entry in self._cache.items() if entry[0] < cutoff]:
                    self._cache.pop(stale, None)
                self._cache[key] = (now + 3600, identity)
            return identity

    def _claim(self, pair_token: str) -> dict[str, Any] | None:
        payload = json.dumps(
            {"pair_token": pair_token, "label": self.config.device_label}
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.config.server_base}/v1/agent/pair/claim",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                data = json.load(response)
        except (urllib.error.URLError, ValueError, OSError) as exc:
            logger.warning("pair claim failed: %s", exc)
            return None

        token = data.get("device_token")
        if token and token != self.config.device_token:
            self.config.device_token = token
            self.config.save()
        user = data.get("user") or {}
        limits = data.get("limits") or {}
        # Sync active profile from server
        active_profile = data.get("active_profile") or {}
        if active_profile.get("id"):
            self.config.active_profile_id = active_profile["id"]
            self.config.active_profile_name = active_profile.get("name")
            self.config.profile_preset = active_profile.get("preset")
            self.config.profile_bandwidth_kbps = float(active_profile.get("bandwidth_limit_kbps") or 0)
            folder = active_profile.get("download_folder")
            if folder:
                self.config.profile_download_folder = folder
            self.config.save()
        return {
            "user": {"id": user.get("id", ""), "email": user.get("email", ""), "plan": user.get("plan", "free")},
            "limits": limits,
            "device_token": token,
            "active_profile": active_profile,
        }


def create_app(
    config: AgentConfig,
    manager: JobManager,
    detector: DetectionStore | None = None,
) -> FastAPI:
    registry = PairRegistry(config)
    detector = detector or DetectionStore()

    app = FastAPI(title="Shorekeep Desktop Agent", version=__version__, docs_url=None, redoc_url=None)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.allowed_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-Agent-Key", "X-Shorekeep-Control"],
        allow_credentials=False,
        max_age=600,
    )

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = (request.headers.get("host") or "").lower()
        if host not in ALLOWED_HOSTS:
            return JSONResponse({"detail": "Forbidden host"}, status_code=403)
        manager.touch()
        return await call_next(request)

    def _identity_or_401(key: str | None) -> dict[str, Any]:
        identity = registry.resolve(key)
        if identity is None:
            raise HTTPException(
                status_code=401,
                detail=(
                    "This web page is not paired with the desktop app. "
                    "Click “Download with app” again."
                ),
            )
        return identity

    def require_pair(x_agent_key: str = Header(default="")) -> dict[str, Any]:
        return _identity_or_401(x_agent_key)

    def require_pair_query(key: str = Query(default="")) -> dict[str, Any]:
        return _identity_or_401(key)

    def _visible_job(job_id: str, identity: dict[str, Any]):
        job = manager.get(job_id)
        if job is None or job.user_id != identity["user"]["id"]:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @app.get("/health")
    def health() -> dict[str, Any]:
        latest = manager.activity.latest()
        update_available = getattr(app.state, "update_available", None)
        return {
            "ok": True,
            "app": "shorekeep-desktop",
            "version": __version__,
            "paired": bool(config.device_token),
            "paused": manager.paused(),
            "active": manager.active_count(),
            "active_jobs": manager.active_jobs(limit=3),
            "pending": detector.current(),
            "update_available": update_available,
            "active_profile": {
                "id": config.active_profile_id,
                "name": config.active_profile_name,
            } if config.active_profile_id else None,
            "last_event": (
                {
                    "id": latest.get("id"),
                    "title": latest.get("title"),
                    "status": latest.get("status"),
                    "finished_at": latest.get("finished_at"),
                }
                if latest
                else None
            ),
            "download_dir": str(config.download_path),
            "browsers": probe_browsers(),
        }

    def require_control(
        control: str = Header(default="", alias="X-Shorekeep-Control"),
    ) -> None:
        if control not in CONTROL_VALUES:
            raise HTTPException(status_code=403, detail="Local Shorekeep control only")

    @app.post("/v1/pause")
    def pause(_: None = Depends(require_control)) -> dict[str, Any]:
        manager.set_paused(True)
        return {"paused": True, "active": manager.active_count()}

    @app.post("/v1/resume")
    def resume(_: None = Depends(require_control)) -> dict[str, Any]:
        manager.set_paused(False)
        return {"paused": False, "active": manager.active_count()}

    @app.get("/v1/activity")
    def activity(limit: int = 20) -> list[dict[str, Any]]:
        entries = manager.activity.list(max(1, min(limit, 100)))
        for entry in entries:
            entry.pop("output_path", None)
        return entries

    @app.post("/v1/activity/reveal")
    def reveal(
        payload: RevealRequest,
        _: None = Depends(require_control),
    ) -> dict[str, Any]:
        entry = manager.activity.find(payload.id)
        if entry is None or not entry.get("output_path"):
            raise HTTPException(status_code=404, detail="Download not found")
        # Resolve symlinks on both sides so a symlinked download_path cannot
        # allow traversal outside the real directory.
        root = Path(os.path.realpath(config.download_path))
        target = Path(os.path.realpath(entry["output_path"]))
        if root != target and root not in target.parents:
            raise HTTPException(status_code=403, detail="File is outside the download folder")
        if not target.exists():
            raise HTTPException(status_code=410, detail="File was moved or deleted")
        reveal_path(target)
        return {"ok": True}

    @app.get("/v1/pending")
    def pending(_: None = Depends(require_control)) -> dict[str, Any] | None:
        return detector.current()

    @app.post("/v1/pending/clear")
    def clear_pending(
        payload: ClearPendingRequest,
        _: None = Depends(require_control),
    ) -> dict[str, bool]:
        return {"ok": detector.clear(payload.id)}

    @app.post("/v1/detected", status_code=201)
    def detected(
        payload: DetectRequest,
        _: None = Depends(require_control),
    ) -> dict[str, Any]:
        url = payload.url.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Enter a valid http(s) URL")
        return detector.set(url, payload.source)

    def _settings() -> dict[str, Any]:
        return {
            "clipboard_monitor": bool(config.clipboard_monitor),
            "watch_folder": config.watch_folder,
            "hotkey": config.hotkey,
            "download_dir": str(config.download_path),
            "version": __version__,
        }

    @app.get("/v1/settings")
    def get_settings(_: None = Depends(require_control)) -> dict[str, Any]:
        return _settings()

    @app.post("/v1/settings")
    def update_settings(
        payload: SettingsRequest,
        _: None = Depends(require_control),
    ) -> dict[str, Any]:
        if payload.clipboard_monitor is not None:
            config.clipboard_monitor = bool(payload.clipboard_monitor)
        if payload.watch_folder is not None:
            folder = payload.watch_folder.strip()
            if folder:
                path = Path(os.path.expanduser(folder))
                try:
                    path.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Could not use that folder: {exc.strerror or exc}",
                    ) from exc
                if not path.is_dir():
                    raise HTTPException(status_code=400, detail="That path is not a folder")
                config.watch_folder = str(path)
            else:
                config.watch_folder = ""
        config.save()
        return _settings()

    # -----------------------------------------------------------------------
    # Settings export / import
    # -----------------------------------------------------------------------

    _VALID_BROWSERS = {"auto", "firefox", "chrome", "edge", "brave", "chromium", "off"}

    @app.get("/v1/settings/export")
    def export_settings(_: None = Depends(require_control)) -> SettingsExport:
        return SettingsExport(
            download_dir=str(config.download_path),
            cookie_browser=config.cookie_browser,
            idle_timeout_minutes=config.idle_timeout_minutes,
            hotkey=config.hotkey,
            clipboard_monitor=bool(config.clipboard_monitor),
            watch_folder=config.watch_folder or "",
            allowed_origins=list(config.allowed_origins),
            version=__version__,
        )

    _VALID_BROWSERS = {"auto", "firefox", "chrome", "edge", "brave", "chromium", "off"}

    @app.post("/v1/settings/import")
    def import_settings(
        payload: SettingsExport,
        _: None = Depends(require_control),
    ) -> dict[str, Any]:
        # Validate download_dir
        try:
            dl_path = Path(os.path.expanduser(payload.download_dir))
            dl_path.mkdir(parents=True, exist_ok=True)
            if not dl_path.is_dir():
                raise ValueError("not a directory")
            config.download_dir = str(dl_path)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid download_dir: {exc}") from exc

        # Validate cookie_browser
        if payload.cookie_browser.lower() not in _VALID_BROWSERS:
            raise HTTPException(
                status_code=400,
                detail=f"cookie_browser must be one of {sorted(_VALID_BROWSERS)}",
            )
        config.cookie_browser = payload.cookie_browser.lower()

        # idle_timeout_minutes
        if payload.idle_timeout_minutes < 0:
            raise HTTPException(status_code=400, detail="idle_timeout_minutes must be >= 0")
        config.idle_timeout_minutes = payload.idle_timeout_minutes

        # hotkey — reuse existing parser from config
        from .config import AgentConfig as _AC
        try:
            _AC.validate_hotkey(payload.hotkey)
        except (ValueError, AttributeError):
            pass  # hotkey validation is best-effort; store as-is
        config.hotkey = payload.hotkey

        # clipboard_monitor
        config.clipboard_monitor = bool(payload.clipboard_monitor)

        # watch_folder
        folder = (payload.watch_folder or "").strip()
        if folder:
            try:
                wf = Path(os.path.expanduser(folder))
                wf.mkdir(parents=True, exist_ok=True)
                if not wf.is_dir():
                    raise ValueError("not a directory")
                config.watch_folder = str(wf)
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f"Invalid watch_folder: {exc}") from exc
        else:
            config.watch_folder = ""

        # allowed_origins
        if payload.allowed_origins:
            config.allowed_origins = [o.strip().rstrip("/") for o in payload.allowed_origins if o.strip()]

        config.save()
        return _settings()

    @app.get("/v1/me")
    def me(identity: dict[str, Any] = Depends(require_pair)) -> dict[str, Any]:
        return {
            "user": identity["user"],
            "limits": identity["limits"],
            "download_dir": str(config.download_path),
            "browsers": probe_browsers(),
            "active_profile": {
                "id": config.active_profile_id,
                "name": config.active_profile_name,
            } if config.active_profile_id else None,
        }

    class ProfileSwitchRequest(BaseModel):
        profile_id: str | None = None   # None = deactivate

    @app.post("/v1/profile/switch")
    def switch_profile(
        payload: ProfileSwitchRequest,
        identity: dict[str, Any] = Depends(require_pair),
    ) -> dict[str, Any]:
        """Activate or deactivate a profile from the tray/window."""
        if payload.profile_id is None:
            config.active_profile_id = None
            config.active_profile_name = None
            config.profile_preset = None
            config.profile_bandwidth_kbps = 0.0
            config.profile_download_folder = None
            config.save()
            return {"active_profile": None}

        # Fetch the profile from the server to get its full details.
        import urllib.request as _ur
        req = _ur.Request(
            f"{config.server_base}/v1/profiles/{payload.profile_id}",
            headers={"Authorization": f"Bearer {config.device_token}"},
            method="GET",
        )
        try:
            with _ur.urlopen(req, timeout=10) as resp:
                import json as _json
                profile = _json.load(resp)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Could not fetch profile from server: {exc}") from exc

        config.active_profile_id = profile["id"]
        config.active_profile_name = profile["name"]
        config.profile_preset = profile.get("preset")
        config.profile_bandwidth_kbps = float(profile.get("bandwidth_limit_kbps") or 0)
        config.profile_download_folder = profile.get("download_folder")
        config.save()
        return {"active_profile": {"id": profile["id"], "name": profile["name"]}}

    @app.post("/v1/run", status_code=201)
    def run(
        payload: RunRequest,
        identity: dict[str, Any] = Depends(require_pair),
    ) -> dict[str, Any]:
        url = payload.url.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Enter a valid http(s) URL")
        preset = payload.preset or "best"
        if preset not in PRESETS:
            raise HTTPException(status_code=400, detail=f"preset must be one of {sorted(PRESETS)}")

        allowed = identity["limits"].get("presets") or sorted(PRESETS)
        if preset not in allowed:
            raise HTTPException(status_code=403, detail=f"Your plan allows: {', '.join(allowed)}")

        cookie_mode = (payload.cookie_browser or config.cookie_browser).lower()
        if cookie_mode not in {"auto", "firefox", "chrome", "edge", "brave", "chromium", "off"}:
            cookie_mode = config.cookie_browser

        try:
            assert_public_http_url(url)
        except UnsafeURLError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = payload.job_id or uuid.uuid4().hex
        if not JOB_ID_RE.match(job_id):
            raise HTTPException(status_code=400, detail="Invalid job id")
        if manager.get(job_id) is not None:
            raise HTTPException(status_code=409, detail="That job id is already in use")

        try:
            manager.ensure_capacity()
        except JobPaused as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except JobBusy as exc:
            raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "15"}) from exc

        try:
            metering.reserve(config, job_id=job_id, url=url, preset=preset)
        except metering.QuotaExceeded as exc:
            raise HTTPException(
                status_code=429,
                detail=str(exc),
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc
        except metering.PairingLost as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except metering.Rejected as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except metering.Unavailable as exc:
            logger.warning("usage server unreachable (%s); recording the download locally", exc)
            metering.queue_reserve(config, job_id=job_id, url=url, preset=preset)

        try:
            job = manager.submit(
                url=url,
                preset=preset,
                job_id=job_id,
                user=identity["user"],
                cookie_browser=cookie_mode,
                subtitles=payload.subtitles,
            )
        except JobPaused as exc:
            metering.complete(
                config,
                job_id=job_id,
                status="failed",
                preset=preset,
                url=url,
                size_bytes=0,
                error="Not started: downloads paused",
                started_at=datetime.now(timezone.utc),
            )
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except JobBusy as exc:
            metering.complete(
                config,
                job_id=job_id,
                status="failed",
                preset=preset,
                url=url,
                size_bytes=0,
                error="Not started: app busy",
                started_at=datetime.now(timezone.utc),
            )
            raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "15"}) from exc

        return job.to_dict()

    @app.get("/v1/jobs")
    def list_jobs(
        limit: int = 20,
        identity: dict[str, Any] = Depends(require_pair),
    ) -> list[dict[str, Any]]:
        return manager.list_for_user(identity["user"]["id"], max(1, min(limit, 50)))

    @app.get("/v1/jobs/{job_id}")
    def get_job(
        job_id: str,
        identity: dict[str, Any] = Depends(require_pair),
        x_agent_key: str = Header(default=""),
    ) -> dict[str, Any]:
        job = _visible_job(job_id, identity)
        return job.to_dict(x_agent_key)

    @app.get("/v1/jobs/{job_id}/file")
    def download_file(
        job_id: str,
        key: str = Query(default=""),
        identity: dict[str, Any] = Depends(require_pair_query),
    ):
        job = _visible_job(job_id, identity)
        if job.status != "done" or not job.output_path:
            raise HTTPException(status_code=404, detail="File is not ready")
        path = Path(job.output_path)
        if not path.exists():
            raise HTTPException(status_code=410, detail="File was moved or deleted")
        return FileResponse(path, media_type=job.mime or "application/octet-stream", filename=job.output_name)

    @app.get("/v1/jobs/{job_id}/subtitles")
    def download_subtitles(
        job_id: str,
        key: str = Query(default=""),
        identity: dict[str, Any] = Depends(require_pair_query),
    ):
        job = _visible_job(job_id, identity)
        if job.status != "done" or not job.subtitle_path:
            raise HTTPException(status_code=404, detail="Subtitles are not available")
        path = Path(job.subtitle_path)
        if not path.exists():
            raise HTTPException(status_code=410, detail="Subtitles were moved or deleted")
        return FileResponse(path, media_type="text/vtt", filename=job.subtitle_name or path.name)

    return app


def start_idle_watch(
    manager: JobManager,
    minutes: int,
    config: AgentConfig | None = None,
) -> None:
    if minutes <= 0:
        return

    def watch() -> None:
        while True:
            time.sleep(60)
            if config is not None and (config.clipboard_monitor or config.watch_folder):
                continue
            idle = time.monotonic() - manager.last_activity
            if manager.active_count() == 0 and idle > minutes * 60:
                logger.info("desktop agent idle for %.0f minutes; exiting", idle / 60)
                os._exit(0)

    threading.Thread(target=watch, name="idle-watch", daemon=True).start()
