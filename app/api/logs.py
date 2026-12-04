from fastapi import APIRouter, Depends, Query, Response
from typing import List, Optional
from app.schemas.email import EmailLogResponse
from app.services.email_service import email_service
from app.auth.deps import require_human_auth

router = APIRouter(prefix="/logs", tags=["Email Logs"], dependencies=[Depends(require_human_auth)])

@router.get("", response_model=List[EmailLogResponse])
async def list_logs(
    response: Response,
    app_id: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    total = await email_service.count_logs(app_id=app_id, status=status, search=search)
    response.headers["X-Total-Count"] = str(total)
    return await email_service.list_logs(app_id=app_id, status=status, search=search, limit=limit, offset=offset)

@router.get("/stats")
async def get_stats():
    return await email_service.get_log_stats()

@router.get("/summary")
async def get_dashboard_summary():
    return await email_service.get_dashboard_summary()
