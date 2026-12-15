"""Tests for Bulk Services API (/apps/mizalla/api/v1/bulk/emailer, /sms, /messenger)."""

import base64
import io
import json
import zipfile
from unittest.mock import MagicMock, patch

import pymupdf as fitz

from mizalla.extensions import db
from mizalla.models import (
    FEATURE_BULK_EMAIL,
    FEATURE_BULK_SMS,
    FEATURE_BULK_WHATSAPP,
    AppFeatureAccess,
    GowaDevice,
    GowaDeviceAccess,
    Member,
)


def _make_sample_pdf(text: str = "@@Name@@") -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=400, height=200)
    page.insert_text((50, 100), text, fontsize=16)
    data = doc.tobytes()
    doc.close()
    return data


def _create_api_member(app, email: str, features: list[str]) -> tuple[int, str]:
    with app.app_context():
        m = Member(name=email.split("@")[0].title(), email=email, is_admin=False, must_set_password=False)
        m.set_password("StrongPass123!")
        api_key = m.generate_api_key()
        db.session.add(m)
        db.session.flush()
        for f in features:
            db.session.add(AppFeatureAccess(member_id=m.id, feature_key=f))
        db.session.commit()
        return m.id, api_key


def test_bulk_api_auth_and_cors(app, client):
    # Missing auth -> 401
    resp = client.post("/apps/mizalla/api/v1/bulk/emailer", json={"email_body": "Hi"})
    assert resp.status_code == 401

    # Missing feature access -> 403
    _, key = _create_api_member(app, "no_perm@example.com", [])
    resp = client.post(
        "/apps/mizalla/api/v1/bulk/emailer",
        headers={"Authorization": f"Bearer {key}"},
        json={"email_body": "Hi"},
    )
    assert resp.status_code == 403

    # CORS OPTIONS preflight with explicit allowlist
    from mizalla.settings import set_setting
    with app.app_context():
        set_setting("bulk_api_cors_origins", "https://app.example.com, http://localhost:5173")
    ok_opt = client.open(
        "/apps/mizalla/api/v1/bulk/emailer",
        method="OPTIONS",
        headers={"Origin": "http://localhost:5173"},
    )
    assert ok_opt.status_code == 204
    assert ok_opt.headers.get("Access-Control-Allow-Origin") == "http://localhost:5173"

    bad_opt = client.open(
        "/apps/mizalla/api/v1/bulk/emailer",
        method="OPTIONS",
        headers={"Origin": "https://evil.example.com"},
    )
    assert bad_opt.status_code == 204
    assert "Access-Control-Allow-Origin" not in bad_opt.headers


def test_bulk_api_render_only_single_pdf_returns_binary(app, client):
    _, key = _create_api_member(app, "pdf_only@example.com", [FEATURE_BULK_EMAIL])
    pdf_bytes = _make_sample_pdf("Hello @@Name@@")

    resp = client.post(
        "/apps/mizalla/api/v1/bulk/emailer",
        headers={"Authorization": f"Bearer {key}"},
        data={
            "variables": json.dumps([{"Name": "Abid Ahmed"}]),
            "files": (io.BytesIO(pdf_bytes), "cert.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    out_doc = fitz.open(stream=resp.data, filetype="pdf")
    assert "Abid" in out_doc[0].get_text()
    out_doc.close()


def test_bulk_api_render_only_multiple_pdfs_returns_zip(app, client):
    _, key = _create_api_member(app, "zip_only@example.com", [FEATURE_BULK_EMAIL])
    pdf_bytes = _make_sample_pdf("Hello @@Name@@")

    resp = client.post(
        "/apps/mizalla/api/v1/bulk/emailer",
        headers={"Authorization": f"Bearer {key}"},
        data={
            "variables": json.dumps([{"Name": "Alice"}, {"Name": "Bob"}]),
            "files": (io.BytesIO(pdf_bytes), "cert.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"
    with zipfile.ZipFile(io.BytesIO(resp.data), "r") as zf:
        names = zf.namelist()
        assert len(names) == 2
        d1 = fitz.open(stream=zf.read(names[0]), filetype="pdf")
        assert "Alice" in d1[0].get_text()
        d1.close()


def test_bulk_api_render_only_body_and_pdf_returns_json(app, client):
    _, key = _create_api_member(app, "json_render@example.com", [FEATURE_BULK_EMAIL])
    pdf_bytes = _make_sample_pdf("Cert for @@Name@@")

    resp = client.post(
        "/apps/mizalla/api/v1/bulk/emailer",
        headers={"Authorization": f"Bearer {key}"},
        data={
            "email_body": "Dear @@Name@@, attached.",
            "variables": json.dumps([{"Name": "Zayd"}]),
            "files": (io.BytesIO(pdf_bytes), "cert.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["email_body"] == "Dear Zayd, attached."
    assert len(data["files"]) == 1
    decoded = base64.b64decode(data["files"][0]["content_base64"])
    d = fitz.open(stream=decoded, filetype="pdf")
    assert "Zayd" in d[0].get_text()
    d.close()


def test_bulk_api_send_emailer_returns_per_recipient_results(app, client):
    _, key = _create_api_member(app, "emailer_api@example.com", [FEATURE_BULK_EMAIL])
    app.config["SENDGRID_API_KEY"] = "SG.test-key"

    mock_sg = MagicMock()
    mock_sg.send.return_value = MagicMock(status_code=202, body=b"")

    with patch("sendgrid.SendGridAPIClient", return_value=mock_sg):
        resp = client.post(
            "/apps/mizalla/api/v1/bulk/emailer",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "subject": "Welcome",
                "sender": "noreply@example.com",
                "email_body": "Hi @@Name@@",
                "recipients": ["alice@example.com", "invalid-email"],
                "variables": [{"Name": "Alice"}, {"Name": "Bad"}],
            },
        )
    assert resp.status_code == 200
    results = resp.get_json()
    assert len(results) == 2
    assert results[0]["recipient"] == "alice@example.com"
    assert results[0]["sent"] is True
    assert results[1]["recipient"] == "invalid-email"
    assert results[1]["sent"] is False


def test_bulk_api_send_sms_returns_per_recipient_results(app, client):
    _, key = _create_api_member(app, "sms_api@example.com", [FEATURE_BULK_SMS])

    with (
        patch("mizalla.bulk_sms.is_configured", return_value=True),
        patch("mizalla.bulk_sms.send_sms", return_value={"tracking_id": "trk_1"}),
    ):
        resp = client.post(
            "/apps/mizalla/api/v1/bulk/sms",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "email_body": "Code for @@Name@@: @@Code@@",
                "recipients": ["+97455550001", "bad-phone"],
                "variables": [{"Name": "Alice", "Code": "111"}, {"Name": "Bob", "Code": "222"}],
            },
        )
    assert resp.status_code == 200
    results = resp.get_json()
    assert len(results) == 2
    assert results[0] == {"recipient": "+97455550001", "sent": True, "error": ""}
    assert results[1]["recipient"] == "bad-phone"
    assert results[1]["sent"] is False


def test_bulk_api_send_messenger_returns_per_recipient_results(app, client):
    member_id, key = _create_api_member(app, "wa_api@example.com", [FEATURE_BULK_WHATSAPP])
    with app.app_context():
        dev = GowaDevice(name="Main WA", device_id="wa-dev-1", status="active")
        db.session.add(dev)
        db.session.flush()
        db.session.add(GowaDeviceAccess(device_id=dev.id, member_id=member_id))
        db.session.commit()

    with patch("mizalla.whatsapp.send_text_message", return_value={"message_id": "msg_1"}):
        resp = client.post(
            "/apps/mizalla/api/v1/bulk/messenger",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "email_body": "Hello @@Name@@",
                "recipients": ["+97455550009"],
                "variables": [{"Name": "Tariq"}],
            },
        )
    assert resp.status_code == 200
    results = resp.get_json()
    assert results == [{"recipient": "+97455550009", "sent": True, "error": ""}]
