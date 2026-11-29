from __future__ import annotations

"""Scheduled bandwidth limits API.

Users can create time-of-day slots with specific KB/s caps. The worker
checks these every minute and updates the global bandwidth limit to the most
restrictive active slot. Slots that do not cover the current hour are ignored.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from ..db import get_session
from ..models import ScheduledBandwidth, User, utcnow
from .deps import require_user

router = APIRouter(prefix="/v1/schedule/bandwidth", tags=["schedule"])

MAX_SLOTS_PER_USER = 24


class SlotCreate(BaseModel):
    label: str = Field(default="", max_length=64)
    start_hour: int = Field(ge=0, le=23)
    end_hour: int = Field(ge=0, le=23)
    limit_kbps: float = Field(ge=0)
    enabled: bool = True


class SlotUpdate(BaseModel):
    label: str | None = Field(default=None, max_length=64)
    start_hour: int | None = Field(default=None, ge=0, le=23)
    end_hour: int | None = Field(default=None, ge=0, le=23)
    limit_kbps: float | None = Field(default=None, ge=0)
    enabled: bool | None = None


class SlotRead(BaseModel):
    id: str
    label: str
    start_hour: int
    end_hour: int
    limit_kbps: float
    enabled: bool
    created_at: datetime


def _to_read(s: ScheduledBandwidth) -> SlotRead:
    return SlotRead(
        id=s.id,
        label=s.label,
        start_hour=s.start_hour,
        end_hour=s.end_hour,
        limit_kbps=s.limit_kbps,
        enabled=s.enabled,
        created_at=s.created_at,
    )


@router.get("", response_model=list[SlotRead])
def list_slots(
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> list[SlotRead]:
    slots = session.exec(
        select(ScheduledBandwidth)
        .where(ScheduledBandwidth.user_id == user.id)
        .order_by(ScheduledBandwidth.start_hour)
    ).all()
    return [_to_read(s) for s in slots]


@router.post("", response_model=SlotRead, status_code=201)
def create_slot(
    payload: SlotCreate,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> SlotRead:
    count = session.exec(
        select(ScheduledBandwidth).where(ScheduledBandwidth.user_id == user.id)
    ).all()
    if len(count) >= MAX_SLOTS_PER_USER:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum {MAX_SLOTS_PER_USER} bandwidth schedule slots allowed.",
        )
    slot = ScheduledBandwidth(
        user_id=user.id,
        label=payload.label,
        start_hour=payload.start_hour,
        end_hour=payload.end_hour,
        limit_kbps=payload.limit_kbps,
        enabled=payload.enabled,
    )
    session.add(slot)
    session.commit()
    session.refresh(slot)
    return _to_read(slot)


@router.patch("/{slot_id}", response_model=SlotRead)
def update_slot(
    slot_id: str,
    payload: SlotUpdate,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> SlotRead:
    slot = session.get(ScheduledBandwidth, slot_id)
    if slot is None or slot.user_id != user.id:
        raise HTTPException(status_code=404, detail="Schedule slot not found")
    if payload.label is not None:
        slot.label = payload.label
    if payload.start_hour is not None:
        slot.start_hour = payload.start_hour
    if payload.end_hour is not None:
        slot.end_hour = payload.end_hour
    if payload.limit_kbps is not None:
        slot.limit_kbps = payload.limit_kbps
    if payload.enabled is not None:
        slot.enabled = payload.enabled
    session.add(slot)
    session.commit()
    session.refresh(slot)
    return _to_read(slot)


@router.delete("/{slot_id}", status_code=204)
def delete_slot(
    slot_id: str,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> None:
    slot = session.get(ScheduledBandwidth, slot_id)
    if slot is None or slot.user_id != user.id:
        raise HTTPException(status_code=404, detail="Schedule slot not found")
    session.delete(slot)
    session.commit()
