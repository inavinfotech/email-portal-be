import csv
import io
import json
import uuid
import datetime
import logging
import aiosmtplib
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Optional, List, Dict, Any, Union, Callable, AsyncIterator
from jinja2 import Template as JinjaTemplate
from pydantic import TypeAdapter, EmailStr
from app.db.database import db_helper
from app.schemas.email import BulkRecipient
from app.services.smtp_service import smtp_service
from app.services.template_service import template_service
from app.services.application_service import application_service

logger = logging.getLogger("uvicorn.error")
_email_adapter = TypeAdapter(EmailStr)

def _normalize_recipients(val: Optional[Union[List[str], str]]) -> Optional[str]:
    """Normalize a list or string of emails into a clean comma-separated string."""
    if not val:
        return None
    if isinstance(val, str):
        emails = [e.strip() for e in val.replace(";", ",").split(",") if e.strip()]
        return ", ".join(emails) if emails else None
    elif isinstance(val, list):
        emails = [str(e).strip() for e in val if str(e).strip()]
        return ", ".join(emails) if emails else None
    return None

class EmailService:
    async def _resolve_smtp_config(
        self,
        app_id: Optional[str] = None,
        smtp_config_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Resolve explicit SMTP gateway, app-assigned gateway, or default active gateway."""
        if smtp_config_id:
            selected = await smtp_service.get_smtp_config(
                smtp_config_id, include_decrypted_password=True
            )
            if not selected or not selected.get("is_active"):
                raise ValueError("Selected SMTP gateway was not found or is inactive.")
            return selected

        smtp_config = None
        if app_id:
            app_record = await application_service.get_application_by_id(app_id)
            if app_record and app_record.get("smtp_config_id"):
                smtp_config = await smtp_service.get_smtp_config(
                    app_record["smtp_config_id"], include_decrypted_password=True
                )

        if not smtp_config:
            smtp_config = await smtp_service.get_default_smtp_config(include_decrypted_password=True)
        return smtp_config

    async def send_templated_email(
        self,
        template_slug: str,
        to_email: str,
        variables: dict,
        to_name: Optional[str] = None,
        cc: Optional[Union[List[str], str]] = None,
        bcc: Optional[Union[List[str], str]] = None,
        app_id: Optional[str] = None,
        smtp_config_id: Optional[str] = None,
        metadata: Optional[dict] = None
    ) -> dict:
        template = await template_service.get_template_by_slug(template_slug)
        if not template:
            raise ValueError(f"Template with slug '{template_slug}' not found.")

        rendered = template_service.render_template(template, variables)
        
        return await self._send_and_log(
            to_email=to_email,
            to_name=to_name,
            cc=cc,
            bcc=bcc,
            subject=rendered["subject"],
            html_body=rendered["html_body"],
            text_body=rendered["text_body"],
            app_id=app_id,
            smtp_config_id=smtp_config_id,
            template_id=template["id"],
            metadata=metadata or {}
        )

    async def send_raw_email(
        self,
        to_email: str,
        subject: str,
        html_body: str,
        text_body: Optional[str] = "",
        to_name: Optional[str] = None,
        cc: Optional[Union[List[str], str]] = None,
        bcc: Optional[Union[List[str], str]] = None,
        app_id: Optional[str] = None,
        smtp_config_id: Optional[str] = None,
        metadata: Optional[dict] = None
    ) -> dict:
        return await self._send_and_log(
            to_email=to_email,
            to_name=to_name,
            cc=cc,
            bcc=bcc,
            subject=subject,
            html_body=html_body,
            text_body=text_body or "",
            app_id=app_id,
            smtp_config_id=smtp_config_id,
            template_id=None,
            metadata=metadata or {}
        )

    def _build_email_message(
        self,
        smtp_config: dict,
        to_email: str,
        to_name: Optional[str],
        subject: str,
        html_body: str,
        text_body: str = "",
        cc_str: Optional[str] = None,
        bcc_str: Optional[str] = None,
    ) -> EmailMessage:
        """Build a standards-compliant EmailMessage with Date and Message-ID headers."""
        msg = EmailMessage()
        from_email = smtp_config["from_email"]
        domain = from_email.split("@")[-1] if "@" in from_email else "localhost"
        msg["From"] = f"{smtp_config['from_name']} <{from_email}>"
        msg["To"] = f"{to_name} <{to_email}>" if to_name else to_email
        if cc_str:
            msg["Cc"] = cc_str
        if bcc_str:
            msg["Bcc"] = bcc_str
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=domain)

        if text_body:
            msg.set_content(text_body)
            msg.add_alternative(html_body, subtype="html")
        else:
            msg.set_content(html_body, subtype="html")
        return msg

    async def _send_and_log(
        self,
        to_email: str,
        to_name: Optional[str],
        subject: str,
        html_body: str,
        text_body: str,
        app_id: Optional[str],
        template_id: Optional[str],
        metadata: dict,
        cc: Optional[Union[List[str], str]] = None,
        bcc: Optional[Union[List[str], str]] = None,
        smtp_config_id: Optional[str] = None,
    ) -> dict:
        log_id = str(uuid.uuid4())
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()

        cc_str = _normalize_recipients(cc)
        bcc_str = _normalize_recipients(bcc)

        smtp_config = await self._resolve_smtp_config(app_id=app_id, smtp_config_id=smtp_config_id)

        if not smtp_config:
            error_msg = "No active SMTP configuration found in dashboard settings."
            await self._create_log(log_id, app_id, template_id, None, to_email, to_name, cc_str, bcc_str, subject, "failed", error_msg, metadata, now)
            raise RuntimeError(error_msg)

        msg = self._build_email_message(
            smtp_config=smtp_config,
            to_email=to_email,
            to_name=to_name,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
            cc_str=cc_str,
            bcc_str=bcc_str,
        )

        status = "sent"
        error_message = None
        sent_at = now

        try:
            smtp = aiosmtplib.SMTP(
                hostname=smtp_config["host"],
                port=smtp_config["port"],
                use_tls=smtp_config["use_ssl"],
                start_tls=smtp_config["use_tls"] if not smtp_config["use_ssl"] else False,
                timeout=15
            )
            await smtp.connect()
            await smtp.login(smtp_config["username"], smtp_config["plain_password"])
            await smtp.send_message(msg)
            await smtp.quit()
        except Exception as e:
            status = "failed"
            error_message = str(e)
            logger.error(f"Email delivery error: {error_message}")

        await self._create_log(
            log_id, app_id, template_id, smtp_config["id"],
            to_email, to_name, cc_str, bcc_str, subject, status, error_message, metadata, now, sent_at if status == "sent" else None
        )

        return {
            "status": status,
            "log_id": log_id,
            "recipient": to_email,
            "message": "Email sent successfully" if status == "sent" else f"Email failed: {error_message}"
        }

    async def _create_log(
        self, log_id, app_id, template_id, smtp_config_id,
        recipient_email, recipient_name, cc, bcc, subject, status, error_message, metadata, created_at, sent_at=None
    ):
        async with db_helper.get_db_connection() as db:
            await db.execute("""
            INSERT INTO email_logs (
                id, app_id, template_id, smtp_config_id, recipient_email, recipient_name,
                cc, bcc, subject, status, error_message, metadata, sent_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                log_id, app_id, template_id, smtp_config_id,
                recipient_email, recipient_name, cc, bcc,
                subject, status, error_message,
                json.dumps(metadata), sent_at, created_at
            ))
            await db.commit()

    async def list_logs(
        self,
        app_id: Optional[str] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 50,
        offset: int = 0
    ) -> List[dict]:
        async with db_helper.get_db_connection() as db:
            query = """
            SELECT 
                el.*,
                a.name AS app_name,
                a.api_key AS api_key,
                s.name AS smtp_name,
                s.from_email AS smtp_from_email,
                t.name AS template_name
            FROM email_logs el
            LEFT JOIN applications a ON el.app_id = a.id
            LEFT JOIN smtp_configs s ON el.smtp_config_id = s.id
            LEFT JOIN email_templates t ON el.template_id = t.id
            WHERE 1=1
            """
            params = []

            if app_id:
                query += " AND el.app_id = ?"
                params.append(app_id)

            if status:
                query += " AND el.status = ?"
                params.append(status)

            if search:
                query += " AND (el.recipient_email LIKE ? OR el.subject LIKE ? OR a.name LIKE ? OR a.api_key LIKE ? OR el.cc LIKE ? OR el.bcc LIKE ?)"
                search_term = f"%{search}%"
                params.extend([search_term, search_term, search_term, search_term, search_term, search_term])

            query += " ORDER BY el.created_at DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])

            cursor = await db.execute(query, params)
            rows = await cursor.fetchall()
            result = []
            for row in rows:
                d = dict(row)
                try:
                    d["metadata"] = json.loads(d["metadata"]) if isinstance(d["metadata"], str) else {}
                except Exception:
                    d["metadata"] = {}
                if not d.get("app_name"):
                    d["app_name"] = "Dashboard Direct" if not d.get("app_id") else "External App"
                result.append(d)
            return result

    def parse_bulk_csv(
        self,
        csv_text: str,
        default_variables: Optional[Dict[str, Any]] = None,
    ) -> List[BulkRecipient]:
        """Parse an uploaded CSV string into validated BulkRecipient records."""
        cleaned = csv_text.lstrip("\ufeff").strip()
        if not cleaned:
            raise ValueError("Uploaded CSV file is empty.")

        reader = csv.DictReader(io.StringIO(cleaned))
        if not reader.fieldnames:
            raise ValueError("CSV file must include a header row (e.g. to_email).")

        field_map = {f.strip().lower(): f for f in reader.fieldnames if f and f.strip()}
        email_col = (
            field_map.get("to_email")
            or field_map.get("email")
            or field_map.get("recipient_email")
            or field_map.get("mail")
        )
        if not email_col:
            raise ValueError("CSV must contain a 'to_email' or 'email' column.")

        name_col = (
            field_map.get("to_name")
            or field_map.get("name")
            or field_map.get("recipient_name")
            or field_map.get("full_name")
        )
        cc_col = field_map.get("cc")
        bcc_col = field_map.get("bcc")
        reserved_cols = {c for c in (email_col, name_col, cc_col, bcc_col) if c}

        defaults = default_variables or {}
        recipients: List[BulkRecipient] = []
        seen_emails = set()

        for row_idx, row in enumerate(reader, start=2):
            raw_email = (row.get(email_col) or "").strip()
            if not raw_email:
                continue
            try:
                valid_email = str(_email_adapter.validate_python(raw_email))
            except Exception:
                raise ValueError(f"Invalid email address '{raw_email}' on CSV row {row_idx}.")

            email_key = valid_email.lower()
            if email_key in seen_emails:
                continue
            seen_emails.add(email_key)

            row_vars = dict(defaults)
            for col in reader.fieldnames:
                if not col or col in reserved_cols:
                    continue
                val = (row.get(col) or "").strip()
                if val != "":
                    row_vars[col.strip()] = val

            recipients.append(
                BulkRecipient(
                    to_email=valid_email,
                    to_name=(row.get(name_col) or "").strip() or None if name_col else None,
                    cc=(row.get(cc_col) or "").strip() or None if cc_col else None,
                    bcc=(row.get(bcc_col) or "").strip() or None if bcc_col else None,
                    variables=row_vars,
                )
            )

        if not recipients:
            raise ValueError("No valid recipients found in the uploaded CSV.")
        return recipients

    async def _connect_bulk_smtp(self, smtp_config: dict) -> tuple[Optional[aiosmtplib.SMTP], Optional[str]]:
        smtp = aiosmtplib.SMTP(
            hostname=smtp_config["host"],
            port=smtp_config["port"],
            use_tls=smtp_config["use_ssl"],
            start_tls=smtp_config["use_tls"] if not smtp_config["use_ssl"] else False,
            timeout=20,
        )
        try:
            await smtp.connect()
            await smtp.login(smtp_config["username"], smtp_config["plain_password"])
            return smtp, None
        except Exception as conn_err:
            logger.error(f"Bulk SMTP connection failed: {conn_err}")
            return None, str(conn_err)

    async def _prepare_bulk_smtp(
        self,
        recipients: list,
        app_id: Optional[str] = None,
        smtp_config_id: Optional[str] = None,
    ) -> dict:
        if not recipients:
            raise ValueError("At least one recipient is required for bulk email sending.")
        smtp_config = await self._resolve_smtp_config(app_id=app_id, smtp_config_id=smtp_config_id)
        if not smtp_config:
            raise RuntimeError("No active SMTP configuration found in dashboard settings.")
        return smtp_config

    async def prepare_bulk_templated(
        self,
        template_slug: str,
        recipients: list,
        app_id: Optional[str] = None,
        smtp_config_id: Optional[str] = None,
    ) -> tuple[dict, str, Callable[[dict], dict]]:
        """Validate template & SMTP gateway before starting a bulk templated dispatch."""
        template = await template_service.get_template_by_slug(template_slug)
        if not template:
            raise ValueError(f"Template with slug '{template_slug}' not found.")
        smtp_config = await self._prepare_bulk_smtp(
            recipients=recipients, app_id=app_id, smtp_config_id=smtp_config_id
        )
        return (
            smtp_config,
            template["id"],
            lambda vars_: template_service.render_template(template, vars_),
        )

    async def prepare_bulk_raw(
        self,
        subject: str,
        html_body: str,
        text_body: str,
        recipients: list,
        app_id: Optional[str] = None,
        smtp_config_id: Optional[str] = None,
    ) -> tuple[dict, None, Callable[[dict], dict]]:
        """Validate Jinja placeholders & SMTP gateway before starting a bulk raw dispatch."""
        subject_tmpl = JinjaTemplate(subject)
        html_tmpl = JinjaTemplate(html_body)
        text_tmpl = JinjaTemplate(text_body or "")
        smtp_config = await self._prepare_bulk_smtp(
            recipients=recipients, app_id=app_id, smtp_config_id=smtp_config_id
        )

        def _render(vars_: dict) -> dict:
            return {
                "subject": subject_tmpl.render(**vars_),
                "html_body": html_tmpl.render(**vars_),
                "text_body": text_tmpl.render(**vars_),
            }

        return smtp_config, None, _render

    async def iter_bulk_messages(
        self,
        recipients: list,
        render_fn: Callable[[dict], dict],
        smtp_config: dict,
        template_id: Optional[str] = None,
        app_id: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> AsyncIterator[dict]:
        """Yield start, per-recipient progress, and completion events while sending bulk emails."""
        total = len(recipients)
        processed = 0
        sent_count = 0
        failed_count = 0

        yield {
            "type": "start",
            "total": total,
            "processed": 0,
            "sent_count": 0,
            "failed_count": 0,
        }

        smtp, conn_err = await self._connect_bulk_smtp(smtp_config)
        meta = metadata or {}

        try:
            for rec in recipients:
                log_id = str(uuid.uuid4())
                now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                cc_str = _normalize_recipients(rec.cc)
                bcc_str = _normalize_recipients(rec.bcc)

                try:
                    rendered = render_fn(rec.variables or {})
                except Exception as render_err:
                    err_msg = f"Template rendering failed: {render_err}"
                    await self._create_log(
                        log_id, app_id, template_id, smtp_config["id"],
                        rec.to_email, rec.to_name, cc_str, bcc_str,
                        "(Render Error)", "failed", err_msg, meta, now, None,
                    )
                    processed += 1
                    failed_count += 1
                    yield {
                        "type": "progress",
                        "total": total,
                        "processed": processed,
                        "sent_count": sent_count,
                        "failed_count": failed_count,
                        "result": {
                            "status": "failed",
                            "log_id": log_id,
                            "recipient": rec.to_email,
                            "message": f"Email failed: {err_msg}",
                        },
                    }
                    continue

                msg = self._build_email_message(
                    smtp_config=smtp_config,
                    to_email=rec.to_email,
                    to_name=rec.to_name,
                    subject=rendered["subject"],
                    html_body=rendered["html_body"],
                    text_body=rendered.get("text_body") or "",
                    cc_str=cc_str,
                    bcc_str=bcc_str,
                )

                status = "sent" if smtp else "failed"
                err_msg = None if smtp else f"SMTP connection failed: {conn_err}"
                if smtp:
                    try:
                        await smtp.send_message(msg)
                    except Exception as send_err:
                        # Attempt one reconnect if the socket dropped mid-batch
                        if not smtp.is_connected:
                            smtp, re_err = await self._connect_bulk_smtp(smtp_config)
                            if smtp:
                                try:
                                    await smtp.send_message(msg)
                                    send_err = None
                                except Exception as retry_err:
                                    send_err = retry_err
                            else:
                                send_err = re_err or send_err
                        if send_err is not None:
                            status = "failed"
                            err_msg = str(send_err)

                await self._create_log(
                    log_id, app_id, template_id, smtp_config["id"],
                    rec.to_email, rec.to_name, cc_str, bcc_str,
                    rendered["subject"], status, err_msg, meta, now,
                    now if status == "sent" else None,
                )

                processed += 1
                if status == "sent":
                    sent_count += 1
                else:
                    failed_count += 1

                yield {
                    "type": "progress",
                    "total": total,
                    "processed": processed,
                    "sent_count": sent_count,
                    "failed_count": failed_count,
                    "result": {
                        "status": status,
                        "log_id": log_id,
                        "recipient": rec.to_email,
                        "message": "Email sent successfully" if status == "sent" else f"Email failed: {err_msg}",
                    },
                }
        finally:
            if smtp:
                try:
                    await smtp.quit()
                except Exception:
                    pass

        yield {
            "type": "complete",
            "total": total,
            "processed": processed,
            "sent_count": sent_count,
            "failed_count": failed_count,
        }

    async def _collect_bulk_messages(
        self,
        recipients: list,
        render_fn: Callable[[dict], dict],
        smtp_config: dict,
        template_id: Optional[str] = None,
        app_id: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> list:
        results = []
        async for event in self.iter_bulk_messages(
            recipients=recipients,
            render_fn=render_fn,
            smtp_config=smtp_config,
            template_id=template_id,
            app_id=app_id,
            metadata=metadata,
        ):
            if event.get("type") == "progress":
                results.append(event["result"])
        return results

    async def send_bulk_templated(
        self,
        template_slug: str,
        recipients: list,
        app_id: Optional[str] = None,
        smtp_config_id: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> list:
        """Send bulk templated emails reusing a single SMTP connection across recipients."""
        smtp_config, template_id, render_fn = await self.prepare_bulk_templated(
            template_slug=template_slug,
            recipients=recipients,
            app_id=app_id,
            smtp_config_id=smtp_config_id,
        )
        return await self._collect_bulk_messages(
            recipients=recipients,
            render_fn=render_fn,
            smtp_config=smtp_config,
            template_id=template_id,
            app_id=app_id,
            metadata=metadata,
        )

    async def send_bulk_raw(
        self,
        subject: str,
        html_body: str,
        text_body: str,
        recipients: list,
        app_id: Optional[str] = None,
        smtp_config_id: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> list:
        """Send bulk raw HTML emails, optionally interpolating {{variable}} placeholders."""
        smtp_config, template_id, render_fn = await self.prepare_bulk_raw(
            subject=subject,
            html_body=html_body,
            text_body=text_body,
            recipients=recipients,
            app_id=app_id,
            smtp_config_id=smtp_config_id,
        )
        return await self._collect_bulk_messages(
            recipients=recipients,
            render_fn=render_fn,
            smtp_config=smtp_config,
            template_id=template_id,
            app_id=app_id,
            metadata=metadata,
        )

    async def count_logs(
        self,
        app_id: Optional[str] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
    ) -> int:
        async with db_helper.get_db_connection() as db:
            query = "SELECT COUNT(*) FROM email_logs el LEFT JOIN applications a ON el.app_id = a.id WHERE 1=1"
            params = []
            if app_id:
                query += " AND el.app_id = ?"
                params.append(app_id)
            if status:
                query += " AND el.status = ?"
                params.append(status)
            if search:
                query += " AND (el.recipient_email LIKE ? OR el.subject LIKE ? OR a.name LIKE ? OR a.api_key LIKE ? OR el.cc LIKE ? OR el.bcc LIKE ?)"
                term = f"%{search}%"
                params.extend([term] * 6)
            cursor = await db.execute(query, params)
            row = await cursor.fetchone()
            return int(row[0] if row else 0)

    async def get_log_stats(self) -> dict:
        today_start = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d 00:00:00")
        async with db_helper.get_db_connection() as db:
            cursor = await db.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END), 0) AS sent,
                    COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed,
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0) AS today
                FROM email_logs
                """,
                (today_start,),
            )
            row = await cursor.fetchone()
            total = int(row["total"] or 0)
            sent = int(row["sent"] or 0)
            failed = int(row["failed"] or 0)
            today = int(row["today"] or 0)

            return {
                "total_emails": total,
                "total_sent": sent,
                "total_failed": failed,
                "sent_today": today,
                "success_rate": round((sent / total * 100), 1) if total > 0 else 100.0,
            }

    async def get_dashboard_summary(self) -> dict:
        stats = await self.get_log_stats()
        async with db_helper.get_db_connection() as db:
            t_count = (await (await db.execute("SELECT COUNT(*) FROM email_templates")).fetchone())[0]
            a_count = (await (await db.execute("SELECT COUNT(*) FROM applications")).fetchone())[0]
            smtp_row = await (
                await db.execute("SELECT id, name, host, from_email, is_default FROM smtp_configs WHERE is_active = 1 ORDER BY is_default DESC LIMIT 1")
            ).fetchone()
        recent = await self.list_logs(limit=6, offset=0)
        return {
            **stats,
            "template_count": int(t_count or 0),
            "app_count": int(a_count or 0),
            "active_smtp": dict(smtp_row) if smtp_row else None,
            "recent_logs": recent,
        }

email_service = EmailService()
