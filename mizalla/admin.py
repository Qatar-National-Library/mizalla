"""Admin blueprint — member, server, settings, and audit management."""

import io
import ipaddress
import os
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from .azure_ai import service_status
from .extensions import db
from .feature_access import sync_member_features
from . import google_analytics
from .jobs import run_all_scheduled_jobs
from .models import (
    FEATURE_KEYS,
    FEATURE_LABELS,
    FEEDBACK_STATUS_ACTIVE,
    FEEDBACK_STATUS_HIDDEN,
    FEEDBACK_TARGET_EXISTING,
    FEEDBACK_TARGET_NEW,
    AppFeatureAccess,
    AppSetting,
    BulkEmailJob,
    CommandGroup,
    CommandGroupPermission,
    CommandItem,
    CommandItemPermission,
    GoogleAnalyticsProperty,
    GowaDevice,
    GowaDeviceAccess,
    Member,
    ProjectMembership,
    Server,
    ServerAccess,
    ServerCredential,
    ServiceAuditLog,
    UtilityAppFeedback,
)
from .settings import (
    BOOLEAN_SETTING_KEYS,
    DEFAULT_APP_SETTINGS,
    DIRECTORY_SETTING_KEYS,
    INTEGER_SETTING_KEYS,
    LABEL_LIST_SETTING_KEYS,
    MULTILINE_SETTING_KEYS,
    RETIRED_SETTING_KEYS,
    get_setting,
    reset_setting,
    seed_default_settings,
    set_setting,
    validate_directory_setting,
    validate_integer_setting,
    validate_label_list,
)
from .auth import generate_password_token, send_password_reset_email, send_welcome_service_email
from .azure_ai import FEATURE_REQUIREMENTS, service_status
from .validators import is_valid_email

bp = Blueprint("admin", __name__, url_prefix="/apps/admin")

#: Per-service notes shown next to each access checkbox, so an administrator
#: can see which services are not usable yet without leaving the member form.
FEATURE_NOTES = {
    "bulk_email": "Send templated email to a recipient list.",
    "bulk_whatsapp": "Send templated messages through a registered GOWA device.",
    "bulk_sms": "Send templated SMS through Pingram, one SMS per recipient.",
    "vision": "Analyse an image: description, full response, and mapped fields.",
    "speech": "Turn text into a playable audio clip.",
    "chat": "Upload documents and ask questions about them.",
    "upload_file": "Store PDF, Word, Excel, PowerPoint, text and HTML files in a folder on the server.",
    "video_upload": "Send videos straight to Cloudflare Stream. Needs a Cloudflare API token in .env.",
    "remote_exec": "Execute remote SSH commands and automated command groups across servers.",
    "analytics": "View Google Analytics metrics, dimensions, and reports (View-only).",
}


def _feature_cards() -> list[dict]:
    cards = []
    for key in FEATURE_KEYS:
        status = service_status(key)
        cards.append(
            {
                "key": key,
                "label": FEATURE_LABELS[key],
                "note": FEATURE_NOTES.get(key, ""),
                "configured": status["configured"],
                "missing": status["missing"],
            }
        )
    return cards





def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


@bp.route("/members", methods=["GET", "POST"])
@admin_required
def member_list():
    devices = GowaDevice.query.order_by(GowaDevice.name).all()
    ga_properties = GoogleAnalyticsProperty.query.filter_by(is_active=True).order_by(GoogleAnalyticsProperty.display_name.asc()).all()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password_mode = request.form.get("password_mode", "invite").strip().lower()
        direct_pwd = request.form.get("password", "")
        confirm_pwd = request.form.get("confirm_password", "")

        if not name or not is_valid_email(email):
            flash("Enter a name and valid email address.", "error")
        elif Member.query.filter_by(email=email).first():
            flash("That email address is already registered.", "error")
        elif password_mode == "direct" and len(direct_pwd) < 12:
            flash("Password must be at least 12 characters long.", "error")
        elif password_mode == "direct" and direct_pwd != confirm_pwd:
            flash("Passwords do not match.", "error")
        else:
            is_admin = bool(request.form.get("is_admin"))
            is_pm = bool(request.form.get("is_pm")) or is_admin
            requested_features = set(request.form.getlist("feature_ids", type=str))
            member = Member(
                name=name,
                email=email,
                designation=request.form.get("designation", "").strip(),
                department_organization=request.form.get("department_organization", "").strip(),
                is_admin=is_admin,
                is_pm=is_pm,
                can_bulk_email="bulk_email" in requested_features,
                must_set_password=(password_mode != "direct"),
                password_hash="!UNSET!",
            )
            token = None
            if password_mode == "direct":
                member.set_password(direct_pwd)
            else:
                token = generate_password_token(member)
            db.session.add(member)
            db.session.flush()
            sync_member_features(member, requested_features, granted_by_id=current_user.id)
            if "bulk_whatsapp" in requested_features:
                new_device_ids = set(request.form.getlist("device_ids", type=int))
                for device_id in new_device_ids:
                    db.session.add(
                        GowaDeviceAccess(device_id=device_id, member_id=member.id, granted_by_id=current_user.id)
                    )
            if "analytics" in requested_features:
                new_ga_prop_ids = set(request.form.getlist("ga_property_ids", type=int))
                if new_ga_prop_ids:
                    for prop in GoogleAnalyticsProperty.query.filter(GoogleAnalyticsProperty.id.in_(new_ga_prop_ids)).all():
                        if member not in prop.authorized_members:
                            prop.authorized_members.append(member)
            db.session.commit()
            if password_mode == "direct":
                send_welcome_service_email(member)
                flash(f"Member account created for '{member.name}'. A welcome email with the service link has been sent to {member.email}.", "success")
            else:
                send_password_reset_email(member, token, is_welcome=True)
                flash(f"Member account created for '{member.name}'. A welcome magic link has been emailed to {member.email} to set their password.", "success")
            return redirect(url_for("admin.member_list"))
    members = Member.query.order_by(Member.name).all()
    # One grouped query for the whole page: N+1 grants lookups would fire on a
    # directory of any size.
    member_features: dict[int, list[str]] = {}
    for member_id, feature_key in db.session.execute(
        db.select(AppFeatureAccess.member_id, AppFeatureAccess.feature_key).order_by(AppFeatureAccess.feature_key)
    ):
        member_features.setdefault(member_id, []).append(feature_key)
    return render_template(
        "members.html",
        members=members,
        member_features=member_features,
        feature_cards=_feature_cards(),
        devices=devices,
        ga_properties=ga_properties,
    )


def get_accessible_servers_for_user(user):
    """Return all servers accessible to the given user. Admins have access to all servers."""
    if not user or not getattr(user, "is_authenticated", False):
        return []
    if getattr(user, "is_admin", False):
        return Server.query.order_by(Server.name).all()
    project_server_ids = set()
    for m in ProjectMembership.query.filter_by(member_id=user.id).all():
        if m.project and m.project.test_server_id:
            project_server_ids.add(m.project.test_server_id)
        if m.project and m.project.production_server_id:
            project_server_ids.add(m.project.production_server_id)
    cred_server_ids = {c.server_id for c in ServerCredential.query.filter_by(user_id=user.id).all()}
    access_server_ids = {a.server_id for a in ServerAccess.query.filter_by(member_id=user.id).all()}
    all_server_ids = project_server_ids | cred_server_ids | access_server_ids
    if all_server_ids:
        return Server.query.filter(Server.id.in_(all_server_ids)).order_by(Server.name).all()
    return []


@bp.route("/members/<int:member_id>/edit", methods=["GET", "POST"])
@admin_required
def member_edit(member_id):
    member = db.get_or_404(Member, member_id)
    devices = GowaDevice.query.order_by(GowaDevice.name).all()
    servers = get_accessible_servers_for_user(current_user)
    ga_properties = GoogleAnalyticsProperty.query.filter_by(is_active=True).order_by(GoogleAnalyticsProperty.display_name.asc()).all()
    current_device_ids = {a.device_id for a in GowaDeviceAccess.query.filter_by(member_id=member.id).all()}
    current_server_ids = {a.server_id for a in ServerAccess.query.filter_by(member_id=member.id).all()}
    current_ga_property_ids = {p.id for p in member.authorized_ga_properties.all()}
    current_feature_ids = {
        row.feature_key
        for row in db.session.scalars(
            db.select(AppFeatureAccess).filter_by(member_id=member.id)
        )
    }

    if request.method == "POST":
        if member.id == current_user.id:
            # Self-account: only password change is allowed
            if "change_password" in request.form:
                current_pwd = request.form.get("current_password", "")
                new_pwd = request.form.get("new_password", "")
                confirm_pwd = request.form.get("confirm_password", "")
                if not member.check_password(current_pwd):
                    flash("Incorrect current password.", "error")
                elif len(new_pwd) < 12:
                    flash("New password must be at least 12 characters long.", "error")
                elif new_pwd != confirm_pwd:
                    flash("New passwords do not match.", "error")
                else:
                    member.set_password(new_pwd)
                    db.session.commit()
                    flash("Your password has been successfully updated.", "success")
                return redirect(url_for("admin.member_edit", member_id=member.id))
            else:
                flash("You cannot revoke your own administrator privileges or modify your account details from here.", "error")
                return redirect(url_for("admin.member_list"))

        new_is_admin = bool(request.form.get("is_admin"))
        member.is_admin = new_is_admin

        member.designation = request.form.get("designation", "").strip()
        member.department_organization = request.form.get("department_organization", "").strip()
        member.is_pm = bool(request.form.get("is_pm")) or member.is_admin
        # Keep the legacy flag in step with the Bulk Emailer grant so the
        # backfill stays idempotent and no access is silently lost.
        requested_features = set(request.form.getlist("feature_ids", type=str))
        member.can_bulk_email = "bulk_email" in requested_features
        sync_member_features(member, requested_features, granted_by_id=current_user.id)

        # Update device access: if Bulk Messenger (bulk_whatsapp) is explicitly unchecked in feature_ids, remove all device access
        features_present = "feature_ids" in request.form or "features_submitted" in request.form
        if features_present and "bulk_whatsapp" not in requested_features:
            new_device_ids = set()
        else:
            new_device_ids = set(request.form.getlist("device_ids", type=int))

        # Revoke access to devices that are no longer selected
        for grant in GowaDeviceAccess.query.filter_by(member_id=member.id).all():
            if grant.device_id not in new_device_ids:
                db.session.delete(grant)
        # Grant access to newly selected devices
        for device_id in new_device_ids - current_device_ids:
            db.session.add(
                GowaDeviceAccess(device_id=device_id, member_id=member.id, granted_by_id=current_user.id)
            )

        # Update server access: if Remote Execution (remote_exec) is explicitly unchecked in feature_ids, remove all server access
        if features_present and "remote_exec" not in requested_features:
            new_server_ids = set()
        else:
            new_server_ids = set(request.form.getlist("server_ids", type=int))

        # Revoke access to servers that are no longer selected
        existing_server_grants = {
            grant.server_id: grant
            for grant in ServerAccess.query.filter_by(member_id=member.id).all()
        }
        for srv_id, grant in existing_server_grants.items():
            if srv_id not in new_server_ids:
                db.session.delete(grant)
            elif not grant.can_view:
                grant.can_view = True
        # Grant access to newly selected servers
        for server_id in new_server_ids - set(existing_server_grants.keys()):
            db.session.add(
                ServerAccess(server_id=server_id, member_id=member.id, granted_by_id=current_user.id, can_view=True)
            )

        # Update Google Analytics property access: if Analytics is explicitly unchecked, revoke all property grants
        if features_present and "analytics" not in requested_features:
            new_ga_prop_ids = set()
        else:
            new_ga_prop_ids = set(request.form.getlist("ga_property_ids", type=int))

        for prop in ga_properties:
            if prop.id in new_ga_prop_ids:
                if member not in prop.authorized_members:
                    prop.authorized_members.append(member)
            else:
                if member in prop.authorized_members:
                    prop.authorized_members.remove(member)

        db.session.commit()
        flash("Member updated.", "success")
        return redirect(url_for("admin.member_list"))
    return render_template(
        "member_form.html",
        member=member,
        devices=devices,
        servers=servers,
        ga_properties=ga_properties,
        current_device_ids=current_device_ids,
        current_server_ids=current_server_ids,
        current_ga_property_ids=current_ga_property_ids,
        current_feature_ids=current_feature_ids,
        feature_cards=_feature_cards(),
    )


@bp.post("/members/<int:member_id>/delete")
@admin_required
def member_delete(member_id):
    member = db.get_or_404(Member, member_id)
    if member.id == current_user.id:
        flash("You cannot delete your own administrator account.", "error")
        return redirect(url_for("admin.member_list"))

    name = member.name
    db.session.delete(member)
    db.session.commit()
    flash(f"Account for '{name}' has been permanently deleted.", "success")
    return redirect(url_for("admin.member_list"))


@bp.post("/members/<int:member_id>/lock")
@admin_required
def member_lock(member_id: int):
    member = db.get_or_404(Member, member_id)
    if member.id == current_user.id:
        flash("You cannot lock your own administrator account.", "error")
    else:
        member.lock(f"Manually locked by Administrator ({current_user.name}).")
        db.session.commit()
        flash(f"Account for '{member.name}' has been locked.", "success")
    next_url = request.referrer or url_for("admin.member_list")
    if "/apps/admin/members" in next_url:
        return redirect(next_url)
    return redirect(url_for("admin.member_list"))


@bp.post("/members/<int:member_id>/unlock")
@admin_required
def member_unlock(member_id: int):
    member = db.get_or_404(Member, member_id)
    member.unlock()
    db.session.commit()
    flash(f"Account for '{member.name}' has been unlocked.", "success")
    next_url = request.referrer or url_for("admin.member_list")
    if "/apps/admin/members" in next_url:
        return redirect(next_url)
    return redirect(url_for("admin.member_list"))


@bp.post("/members/<int:member_id>/resend-invite")
@admin_required
def member_resend_invite(member_id: int):
    member = db.get_or_404(Member, member_id)
    token = generate_password_token(member)
    db.session.commit()
    send_password_reset_email(member, token, is_welcome=member.must_set_password)
    flash(f"Password setup link resent to {member.email}.", "success")
    return redirect(url_for("admin.member_list"))


@bp.route("/bulk-email-audit")
@admin_required
def bulk_email_audit():
    """Admin view of all bulk email jobs with audit trail."""
    jobs = BulkEmailJob.query.order_by(BulkEmailJob.created_at.desc()).all()
    return render_template("bulk_email_admin.html", jobs=jobs)


def _start_connection_cycle(app, server_id: int, username: str, password: str, max_retries: int = 5):
    import threading

    thread = threading.Thread(
        target=_run_connection_cycle,
        args=(app, server_id, username, password, max_retries),
        daemon=True,
    )
    thread.start()


def _run_connection_cycle(app, server_id: int, username: str, password: str, max_retries: int = 5):
    import asyncio
    import time
    from datetime import datetime, timezone
    from .asyncssh_engine import test_ssh_connection

    with app.app_context():
        server = db.session.get(Server, server_id)
        if not server:
            return
        ip = server.ip
        port = server.ssh_port or 22

    last_error = "Connection timed out"
    for attempt in range(1, max_retries + 1):
        with app.app_context():
            server = db.session.get(Server, server_id)
            if not server:
                return
            server.agent_status = "connecting"
            server.connection_attempts = attempt
            server.max_connection_attempts = max_retries
            server.connection_message = f"Initiating connection cycle ({attempt} of {max_retries} retries)..."
            db.session.commit()

        try:
            coro_or_res = test_ssh_connection(
                ip=ip,
                port=port,
                username=username,
                password=password,
            )
            if asyncio.iscoroutine(coro_or_res):
                success, msg, telemetry = asyncio.run(coro_or_res)
            else:
                success, msg, telemetry = coro_or_res
        except Exception as exc:
            success = False
            msg = str(exc)
            telemetry = {}

        if success:
            with app.app_context():
                server = db.session.get(Server, server_id)
                if server:
                    server.agent_status = "online"
                    server.connection_attempts = 0
                    server.connection_message = "Connected successfully."
                    if telemetry.get("operating_system"):
                        server.operating_system = telemetry["operating_system"]
                    elif telemetry.get("os_version"):
                        server.operating_system = telemetry["os_version"]
                    elif telemetry.get("os_type"):
                        server.operating_system = telemetry["os_type"].title()
                    if telemetry.get("packages_summary"):
                        server.technology_packages = telemetry["packages_summary"]
                    if telemetry.get("os_type"):
                        server.os_type = telemetry["os_type"]
                    if telemetry.get("os_version"):
                        server.os_version = telemetry["os_version"]

                    # Hardware & Runtime Telemetry
                    if "ram_total" in telemetry:
                        server.ram_total = telemetry.get("ram_total") or ""
                    if "ram_used" in telemetry:
                        server.ram_used = telemetry.get("ram_used") or ""
                    if "ram_percent" in telemetry:
                        try:
                            server.ram_percent = float(telemetry.get("ram_percent") or 0.0)
                        except (ValueError, TypeError):
                            server.ram_percent = 0.0
                    if "disk_total" in telemetry:
                        server.disk_total = telemetry.get("disk_total") or ""
                    if "disk_used" in telemetry:
                        server.disk_used = telemetry.get("disk_used") or ""
                    if "disk_percent" in telemetry:
                        try:
                            server.disk_percent = float(telemetry.get("disk_percent") or 0.0)
                        except (ValueError, TypeError):
                            server.disk_percent = 0.0
                    if "core_tags" in telemetry:
                        server.core_tags = telemetry.get("core_tags") or ""
                    if "k8s_pods" in telemetry:
                        server.k8s_pods = telemetry.get("k8s_pods") or ""
                    if "docker_compose_content" in telemetry:
                        server.docker_compose_content = telemetry.get("docker_compose_content") or ""
                    if "docker_compose_path" in telemetry:
                        server.docker_compose_path = telemetry.get("docker_compose_path") or ""

                    now = datetime.now(timezone.utc)
                    server.last_checked = now
                    server.agent_last_seen = now
                    server.status = "available"
                    db.session.commit()
            return
        else:
            last_error = msg
            if attempt < max_retries:
                time.sleep(1.5)

    with app.app_context():
        server = db.session.get(Server, server_id)
        if server:
            server.agent_status = "failed"
            server.connection_attempts = max_retries
            server.connection_message = f"Connection failed after {max_retries} retries: {last_error}"
            db.session.commit()


@bp.route("/servers", methods=["GET", "POST"])
@admin_required
def server_list():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        ip = request.form.get("ip", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        operating_system = request.form.get("operating_system", "").strip() or "Detecting..."
        technology_packages = request.form.get("technology_packages", "").strip()
        try:
            ipaddress.ip_address(ip)
            valid_ip = True
        except ValueError:
            valid_ip = False
        if not name or not valid_ip:
            flash("Server name and valid IP address are required.", "error")
        else:
            server = Server(
                name=name,
                ip=ip,
                operating_system=operating_system,
                technology_packages=technology_packages,
                agent_status="connecting" if username else "offline",
                connection_attempts=1 if username else 0,
                max_connection_attempts=5,
                connection_message="Initiating connection cycle (1 of 5 retries)..." if username else "",
            )
            db.session.add(server)
            db.session.flush()

            if username:
                cred = ServerCredential(
                    server_id=server.id,
                    user_id=None,
                    is_default=True,
                    username=username,
                    status="available",
                )
                if password:
                    cred.password = password
                db.session.add(cred)

            db.session.commit()

            if username:
                _start_connection_cycle(current_app._get_current_object(), server.id, username, password)

            flash("Server created.", "success")
            return redirect(url_for("admin.server_list"))
    return render_template("servers.html", servers=Server.query.order_by(Server.name).all())


@bp.route("/servers/<int:server_id>/edit", methods=["GET", "POST"])
@admin_required
def server_edit(server_id):
    server = db.get_or_404(Server, server_id)
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        ip = request.form.get("ip", "").strip()
        operating_system = request.form.get("operating_system", "").strip() or server.operating_system
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        try:
            ipaddress.ip_address(ip)
            valid_ip = True
        except ValueError:
            valid_ip = False
        if not name or not valid_ip:
            flash("Server name and valid IP address are required.", "error")
        else:
            server.name = name
            server.ip = ip
            server.operating_system = operating_system
            if "technology_packages" in request.form:
                server.technology_packages = request.form.get("technology_packages", "").strip()

            if username:
                cred = server.default_credential
                if not cred:
                    cred = ServerCredential(
                        server_id=server.id,
                        user_id=None,
                        is_default=True,
                        username=username,
                        status="available",
                    )
                    db.session.add(cred)
                cred.username = username
                if password:
                    cred.password = password

            db.session.commit()

            active_username = username or (server.default_credential.username if server.default_credential else "")
            active_password = password or (server.default_credential.password if server.default_credential else "")
            if active_username:
                server.agent_status = "connecting"
                server.connection_attempts = 1
                server.max_connection_attempts = 5
                server.connection_message = "Initiating connection cycle (1 of 5 retries)..."
                db.session.commit()
                _start_connection_cycle(current_app._get_current_object(), server.id, active_username, active_password or "")

            flash("Server updated.", "success")
            return redirect(url_for("admin.server_list"))
    return render_template("server_form.html", server=server)


@bp.route("/servers/<int:server_id>/reconnect", methods=["POST"])
@admin_required
def server_reconnect(server_id):
    server = db.get_or_404(Server, server_id)

    if request.is_json:
        data = request.get_json() or {}
        username = (data.get("username") or "").strip()
        password = data.get("password") or ""
    else:
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

    cred = server.default_credential
    if not cred:
        cred = ServerCredential(
            server_id=server.id,
            user_id=None,
            is_default=True,
            username=username or "root",
            status="available",
        )
        db.session.add(cred)

    if username:
        cred.username = username
    if password is not None and password != "":
        cred.password = password

    server.agent_status = "connecting"
    server.connection_attempts = 1
    server.max_connection_attempts = 5
    server.connection_message = "Initiating connection cycle (1 of 5 retries)..."
    db.session.commit()

    active_username = cred.username
    active_password = cred.password

    _start_connection_cycle(current_app._get_current_object(), server.id, active_username, active_password, max_retries=5)

    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.headers.get("Accept") == "application/json":
        return jsonify({
            "ok": True,
            "agent_status": "connecting",
            "connection_attempts": 1,
            "max_connection_attempts": 5,
            "connection_message": "Initiating connection cycle (1 of 5 retries)...",
        })

    flash("Reconnection cycle initiated (up to 5 retries).", "success")
    return redirect(url_for("admin.server_list"))


@bp.route("/servers/<int:server_id>/connection-status")
@admin_required
def server_connection_status(server_id):
    server = db.get_or_404(Server, server_id)
    return jsonify({
        "id": server.id,
        "name": server.name,
        "ip": server.ip,
        "operating_system": server.operating_system,
        "technology_packages": server.technology_packages,
        "agent_status": server.agent_status,
        "is_online": server.agent_status == "online",
        "connection_attempts": server.connection_attempts,
        "max_connection_attempts": server.max_connection_attempts or 5,
        "connection_message": server.connection_message or "",
        "ram_total": server.ram_total or "",
        "ram_used": server.ram_used or "",
        "ram_percent": server.ram_percent or 0.0,
        "disk_total": server.disk_total or "",
        "disk_used": server.disk_used or "",
        "disk_percent": server.disk_percent or 0.0,
        "core_tags": server.core_tags or "",
        "tag_lines": server.get_tag_lines(),
        "has_telemetry": server.has_telemetry,
        "k8s_pods": server.get_k8s_pods(),
        "docker_compose_content": server.docker_compose_content or "",
        "docker_compose_path": server.docker_compose_path or "",
        "has_docker_compose": server.has_docker_compose,
    })


@bp.post("/servers/<int:server_id>/delete")
@admin_required
def server_delete(server_id):
    server = db.get_or_404(Server, server_id)
    if server.test_projects or server.production_projects:
        flash("Unassign this server from projects before deleting it.", "error")
    else:
        db.session.delete(server)
        db.session.commit()
        flash("Server deleted.", "success")
    return redirect(request.referrer or url_for("admin.server_list"))


@bp.route("/settings", methods=["GET", "POST"])
@admin_required
def settings_list():
    seed_default_settings()
    if request.method == "POST":
        reset_key = request.form.get("reset", "").strip()
        if reset_key:
            if reset_setting(reset_key):
                flash(f"'{reset_key}' restored to its default value.", "success")
            else:
                flash(f"'{reset_key}' is not a known setting and was not changed.", "error")
            return redirect(url_for("admin.settings_list"))

        validated = {}
        errors = []
        for key in LABEL_LIST_SETTING_KEYS:
            if key in request.form:
                try:
                    validated[key] = ", ".join(validate_label_list(request.form.get(key, ""), key))
                except ValueError as error:
                    errors.append(f"{key}: {error}")
        for key in DIRECTORY_SETTING_KEYS:
            if key in request.form:
                try:
                    validated[key] = validate_directory_setting(request.form.get(key, ""), key)
                except ValueError as error:
                    errors.append(f"{key}: {error}")
        for key in INTEGER_SETTING_KEYS:
            if key in request.form:
                try:
                    validated[key] = validate_integer_setting(request.form.get(key, ""), key)
                except ValueError as error:
                    errors.append(f"{key}: {error}")
        if errors:
            for message in errors:
                flash(message, "error")
            return redirect(url_for("admin.settings_list"))

        for setting in AppSetting.query.all():
            if setting.key in request.form:
                set_setting(setting.key, validated.get(setting.key, request.form.get(setting.key, "").strip()), setting.description)
        flash("Settings saved successfully.", "success")
        return redirect(url_for("admin.settings_list"))

    settings = AppSetting.query.filter(AppSetting.key.notin_(RETIRED_SETTING_KEYS)).order_by(AppSetting.key).all()
    secret_key_configured = bool(os.environ.get("SECRET_KEY"))
    sendgrid_key_configured = bool(os.environ.get("SENDGRID_API_KEY"))

    # Credentials are never editable here - they live in .env - so the screen
    # reports each service as ready or not. service_status reads the
    # environment, which needs no database round-trip.
    service_states = {feature: service_status(feature) for feature in FEATURE_KEYS}

    return render_template(
        "settings.html",
        settings=settings,
        defaults={key: value for key, (value, _description) in DEFAULT_APP_SETTINGS.items()},
        in_effect={setting.key: get_setting(setting.key) for setting in settings},
        label_list_keys=LABEL_LIST_SETTING_KEYS,
        multiline_keys=MULTILINE_SETTING_KEYS,
        boolean_keys=BOOLEAN_SETTING_KEYS,
        directory_keys=DIRECTORY_SETTING_KEYS,
        integer_keys=tuple(INTEGER_SETTING_KEYS),
        # What blank means for each directory setting, so an administrator can see
        # where files go today without having to know the application layout.
        directory_placeholders={
            "upload_file_folder": str(Path(current_app.config["UPLOAD_FOLDER"])),
        },
        integer_bounds={key: bounds for key, bounds in INTEGER_SETTING_KEYS.items()},
        secret_key_configured=secret_key_configured,
        sendgrid_key_configured=sendgrid_key_configured,
        service_states=service_states,
        feature_labels=FEATURE_LABELS,
    )


@bp.post("/settings/run-jobs")
@admin_required
def run_jobs_now():
    results = run_all_scheduled_jobs()
    total_sent = sum(results.values())
    flash(f"Scheduled jobs ran successfully. Sent {total_sent} notification emails ({results}).", "success")
    return redirect(url_for("admin.settings_list"))


# ─── Bulk Email Audit ───────────────────────────────────────────────────────

@bp.get("/bulk-email-audit/export")
@admin_required
def bulk_email_audit_export():
    """Export all bulk email jobs to Excel or CSV with UTF-8 support."""
    import csv
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.styles import Font

    export_format = request.args.get("format", "xlsx").lower()
    jobs = BulkEmailJob.query.order_by(BulkEmailJob.created_at.desc()).all()

    if export_format == "csv":
        # csv.writer emits str, so the buffer is text and encoded on the way
        # out. Writing str into a BytesIO raises TypeError rather than
        # producing a file.
        text = io.StringIO()
        writer = csv.writer(text)
        writer.writerow(["Job ID", "Subject", "From", "Created By", "Created At", "Total", "Sent", "Errors", "Duration (s)", "Summary"])
        for job in jobs:
            writer.writerow([
                job.id, job.subject, job.sender, job.created_by_name,
                job.created_at.strftime("%Y-%m-%d %H:%M:%S") if job.created_at else "",
                job.total, job.sent, job.errors, job.duration_seconds or "", job.summary,
            ])
            for r in job.recipients:
                writer.writerow(["", "", "", "", "", "", "", "", "", f"  → {r.to_email}: {r.status} — {r.reason}"])
        # utf-8-sig so Excel opens non-Latin text without mangling it.
        output = io.BytesIO(text.getvalue().encode("utf-8-sig"))
        output.seek(0)
        return send_file(output, mimetype="text/csv", as_attachment=True, download_name="bulk_email_audit.csv")

    # Default: Excel
    output = io.BytesIO()
    wb = Workbook()
    ws = wb.active
    ws.title = "Bulk Email Audit"
    ws.append(["Job ID", "Subject", "From", "Created By", "Created At", "Total", "Sent", "Errors", "Duration (s)", "Summary"])
    for job in jobs:
        ws.append([
            job.id, job.subject, job.sender, job.created_by_name,
            job.created_at.strftime("%Y-%m-%d %H:%M:%S") if job.created_at else "",
            job.total, job.sent, job.errors, job.duration_seconds or "", job.summary,
        ])
        for r in job.recipients:
            ws.append(["", "", "", "", "", "", "", "", "", f"  → {r.to_email}: {r.status} — {r.reason}"])

    for row in ws.iter_rows(min_row=1, max_row=1):
        for cell in row:
            if cell.value:
                cell.font = Font(bold=True)

    # openpyxl writes nothing until asked. Without this the .xlsx is valid HTTP
    # but empty: 200, right Content-Type, zero bytes.
    wb.save(output)
    output.seek(0)
    return send_file(output, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name="bulk_email_audit.xlsx")


# ─── WhatsApp Audit ─────────────────────────────────────────────────────────

@bp.route("/whatsapp-audit")
@admin_required
def whatsapp_audit():
    """Admin view of all bulk WhatsApp jobs with audit trail."""
    from .models import WhatsAppJob
    jobs = WhatsAppJob.query.order_by(WhatsAppJob.created_at.desc()).all()
    return render_template("whatsapp_audit.html", jobs=jobs)


@bp.get("/whatsapp-audit/export")
@admin_required
def whatsapp_audit_export():
    """Export all bulk WhatsApp jobs to Excel or CSV with UTF-8 support."""
    import csv
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from .models import WhatsAppJob

    export_format = request.args.get("format", "xlsx").lower()
    jobs = WhatsAppJob.query.order_by(WhatsAppJob.created_at.desc()).all()

    if export_format == "csv":
        # csv.writer emits str, so the buffer is text and encoded on the way
        # out. Writing str into a BytesIO raises TypeError rather than
        # producing a file.
        text = io.StringIO()
        writer = csv.writer(text)
        writer.writerow(["Job ID", "Device", "Created By", "Created At", "Total", "Sent", "Errors", "Duration (s)", "Summary"])
        for job in jobs:
            writer.writerow([
                job.id, job.device_name, job.created_by_name,
                job.created_at.strftime("%Y-%m-%d %H:%M:%S") if job.created_at else "",
                job.total, job.sent, job.errors, job.duration_seconds or "", job.summary,
            ])
            for r in job.recipients:
                writer.writerow(["", "", "", "", "", "", "", "", f"  → {r.phone}: {r.status} — {r.reason}"])
        # utf-8-sig so Excel opens non-Latin text without mangling it.
        output = io.BytesIO(text.getvalue().encode("utf-8-sig"))
        output.seek(0)
        return send_file(output, mimetype="text/csv", as_attachment=True, download_name="whatsapp_audit.csv")

    # Default: Excel
    output = io.BytesIO()
    wb = Workbook()
    ws = wb.active
    ws.title = "WhatsApp Audit"
    ws.append(["Job ID", "Device", "Created By", "Created At", "Total", "Sent", "Errors", "Duration (s)", "Summary"])
    for job in jobs:
        ws.append([
            job.id, job.device_name, job.created_by_name,
            job.created_at.strftime("%Y-%m-%d %H:%M:%S") if job.created_at else "",
            job.total, job.sent, job.errors, job.duration_seconds or "", job.summary,
        ])
        for r in job.recipients:
            ws.append(["", "", "", "", "", "", "", "", f"  → {r.phone}: {r.status} — {r.reason}"])

    for row in ws.iter_rows(min_row=1, max_row=1):
        for cell in row:
            if cell.value:
                cell.font = Font(bold=True)

    # openpyxl writes nothing until asked. Without this the .xlsx is valid HTTP
    # but empty: 200, right Content-Type, zero bytes.
    wb.save(output)
    output.seek(0)
    return send_file(output, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name="whatsapp_audit.xlsx")


# ─── SMS Audit ───────────────────────────────────────────────────────────────

@bp.route("/sms-audit")
@admin_required
def sms_audit():
    """Admin view of all bulk SMS jobs with audit trail."""
    from .models import SmsJob
    jobs = SmsJob.query.order_by(SmsJob.created_at.desc()).all()
    return render_template("sms_audit.html", jobs=jobs)


@bp.get("/sms-audit/export")
@admin_required
def sms_audit_export():
    """Export all bulk SMS jobs to Excel or CSV with UTF-8 support."""
    import csv
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from .models import SmsJob

    export_format = request.args.get("format", "xlsx").lower()
    jobs = SmsJob.query.order_by(SmsJob.created_at.desc()).all()

    if export_format == "csv":
        # csv.writer emits str, so the buffer is text and encoded on the way
        # out. Writing str into a BytesIO (as the sibling exports do) raises
        # TypeError rather than producing a file.
        text = io.StringIO()
        writer = csv.writer(text)
        writer.writerow(["Job ID", "Sender", "Region", "Created By", "Created At", "Total", "Sent", "Errors", "Duration (s)", "Summary"])
        for job in jobs:
            writer.writerow([
                job.id, job.sender, job.region, job.created_by_name,
                job.created_at.strftime("%Y-%m-%d %H:%M:%S") if job.created_at else "",
                job.total, job.sent, job.errors, job.duration_seconds or "", job.summary,
            ])
            for r in job.recipients:
                writer.writerow(["", "", "", "", "", "", "", "", "", f"  → {r.phone}: {r.status} — {r.reason}"])
        # utf-8-sig so Excel opens Arabic text without mangling it.
        output = io.BytesIO(text.getvalue().encode("utf-8-sig"))
        output.seek(0)
        return send_file(output, mimetype="text/csv", as_attachment=True, download_name="sms_audit.csv")

    # Default: Excel
    output = io.BytesIO()
    wb = Workbook()
    ws = wb.active
    ws.title = "SMS Audit"
    ws.append(["Job ID", "Sender", "Region", "Created By", "Created At", "Total", "Sent", "Errors", "Duration (s)", "Summary"])
    for job in jobs:
        ws.append([
            job.id, job.sender, job.region, job.created_by_name,
            job.created_at.strftime("%Y-%m-%d %H:%M:%S") if job.created_at else "",
            job.total, job.sent, job.errors, job.duration_seconds or "", job.summary,
        ])
        for r in job.recipients:
            ws.append(["", "", "", "", "", "", "", "", "", f"  → {r.phone}: {r.status} — {r.reason}"])

    for row in ws.iter_rows(min_row=1, max_row=1):
        for cell in row:
            if cell.value:
                cell.font = Font(bold=True)

    wb.save(output)
    output.seek(0)
    return send_file(output, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name="sms_audit.xlsx")


# ─── Service Audit Trail ───────────────────────────────────────────────────

@bp.route("/service-audit")
@admin_required
def service_audit():
    """Admin view of all service audit logs (who, when, request, response)."""
    service_filter = request.args.get("service", "").strip()
    status_filter = request.args.get("status", "").strip()
    start_date_str = request.args.get("start_date", "").strip()
    end_date_str = request.args.get("end_date", "").strip()

    query = ServiceAuditLog.query.order_by(ServiceAuditLog.created_at.desc())
    if service_filter:
        query = query.filter_by(service_key=service_filter)
    if status_filter:
        query = query.filter_by(status=status_filter)

    if start_date_str:
        try:
            start_date = datetime.strptime(start_date_str, "%Y-%m-%d")
            query = query.filter(ServiceAuditLog.created_at >= start_date)
        except ValueError:
            start_date_str = ""

    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str, "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999999)
            query = query.filter(ServiceAuditLog.created_at <= end_date)
        except ValueError:
            end_date_str = ""

    logs = query.limit(500).all()
    return render_template(
        "service_audit_admin.html",
        logs=logs,
        service_filter=service_filter,
        status_filter=status_filter,
        start_date=start_date_str,
        end_date=end_date_str,
        feature_labels=FEATURE_LABELS,
    )


@bp.get("/service-audit/export")
@admin_required
def service_audit_export():
    """Export all service audit log entries to Excel or CSV."""
    import csv
    from openpyxl import Workbook
    from openpyxl.styles import Font

    export_format = request.args.get("format", "xlsx").lower()
    service_filter = request.args.get("service", "").strip()
    status_filter = request.args.get("status", "").strip()
    start_date_str = request.args.get("start_date", "").strip()
    end_date_str = request.args.get("end_date", "").strip()

    query = ServiceAuditLog.query.order_by(ServiceAuditLog.created_at.desc())
    if service_filter:
        query = query.filter_by(service_key=service_filter)
    if status_filter:
        query = query.filter_by(status=status_filter)

    if start_date_str:
        try:
            start_date = datetime.strptime(start_date_str, "%Y-%m-%d")
            query = query.filter(ServiceAuditLog.created_at >= start_date)
        except ValueError:
            pass

    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str, "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999999)
            query = query.filter(ServiceAuditLog.created_at <= end_date)
        except ValueError:
            pass

    logs = query.all()

    if export_format == "csv":
        text = io.StringIO()
        writer = csv.writer(text)
        writer.writerow(["ID", "Timestamp (UTC)", "Service", "Action", "Actor Name", "Actor Email", "Status", "Duration (ms)", "Request Values", "Response Values"])
        for log in logs:
            writer.writerow([
                log.id,
                log.created_at.strftime("%Y-%m-%d %H:%M:%S") if log.created_at else "",
                FEATURE_LABELS.get(log.service_key, log.service_name or log.service_key),
                log.action,
                log.actor_name,
                log.actor_email,
                log.status,
                log.duration_ms or 0,
                log.request_data or "",
                log.response_data or "",
            ])
        output = io.BytesIO(text.getvalue().encode("utf-8-sig"))
        output.seek(0)
        return send_file(output, mimetype="text/csv", as_attachment=True, download_name="service_audit_trail.csv")

    # Excel format
    output = io.BytesIO()
    wb = Workbook()
    ws = wb.active
    ws.title = "Service Audit Trail"
    ws.append(["ID", "Timestamp (UTC)", "Service", "Action", "Actor Name", "Actor Email", "Status", "Duration (ms)", "Request Values", "Response Values"])
    for log in logs:
        ws.append([
            log.id,
            log.created_at.strftime("%Y-%m-%d %H:%M:%S") if log.created_at else "",
            FEATURE_LABELS.get(log.service_key, log.service_name or log.service_key),
            log.action,
            log.actor_name,
            log.actor_email,
            log.status,
            log.duration_ms or 0,
            log.request_data or "",
            log.response_data or "",
        ])

    for row in ws.iter_rows(min_row=1, max_row=1):
        for cell in row:
            if cell.value:
                cell.font = Font(bold=True)

    wb.save(output)
    output.seek(0)
    return send_file(output, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name="service_audit_trail.xlsx")


# ─── Utility Application Feedback & Suggestions Moderation ─────────────────

@bp.route("/feedback")
@admin_required
def feedback_dashboard():
    """Admin dashboard for viewing, monitoring, and moderating utility app feedback."""
    app_filter = request.args.get("app", "").strip()
    target_filter = request.args.get("target", "").strip()
    status_filter = request.args.get("status", "").strip()

    query = UtilityAppFeedback.query.order_by(UtilityAppFeedback.created_at.desc(), UtilityAppFeedback.id.desc())
    if app_filter:
        query = query.filter_by(feature_key=app_filter)
    if target_filter:
        query = query.filter_by(target_type=target_filter)
    if status_filter:
        query = query.filter_by(status=status_filter)

    feedbacks = query.all()

    # Calculate overall metrics
    all_existing = UtilityAppFeedback.query.filter_by(target_type=FEEDBACK_TARGET_EXISTING).all()
    overall_existing_count = len(all_existing)
    rated = [fb.rating for fb in all_existing if fb.rating is not None]
    overall_avg_display = round(sum(rated) / len(rated), 1) if rated else None

    overall_new_count = UtilityAppFeedback.query.filter_by(target_type=FEEDBACK_TARGET_NEW).count()

    # Stats per feature key
    stats_by_key = {}
    for key in FEATURE_KEYS:
        app_feedbacks = [fb for fb in all_existing if fb.feature_key == key]
        ratings = [fb.rating for fb in app_feedbacks if fb.rating is not None]
        avg = round(sum(ratings) / len(ratings), 1) if ratings else None
        stats_by_key[key] = {
            "avg_rating": avg,
            "total_count": len(app_feedbacks),
        }

    return render_template(
        "feedback_admin.html",
        feedbacks=feedbacks,
        overall_avg_display=overall_avg_display,
        overall_existing_count=overall_existing_count,
        overall_new_count=overall_new_count,
        feature_keys=FEATURE_KEYS,
        stats_by_key=stats_by_key,
        app_filter=app_filter,
        feature_labels=FEATURE_LABELS,
        target_filter=target_filter,
        status_filter=status_filter,
    )


@bp.post("/feedback/<int:feedback_id>/status")
@admin_required
def feedback_toggle_status(feedback_id: int):
    """Toggle visibility status of a feedback entry between active and hidden."""
    feedback = db.session.get(UtilityAppFeedback, feedback_id)
    if not feedback:
        return jsonify(error="Feedback not found"), 404

    new_status = request.form.get("status", "").strip().lower()
    if new_status not in (FEEDBACK_STATUS_ACTIVE, FEEDBACK_STATUS_HIDDEN):
        return jsonify(error="Invalid status"), 400

    feedback.status = new_status
    feedback.admin_reviewed_by_id = current_user.id
    feedback.admin_reviewed_at = datetime.now(timezone.utc)
    db.session.commit()

    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
        return jsonify(success=True, status=feedback.status)

    flash("Feedback visibility updated.", "success")
    return redirect(url_for("admin.feedback_dashboard"))


@bp.post("/feedback/<int:feedback_id>/notes")
@admin_required
def feedback_save_notes(feedback_id: int):
    """Record internal admin notes/comments against user feedback."""
    feedback = db.session.get(UtilityAppFeedback, feedback_id)
    if not feedback:
        return jsonify(error="Feedback not found"), 404

    admin_notes = request.form.get("admin_notes", "").strip()
    feedback.admin_notes = admin_notes
    feedback.admin_reviewed_by_id = current_user.id
    feedback.admin_reviewed_at = datetime.now(timezone.utc)
    db.session.commit()

    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
        return jsonify(
            success=True,
            admin_notes=feedback.admin_notes,
            reviewer_name=current_user.name,
            reviewed_at=feedback.admin_reviewed_at.strftime("%Y-%m-%d %H:%M") if feedback.admin_reviewed_at else "",
        )

    flash("Admin notes saved.", "success")
    return redirect(url_for("admin.feedback_dashboard"))


@bp.get("/feedback/export")
@admin_required
def feedback_export():
    """Export feedback submissions to Excel (.xlsx) or CSV."""
    import csv
    from openpyxl import Workbook
    from openpyxl.styles import Font

    export_format = request.args.get("format", "xlsx").lower()
    app_filter = request.args.get("app", "").strip()
    target_filter = request.args.get("target", "").strip()
    status_filter = request.args.get("status", "").strip()

    query = UtilityAppFeedback.query.order_by(UtilityAppFeedback.created_at.desc(), UtilityAppFeedback.id.desc())
    if app_filter:
        query = query.filter_by(feature_key=app_filter)
    if target_filter:
        query = query.filter_by(target_type=target_filter)
    if status_filter:
        query = query.filter_by(status=status_filter)

    feedbacks = query.all()

    if export_format == "csv":
        text = io.StringIO()
        writer = csv.writer(text)
        writer.writerow([
            "ID", "Submitted (UTC)", "Category", "Utility App", "Rating (1-10)",
            "User Comments", "Member Name", "Member Email", "Status",
            "Admin Notes", "Reviewed By", "Reviewed At"
        ])
        for fb in feedbacks:
            writer.writerow([
                fb.id,
                fb.created_at.strftime("%Y-%m-%d %H:%M") if fb.created_at else "",
                "New Proposal" if fb.target_type == FEEDBACK_TARGET_NEW else "Existing Review",
                FEATURE_LABELS.get(fb.feature_key, fb.app_title),
                fb.rating if fb.rating is not None else "",
                fb.comments or "",
                fb.member_name or (fb.member.name if fb.member else ""),
                fb.member_email or (fb.member.email if fb.member else ""),
                fb.status,
                fb.admin_notes or "",
                fb.admin_reviewer.name if fb.admin_reviewer else "",
                fb.admin_reviewed_at.strftime("%Y-%m-%d %H:%M") if fb.admin_reviewed_at else "",
            ])
        output = io.BytesIO(text.getvalue().encode("utf-8-sig"))
        output.seek(0)
        return send_file(output, mimetype="text/csv", as_attachment=True, download_name="utility_app_feedback.csv")

    # Excel format
    output = io.BytesIO()
    wb = Workbook()
    ws = wb.active
    ws.title = "Utility App Feedback"
    ws.append([
        "ID", "Submitted (UTC)", "Category", "Utility App", "Rating (1-10)",
        "User Comments", "Member Name", "Member Email", "Status",
        "Admin Notes", "Reviewed By", "Reviewed At"
    ])
    for fb in feedbacks:
        ws.append([
            fb.id,
            fb.created_at.strftime("%Y-%m-%d %H:%M") if fb.created_at else "",
            "New Proposal" if fb.target_type == FEEDBACK_TARGET_NEW else "Existing Review",
            FEATURE_LABELS.get(fb.feature_key, fb.app_title),
            fb.rating if fb.rating is not None else "",
            fb.comments or "",
            fb.member_name or (fb.member.name if fb.member else ""),
            fb.member_email or (fb.member.email if fb.member else ""),
            fb.status,
            fb.admin_notes or "",
            fb.admin_reviewer.name if fb.admin_reviewer else "",
            fb.admin_reviewed_at.strftime("%Y-%m-%d %H:%M") if fb.admin_reviewed_at else "",
        ])

    for row in ws.iter_rows(min_row=1, max_row=1):
        for cell in row:
            if cell.value:
                cell.font = Font(bold=True)

    wb.save(output)
    output.seek(0)
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name="utility_app_feedback.xlsx",
    )


@bp.route("/permissions-matrix", methods=["GET", "POST"])
@admin_required
def permissions_matrix():
    members = Member.query.order_by(Member.name).all()
    non_admin_members = [m for m in members if not m.is_admin]
    servers = Server.query.order_by(Server.name).all()
    command_items = CommandItem.query.order_by(CommandItem.name).all()
    command_groups = CommandGroup.query.order_by(CommandGroup.name).all()

    active_tab = request.args.get("active_tab", "server_access")

    if request.method == "POST":
        matrix_type = request.form.get("matrix_type", "server_access")
        active_tab = matrix_type

        if matrix_type in ("member_capabilities", "all"):
            for m in non_admin_members:
                m.can_add_command_items = bool(request.form.get(f"can_add_items_{m.id}"))
                m.can_add_command_groups = bool(request.form.get(f"can_add_groups_{m.id}"))
            db.session.commit()
            if matrix_type == "member_capabilities":
                flash("Member capabilities updated successfully.", "success")

        if matrix_type in ("server_access", "all"):
            for s in servers:
                for m in non_admin_members:
                    can_view = bool(request.form.get(f"srv_view_{s.id}_{m.id}"))
                    can_edit = bool(request.form.get(f"srv_edit_{s.id}_{m.id}"))
                    access = ServerAccess.query.filter_by(server_id=s.id, member_id=m.id).first()
                    if can_view or can_edit:
                        if not access:
                            access = ServerAccess(server_id=s.id, member_id=m.id, granted_by_id=current_user.id)
                            db.session.add(access)
                        access.can_view = can_view
                        access.can_edit = can_edit
                    else:
                        if access:
                            access.can_view = False
                            access.can_edit = False
            db.session.commit()
            if matrix_type == "server_access":
                flash("Server access permissions updated successfully.", "success")

        if matrix_type in ("command_items", "all"):
            for item in command_items:
                for m in non_admin_members:
                    if item.created_by_id == m.id:
                        continue
                    can_view = bool(request.form.get(f"item_view_{item.id}_{m.id}"))
                    can_edit = bool(request.form.get(f"item_edit_{item.id}_{m.id}"))
                    perm = CommandItemPermission.query.filter_by(command_item_id=item.id, user_id=m.id).first()
                    if can_view or can_edit:
                        if not perm:
                            perm = CommandItemPermission(command_item_id=item.id, user_id=m.id)
                            db.session.add(perm)
                        perm.can_view = can_view
                        perm.can_run = can_view
                        perm.can_view_logs = can_view
                        perm.can_edit = can_edit
                        perm.can_duplicate = can_edit
                    else:
                        if perm:
                            perm.can_view = False
                            perm.can_run = False
                            perm.can_view_logs = False
                            perm.can_edit = False
                            perm.can_duplicate = False
            db.session.commit()
            if matrix_type == "command_items":
                flash("Command Items permissions updated successfully.", "success")

        if matrix_type in ("command_groups", "all"):
            for group in command_groups:
                for m in non_admin_members:
                    if group.created_by_id == m.id:
                        continue
                    can_view = bool(request.form.get(f"group_view_{group.id}_{m.id}"))
                    can_edit = bool(request.form.get(f"group_edit_{group.id}_{m.id}"))
                    perm = CommandGroupPermission.query.filter_by(group_id=group.id, user_id=m.id).first()
                    if can_view or can_edit:
                        if not perm:
                            perm = CommandGroupPermission(group_id=group.id, user_id=m.id)
                            db.session.add(perm)
                        perm.can_view = can_view
                        perm.can_run = can_view
                        perm.can_view_logs = can_view
                        perm.can_edit = can_edit
                        perm.can_duplicate = can_edit
                    else:
                        if perm:
                            perm.can_view = False
                            perm.can_run = False
                            perm.can_view_logs = False
                            perm.can_edit = False
                            perm.can_duplicate = False
            db.session.commit()
            if matrix_type == "command_groups":
                flash("Command Groups permissions updated successfully.", "success")

        if matrix_type == "all":
            flash("All permissions updated successfully.", "success")

        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
            return jsonify({"success": True, "message": "Permissions updated successfully."})
        return redirect(url_for("admin.permissions_matrix", active_tab=active_tab))

    server_access_map = {(sa.server_id, sa.member_id): sa for sa in ServerAccess.query.all()}
    item_perms_map = {(p.command_item_id, p.user_id): p for p in CommandItemPermission.query.all()}
    group_perms_map = {(p.group_id, p.user_id): p for p in CommandGroupPermission.query.all()}

    return render_template(
        "admin_permissions_grid.html",
        members=members,
        non_admin_members=non_admin_members,
        servers=servers,
        command_items=command_items,
        command_groups=command_groups,
        server_access_map=server_access_map,
        item_perms_map=item_perms_map,
        group_perms_map=group_perms_map,
        active_tab=active_tab,
    )


@bp.route("/analytics-properties", methods=["GET"])
@admin_required
def analytics_properties():
    """Admin management screen for Google Analytics properties and member access."""
    properties = GoogleAnalyticsProperty.query.order_by(GoogleAnalyticsProperty.display_name.asc()).all()
    members = Member.query.filter_by(is_admin=False).order_by(Member.name.asc()).all()
    last_synced_at = db.session.query(db.func.max(GoogleAnalyticsProperty.last_synced_at)).scalar()
    return render_template(
        "analytics_properties.html",
        properties=properties,
        members=members,
        last_synced_at=last_synced_at,
    )


@bp.route("/analytics-properties/sync", methods=["POST"])
@admin_required
def analytics_properties_sync():
    """Manually fetches and synchronizes GA properties from Google Analytics Admin API on demand."""
    try:
        discovered = google_analytics.discover_properties()
        new_count = 0
        updated_count = 0
        now = datetime.now(timezone.utc)
        for item in discovered:
            prop_id = item["property_id"]
            existing = GoogleAnalyticsProperty.query.filter_by(property_id=prop_id).first()
            if existing:
                existing.display_name = item["display_name"]
                existing.account_name = item["account_name"]
                existing.last_synced_at = now
                updated_count += 1
            else:
                new_prop = GoogleAnalyticsProperty(
                    property_id=prop_id,
                    display_name=item["display_name"],
                    account_name=item["account_name"],
                    last_synced_at=now,
                )
                db.session.add(new_prop)
                new_count += 1
        db.session.commit()
        flash(f"Refetched {len(discovered)} properties from Google Analytics ({new_count} new, {updated_count} updated).", "success")
    except Exception as e:
        flash(f"Failed to refetch Google Analytics properties: {e}", "error")
    return redirect(url_for("admin.analytics_properties"))


@bp.route("/analytics-properties/<int:prop_id>/access", methods=["POST"])
@admin_required
def analytics_property_update_access(prop_id: int):
    """Updates friendly name and access permissions for a specific property."""
    prop = db.session.get(GoogleAnalyticsProperty, prop_id)
    if not prop:
        flash("Property not found.", "error")
        return redirect(url_for("admin.analytics_properties"))

    if "user_friendly_name" in request.form:
        prop.user_friendly_name = request.form.get("user_friendly_name", "").strip()

    all_members = request.form.get("all_members") == "1"
    prop.all_members = all_members

    if not all_members:
        member_ids = request.form.getlist("member_ids", type=int)
        selected_members = Member.query.filter(Member.id.in_(member_ids)).all() if member_ids else []
        prop.authorized_members = selected_members
    else:
        prop.authorized_members = []

    db.session.commit()
    flash(f"Updated settings for '{prop.friendly_label}'.", "success")
    return redirect(url_for("admin.analytics_properties"))


@bp.route("/analytics-properties/add", methods=["POST"])
@admin_required
def analytics_property_add_manual():
    """Manually add a Google Analytics property ID."""
    raw_prop_id = request.form.get("property_id", "").strip().replace("properties/", "")
    display_name = request.form.get("display_name", "").strip()
    user_friendly_name = request.form.get("user_friendly_name", "").strip()
    account_name = request.form.get("account_name", "").strip() or "Manual Registration"

    if not raw_prop_id or not display_name:
        flash("Property ID and Property Name are required.", "error")
        return redirect(url_for("admin.analytics_properties"))

    existing = GoogleAnalyticsProperty.query.filter_by(property_id=raw_prop_id).first()
    if existing:
        flash(f"Property with ID '{raw_prop_id}' already exists.", "error")
        return redirect(url_for("admin.analytics_properties"))

    new_prop = GoogleAnalyticsProperty(
        property_id=raw_prop_id,
        display_name=display_name,
        user_friendly_name=user_friendly_name,
        account_name=account_name,
        last_synced_at=datetime.now(timezone.utc),
    )
    db.session.add(new_prop)
    db.session.commit()
    flash(f"Added Google Analytics property '{new_prop.friendly_label}'.", "success")
    return redirect(url_for("admin.analytics_properties"))


@bp.route("/analytics-properties/<int:prop_id>/delete", methods=["POST"])
@admin_required
def analytics_property_delete(prop_id: int):
    """Delete a Google Analytics property."""
    prop = db.session.get(GoogleAnalyticsProperty, prop_id)
    if prop:
        display_name = prop.display_name
        db.session.delete(prop)
        db.session.commit()
        flash(f"Deleted property '{display_name}'.", "success")
    return redirect(url_for("admin.analytics_properties"))





@bp.route("/remote-clients", methods=["GET"])
@admin_required
def remote_clients():
    """Admin UI for configuring Bulk API CORS origins and managing member API keys."""
    from flask import current_app
    from .settings import get_setting

    cors_origins = get_setting("bulk_api_cors_origins") or ""
    env_cors_origins = current_app.config.get("BULK_API_CORS_ORIGINS", "*")
    members = Member.query.order_by(Member.name.asc()).all()
    member_features: dict[int, list[str]] = {}
    for member_id, feature_key in db.session.execute(
        db.select(AppFeatureAccess.member_id, AppFeatureAccess.feature_key).order_by(AppFeatureAccess.feature_key)
    ):
        member_features.setdefault(member_id, []).append(feature_key)

    return render_template(
        "remote_clients.html",
        cors_origins=cors_origins,
        env_cors_origins=env_cors_origins,
        members=members,
        member_features=member_features,
    )


@bp.post("/remote-clients/cors")
@admin_required
def remote_clients_save_cors():
    """Save comma-separated CORS allowed origins for Bulk Services API."""
    from .settings import set_setting

    raw_origins = request.form.get("bulk_api_cors_origins", "").strip()
    entries = [o.strip().rstrip("/") for o in raw_origins.replace("\n", ",").split(",") if o.strip()]
    normalized = ", ".join(entries)
    set_setting("bulk_api_cors_origins", normalized)
    flash("CORS allowed origins updated.", "success")
    return redirect(url_for("admin.remote_clients"))


@bp.post("/remote-clients/api-keys/<int:member_id>/generate")
@admin_required
def remote_clients_generate_key(member_id: int):
    """Generate or regenerate an API key for a member."""
    member = db.get_or_404(Member, member_id)
    had_key = bool(member.api_key)
    member.generate_api_key()
    db.session.commit()
    flash(f"API key {'regenerated' if had_key else 'generated'} for {member.name}.", "success")
    return redirect(url_for("admin.remote_clients"))


@bp.post("/remote-clients/api-keys/<int:member_id>/revoke")
@admin_required
def remote_clients_revoke_key(member_id: int):
    """Revoke a member's API key."""
    member = db.get_or_404(Member, member_id)
    member.api_key = None
    db.session.commit()
    flash(f"API key revoked for {member.name}.", "success")
    return redirect(url_for("admin.remote_clients"))
