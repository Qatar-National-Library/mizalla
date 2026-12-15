"""REST API endpoints for Bulk Services (Emailer, SMS, Messenger).

Reuses the existing Form POST validation, job tracking, audit logging, and
background worker pipelines, while supporting:
- Render-only mode when ``recipients`` is omitted, null, or empty:
  - Single PDF only -> raw ``application/pdf`` binary
  - Multiple PDFs only -> ``application/zip`` archive
  - Otherwise (``email_body`` present, etc.) -> JSON with substituted text & base64 files
- Send mode when ``recipients`` is provided -> JSON array of per-recipient
  ``{"recipient": ..., "sent": true/false, "error": "..."}`` results.
"""

from __future__ import annotations

import base64
import io
import json
import mimetypes
import secrets
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from flask import Response, current_app, jsonify, request
from werkzeug.utils import secure_filename

from . import bulk_email, bulk_sms, whatsapp
from .extensions import db
from .feature_access import has_feature_access
from .models import (
    FEATURE_BULK_EMAIL,
    FEATURE_BULK_SMS,
    FEATURE_BULK_WHATSAPP,
    BulkEmailJob,
    GowaDevice,
    GowaDeviceAccess,
    SmsJob,
    WhatsAppJob,
)
from .service_audit import record_service_audit
from .settings import get_setting
from .shared import (
    clean_html,
    is_cleanable_html,
    substitute_attachment,
    substitute_template,
)


def _allowed_cors_origins() -> list[str]:
    raw = (get_setting("bulk_api_cors_origins") or "").strip()
    if not raw:
        raw = str(current_app.config.get("BULK_API_CORS_ORIGINS", "*") or "*").strip()
    if not raw:
        return ["*"]
    return [o.strip().rstrip("/") for o in raw.replace("\n", ",").split(",") if o.strip()]


def _apply_cors_headers(response):
    allowed = _allowed_cors_origins()
    origin = (request.headers.get("Origin") or "").strip().rstrip("/")
    if "*" in allowed:
        response.headers["Access-Control-Allow-Origin"] = "*"
    elif origin and origin in allowed:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
    response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-API-Key"
    response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    response.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
    return response


def _cors_json(payload, status: int = 200):
    resp = jsonify(payload)
    resp.status_code = status
    return _apply_cors_headers(resp)


def _parse_bool(val, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"true", "1", "yes", "on"}


def _parse_json_or_csv_list(raw) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if x is not None and str(x).strip()]
        return items if items else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s.lower() == "null":
            return None
        if s.startswith("["):
            parsed = json.loads(s)
            if parsed is None:
                return None
            if not isinstance(parsed, list):
                raise ValueError("'recipients' must be a JSON array.")
            items = [str(x).strip() for x in parsed if x is not None and str(x).strip()]
            return items if items else None
        items = [p.strip() for p in s.split(",") if p.strip()]
        return items if items else None
    raise ValueError("'recipients' must be a JSON array or comma-separated string.")


def _parse_variables(raw) -> list[dict]:
    if raw is None:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s.lower() == "null":
            return []
        raw = json.loads(s)
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("Each entry in 'variables' must be a key-value JSON object.")
        return raw
    raise ValueError("'variables' must be a JSON array of key-value objects.")


def _parse_bulk_request(allowed_extensions: set[str]) -> tuple[dict | None, tuple | None]:
    """Parse multipart/form-data or application/json request into normalized dict."""
    is_json = request.is_json and not request.form and not request.files
    data = (request.get_json(silent=True) or {}) if is_json else request.form

    email_body = (
        data.get("email_body")
        if data.get("email_body") is not None
        else (data.get("body") if data.get("body") is not None else data.get("message", ""))
    )
    email_body = "" if email_body is None else str(email_body)

    subject = str(data.get("subject") or "").strip()
    if len(subject) > 100:
        return None, _cors_json({"error": "Subject cannot exceed 100 characters."}, 400)

    sender = str(data.get("sender") or "").strip()
    if len(sender) > 50:
        return None, _cors_json({"error": "Sender cannot exceed 50 characters."}, 400)

    device_id = str(data.get("device_id") or "").strip()

    lock_raw = data.get("lock_pdf") if "lock_pdf" in data else data.get("lock_substituted_pdf")
    lock_pdf = _parse_bool(lock_raw, default=True)

    align_raw = (
        data.get("alignment")
        or data.get("pdf_alignment")
        or data.get("pdf_text_alignment")
        or "center"
    )
    pdf_alignment = str(align_raw).strip().lower() or "center"

    try:
        recipients = _parse_json_or_csv_list(data.get("recipients"))
    except (ValueError, json.JSONDecodeError) as exc:
        return None, _cors_json({"error": f"Invalid 'recipients': {exc}"}, 400)

    try:
        variables = _parse_variables(data.get("variables"))
    except (ValueError, json.JSONDecodeError) as exc:
        return None, _cors_json({"error": f"Invalid 'variables': {exc}"}, 400)

    files: list[tuple[str, bytes]] = []
    if is_json:
        raw_files = data.get("files") or []
        if isinstance(raw_files, dict):
            raw_files = [raw_files]
        if not isinstance(raw_files, list):
            return None, _cors_json({"error": "'files' must be a list of {filename, content_base64} objects."}, 400)
        for idx, item in enumerate(raw_files):
            if not isinstance(item, dict) or not item.get("filename"):
                return None, _cors_json({"error": f"File entry #{idx + 1} requires 'filename'."}, 400)
            filename = secure_filename(str(item["filename"]))
            ext = Path(filename).suffix.lower()
            if ext not in allowed_extensions:
                return None, _cors_json({"error": f"Unsupported attachment: {filename}."}, 400)
            try:
                content = base64.b64decode(item.get("content_base64", ""), validate=True)
            except Exception:
                return None, _cors_json({"error": f"Invalid base64 content for '{filename}'."}, 400)
            if is_cleanable_html(filename):
                content = clean_html(content.decode("utf-8", errors="replace")).encode("utf-8")
            files.append((filename, content))
    else:
        uploaded_list = request.files.getlist("files") + request.files.getlist("attachments")
        for uploaded in uploaded_list:
            if not uploaded or not getattr(uploaded, "filename", ""):
                continue
            filename = secure_filename(uploaded.filename)
            ext = Path(filename).suffix.lower()
            if ext not in allowed_extensions:
                return None, _cors_json({"error": f"Unsupported attachment: {filename}."}, 400)
            content = uploaded.read()
            if is_cleanable_html(filename):
                content = clean_html(content.decode("utf-8", errors="replace")).encode("utf-8")
            files.append((filename, content))

    return {
        "email_body": email_body,
        "subject": subject,
        "sender": sender,
        "device_id": device_id,
        "lock_pdf": lock_pdf,
        "pdf_alignment": pdf_alignment,
        "recipients": recipients,
        "variables": variables,
        "files": files,
    }, None


def _handle_render_only(parsed: dict):
    email_body: str = parsed["email_body"]
    files: list[tuple[str, bytes]] = parsed["files"]
    variables: list[dict] = parsed["variables"]
    lock_pdf: bool = parsed["lock_pdf"]
    pdf_alignment: str = parsed["pdf_alignment"]

    if not email_body.strip() and not files:
        return _cors_json({"error": "Provide at least 'files' or 'email_body' when 'recipients' is omitted."}, 400)

    rows = variables if variables else [{}]
    all_pdfs = bool(files) and all(fname.lower().endswith(".pdf") for fname, _ in files)

    # Case A: Single PDF only -> raw application/pdf binary
    if not email_body.strip() and all_pdfs and len(files) == 1 and len(rows) == 1:
        fname, raw_bytes = files[0]
        rendered_pdf = substitute_attachment(
            fname, raw_bytes, rows[0], convert_pdf=False, lock_pdf=lock_pdf, pdf_alignment=pdf_alignment
        )
        resp = Response(rendered_pdf, status=200, mimetype="application/pdf")
        resp.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
        return _apply_cors_headers(resp)

    # Case B: Multiple PDFs only -> application/zip
    if not email_body.strip() and all_pdfs and (len(files) * len(rows) > 1):
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for r_idx, row in enumerate(rows, start=1):
                for fname, raw_bytes in files:
                    rendered_pdf = substitute_attachment(
                        fname, raw_bytes, row, convert_pdf=False, lock_pdf=lock_pdf, pdf_alignment=pdf_alignment
                    )
                    arcname = f"{r_idx}_{fname}" if len(rows) > 1 else fname
                    zf.writestr(arcname, rendered_pdf)
        resp = Response(zip_buf.getvalue(), status=200, mimetype="application/zip")
        resp.headers["Content-Disposition"] = 'attachment; filename="substituted_pdfs.zip"'
        return _apply_cors_headers(resp)

    # Case C: JSON response with substituted email_body and base64-encoded files
    rendered_items = []
    for row in rows:
        rendered_body = substitute_template(email_body, row) if email_body else ""
        rendered_files = []
        for fname, raw_bytes in files:
            sub_bytes = substitute_attachment(
                fname, raw_bytes, row, convert_pdf=False, lock_pdf=lock_pdf, pdf_alignment=pdf_alignment
            )
            ctype, _ = mimetypes.guess_type(fname)
            rendered_files.append({
                "filename": fname,
                "content_type": ctype or "application/octet-stream",
                "content_base64": base64.b64encode(sub_bytes).decode("ascii"),
            })
        rendered_items.append({"email_body": rendered_body, "files": rendered_files})

    if len(rendered_items) == 1:
        return _cors_json(rendered_items[0], 200)
    return _cors_json({
        "email_body": rendered_items[0]["email_body"],
        "files": rendered_items[0]["files"],
        "items": rendered_items,
    }, 200)


def _align_rows(recipients: list[str], variables: list[dict]) -> list[dict]:
    if not variables:
        return [{} for _ in recipients]
    if len(variables) == 1:
        return [variables[0] for _ in recipients]
    return [variables[i] if i < len(variables) else {} for i in range(len(recipients))]


def _format_send_results(recipients: list[str], job_results: list[dict]) -> list[dict]:
    by_recipient: dict[str, list[dict]] = {}
    for res in job_results:
        by_recipient.setdefault(res.get("to", ""), []).append(res)
    output = []
    for rec in recipients:
        matches = by_recipient.get(rec)
        item = matches.pop(0) if matches else None
        if item:
            output.append({
                "recipient": rec,
                "sent": item.get("status") == "SENT",
                "error": item.get("reason", "") or "",
            })
        else:
            output.append({"recipient": rec, "sent": False, "error": "No result recorded."})
    return output


def register_bulk_api_routes(bp, api_auth_required):
    """Attach /bulk/emailer, /bulk/sms, and /bulk/messenger routes to the API blueprint."""

    @bp.route("/bulk/emailer", methods=["OPTIONS"])
    @bp.route("/bulk/sms", methods=["OPTIONS"])
    @bp.route("/bulk/messenger", methods=["OPTIONS"])
    def bulk_api_preflight():
        return _apply_cors_headers(Response(status=204))

    @bp.post("/bulk/emailer")
    @api_auth_required
    def api_bulk_emailer():
        member = request.api_member
        if not has_feature_access(member, FEATURE_BULK_EMAIL):
            return _cors_json({"error": "Access denied to Bulk Emailer."}, 403)

        parsed, err = _parse_bulk_request(bulk_email.ALLOWED_ATTACHMENTS)
        if err:
            return err

        if parsed["recipients"] is None:
            return _handle_render_only(parsed)

        recipients = parsed["recipients"]
        subject = parsed["subject"]
        body = parsed["email_body"]
        sender = parsed["sender"] or member.email

        if not subject or not body.strip():
            return _cors_json({"error": "Email 'subject' and 'email_body' are required when sending."}, 400)
        if "\r" in subject or "\n" in subject:
            return _cors_json({"error": "Email subject cannot contain line breaks."}, 400)
        if not bulk_email.EMAIL_PATTERN.fullmatch(sender):
            return _cors_json({"error": "Enter a valid sender email address."}, 400)

        max_recipients = current_app.config.get("MAX_RECIPIENTS", 2000)
        if len(recipients) > max_recipients:
            return _cors_json({"error": f"The list exceeds the {max_recipients} recipient limit."}, 400)

        attachments = [(fname, content, False) for fname, content in parsed["files"]]
        total_att_bytes = sum(len(att[1]) for att in attachments)
        if total_att_bytes > 20 * 1024 * 1024:
            return _cors_json({"error": "Total attachment size exceeds SendGrid's 20 MB limit."}, 400)

        rows_data = _align_rows(recipients, parsed["variables"])
        total = len(recipients)
        job_id = secrets.randbelow(2**53 - 1)
        created_at = datetime.now(timezone.utc)
        api_key = current_app.config.get("SENDGRID_API_KEY", "")

        with bulk_email.jobs_lock:
            bulk_email.jobs[job_id] = {
                "total": total, "results": [], "complete": False,
                "sent": 0, "errors": 0, "created_at": created_at,
                "completed_at": None, "duration_seconds": None,
                "created_by_name": member.name, "cancelled": False,
            }

        db.session.add(BulkEmailJob(
            id=job_id, created_by=member, created_by_name=member.name,
            total=total, subject=subject, sender=sender, attachment_count=len(attachments),
        ))
        record_service_audit(
            service_key=FEATURE_BULK_EMAIL,
            action="api_send_campaign",
            request_data={"subject": subject, "sender": sender, "recipient_count": total, "attachment_count": len(attachments)},
            response_data={"job_id": job_id},
            status="SUCCESS",
        )
        db.session.commit()

        bulk_email.process_job(
            job_id, recipients, sender, subject, body, attachments,
            member.name, api_key, rows_data,
            lock_pdf=parsed["lock_pdf"], pdf_alignment=parsed["pdf_alignment"],
        )

        with bulk_email.jobs_lock:
            results = list(bulk_email.jobs[job_id]["results"])
        return _cors_json(_format_send_results(recipients, results), 200)

    @bp.post("/bulk/sms")
    @api_auth_required
    def api_bulk_sms():
        member = request.api_member
        if not has_feature_access(member, FEATURE_BULK_SMS):
            return _cors_json({"error": "Access denied to Bulk SMS."}, 403)

        parsed, err = _parse_bulk_request(bulk_email.ALLOWED_ATTACHMENTS)
        if err:
            return err

        if parsed["recipients"] is None:
            return _handle_render_only(parsed)

        if not bulk_sms.is_configured():
            return _cors_json({"error": "Bulk SMS is not configured."}, 503)

        recipients = parsed["recipients"]
        message = parsed["email_body"].strip()
        sender = parsed["sender"] or None

        if not message:
            return _cors_json({"error": "'email_body' (SMS message) is required when sending."}, 400)

        max_recipients = current_app.config.get("MAX_RECIPIENTS", 2000)
        if len(recipients) > max_recipients:
            return _cors_json({"error": f"The list exceeds the {max_recipients} recipient limit."}, 400)

        over_limit = bulk_sms.limit_message(message)
        if over_limit:
            return _cors_json({"error": over_limit}, 400)

        rows_data = _align_rows(recipients, parsed["variables"])
        total = len(recipients)
        job_id = secrets.token_urlsafe(24)
        created_at = datetime.now(timezone.utc)

        with bulk_sms.jobs_lock:
            bulk_sms.jobs[job_id] = {
                "total": total, "results": [], "complete": False,
                "sent": 0, "errors": 0, "created_at": created_at,
                "completed_at": None, "duration_seconds": None,
                "created_by_name": member.name,
            }

        db.session.add(SmsJob(
            id=job_id, created_by=member, created_by_name=member.name,
            total=total, sender=sender or "", region=bulk_sms.region(), message_preview=message[:500],
        ))
        record_service_audit(
            service_key=FEATURE_BULK_SMS,
            action="api_send_campaign",
            request_data={"sender": sender or "", "recipient_count": total, "message_preview": message[:100]},
            response_data={"job_id": job_id},
            status="SUCCESS",
        )
        db.session.commit()

        bulk_sms.process_job(
            current_app._get_current_object(), job_id, recipients, message, sender, member.name, rows_data
        )

        with bulk_sms.jobs_lock:
            results = list(bulk_sms.jobs[job_id]["results"])
        return _cors_json(_format_send_results(recipients, results), 200)

    @bp.post("/bulk/messenger")
    @api_auth_required
    def api_bulk_messenger():
        member = request.api_member
        if not has_feature_access(member, FEATURE_BULK_WHATSAPP):
            return _cors_json({"error": "Access denied to Bulk Messenger."}, 403)

        parsed, err = _parse_bulk_request(whatsapp.ALLOWED_ATTACHMENTS)
        if err:
            return err

        if parsed["recipients"] is None:
            return _handle_render_only(parsed)

        recipients = parsed["recipients"]
        message = parsed["email_body"].strip()
        if not message:
            return _cors_json({"error": "'email_body' (message) is required when sending."}, 400)

        max_recipients = current_app.config.get("MAX_RECIPIENTS", 2000)
        if len(recipients) > max_recipients:
            return _cors_json({"error": f"The list exceeds the {max_recipients} recipient limit."}, 400)

        device = None
        if parsed["device_id"]:
            device = db.session.get(GowaDevice, parsed["device_id"])
            if not device or device.status != "active":
                return _cors_json({"error": "Selected device is not available."}, 400)
            if not member.is_admin:
                has_access = GowaDeviceAccess.query.filter_by(device_id=device.id, member_id=member.id).first()
                if not has_access:
                    return _cors_json({"error": "You do not have access to this device."}, 403)
        else:
            if member.is_admin:
                device = GowaDevice.query.filter_by(status="active").order_by(GowaDevice.name).first()
            else:
                device = (
                    GowaDevice.query.join(GowaDeviceAccess, GowaDeviceAccess.device_id == GowaDevice.id)
                    .filter(GowaDevice.status == "active", GowaDeviceAccess.member_id == member.id)
                    .order_by(GowaDevice.name)
                    .first()
                )
            if not device:
                return _cors_json({"error": "No active WhatsApp device is available for this account."}, 400)

        attachments = [(fname, content, False) for fname, content in parsed["files"]]
        rows_data = _align_rows(recipients, parsed["variables"])
        total = len(recipients)
        job_id = secrets.randbelow(2**53 - 1)
        created_at = datetime.now(timezone.utc)

        with whatsapp.jobs_lock:
            whatsapp.jobs[job_id] = {
                "total": total, "results": [], "complete": False,
                "sent": 0, "errors": 0, "created_at": created_at,
                "completed_at": None, "duration_seconds": None,
                "created_by_name": member.name,
            }

        db.session.add(WhatsAppJob(
            id=job_id, created_by=member, created_by_name=member.name,
            total=total, device_id=device.id, device_name=device.name,
            message_preview=message[:500], attachment_count=len(attachments),
        ))
        record_service_audit(
            service_key=FEATURE_BULK_WHATSAPP,
            action="api_send_campaign",
            request_data={"device_id": device.id, "device_name": device.name, "recipient_count": total, "message_preview": message[:100]},
            response_data={"job_id": job_id},
            status="SUCCESS",
        )
        db.session.commit()

        whatsapp.process_job(
            job_id, recipients, message, attachments, device.device_id,
            member.name, rows_data,
            lock_pdf=parsed["lock_pdf"], pdf_alignment=parsed["pdf_alignment"],
        )

        with whatsapp.jobs_lock:
            results = list(whatsapp.jobs[job_id]["results"])
        return _cors_json(_format_send_results(recipients, results), 200)
