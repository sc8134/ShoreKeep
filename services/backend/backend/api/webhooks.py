from __future__ import annotations

"""Per-user webhook configuration API.

Each user can register one webhook URL. The pipeline fires it on job
completion (and optionally failure). Payloads are HMAC-SHA256 signed when
a secret is configured.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from ..db import get_session
from ..models import WebhookConfig, User, utcnow
from ..security import UnsafeURLError, assert_public_http_url
from .deps import require_user

router = APIRouter(prefix="/v1/webhook", tags=["webhook"])


class WebhookSet(BaseModel):
    url: str = Field(min_length=10, max_length=2048)
    secret: str | None = Field(default=None, max_length=256)
    on_done: bool = True
    on_failed: bool = False
    enabled: bool = True


class WebhookUpdate(BaseModel):
    url: str | None = Field(default=None, min_length=10, max_length=2048)
    secret: str | None = Field(default=None, max_length=256)
    clear_secret: bool = False
    on_done: bool | None = None
    on_failed: bool | None = None
    enabled: bool | None = None


class WebhookRead(BaseModel):
    id: str
    url: str
    has_secret: bool
    on_done: bool
    on_failed: bool
    enabled: bool
    created_at: datetime
    updated_at: datetime


def _to_read(w: WebhookConfig) -> WebhookRead:
    return WebhookRead(
        id=w.id,
        url=w.url,
        has_secret=bool(w.secret),
        on_done=w.on_done,
        on_failed=w.on_failed,
        enabled=w.enabled,
        created_at=w.created_at,
        updated_at=w.updated_at,
    )


def _validate_url(url: str) -> None:
    try:
        assert_public_http_url(url)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("", response_model=WebhookRead | None)
def get_webhook(
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> WebhookRead | None:
    w = session.exec(
        select(WebhookConfig).where(WebhookConfig.user_id == user.id)
    ).first()
    return _to_read(w) if w else None


@router.put("", response_model=WebhookRead, status_code=200)
def set_webhook(
    payload: WebhookSet,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> WebhookRead:
    _validate_url(payload.url)
    w = session.exec(
        select(WebhookConfig).where(WebhookConfig.user_id == user.id)
    ).first()
    if w is None:
        w = WebhookConfig(user_id=user.id, url=payload.url)
    w.url = payload.url
    w.secret = payload.secret or None
    w.on_done = payload.on_done
    w.on_failed = payload.on_failed
    w.enabled = payload.enabled
    w.updated_at = utcnow()
    session.add(w)
    session.commit()
    session.refresh(w)
    return _to_read(w)


@router.patch("", response_model=WebhookRead)
def update_webhook(
    payload: WebhookUpdate,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> WebhookRead:
    w = session.exec(
        select(WebhookConfig).where(WebhookConfig.user_id == user.id)
    ).first()
    if w is None:
        raise HTTPException(status_code=404, detail="No webhook configured")
    if payload.url is not None:
        _validate_url(payload.url)
        w.url = payload.url
    if payload.clear_secret:
        w.secret = None
    elif payload.secret is not None:
        w.secret = payload.secret
    if payload.on_done is not None:
        w.on_done = payload.on_done
    if payload.on_failed is not None:
        w.on_failed = payload.on_failed
    if payload.enabled is not None:
        w.enabled = payload.enabled
    w.updated_at = utcnow()
    session.add(w)
    session.commit()
    session.refresh(w)
    return _to_read(w)


@router.delete("", status_code=204)
def delete_webhook(
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> None:
    w = session.exec(
        select(WebhookConfig).where(WebhookConfig.user_id == user.id)
    ).first()
    if w is None:
        raise HTTPException(status_code=404, detail="No webhook configured")
    session.delete(w)
    session.commit()
