from typing import Any, Dict

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.auth.deps import require_human_auth
from app.core.config import settings
from app.db.database import db_helper
from app.shared.settings_store import get_settings_map_async, upsert_settings_map_async

router = APIRouter(prefix="/settings", tags=["Settings"], dependencies=[Depends(require_human_auth)])

DEFAULT_EMAIL_SETTINGS: Dict[str, Any] = {
    "otp_length": settings.OTP_LENGTH,
    "otp_expiry_minutes": settings.OTP_EXPIRY_MINUTES,
    "otp_max_attempts": settings.OTP_MAX_ATTEMPTS,
    "default_rate_limit_rpm": 60,
    "smtp_timeout_seconds": 15,
}


class EmailSettingsUpdate(BaseModel):
    otp_length: int | None = None
    otp_expiry_minutes: int | None = None
    otp_max_attempts: int | None = None
    default_rate_limit_rpm: int | None = None
    smtp_timeout_seconds: int | None = None


@router.get("", response_model=Dict[str, Any])
async def get_email_settings():
    async with db_helper.get_db_connection() as db:
        return await get_settings_map_async(db, DEFAULT_EMAIL_SETTINGS)


@router.put("", response_model=Dict[str, Any])
async def update_email_settings(payload: EmailSettingsUpdate):
    async with db_helper.get_db_connection() as db:
        return await upsert_settings_map_async(
            db, payload.model_dump(exclude_none=True), DEFAULT_EMAIL_SETTINGS
        )

