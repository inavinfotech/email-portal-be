import json
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from app.schemas.email import (
    SendTemplatedEmailRequest,
    SendRawEmailRequest,
    SendBulkEmailRequest,
    SendBulkRawEmailRequest,
    EmailSendResponse,
    BulkEmailResponse,
)
from app.services.email_service import email_service
from app.auth.deps import get_authenticated_user

router = APIRouter(prefix="/send", tags=["Send Emails"])

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _format_sse(event_type: str, payload: dict) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload)}\n\n"


def _sse_bulk_response(
    request: Request,
    *,
    recipients: list,
    render_fn,
    smtp_config: dict,
    template_id: Optional[str],
    app_id: Optional[str],
    metadata: Optional[dict] = None,
) -> StreamingResponse:
    """Create an SSE StreamingResponse that closes automatically once bulk sending completes."""

    async def event_generator():
        try:
            async for event in email_service.iter_bulk_messages(
                recipients=recipients,
                render_fn=render_fn,
                smtp_config=smtp_config,
                template_id=template_id,
                app_id=app_id,
                metadata=metadata,
            ):
                if await request.is_disconnected():
                    break
                yield _format_sse(event["type"], event)
        except Exception as exc:
            yield _format_sse("error", {"type": "error", "detail": str(exc)})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


def _parse_upload_inputs(
    raw_bytes: bytes,
    default_variables: Optional[str],
):
    try:
        csv_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        csv_text = raw_bytes.decode("latin-1")

    parsed_defaults = json.loads(default_variables) if default_variables else {}
    if not isinstance(parsed_defaults, dict):
        raise ValueError("default_variables must be a JSON object.")

    return email_service.parse_bulk_csv(csv_text, default_variables=parsed_defaults)


def _resolve_client_context(current_client: dict, req_smtp_config_id: Optional[str]):
    is_human = current_client.get("type") == "user"
    app_id = current_client.get("id") if not is_human else None
    smtp_config_id = req_smtp_config_id if is_human else None
    return app_id, smtp_config_id


def _summarize_bulk_results(results: list) -> dict:
    sent_count = sum(1 for r in results if r.get("status") == "sent")
    failed_count = len(results) - sent_count
    return {
        "total": len(results),
        "sent_count": sent_count,
        "failed_count": failed_count,
        "results": results,
    }


@router.post("", response_model=EmailSendResponse)
async def send_templated_email(req: SendTemplatedEmailRequest, current_client: dict = Depends(get_authenticated_user)):
    app_id, smtp_config_id = _resolve_client_context(current_client, req.smtp_config_id)
    try:
        res = await email_service.send_templated_email(
            template_slug=req.template_slug,
            to_email=req.to_email,
            to_name=req.to_name,
            cc=req.cc,
            bcc=req.bcc,
            variables=req.variables,
            app_id=app_id,
            smtp_config_id=smtp_config_id,
            metadata=req.metadata
        )
        return res
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/raw", response_model=EmailSendResponse)
async def send_raw_email(req: SendRawEmailRequest, current_client: dict = Depends(get_authenticated_user)):
    app_id, smtp_config_id = _resolve_client_context(current_client, req.smtp_config_id)
    try:
        res = await email_service.send_raw_email(
            to_email=req.to_email,
            to_name=req.to_name,
            cc=req.cc,
            bcc=req.bcc,
            subject=req.subject,
            html_body=req.html_body,
            text_body=req.text_body,
            app_id=app_id,
            smtp_config_id=smtp_config_id,
            metadata=req.metadata
        )
        return res
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/bulk", response_model=BulkEmailResponse)
async def send_bulk_emails(req: SendBulkEmailRequest, current_client: dict = Depends(get_authenticated_user)):
    app_id, smtp_config_id = _resolve_client_context(current_client, req.smtp_config_id)
    try:
        results = await email_service.send_bulk_templated(
            template_slug=req.template_slug,
            recipients=req.recipients,
            app_id=app_id,
            smtp_config_id=smtp_config_id,
            metadata=req.metadata,
        )
        return _summarize_bulk_results(results)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/bulk/stream")
async def stream_bulk_emails(
    req: SendBulkEmailRequest,
    request: Request,
    current_client: dict = Depends(get_authenticated_user),
):
    """Stream per-email bulk dispatch progress over SSE and close on completion."""
    app_id, smtp_config_id = _resolve_client_context(current_client, req.smtp_config_id)
    try:
        smtp_config, template_id, render_fn = await email_service.prepare_bulk_templated(
            template_slug=req.template_slug,
            recipients=req.recipients,
            app_id=app_id,
            smtp_config_id=smtp_config_id,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    return _sse_bulk_response(
        request,
        recipients=req.recipients,
        render_fn=render_fn,
        smtp_config=smtp_config,
        template_id=template_id,
        app_id=app_id,
        metadata=req.metadata,
    )


@router.post("/bulk/raw", response_model=BulkEmailResponse)
async def send_bulk_raw_emails(req: SendBulkRawEmailRequest, current_client: dict = Depends(get_authenticated_user)):
    app_id, smtp_config_id = _resolve_client_context(current_client, req.smtp_config_id)
    try:
        results = await email_service.send_bulk_raw(
            subject=req.subject,
            html_body=req.html_body,
            text_body=req.text_body or "",
            recipients=req.recipients,
            app_id=app_id,
            smtp_config_id=smtp_config_id,
            metadata=req.metadata,
        )
        return _summarize_bulk_results(results)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/bulk/raw/stream")
async def stream_bulk_raw_emails(
    req: SendBulkRawEmailRequest,
    request: Request,
    current_client: dict = Depends(get_authenticated_user),
):
    """Stream per-email raw HTML bulk dispatch progress over SSE and close on completion."""
    app_id, smtp_config_id = _resolve_client_context(current_client, req.smtp_config_id)
    try:
        smtp_config, template_id, render_fn = await email_service.prepare_bulk_raw(
            subject=req.subject,
            html_body=req.html_body,
            text_body=req.text_body or "",
            recipients=req.recipients,
            app_id=app_id,
            smtp_config_id=smtp_config_id,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    return _sse_bulk_response(
        request,
        recipients=req.recipients,
        render_fn=render_fn,
        smtp_config=smtp_config,
        template_id=template_id,
        app_id=app_id,
        metadata=req.metadata,
    )


@router.post("/bulk/upload", response_model=BulkEmailResponse)
async def send_bulk_csv_upload(
    file: UploadFile = File(...),
    template_slug: Optional[str] = Form(None),
    subject: Optional[str] = Form(None),
    html_body: Optional[str] = Form(None),
    text_body: Optional[str] = Form(""),
    smtp_config_id: Optional[str] = Form(None),
    default_variables: Optional[str] = Form("{}"),
    current_client: dict = Depends(get_authenticated_user),
):
    """Upload a CSV file of recipients and dispatch bulk templated or raw HTML emails."""
    app_id, resolved_smtp_id = _resolve_client_context(current_client, smtp_config_id or None)
    try:
        raw_bytes = await file.read()
        recipients = _parse_upload_inputs(raw_bytes, default_variables)

        if template_slug:
            results = await email_service.send_bulk_templated(
                template_slug=template_slug,
                recipients=recipients,
                app_id=app_id,
                smtp_config_id=resolved_smtp_id,
            )
        elif subject and html_body:
            results = await email_service.send_bulk_raw(
                subject=subject,
                html_body=html_body,
                text_body=text_body or "",
                recipients=recipients,
                app_id=app_id,
                smtp_config_id=resolved_smtp_id,
            )
        else:
            raise ValueError("Provide either template_slug or both subject and html_body.")

        return _summarize_bulk_results(results)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/bulk/upload/stream")
async def stream_bulk_csv_upload(
    request: Request,
    file: UploadFile = File(...),
    template_slug: Optional[str] = Form(None),
    subject: Optional[str] = Form(None),
    html_body: Optional[str] = Form(None),
    text_body: Optional[str] = Form(""),
    smtp_config_id: Optional[str] = Form(None),
    default_variables: Optional[str] = Form("{}"),
    current_client: dict = Depends(get_authenticated_user),
):
    """Upload a CSV file and stream per-email bulk dispatch progress over SSE."""
    app_id, resolved_smtp_id = _resolve_client_context(current_client, smtp_config_id or None)
    try:
        raw_bytes = await file.read()
        recipients = _parse_upload_inputs(raw_bytes, default_variables)

        if template_slug:
            smtp_config, template_id, render_fn = await email_service.prepare_bulk_templated(
                template_slug=template_slug,
                recipients=recipients,
                app_id=app_id,
                smtp_config_id=resolved_smtp_id,
            )
        elif subject and html_body:
            smtp_config, template_id, render_fn = await email_service.prepare_bulk_raw(
                subject=subject,
                html_body=html_body,
                text_body=text_body or "",
                recipients=recipients,
                app_id=app_id,
                smtp_config_id=resolved_smtp_id,
            )
        else:
            raise ValueError("Provide either template_slug or both subject and html_body.")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    return _sse_bulk_response(
        request,
        recipients=recipients,
        render_fn=render_fn,
        smtp_config=smtp_config,
        template_id=template_id,
        app_id=app_id,
    )

