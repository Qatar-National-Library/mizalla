"""Tests for Admin UI Remote Clients tab (CORS Origins & API Keys management)."""

from mizalla.extensions import db
from mizalla.models import FEATURE_BULK_EMAIL, AppFeatureAccess, Member
from mizalla.settings import get_setting


def _create_member(email: str, *, is_admin: bool = False) -> Member:
    m = Member(name=email.split("@")[0].title(), email=email, is_admin=is_admin, must_set_password=False)
    m.set_password("StrongPass123!")
    db.session.add(m)
    db.session.flush()
    return m


def test_remote_clients_requires_admin(app, client):
    with app.app_context():
        user = _create_member("regular_rc@example.com", is_admin=False)
        db.session.commit()
        user_id = user.id

    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)

    assert client.get("/apps/admin/remote-clients").status_code == 403
    assert client.post("/apps/admin/remote-clients/cors", data={"bulk_api_cors_origins": "*"}).status_code == 403


def test_remote_clients_cors_origins_and_api_keys(app, client):
    with app.app_context():
        admin = _create_member("admin_rc@example.com", is_admin=True)
        user = _create_member("api_user_rc@example.com", is_admin=False)
        db.session.add(AppFeatureAccess(member_id=user.id, feature_key=FEATURE_BULK_EMAIL))
        db.session.commit()
        admin_id, user_id = admin.id, user.id

    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)

    # 1. Page renders with Remote Clients tab, CORS textarea, and member list
    resp = client.get("/apps/admin/remote-clients")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Remote Clients" in html
    assert 'name="bulk_api_cors_origins"' in html
    assert "api_user_rc@example.com" in html

    # 2. Save comma-separated CORS origins and verify OPTIONS preflight honors them
    cors_resp = client.post(
        "/apps/admin/remote-clients/cors",
        data={"bulk_api_cors_origins": "https://portal.example.com, http://localhost:5173/"},
        follow_redirects=False,
    )
    assert cors_resp.status_code == 302
    with app.app_context():
        assert get_setting("bulk_api_cors_origins") == "https://portal.example.com, http://localhost:5173"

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
        headers={"Origin": "https://unlisted.example.com"},
    )
    assert bad_opt.status_code == 204
    assert "Access-Control-Allow-Origin" not in bad_opt.headers

    # 3. Generate API key -> works for Bearer auth
    gen_resp = client.post(f"/apps/admin/remote-clients/api-keys/{user_id}/generate", follow_redirects=False)
    assert gen_resp.status_code == 302
    with app.app_context():
        u = db.session.get(Member, user_id)
        key1 = u.api_key
        assert key1 and len(key1) == 64

    api_ok = client.post(
        "/apps/mizalla/api/v1/bulk/emailer",
        headers={"Authorization": f"Bearer {key1}"},
        json={"email_body": "Hello"},
    )
    assert api_ok.status_code == 200

    # 4. Regenerate API key -> old key fails (401), new key succeeds (200)
    regen_resp = client.post(f"/apps/admin/remote-clients/api-keys/{user_id}/generate", follow_redirects=False)
    assert regen_resp.status_code == 302
    with app.app_context():
        u = db.session.get(Member, user_id)
        key2 = u.api_key
        assert key2 and key2 != key1

    assert client.post(
        "/apps/mizalla/api/v1/bulk/emailer",
        headers={"Authorization": f"Bearer {key1}"},
        json={"email_body": "Hello"},
    ).status_code == 401
    assert client.post(
        "/apps/mizalla/api/v1/bulk/emailer",
        headers={"Authorization": f"Bearer {key2}"},
        json={"email_body": "Hello"},
    ).status_code == 200

    # 5. Revoke API key -> key cleared and Bearer auth returns 401
    rev_resp = client.post(f"/apps/admin/remote-clients/api-keys/{user_id}/revoke", follow_redirects=False)
    assert rev_resp.status_code == 302
    with app.app_context():
        u = db.session.get(Member, user_id)
        assert u.api_key is None

    assert client.post(
        "/apps/mizalla/api/v1/bulk/emailer",
        headers={"Authorization": f"Bearer {key2}"},
        json={"email_body": "Hello"},
    ).status_code == 401
