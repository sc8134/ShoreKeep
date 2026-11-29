from __future__ import annotations

"""Download profiles API.

A DownloadProfile groups a name, download folder, quality preset, bandwidth
cap, and an optional cookie profile. The user can mark one profile as the
active profile; job creation automatically inherits its defaults for any field
the job does not explicitly override.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from ..db import get_session
from ..models import CookieProfile, DownloadProfile, User, utcnow
from .deps import require_user

router = APIRouter(prefix="/v1/profiles", tags=["profiles"])

MAX_PROFILES_PER_USER = 20
VALID_PRESETS = {"best", "1080p", "720p", "480p", "audio"}


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class ProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    download_folder: str | None = Field(default=None, max_length=512)
    preset: str | None = Field(default=None)
    bandwidth_limit_kbps: float = Field(default=0.0, ge=0)
    cookie_profile_id: str | None = None
    is_default: bool = False


class ProfileUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    download_folder: str | None = Field(default=None, max_length=512)
    preset: str | None = None
    bandwidth_limit_kbps: float | None = Field(default=None, ge=0)
    cookie_profile_id: str | None = None
    # Use sentinel to distinguish "not provided" from "explicitly set to None"
    clear_cookie_profile: bool = False
    clear_folder: bool = False
    is_default: bool | None = None


class ProfileRead(BaseModel):
    id: str
    name: str
    download_folder: str | None
    preset: str | None
    bandwidth_limit_kbps: float
    cookie_profile_id: str | None
    cookie_profile_name: str | None
    is_default: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _to_read(
    profile: DownloadProfile,
    active_id: str | None,
    cookie_name: str | None,
) -> ProfileRead:
    return ProfileRead(
        id=profile.id,
        name=profile.name,
        download_folder=profile.download_folder,
        preset=profile.preset,
        bandwidth_limit_kbps=profile.bandwidth_limit_kbps,
        cookie_profile_id=profile.cookie_profile_id,
        cookie_profile_name=cookie_name,
        is_default=profile.is_default,
        is_active=profile.id == active_id,
        created_at=profile.created_at,
        updated_at=profile.updated_at,
    )


def _resolve_cookie_name(session: Session, profile: DownloadProfile) -> str | None:
    if not profile.cookie_profile_id:
        return None
    cp = session.get(CookieProfile, profile.cookie_profile_id)
    return cp.name if cp else None


def _clear_default(session: Session, user_id: str, exclude_id: str) -> None:
    """Remove is_default from all other profiles when a new default is set."""
    others = session.exec(
        select(DownloadProfile)
        .where(DownloadProfile.user_id == user_id, DownloadProfile.is_default == True)  # noqa: E712
        .where(DownloadProfile.id != exclude_id)
    ).all()
    for p in others:
        p.is_default = False
        session.add(p)


def _validate_preset(preset: str | None) -> None:
    if preset is not None and preset not in VALID_PRESETS:
        raise HTTPException(
            status_code=400,
            detail=f"preset must be one of {sorted(VALID_PRESETS)} or null",
        )


def _validate_cookie_profile(
    session: Session, user_id: str, cookie_profile_id: str | None
) -> None:
    if cookie_profile_id is None:
        return
    cp = session.get(CookieProfile, cookie_profile_id)
    if cp is None or cp.user_id != user_id:
        raise HTTPException(status_code=404, detail="Cookie profile not found")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("", response_model=list[ProfileRead])
def list_profiles(
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> list[ProfileRead]:
    profiles = session.exec(
        select(DownloadProfile)
        .where(DownloadProfile.user_id == user.id)
        .order_by(DownloadProfile.created_at.desc())
    ).all()
    active_id = getattr(user, "active_profile_id", None)
    return [_to_read(p, active_id, _resolve_cookie_name(session, p)) for p in profiles]


@router.post("", response_model=ProfileRead, status_code=201)
def create_profile(
    payload: ProfileCreate,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> ProfileRead:
    count = session.exec(
        select(DownloadProfile).where(DownloadProfile.user_id == user.id)
    ).all()
    if len(count) >= MAX_PROFILES_PER_USER:
        raise HTTPException(
            status_code=400,
            detail=f"You can have at most {MAX_PROFILES_PER_USER} download profiles.",
        )

    _validate_preset(payload.preset)
    _validate_cookie_profile(session, user.id, payload.cookie_profile_id)

    if payload.is_default:
        # find any existing default and clear it; defer so we can get the new id first
        pass

    profile = DownloadProfile(
        user_id=user.id,
        name=payload.name.strip(),
        download_folder=payload.download_folder or None,
        preset=payload.preset or None,
        bandwidth_limit_kbps=payload.bandwidth_limit_kbps,
        cookie_profile_id=payload.cookie_profile_id,
        is_default=payload.is_default,
    )
    session.add(profile)
    session.flush()  # get the id

    if payload.is_default:
        _clear_default(session, user.id, profile.id)
        # auto-activate when setting as default
        user.active_profile_id = profile.id
        session.add(user)

    session.commit()
    session.refresh(profile)
    return _to_read(
        profile,
        getattr(user, "active_profile_id", None),
        _resolve_cookie_name(session, profile),
    )


@router.get("/{profile_id}", response_model=ProfileRead)
def get_profile(
    profile_id: str,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> ProfileRead:
    profile = session.get(DownloadProfile, profile_id)
    if profile is None or profile.user_id != user.id:
        raise HTTPException(status_code=404, detail="Profile not found")
    return _to_read(
        profile,
        getattr(user, "active_profile_id", None),
        _resolve_cookie_name(session, profile),
    )


@router.patch("/{profile_id}", response_model=ProfileRead)
def update_profile(
    profile_id: str,
    payload: ProfileUpdate,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> ProfileRead:
    profile = session.get(DownloadProfile, profile_id)
    if profile is None or profile.user_id != user.id:
        raise HTTPException(status_code=404, detail="Profile not found")

    if payload.name is not None:
        profile.name = payload.name.strip()
    if payload.clear_folder:
        profile.download_folder = None
    elif payload.download_folder is not None:
        profile.download_folder = payload.download_folder or None
    if payload.preset is not None:
        _validate_preset(payload.preset)
        profile.preset = payload.preset or None
    if payload.bandwidth_limit_kbps is not None:
        profile.bandwidth_limit_kbps = payload.bandwidth_limit_kbps
    if payload.clear_cookie_profile:
        profile.cookie_profile_id = None
    elif payload.cookie_profile_id is not None:
        _validate_cookie_profile(session, user.id, payload.cookie_profile_id)
        profile.cookie_profile_id = payload.cookie_profile_id
    if payload.is_default is not None:
        profile.is_default = payload.is_default
        if payload.is_default:
            _clear_default(session, user.id, profile.id)
            user.active_profile_id = profile.id
            session.add(user)

    profile.updated_at = utcnow()
    session.add(profile)
    session.commit()
    session.refresh(profile)
    return _to_read(
        profile,
        getattr(user, "active_profile_id", None),
        _resolve_cookie_name(session, profile),
    )


@router.delete("/{profile_id}", status_code=204)
def delete_profile(
    profile_id: str,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> None:
    profile = session.get(DownloadProfile, profile_id)
    if profile is None or profile.user_id != user.id:
        raise HTTPException(status_code=404, detail="Profile not found")
    # Clear active_profile_id if this was the active one
    if getattr(user, "active_profile_id", None) == profile_id:
        user.active_profile_id = None
        session.add(user)
    session.delete(profile)
    session.commit()


@router.post("/{profile_id}/activate", response_model=ProfileRead)
def activate_profile(
    profile_id: str,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> ProfileRead:
    """Set the profile as the active one for this user."""
    profile = session.get(DownloadProfile, profile_id)
    if profile is None or profile.user_id != user.id:
        raise HTTPException(status_code=404, detail="Profile not found")
    user.active_profile_id = profile_id
    session.add(user)
    session.commit()
    session.refresh(profile)
    return _to_read(profile, profile_id, _resolve_cookie_name(session, profile))


@router.post("/deactivate", status_code=200)
def deactivate_profile(
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> dict:
    """Clear the active profile so jobs use their own explicit settings."""
    user.active_profile_id = None
    session.add(user)
    session.commit()
    return {"active_profile_id": None}
