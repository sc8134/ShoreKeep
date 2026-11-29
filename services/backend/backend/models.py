from datetime import datetime, timezone
from uuid import uuid4

from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


TERMINAL_STATUSES = {"done", "failed", "expired"}
RUNNING_STATUSES = {"extracting", "downloading", "processing", "uploading"}
ACTIVE_STATUSES = {"queued", "paused", *RUNNING_STATUSES}


class User(SQLModel, table=True):
    id: str = Field(primary_key=True, default_factory=lambda: uuid4().hex)
    email: str = Field(index=True, unique=True)
    password_hash: str
    plan: str = "free"
    status: str = "active"
    created_at: datetime = Field(default_factory=utcnow, index=True)
    # Email verification
    email_verified: bool = Field(default=False)
    email_verify_token_hash: str | None = Field(default=None, index=True)
    email_verify_expires_at: datetime | None = None
    # Password reset
    reset_token_hash: str | None = Field(default=None, index=True)
    reset_token_expires_at: datetime | None = None
    # Active download profile (nullable = no active profile)
    active_profile_id: str | None = Field(default=None, index=True)


class AuthSession(SQLModel, table=True):
    token_hash: str = Field(primary_key=True)
    user_id: str = Field(index=True, foreign_key="user.id")
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime = Field(index=True)
    ip_hash: str | None = None
    user_agent: str | None = None


class AgentPair(SQLModel, table=True):
    token_hash: str = Field(primary_key=True)
    user_id: str = Field(index=True, foreign_key="user.id")
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime = Field(index=True)


class AgentDevice(SQLModel, table=True):
    id: str = Field(primary_key=True, default_factory=lambda: uuid4().hex)
    token_hash: str = Field(index=True, unique=True)
    user_id: str = Field(index=True, foreign_key="user.id")
    label: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime | None = None


class DesktopJob(SQLModel, table=True):
    id: str = Field(primary_key=True)
    job_id: str = Field(index=True)
    user_id: str = Field(index=True, foreign_key="user.id")
    device_id: str = Field(index=True, foreign_key="agentdevice.id")
    preset: str = "best"
    status: str = "running"
    size_bytes: int = 0
    host: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)
    finished_at: datetime | None = None


class Subscription(SQLModel, table=True):
    user_id: str = Field(primary_key=True, foreign_key="user.id")
    provider: str = "paddle"
    customer_id: str | None = Field(default=None, index=True)
    subscription_id: str | None = Field(default=None, index=True, unique=True)
    price_id: str | None = None
    interval: str | None = None
    status: str = "inactive"
    current_period_end: datetime | None = None
    cancel_at_period_end: bool = False
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class BillingEvent(SQLModel, table=True):
    event_id: str = Field(primary_key=True)
    event_type: str = Field(index=True)
    user_id: str | None = Field(default=None, index=True)
    received_at: datetime = Field(default_factory=utcnow, index=True)


class BandwidthSettings(SQLModel, table=True):
    """Persisted global bandwidth limit. Single row keyed by id=1."""

    id: int = Field(primary_key=True, default=1)
    limit_kbps: float = Field(default=0.0)
    updated_at: datetime = Field(default_factory=utcnow)


class CookieProfile(SQLModel, table=True):
    """Named, encrypted cookies.txt stored per user for reuse across jobs."""

    id: str = Field(primary_key=True, default_factory=lambda: uuid4().hex)
    user_id: str = Field(index=True, foreign_key="user.id")
    name: str = Field(max_length=64)
    domain: str = Field(max_length=253)
    cookies_enc: str
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class DownloadProfile(SQLModel, table=True):
    """Full download profile: name, folder, preset, bandwidth cap, optional cookies."""

    id: str = Field(primary_key=True, default_factory=lambda: uuid4().hex)
    user_id: str = Field(index=True, foreign_key="user.id")
    name: str = Field(max_length=64)
    download_folder: str | None = Field(default=None, max_length=512)
    preset: str | None = Field(default=None, max_length=16)
    bandwidth_limit_kbps: float = Field(default=0.0)
    cookie_profile_id: str | None = Field(default=None, foreign_key="cookieprofile.id")
    is_default: bool = Field(default=False)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ScheduledBandwidth(SQLModel, table=True):
    """Time-of-day bandwidth schedule slot."""

    id: str = Field(primary_key=True, default_factory=lambda: uuid4().hex)
    user_id: str = Field(index=True, foreign_key="user.id")
    label: str = Field(default="", max_length=64)
    start_hour: int = Field(ge=0, le=23)
    end_hour: int = Field(ge=0, le=23)
    limit_kbps: float = Field(ge=0)
    enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=utcnow)


class WebhookConfig(SQLModel, table=True):
    """Per-user webhook fired on job completion."""

    id: str = Field(primary_key=True, default_factory=lambda: uuid4().hex)
    user_id: str = Field(index=True, unique=True, foreign_key="user.id")
    url: str = Field(max_length=2048)
    secret: str | None = Field(default=None, max_length=256)
    on_done: bool = Field(default=True)
    on_failed: bool = Field(default=False)
    enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Job(SQLModel, table=True):
    id: str = Field(primary_key=True)
    url: str
    preset: str = "best"
    user_id: str | None = Field(default=None, index=True, foreign_key="user.id")
    client_hash: str | None = Field(default=None, index=True)
    cookies_enc: str | None = None
    want_subtitles: bool = False
    max_filesize_mb: int | None = None

    status: str = "queued"
    stage: str = "queued"
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    speed_bps: float = 0.0
    eta_seconds: float | None = None

    title: str | None = None
    duration: float | None = None
    thumbnail: str | None = None
    engine: str | None = None

    output_name: str | None = None
    output_path: str | None = None
    output_size: int | None = None
    mime: str | None = None

    subtitle_name: str | None = None
    subtitle_path: str | None = None
    subtitle_lang: str | None = None
    chapters: str | None = None

    playlist_index: int | None = None
    playlist_count: int | None = None

    error: str | None = None
    error_code: str | None = None
    worker_id: str | None = None

    # Priority and scheduling
    priority: int = Field(default=0)
    run_after: datetime | None = None

    # Playlist per-item children
    parent_job_id: str | None = Field(default=None, index=True, foreign_key="job.id")
    item_index: int | None = None

    # Phase 1 — bandwidth + retry
    bandwidth_limit_kbps: float = Field(default=0.0)
    retry_count: int = Field(default=0)
    max_retries: int = Field(default=0)

    # Phase 2 — active profile at creation time
    profile_id: str | None = Field(default=None, index=True)

    # Phase 3 — post-download action
    post_action: str = Field(default="none")
    post_action_dest: str | None = Field(default=None, max_length=512)

    created_at: datetime = Field(default_factory=utcnow, index=True)
    started_at: datetime | None = None
    finished_at: datetime | None = None
