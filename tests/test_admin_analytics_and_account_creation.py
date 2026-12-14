"""Tests for per-account Google Analytics property access in Admin UI
and optional direct password setup on account creation.
"""

from unittest.mock import patch

from mizalla.extensions import db
from mizalla.models import (
    FEATURE_ANALYTICS,
    GoogleAnalyticsProperty,
    Member,
)


def _create_admin(email="admin_ga@example.com") -> Member:
    m = Member(name="Admin User", email=email, is_admin=True, must_set_password=False)
    m.set_password("AdminPassword123!")
    db.session.add(m)
    db.session.flush()
    return m


def _create_ga_property(prop_id: str, display_name: str) -> GoogleAnalyticsProperty:
    p = GoogleAnalyticsProperty(
        property_id=prop_id,
        display_name=display_name,
        is_active=True,
        all_members=False,
    )
    db.session.add(p)
    db.session.flush()
    return p


def test_create_member_with_analytics_property_access(app, client):
    with app.app_context():
        admin = _create_admin("admin_ga_create@example.com")
        p1 = _create_ga_property("111111", "Main Library Site")
        p2 = _create_ga_property("222222", "Archive Portal")
        db.session.commit()
        admin_id, p1_id, p2_id = admin.id, p1.id, p2.id

    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)

    with patch("mizalla.admin.send_password_reset_email"):
        resp = client.post(
            "/apps/admin/members",
            data={
                "name": "Analyst One",
                "email": "analyst1@example.com",
                "password_mode": "invite",
                "feature_ids": [FEATURE_ANALYTICS],
                "ga_property_ids": [str(p1_id)],
            },
            follow_redirects=False,
        )
    assert resp.status_code == 302

    with app.app_context():
        analyst = Member.query.filter_by(email="analyst1@example.com").first()
        assert analyst is not None
        accessible = GoogleAnalyticsProperty.accessible_properties_for(analyst)
        assert [p.id for p in accessible] == [p1_id]
        assert p2_id not in [p.id for p in accessible]


def test_edit_member_analytics_properties_panel_and_sync(app, client):
    with app.app_context():
        admin = _create_admin("admin_ga_edit@example.com")
        user = Member(name="Analyst Two", email="analyst2@example.com", is_admin=False, must_set_password=False)
        user.set_password("UserPassword123!")
        db.session.add(user)
        p1 = _create_ga_property("333333", "Catalog")
        p2 = _create_ga_property("444444", "Digital Repo")
        db.session.commit()
        admin_id, user_id, p1_id, p2_id = admin.id, user.id, p1.id, p2.id

    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)

    get_resp = client.get(f"/apps/admin/members/{user_id}/edit")
    assert get_resp.status_code == 200
    html = get_resp.get_data(as_text=True)
    assert 'id="registered-ga-properties-panel"' in html
    assert 'name="ga_property_ids"' in html
    assert 'form="member-edit-form"' in html

    # Grant Analytics with only p2
    post_resp = client.post(
        f"/apps/admin/members/{user_id}/edit",
        data={
            "designation": "Analyst",
            "department_organization": "Data",
            "features_submitted": "1",
            "feature_ids": [FEATURE_ANALYTICS],
            "ga_property_ids": [str(p2_id)],
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 302

    with app.app_context():
        u = db.session.get(Member, user_id)
        accessible = GoogleAnalyticsProperty.accessible_properties_for(u)
        assert [p.id for p in accessible] == [p2_id]

    # Revoke Analytics feature -> clears property grants
    client.post(
        f"/apps/admin/members/{user_id}/edit",
        data={
            "designation": "Analyst",
            "department_organization": "Data",
            "features_submitted": "1",
        },
        follow_redirects=False,
    )
    with app.app_context():
        u = db.session.get(Member, user_id)
        assert GoogleAnalyticsProperty.accessible_properties_for(u) == []


def test_create_member_with_direct_password_and_welcome_email(app, client):
    with app.app_context():
        admin = _create_admin("admin_direct_pwd@example.com")
        db.session.commit()
        admin_id = admin.id

    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)

    # 1. Too short password -> rejected
    short_resp = client.post(
        "/apps/admin/members",
        data={
            "name": "Direct User",
            "email": "direct1@example.com",
            "password_mode": "direct",
            "password": "short",
            "confirm_password": "short",
        },
        follow_redirects=True,
    )
    assert "at least 12 characters" in short_resp.get_data(as_text=True)
    with app.app_context():
        assert Member.query.filter_by(email="direct1@example.com").first() is None

    # 2. Mismatched password -> rejected
    mismatch_resp = client.post(
        "/apps/admin/members",
        data={
            "name": "Direct User",
            "email": "direct1@example.com",
            "password_mode": "direct",
            "password": "ValidPassword123!",
            "confirm_password": "DifferentPassword123!",
        },
        follow_redirects=True,
    )
    assert "Passwords do not match" in mismatch_resp.get_data(as_text=True)
    with app.app_context():
        assert Member.query.filter_by(email="direct1@example.com").first() is None

    # 3. Valid direct password -> creates account, sends welcome service email (without plaintext password)
    with patch("mizalla.auth.send_email") as mock_send_email:
        mock_send_email.return_value = True
        ok_resp = client.post(
            "/apps/admin/members",
            data={
                "name": "Direct User",
                "email": "direct1@example.com",
                "password_mode": "direct",
                "password": "ValidPassword123!",
                "confirm_password": "ValidPassword123!",
            },
            follow_redirects=False,
        )
    assert ok_resp.status_code == 302
    mock_send_email.assert_called_once()
    to_email, subject, html_body, text_body = mock_send_email.call_args.args
    assert to_email == "direct1@example.com"
    assert "/apps/login" in html_body
    assert "ValidPassword123!" not in html_body
    assert "ValidPassword123!" not in text_body

    with app.app_context():
        m = Member.query.filter_by(email="direct1@example.com").first()
        assert m is not None
        assert m.must_set_password is False
        assert m.password_reset_token_hash is None
        assert m.check_password("ValidPassword123!") is True

    # Verify user can log in immediately
    client.post("/apps/logout", follow_redirects=True)
    login_resp = client.post(
        "/apps/login",
        data={"email": "direct1@example.com", "password": "ValidPassword123!"},
        follow_redirects=True,
    )
    assert login_resp.status_code == 200
    assert "Sign Out" in login_resp.get_data(as_text=True)
