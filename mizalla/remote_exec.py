"""Remote Server Command Execution and Orchestration Blueprint (Pure Flask + AsyncSSH).

Features:
- Agentless AsyncSSH execution with persistent single-session sequential groups.
- Server Cards with live status badges, password copy, and inline credential fallback.
- Command Items (Remote, Local, Upload) with deduplicated {{ Variable }} placeholders.
- Command Groups with ADD, CLEAR, MOVE UP, MOVE DOWN, EDIT, REMOVE.
- DUPLICATE for both Command Items and Command Groups.
- Live RUNNING status with spinner and button lockout visible to all users who can run.
- Accordion history with green tick (✓) and red cross (✗), 25-item pagination, lazy-loaded last 10 lines.
- Granular Admin RBAC: can_run, can_view_logs, can_edit, can_create, can_duplicate.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from functools import wraps

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from .asyncssh_engine import extract_variable_names, test_ssh_connection
from .command_group_transfer import BundleError, export_group, import_group, parse_bundle
from .extensions import db
from .feature_access import has_feature_access
from .models import (
    COMMAND_STATUS_COMPLETED,
    COMMAND_STATUS_FAILED,
    COMMAND_STATUS_PENDING,
    COMMAND_STATUS_RUNNING,
    COMMAND_STATUS_TERMINATED,
    COMMAND_TYPE_LOCAL,
    COMMAND_TYPE_REMOTE,
    COMMAND_TYPE_UPLOAD,
    FEATURE_REMOTE_EXEC,
    VAR_TYPE_BOOLEAN,
    VAR_TYPE_NUMBER,
    VAR_TYPE_TEXT,
    CommandAudit,
    CommandGroup,
    CommandGroupItem,
    CommandGroupPermission,
    CommandItem,
    CommandItemPermission,
    CommandVariable,
    Member,
    Server,
    ServerAccess,
    ServerCredential,
)
from .remote_exec_client import (
    dispatch_command_group,
    dispatch_command_item,
    get_connectable_servers_for_user,
    get_effective_credential,
    get_server_user_auth_status,
    probe_server_health_sync,
    terminate_running_audit,
    user_can_add_group,
    user_can_add_item,
    user_can_delete_group,
    user_can_delete_item,
    user_can_duplicate_group,
    user_can_duplicate_item,
    user_can_edit_group,
    user_can_edit_item,
    user_can_run_group,
    user_can_run_item,
    user_can_view_group,
    user_can_view_group_logs,
    user_can_view_item,
    user_can_view_item_logs,
    user_can_view_server,
)

bp = Blueprint("remote_exec", __name__, url_prefix="/apps/remote-exec")


def remote_exec_required(view):
    """Enforce feature grant access for remote execution."""
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not has_feature_access(current_user, FEATURE_REMOTE_EXEC):
            return render_template(
                "error.html",
                title="Not permitted",
                message=(
                    "You do not have access to Remote Command Execution. "
                    "An administrator grants this service from Member accounts."
                ),
            ), 403
        return view(*args, **kwargs)
    return wrapped


# ─── Dashboard ───────────────────────────────────────────────────────────────

@bp.route("/")
@remote_exec_required
def dashboard():
    """Main dashboard displaying Server Cards, Command Groups, Items, and Accordions."""
    page = request.args.get("page", 1, type=int)
    per_page = 25

    # Filter servers by View permission
    all_servers = Server.query.order_by(Server.name).all()
    servers = [s for s in all_servers if user_can_view_server(current_user, s)]

    # Compute server auth and connection states for the logged-in user
    server_auth = {s.id: get_server_user_auth_status(s, current_user) for s in servers}
    connectable_servers = [s for s in servers if server_auth[s.id]["is_connectable"]]

    # Accessible Command Groups
    all_groups = CommandGroup.query.order_by(CommandGroup.name).all()
    accessible_groups = [g for g in all_groups if user_can_view_group(current_user, g)]

    # Accessible Command Items
    all_items = CommandItem.query.order_by(CommandItem.name).all()
    accessible_items = [i for i in all_items if user_can_view_item(current_user, i)]

    # Historical Audits (paginated 25 per page)
    # Filter audits to commands on accessible servers
    accessible_server_ids = [s.id for s in servers]
    query = CommandAudit.query.order_by(CommandAudit.created_at.desc())
    if not current_user.is_admin:
        if accessible_server_ids:
            query = query.filter(CommandAudit.server_id.in_(accessible_server_ids))
        else:
            query = query.filter(CommandAudit.id == -1)
    total_audits = query.count()
    total_pages = max(1, math.ceil(total_audits / per_page))
    page = max(1, min(page, total_pages))

    history_audits = query.offset((page - 1) * per_page).limit(per_page).all()

    # Currently running audits for instant template rendering of RUNNING spinner and disabled buttons
    active_audits = CommandAudit.query.filter(
        CommandAudit.status.in_([COMMAND_STATUS_PENDING, COMMAND_STATUS_RUNNING])
    ).all()
    running_item_ids = {a.command_item_id for a in active_audits if a.command_item_id}
    running_group_ids = {a.group_id for a in active_audits if a.group_id}

    # Build can_view_logs mapping for history items
    logs_allowed = {}
    for audit in history_audits:
        can_view = False
        if current_user.is_admin:
            can_view = True
        elif audit.group_id and audit.group:
            can_view = user_can_view_group_logs(current_user, audit.group)
        elif audit.command_item_id and audit.command_item:
            can_view = user_can_view_item_logs(current_user, audit.command_item)
        elif audit.user_id == current_user.id:
            can_view = True
        logs_allowed[audit.id] = can_view

    return render_template(
        "remote_exec_dashboard.html",
        servers=servers,
        server_auth=server_auth,
        connectable_servers=connectable_servers,
        can_add_item=user_can_add_item(current_user),
        can_add_group=user_can_add_group(current_user),
        command_groups=accessible_groups,
        command_items=accessible_items,
        history_audits=history_audits,
        logs_allowed=logs_allowed,
        current_page=page,
        total_pages=total_pages,
        running_group_ids=running_group_ids,
        running_item_ids=running_item_ids,
        user_can_edit_group=lambda g: user_can_edit_group(current_user, g),
        user_can_delete_group=lambda g: user_can_delete_group(current_user, g),
        user_can_duplicate_group=lambda g: user_can_duplicate_group(current_user, g),
        user_can_edit_item=lambda i: user_can_edit_item(current_user, i),
        user_can_delete_item=lambda i: user_can_delete_item(current_user, i),
        user_can_duplicate_item=lambda i: user_can_duplicate_item(current_user, i),
        import_servers=all_servers if current_user.is_admin else [],
    )


# ─── Live Status Polling (Running Spinner & Button Lockout) ───────────────────

@bp.get("/active-status")
@remote_exec_required
def active_status():
    """Returns currently running command audits, items, and groups.
    
    Visible to all users who can run items or groups so buttons disable and
    the word 'RUNNING' with a SPINNER appears simultaneously.
    """
    running_audits = CommandAudit.query.filter(
        CommandAudit.status.in_([COMMAND_STATUS_PENDING, COMMAND_STATUS_RUNNING])
    ).all()

    running_item_ids = [a.command_item_id for a in running_audits if a.command_item_id]
    running_group_ids = [a.group_id for a in running_audits if a.group_id]
    running_group_steps = {}
    for a in running_audits:
        if a.group_id and a.entry_type == "group":
            running_group_steps[str(a.group_id)] = {
                "audit_id": a.id,
                "status": a.status,
                "steps": a.steps_data,
            }

    return jsonify(
        has_running=bool(running_audits),
        running_item_ids=running_item_ids,
        running_group_ids=running_group_ids,
        running_group_steps=running_group_steps,
        running_audits=[
            {
                "id": a.id,
                "task_id": a.task_id,
                "title": a.title,
                "status": a.status,
                "entry_type": a.entry_type,
                "item_id": a.command_item_id,
                "group_id": a.group_id,
                "steps": a.steps_data,
            }
            for a in running_audits
        ],
    )


# ─── Credential Copy, Verification & Fallback Endpoints ───────────────────────

@bp.get("/servers/<int:server_id>/password")
@remote_exec_required
def get_server_password(server_id: int):
    """Returns decrypted password for clipboard copy."""
    server = Server.query.get_or_404(server_id)
    if not user_can_view_server(current_user, server):
        return jsonify(success=False, error="You do not have access to this server."), 403

    auth = get_server_user_auth_status(server, current_user)
    if not auth["can_copy_password"]:
        return jsonify(success=False, error="Password copy is disabled for this server."), 403

    cred = get_effective_credential(server_id, current_user.id)
    if not cred or not cred.password:
        return jsonify(success=False, error="No password configured for this server."), 404
    return jsonify(success=True, password=cred.password)


@bp.post("/servers/<int:server_id>/verify")
@remote_exec_required
def verify_server_connection(server_id: int):
    """Reconnect / verify SSH connection using effective user credentials with 5s timeout."""
    server = Server.query.get_or_404(server_id)
    if not user_can_view_server(current_user, server):
        return jsonify(success=False, error="You do not have access to this server."), 403

    cred = get_effective_credential(server_id, current_user.id)
    if not cred or (not cred.password and not cred.private_key):
        return jsonify(
            success=False,
            error="No credentials found for this server. Please enter credentials.",
            no_credentials=True,
        ), 400

    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        ok, msg, telemetry = loop.run_until_complete(
            test_ssh_connection(
                ip=server.ip,
                port=server.ssh_port or 22,
                username=cred.username,
                password=cred.password,
                private_key=cred.private_key,
                timeout=5,
            )
        )
    except Exception as exc:
        ok = False
        msg = str(exc)
        telemetry = {}
    finally:
        loop.close()

    grant = ServerAccess.query.filter_by(server_id=server.id, member_id=current_user.id).first()
    if not grant:
        grant = ServerAccess(server_id=server.id, member_id=current_user.id, granted_by_id=current_user.id)
        db.session.add(grant)

    now_utc = datetime.now(timezone.utc)
    if ok:
        grant.last_connected_at = now_utc
        grant.connection_status = "available"
        cred.status = "available"
        cred.last_tested = now_utc

        server.status = "available"
        server.last_checked = now_utc
        if telemetry.get("operating_system"):
            server.operating_system = telemetry["operating_system"]
        elif telemetry.get("os_version"):
            server.operating_system = telemetry["os_version"]
        if telemetry.get("os_type"):
            server.os_type = telemetry["os_type"]
        if telemetry.get("os_version"):
            server.os_version = telemetry["os_version"]
        if telemetry.get("packages_summary"):
            server.packages_summary = telemetry["packages_summary"]
        if telemetry.get("ram_total"):
            server.ram_total = telemetry["ram_total"]
        if telemetry.get("ram_used"):
            server.ram_used = telemetry["ram_used"]
        if "ram_percent" in telemetry:
            server.ram_percent = float(telemetry.get("ram_percent") or 0.0)
        if telemetry.get("disk_total"):
            server.disk_total = telemetry["disk_total"]
        if telemetry.get("disk_used"):
            server.disk_used = telemetry["disk_used"]
        if "disk_percent" in telemetry:
            server.disk_percent = float(telemetry.get("disk_percent") or 0.0)
        if "core_tags" in telemetry:
            server.core_tags = telemetry.get("core_tags") or ""
        if "k8s_pods" in telemetry:
            pods = telemetry.get("k8s_pods")
            if isinstance(pods, (list, dict)):
                server.k8s_pods = json.dumps(pods)
            else:
                server.k8s_pods = pods or ""
        if "docker_compose_content" in telemetry:
            server.docker_compose_content = telemetry.get("docker_compose_content") or ""
        if "docker_compose_path" in telemetry:
            server.docker_compose_path = telemetry.get("docker_compose_path") or ""

        db.session.commit()

        auth = get_server_user_auth_status(server, current_user)
        formatted_time = now_utc.strftime("%b %d, %Y %H:%M")

        return jsonify(
            success=True,
            message="Connection verified successfully!",
            last_connected_at=formatted_time,
            last_connected_formatted=formatted_time,
            can_copy_password=auth["can_copy_password"],
            os_type=server.os_type,
            os_version=server.os_version,
            operating_system=server.operating_system,
            ram_total=server.ram_total,
            ram_used=server.ram_used,
            ram_percent=server.ram_percent,
            disk_total=server.disk_total,
            disk_used=server.disk_used,
            disk_percent=server.disk_percent,
            core_tags=server.core_tags,
            tag_lines=server.get_tag_lines(),
            k8s_pods=server.get_k8s_pods(),
            docker_compose_content=server.docker_compose_content or "",
            docker_compose_path=server.docker_compose_path or "",
            has_docker_compose=server.has_docker_compose,
        )
    else:
        grant.connection_status = "failed"
        cred.status = "failed"
        cred.last_tested = now_utc
        db.session.commit()
        return jsonify(success=False, error=msg)


@bp.post("/servers/<int:server_id>/fallback-credential")
@remote_exec_required
def save_fallback_credential(server_id: int):
    """Inline credential fallback form: tests connection immediately via AsyncSSH and saves."""
    server = Server.query.get_or_404(server_id)
    if not user_can_view_server(current_user, server):
        return jsonify(success=False, error="You do not have access to this server."), 403

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "").strip()
    private_key = request.form.get("private_key", "").strip()

    if not username:
        return jsonify(success=False, error="Username is required."), 400

    # Test connection via AsyncSSH
    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        ok, msg, telemetry = loop.run_until_complete(
            test_ssh_connection(
                ip=server.ip,
                port=server.ssh_port or 22,
                username=username,
                password=password,
                private_key=private_key,
                timeout=5,
            )
        )
    finally:
        loop.close()

    if not ok:
        return jsonify(success=False, error=msg), 400

    now_utc = datetime.now(timezone.utc)

    # Save credential for this user
    cred = ServerCredential.query.filter_by(server_id=server.id, user_id=current_user.id).first()
    if not cred:
        cred = ServerCredential(server_id=server.id, user_id=current_user.id)
        db.session.add(cred)

    cred.username = username
    if password:
        cred.password = password
    if private_key:
        cred.private_key = private_key
    cred.status = "available"
    cred.last_tested = now_utc

    # If current user is Admin, set as default credential
    if current_user.is_admin:
        cred.is_default = True

    # Record user connection in ServerAccess
    grant = ServerAccess.query.filter_by(server_id=server.id, member_id=current_user.id).first()
    if not grant:
        grant = ServerAccess(server_id=server.id, member_id=current_user.id, granted_by_id=current_user.id)
        db.session.add(grant)
    grant.last_connected_at = now_utc
    grant.connection_status = "available"

    # Update server telemetry
    server.status = "available"
    server.last_checked = now_utc
    if telemetry.get("operating_system"):
        server.operating_system = telemetry["operating_system"]
    elif telemetry.get("os_version"):
        server.operating_system = telemetry["os_version"]
    if telemetry.get("os_type"):
        server.os_type = telemetry["os_type"]
    if telemetry.get("os_version"):
        server.os_version = telemetry["os_version"]
    if telemetry.get("packages_summary"):
        server.packages_summary = telemetry["packages_summary"]
    if telemetry.get("ram_total"):
        server.ram_total = telemetry["ram_total"]
    if telemetry.get("ram_used"):
        server.ram_used = telemetry["ram_used"]
    if "ram_percent" in telemetry:
        server.ram_percent = float(telemetry.get("ram_percent") or 0.0)
    if telemetry.get("disk_total"):
        server.disk_total = telemetry["disk_total"]
    if telemetry.get("disk_used"):
        server.disk_used = telemetry["disk_used"]
    if "disk_percent" in telemetry:
        server.disk_percent = float(telemetry.get("disk_percent") or 0.0)
    if "core_tags" in telemetry:
        server.core_tags = telemetry.get("core_tags") or ""
    if "k8s_pods" in telemetry:
        pods = telemetry.get("k8s_pods")
        if isinstance(pods, (list, dict)):
            server.k8s_pods = json.dumps(pods)
        else:
            server.k8s_pods = pods or ""
    if "docker_compose_content" in telemetry:
        server.docker_compose_content = telemetry.get("docker_compose_content") or ""
    if "docker_compose_path" in telemetry:
        server.docker_compose_path = telemetry.get("docker_compose_path") or ""

    db.session.commit()
    formatted_time = now_utc.strftime("%b %d, %Y %H:%M")
    return jsonify(
        success=True,
        message="Connection verified! Server is now AVAILABLE.",
        last_connected_at=formatted_time,
        last_connected_formatted=formatted_time,
        can_copy_password=True,
        os_type=server.os_type,
        os_version=server.os_version,
        operating_system=server.operating_system,
        ram_total=server.ram_total,
        ram_used=server.ram_used,
        ram_percent=server.ram_percent,
        disk_total=server.disk_total,
        disk_used=server.disk_used,
        disk_percent=server.disk_percent,
        core_tags=server.core_tags,
        tag_lines=server.get_tag_lines(),
        k8s_pods=server.get_k8s_pods(),
        docker_compose_content=server.docker_compose_content or "",
        docker_compose_path=server.docker_compose_path or "",
        has_docker_compose=server.has_docker_compose,
    )


# ─── Dynamic Variable Modal Pre-Flight ────────────────────────────────────────

@bp.get("/run-modal/<entry_type>/<int:target_id>")
@remote_exec_required
def get_run_modal_data(entry_type: str, target_id: int):
    """Prepares variable definitions for a Command Item or Command Group.
    
    Uses a SET of variable names across all items so duplicate variable names
    are asked only ONCE.
    """
    variables_map = {}
    has_upload = False

    is_general = False
    available_servers = []
    if entry_type == "item":
        item = CommandItem.query.get_or_404(target_id)
        if not user_can_run_item(current_user, item):
            return jsonify(error="Permission denied to run this Command Item."), 403

        title = item.name
        server_name = item.server.name if item.server else "Unknown Server"
        has_upload = (item.command_type == COMMAND_TYPE_UPLOAD)

        # Stored variables
        for v in item.variables:
            variables_map[v.name] = {
                "name": v.name,
                "description": v.description or "",
                "var_type": v.var_type,
                "default_value": v.default_value or "",
            }

        # Any raw {{ Variable }} found in content
        found_tokens = extract_variable_names(item.command_content)
        for tok in found_tokens:
            if tok not in variables_map:
                variables_map[tok] = {
                    "name": tok,
                    "description": "",
                    "var_type": VAR_TYPE_TEXT,
                    "default_value": "",
                }

    else:
        group = CommandGroup.query.get_or_404(target_id)
        if not user_can_run_group(current_user, group):
            return jsonify(error="Permission denied to run this Command Group."), 403

        title = group.name
        is_general = (group.server_id is None)
        server_name = group.server.name if group.server else "General (Any Server)"
        if is_general:
            available_servers = [
                {"id": s.id, "name": s.name, "ip": s.ip}
                for s in Server.query.order_by(Server.name).all()
                if user_can_view_server(current_user, s)
            ]

        # Loop through all group items preserving sequence and grouping variables
        items_data = []
        distinct_var_names = set()

        for g_item in group.items:
            c_item = g_item.command_item
            if not c_item:
                continue
            if c_item.command_type == COMMAND_TYPE_UPLOAD:
                has_upload = True

            item_vars_map = {}
            for v in c_item.variables:
                item_vars_map[v.name] = {
                    "name": v.name,
                    "description": v.description or "",
                    "var_type": v.var_type,
                    "default_value": v.default_value or "",
                }
                distinct_var_names.add(v.name)
                if v.name not in variables_map:
                    variables_map[v.name] = item_vars_map[v.name]

            found_tokens = extract_variable_names(c_item.command_content)
            for tok in found_tokens:
                if tok not in item_vars_map:
                    var_info = {
                        "name": tok,
                        "description": "",
                        "var_type": VAR_TYPE_TEXT,
                        "default_value": "",
                    }
                    item_vars_map[tok] = var_info
                    distinct_var_names.add(tok)
                    if tok not in variables_map:
                        variables_map[tok] = var_info

            items_data.append({
                "id": c_item.id,
                "name": c_item.name,
                "command_type": c_item.command_type,
                "variables": list(item_vars_map.values()),
            })

    total_distinct_vars = len(distinct_var_names) if entry_type == "group" else len(variables_map)

    return jsonify(
        success=True,
        title=title,
        server_name=server_name,
        entry_type=entry_type,
        target_id=target_id,
        has_upload=has_upload,
        is_general=is_general,
        available_servers=available_servers,
        total_variables=total_distinct_vars,
        variables=list(variables_map.values()),
        items=items_data if entry_type == "group" else [],
    )


# ─── Execution Dispatch ───────────────────────────────────────────────────────

@bp.post("/run/<entry_type>/<int:target_id>")
@remote_exec_required
def execute_target(entry_type: str, target_id: int):
    """Executes a Command Item or Command Group with variable values."""
    client_ip = request.remote_addr or ""

    # Parse variable inputs (supports json or form data)
    variables = {}
    if request.is_json:
        variables = request.json.get("variables", {})
    else:
        for key, val in request.form.items():
            if key.startswith("var_"):
                var_name = key[4:]
                variables[var_name] = val

    # Handle file uploads if present
    uploaded_files = []
    if "files" in request.files:
        for f in request.files.getlist("files"):
            if f.filename:
                uploaded_files.append((f.filename, f.read()))

    is_general = False
    available_servers = []
    if entry_type == "item":
        msg = "Command Items cannot be run directly. Add them to a Command Group to run on a target server."
        return jsonify(
            success=False,
            error=msg,
            message=msg,
        ), 400

    group = CommandGroup.query.get_or_404(target_id)
    if not user_can_run_group(current_user, group):
        return jsonify(error="Permission denied to run this group."), 403

    target_server_id = group.server_id
    if target_server_id is None:
        raw_sid = request.json.get("server_id") if request.is_json else request.form.get("server_id")
        try:
            target_server_id = int(raw_sid) if raw_sid not in (None, "") else None
        except (ValueError, TypeError):
            target_server_id = None
        if not target_server_id:
            return jsonify(success=False, error="Please select a target server to run this General Command Group."), 400
        chosen_server = db.session.get(Server, target_server_id)
        if not chosen_server or not user_can_view_server(current_user, chosen_server):
            return jsonify(success=False, error="Access to selected target server is denied."), 403
    elif group.server and not user_can_view_server(current_user, group.server):
        return jsonify(error="Access to target server is denied."), 403

    # Validate variable types according to declarations
    for g_item in group.items:
        c_item = g_item.command_item
        if not c_item:
            continue
        for v in c_item.variables:
            if v.name in variables:
                raw_val = str(variables[v.name]).strip()
                if v.var_type == VAR_TYPE_NUMBER and raw_val != "":
                    try:
                        float(raw_val)
                    except ValueError:
                        return jsonify(error=f"Variable '{v.name}' in step '{c_item.name}' requires a numeric value, got '{raw_val}'."), 400
                elif v.var_type == VAR_TYPE_BOOLEAN:
                    # Normalize boolean strings
                    if raw_val.lower() in ("true", "1", "yes", "on"):
                        variables[v.name] = "true"
                    elif raw_val.lower() in ("false", "0", "no", "off", ""):
                        variables[v.name] = "false"

    audit = dispatch_command_group(
        user_id=current_user.id,
        group_id=group.id,
        variables=variables,
        uploaded_files=uploaded_files,
        client_ip=client_ip,
        server_id=target_server_id,
    )

    return jsonify(
        success=True,
        message="Command Group dispatched.",
        task_id=audit.task_id,
        audit_id=audit.id,
    )


# ─── Accordion Lazy Loading (Last 10 Lines) & Full Log ────────────────────────

@bp.get("/commands/<int:audit_id>/last-10")
@remote_exec_required
def get_audit_last_10(audit_id: int):
    """Lazy-loads the last 10 lines of output for the accordion body."""
    audit = CommandAudit.query.get_or_404(audit_id)
    if not current_user.is_admin and audit.server_id is not None:
        srv = db.session.get(Server, audit.server_id)
        if not srv or not user_can_view_server(current_user, srv):
            return jsonify(
                success=False,
                error="Access to this server's execution logs is restricted.",
                restricted=True,
            ), 403

    # Check can_view_logs permission
    can_view = False
    if current_user.is_admin:
        can_view = True
    elif audit.group_id and audit.group:
        can_view = user_can_view_group_logs(current_user, audit.group)
    elif audit.command_item_id and audit.command_item:
        can_view = user_can_view_item_logs(current_user, audit.command_item)
    elif audit.user_id == current_user.id:
        can_view = True

    if not can_view:
        return jsonify(
            success=False,
            error="Output restricted. You do not have permission to view execution logs.",
            restricted=True,
        ), 403

    return jsonify(
        success=True,
        has_output=audit.has_output,
        last_10=audit.last_10_lines_output,
        status=audit.status,
        exit_code=audit.exit_code,
        duration=f"{audit.duration_seconds:.1f}s" if audit.duration_seconds is not None else "--",
    )


@bp.get("/commands/<int:audit_id>/full-log")
@remote_exec_required
def get_audit_full_log(audit_id: int):
    """Full-screen viewer for complete command log."""
    audit = CommandAudit.query.get_or_404(audit_id)
    if not current_user.is_admin and audit.server_id is not None:
        srv = db.session.get(Server, audit.server_id)
        if not srv or not user_can_view_server(current_user, srv):
            flash("You do not have access to this server's execution logs.", "error")
            return redirect(url_for("remote_exec.dashboard"))

    # Check can_view_logs permission
    can_view = False
    if current_user.is_admin:
        can_view = True
    elif audit.group_id and audit.group:
        can_view = user_can_view_group_logs(current_user, audit.group)
    elif audit.command_item_id and audit.command_item:
        can_view = user_can_view_item_logs(current_user, audit.command_item)
    elif audit.user_id == current_user.id:
        can_view = True

    if not can_view:
        flash("You do not have permission to view logs for this execution.", "error")
        return redirect(url_for("remote_exec.dashboard"))

    return render_template("command_full_log.html", audit=audit)


@bp.get("/commands/<int:audit_id>/live-stream")
@remote_exec_required
def get_audit_live_stream(audit_id: int):
    """Returns real-time execution status and logs for the live terminal modal."""
    audit = CommandAudit.query.get_or_404(audit_id)
    if not current_user.is_admin and audit.server_id is not None:
        srv = db.session.get(Server, audit.server_id)
        if not srv or not user_can_view_server(current_user, srv):
            return jsonify(error="Access to this server's execution logs is restricted."), 403

    can_view = False
    if current_user.is_admin:
        can_view = True
    elif audit.group_id and audit.group:
        can_view = user_can_view_group_logs(current_user, audit.group)
    elif audit.command_item_id and audit.command_item:
        can_view = user_can_view_item_logs(current_user, audit.command_item)
    elif audit.user_id == current_user.id:
        can_view = True

    if not can_view:
        return jsonify(error="Permission denied."), 403

    steps = []
    if audit.entry_type == "group":
        for s in audit.get_step_items():
            steps.append({
                "item_id": s.get("item_id"),
                "name": s.get("name"),
                "command_type": s.get("command_type"),
                "status": s.get("status"),
                "exit_code": s.get("exit_code"),
                "script": s.get("script") or s.get("command_content") or "",
                "output": s.get("output") or "",
            })
    else:
        steps.append({
            "item_id": audit.command_item_id,
            "name": audit.title,
            "command_type": "script",
            "status": audit.status,
            "exit_code": audit.exit_code,
            "script": audit.command_content or "",
            "output": audit.full_output or "",
        })

    is_running = audit.status in (COMMAND_STATUS_PENDING, COMMAND_STATUS_RUNNING)
    return jsonify(
        audit_id=audit.id,
        title=audit.title,
        status=audit.status,
        is_running=is_running,
        exit_code=audit.exit_code,
        group_id=audit.group_id,
        server_name=audit.server.name if audit.server else "Unknown Server",
        duration_seconds=round(audit.duration_seconds, 1) if audit.duration_seconds is not None else None,
        steps=steps,
        full_output=audit.full_output or "",
    )


# ─── Process & Group Termination ──────────────────────────────────────────────

@bp.post("/groups/<int:group_id>/abort")
@remote_exec_required
def abort_group(group_id: int):
    """Aborts an active Command Group execution and closes the SSH connection."""
    group = CommandGroup.query.get_or_404(group_id)
    if not (current_user.is_admin or user_can_run_group(current_user, group)):
        return jsonify(error="Unauthorized to abort this command group execution."), 403

    # Find active audit for this group
    active_audit = CommandAudit.query.filter(
        CommandAudit.group_id == group_id,
        CommandAudit.status.in_([COMMAND_STATUS_PENDING, COMMAND_STATUS_RUNNING]),
    ).order_by(CommandAudit.id.desc()).first()

    if not active_audit:
        return jsonify(success=False, message="No active execution found for this command group.")

    ok = terminate_running_audit(active_audit.id)
    return jsonify(
        success=ok,
        audit_id=active_audit.id,
        message="Command Group execution aborted and SSH connection closed." if ok else "Execution already ended.",
    )


@bp.post("/commands/<int:audit_id>/terminate")
@remote_exec_required
def terminate_command(audit_id: int):
    """Terminates an active execution."""
    audit = CommandAudit.query.get_or_404(audit_id)
    if not (current_user.is_admin or audit.user_id == current_user.id):
        return jsonify(error="Unauthorized to terminate this execution."), 403

    ok = terminate_running_audit(audit.id)
    return jsonify(success=ok, message="Termination signal sent." if ok else "Process already completed.")


# ─── Duplication Endpoints ────────────────────────────────────────────────────

@bp.post("/items/<int:item_id>/duplicate")
@remote_exec_required
def duplicate_item(item_id: int):
    """Duplicating a Command Item clones it with Created_By=current_user."""
    import os
    import shutil
    from flask import current_app

    item = CommandItem.query.get_or_404(item_id)
    if not user_can_duplicate_item(current_user, item):
        flash("You do not have permission to duplicate this Command Item.", "error")
        return redirect(url_for("remote_exec.dashboard"))

    new_item = CommandItem(
        server_id=None,
        name=f"{item.name} (Copy)",
        command_type=item.command_type,
        command_content=item.command_content,
        created_by_id=current_user.id,
        created_on=datetime.now(timezone.utc),
    )
    db.session.add(new_item)
    db.session.flush()

    for v in item.variables:
        new_v = CommandVariable(
            command_item_id=new_item.id,
            name=v.name,
            description=v.description,
            var_type=v.var_type,
            default_value=v.default_value,
        )
        db.session.add(new_v)

    if item.command_type == COMMAND_TYPE_UPLOAD:
        new_item.command_content = "(No files uploaded)"

    db.session.commit()
    if item.command_type == COMMAND_TYPE_UPLOAD:
        flash(f"Command Item '{item.name}' duplicated without files. Please edit to upload files for this instance.", "success")
    else:
        flash(f"Command Item '{item.name}' duplicated successfully.", "success")
    return redirect(url_for("remote_exec.dashboard"))


@bp.post("/groups/<int:group_id>/duplicate")
@remote_exec_required
def duplicate_group(group_id: int):
    """Duplicating a Command Group clones the group definition and links the same Command Items."""
    group = CommandGroup.query.get_or_404(group_id)
    if not user_can_duplicate_group(current_user, group):
        flash("You do not have permission to duplicate this Command Group.", "error")
        return redirect(url_for("remote_exec.dashboard"))

    new_group = CommandGroup(
        server_id=group.server_id,
        name=f"{group.name} (Copy)",
        description=group.description,
        run_in_parallel=group.run_in_parallel,
        stop_on_error=group.stop_on_error,
        created_by_id=current_user.id,
        created_on=datetime.now(timezone.utc),
    )
    db.session.add(new_group)
    db.session.flush()

    # Link the same Command Items in sequence (updating an item updates it across all groups)
    for g_item in group.items:
        if not g_item.command_item_id:
            continue
        link = CommandGroupItem(
            group_id=new_group.id,
            command_item_id=g_item.command_item_id,
            sequence_order=g_item.sequence_order,
        )
        db.session.add(link)

    db.session.commit()
    flash(f"Command Group '{group.name}' duplicated.", "success")
    return redirect(url_for("remote_exec.group_edit", group_id=new_group.id))


# ─── Import / Export (copy Command Groups between Mizalla instances, Admin only) ─

@bp.get("/groups/<int:group_id>/export")
@remote_exec_required
def export_group_json(group_id: int):
    """Returns a portable JSON bundle of a Command Group and its Command Items."""
    if not current_user.is_admin:
        return jsonify(success=False, error="Only Admins can export Command Groups."), 403
    group = CommandGroup.query.get_or_404(group_id)
    bundle = export_group(group)
    return jsonify(success=True, json=json.dumps(bundle, indent=2, ensure_ascii=False), name=group.name)


@bp.post("/groups/import")
@remote_exec_required
def import_group_json():
    """Creates a new Command Group on a chosen server from a pasted JSON bundle."""
    if not current_user.is_admin:
        return jsonify(success=False, error="Only Admins can import Command Groups."), 403

    server_id = request.form.get("server_id", type=int)
    server = db.session.get(Server, server_id) if server_id else None
    try:
        if server is None:
            raise BundleError("Please select a valid target server.")
        bundle = parse_bundle(request.form.get("bundle_json", ""))
        group, needs_files = import_group(
            bundle, server=server, name=request.form.get("name", ""), creator=current_user
        )
        db.session.commit()
    except BundleError as exc:
        db.session.rollback()
        return jsonify(success=False, error=str(exc)), 400

    msg = f"Command Group '{group.name}' imported with {len(group.items)} Command Item(s)."
    if needs_files:
        msg += " Upload items need files re-attached: " + ", ".join(needs_files) + "."
    flash(msg, "success")
    return jsonify(success=True, group_id=group.id, needs_files=needs_files)


# ─── Command Item CRUD & Modal Save ───────────────────────────────────────────

@bp.get("/items/<int:item_id>/data")
@remote_exec_required
def get_item_data(item_id: int):
    """Returns JSON details of a Command Item for edit modals."""
    import os
    from flask import current_app

    item = CommandItem.query.get_or_404(item_id)
    if not user_can_view_item(current_user, item):
        return jsonify(error="Unauthorized"), 403

    files = []
    if item.command_type == COMMAND_TYPE_UPLOAD:
        upload_dir = os.path.join(current_app.instance_path, "command_uploads", str(item.id))
        if os.path.isdir(upload_dir):
            for fname in os.listdir(upload_dir):
                fpath = os.path.join(upload_dir, fname)
                if os.path.isfile(fpath):
                    files.append({
                        "name": fname,
                        "size": os.path.getsize(fpath),
                    })

    variables = [{
        "name": v.name,
        "description": v.description or "",
        "var_type": v.var_type,
        "default_value": v.default_value or "",
    } for v in item.variables]

    return jsonify(
        id=item.id,
        name=item.name,
        command_type=item.command_type,
        target_os=getattr(item, "target_os", "all") or "all",
        command_content=item.command_content,
        variables=variables,
        files=files,
    )


@bp.post("/items/<int:item_id>/delete-file")
@remote_exec_required
def delete_item_file(item_id: int):
    """Deletes an attached file from an upload Command Item."""
    import os
    from flask import current_app

    item = CommandItem.query.get_or_404(item_id)
    if not user_can_edit_item(current_user, item):
        return jsonify(error="Unauthorized"), 403

    filename = request.form.get("filename", "").strip()
    if filename:
        upload_dir = os.path.join(current_app.instance_path, "command_uploads", str(item.id))
        fpath = os.path.join(upload_dir, os.path.basename(filename))
        if os.path.isfile(fpath):
            os.remove(fpath)
        existing_files = [f for f in os.listdir(upload_dir) if os.path.isfile(os.path.join(upload_dir, f))] if os.path.isdir(upload_dir) else []
        item.command_content = f"Uploaded Files: {', '.join(existing_files)}" if existing_files else "(No files uploaded)"
        db.session.commit()
        return jsonify(success=True, remaining_files=existing_files)
    return jsonify(error="Filename required"), 400


@bp.post("/items/save")
@remote_exec_required
def save_item():
    """Create or update a server-independent Command Item with inferred variables."""
    import os
    import secrets
    from flask import current_app
    from werkzeug.utils import secure_filename

    is_ajax = request.form.get("ajax") == "1" or request.headers.get("X-Requested-With") == "XMLHttpRequest"

    item_id = request.form.get("item_id", type=int)
    name = request.form.get("name", "").strip()
    command_type = request.form.get("command_type", COMMAND_TYPE_REMOTE)
    target_os = request.form.get("target_os", "all").strip().lower()
    if target_os not in ("all", "linux", "ubuntu", "rhel", "windows"):
        target_os = "all"
    command_content = request.form.get("command_content", "")

    if not name:
        if is_ajax:
            return jsonify(success=False, error="Command Item name is required."), 400
        flash("Command Item name is required.", "error")
        return redirect(request.form.get("next") or url_for("remote_exec.dashboard"))

    if command_type not in (COMMAND_TYPE_REMOTE, COMMAND_TYPE_LOCAL, COMMAND_TYPE_UPLOAD):
        command_type = COMMAND_TYPE_REMOTE

    if item_id:
        item = CommandItem.query.get_or_404(item_id)
        if not user_can_edit_item(current_user, item):
            if is_ajax:
                return jsonify(success=False, error="You do not have permission to edit this Command Item."), 403
            flash("You do not have permission to edit this Command Item.", "error")
            return redirect(request.form.get("next") or url_for("remote_exec.dashboard"))
        item.name = name
        item.command_type = command_type
        item.target_os = target_os
        item.updated_on = datetime.now(timezone.utc)
        if command_type != COMMAND_TYPE_UPLOAD:
            item.command_content = command_content
    else:
        if not user_can_add_item(current_user):
            if is_ajax:
                return jsonify(success=False, error="You do not have permission to create Command Items. Contact an Admin."), 403
            flash("You do not have permission to create Command Items. Contact an Admin.", "error")
            return redirect(request.form.get("next") or url_for("remote_exec.dashboard"))

        item = CommandItem(
            server_id=None,
            name=name,
            command_type=command_type,
            target_os=target_os,
            command_content=command_content if command_type != COMMAND_TYPE_UPLOAD else "",
            created_by_id=current_user.id,
            created_on=datetime.now(timezone.utc),
        )
        db.session.add(item)
        db.session.flush()

    # Handle Upload File(s)
    if command_type == COMMAND_TYPE_UPLOAD:
        upload_dir = os.path.join(current_app.instance_path, "command_uploads", str(item.id))
        os.makedirs(upload_dir, exist_ok=True)
        uploaded_files = request.files.getlist("upload_files") + request.files.getlist("files")
        max_size = 5 * 1024 * 1024  # 5 MB per file
        for f in uploaded_files:
            if f and f.filename:
                # Validate size <= 5 MB
                f.seek(0, os.SEEK_END)
                f_size = f.tell()
                f.seek(0)
                if f_size > max_size:
                    if is_ajax:
                        return jsonify(success=False, error=f"File '{f.filename}' exceeds maximum allowed size (5 MB limit)."), 400
                    flash(f"File '{f.filename}' exceeds maximum allowed size (5 MB limit).", "error")
                    return redirect(request.form.get("next") or url_for("remote_exec.dashboard"))
                fname = secure_filename(f.filename) or f"file_{secrets.token_hex(4)}"
                f.save(os.path.join(upload_dir, fname))

        existing_files = [f for f in os.listdir(upload_dir) if os.path.isfile(os.path.join(upload_dir, f))] if os.path.isdir(upload_dir) else []
        item.command_content = f"Uploaded Files: {', '.join(existing_files)}" if existing_files else "(No files uploaded)"
        item.variables.clear()
    else:
        # Inferred Variables for remote / local scripts
        var_overrides = {}

        # 1. Parse JSON variables if provided (modal / programmatic API)
        v_json_raw = request.form.get("variables_json", "").strip()
        if v_json_raw:
            try:
                loaded = json.loads(v_json_raw)
                if isinstance(loaded, dict):
                    var_overrides.update(loaded)
            except Exception:
                pass

        # 2. Parse parallel list inputs (from hidden form inputs)
        var_names = request.form.getlist("var_name[]")
        var_types = request.form.getlist("var_type[]")
        var_defaults = request.form.getlist("var_default[]")
        var_descs = request.form.getlist("var_desc[]")
        for i, vname in enumerate(var_names):
            vname = vname.strip()
            if vname:
                var_overrides[vname] = {
                    "var_type": var_types[i].strip() if i < len(var_types) else VAR_TYPE_TEXT,
                    "default_value": var_defaults[i].strip() if i < len(var_defaults) else "",
                    "description": var_descs[i].strip() if i < len(var_descs) else "",
                }

        # 3. Parse individual prefixed inputs
        for key, val in request.form.items():
            if key.startswith("var_type_"):
                vname = key[len("var_type_"):].strip()
                var_overrides.setdefault(vname, {})["var_type"] = val.strip()
            elif key.startswith("var_default_"):
                vname = key[len("var_default_"):].strip()
                var_overrides.setdefault(vname, {})["default_value"] = val.strip()
            elif key.startswith("var_desc_"):
                vname = key[len("var_desc_"):].strip()
                var_overrides.setdefault(vname, {})["description"] = val.strip()

        item.sync_inferred_variables(var_overrides)

    db.session.commit()
    flash(f"Command Item '{item.name}' saved successfully.", "success")

    if is_ajax:
        type_label = (
            "On Remote Server" if item.command_type == COMMAND_TYPE_REMOTE
            else ("On Local Server" if item.command_type == COMMAND_TYPE_LOCAL
            else ("Upload File(s)" if item.command_type == COMMAND_TYPE_UPLOAD else item.command_type))
        )
        return jsonify(
            success=True,
            item={
                "id": item.id,
                "name": item.name,
                "command_type": item.command_type,
                "type_label": type_label,
                "target_os": item.effective_target_os,
                "command_content": item.command_content,
                "creator_name": item.creator.name if item.creator else "Unknown",
                "can_edit": user_can_edit_item(current_user, item),
                "variables": [v.name for v in item.variables],
                "last_modified": item.last_modified_timestamp,
            }
        )

    next_url = request.form.get("next") or request.referrer or url_for("remote_exec.dashboard")
    return redirect(next_url)


@bp.post("/items/<int:item_id>/delete")
@remote_exec_required
def delete_item(item_id: int):
    """Deletes a Command Item."""
    item = CommandItem.query.get_or_404(item_id)
    if not user_can_edit_item(current_user, item):
        flash("You do not have permission to delete this Command Item.", "error")
        return redirect(url_for("remote_exec.dashboard"))

    import os
    import shutil
    from flask import current_app

    upload_dir = os.path.join(current_app.instance_path, "command_uploads", str(item.id))
    if os.path.isdir(upload_dir):
        shutil.rmtree(upload_dir, ignore_errors=True)

    db.session.delete(item)
    db.session.commit()
    flash(f"Command Item '{item.name}' deleted.", "info")
    return redirect(url_for("remote_exec.dashboard"))


# ─── Command Group CRUD & Builder ─────────────────────────────────────────────

@bp.route("/groups/new", methods=["GET", "POST"])
@remote_exec_required
def group_create():
    """Create a new Command Group."""
    if not user_can_add_group(current_user):
        flash("You do not have permission to create Command Groups. Contact an Admin.", "error")
        return redirect(url_for("remote_exec.dashboard"))

    connectable_servers = get_connectable_servers_for_user(current_user)
    available_items = [
        i for i in CommandItem.query.order_by(CommandItem.name).all()
        if user_can_view_item(current_user, i)
    ]

    can_add_item = user_can_add_item(current_user)
    can_edit_item = lambda i: user_can_edit_item(current_user, i)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        server_id = request.form.get("server_id", type=int)
        description = request.form.get("description", "").strip()
        run_in_parallel = bool(request.form.get("run_in_parallel"))
        stop_on_error = bool(request.form.get("stop_on_error", True))
        item_ids = request.form.getlist("item_ids[]") or request.form.getlist("item_ids")

        if not name:
            flash("Group name is required.", "error")
            return render_template("command_group_form.html", group=None, servers=connectable_servers, available_items=available_items, can_add_item=can_add_item, can_edit_item=can_edit_item)

        if server_id:
            target_server = Server.query.get(server_id)
            if not target_server or not user_can_view_server(current_user, target_server):
                flash("Selected target server is not accessible.", "error")
                return render_template("command_group_form.html", group=None, servers=connectable_servers, available_items=available_items, can_add_item=can_add_item, can_edit_item=can_edit_item)

            auth = get_server_user_auth_status(target_server, current_user)
            if not auth["is_connectable"]:
                flash("You must connect to this server at least once before creating a Command Group on it.", "error")
                return render_template("command_group_form.html", group=None, servers=connectable_servers, available_items=available_items, can_add_item=can_add_item, can_edit_item=can_edit_item)
        else:
            server_id = None

        group = CommandGroup(
            server_id=server_id,
            name=name,
            description=description,
            run_in_parallel=run_in_parallel,
            stop_on_error=stop_on_error,
            created_by_id=current_user.id,
            created_on=datetime.now(timezone.utc),
        )
        db.session.add(group)
        db.session.flush()

        # Link submitted item_ids in order
        for idx, item_id_str in enumerate(item_ids, start=1):
            try:
                c_item_id = int(item_id_str)
                c_item = CommandItem.query.get(c_item_id)
                if c_item and user_can_view_item(current_user, c_item):
                    link = CommandGroupItem(
                        group_id=group.id,
                        command_item_id=c_item.id,
                        sequence_order=idx,
                    )
                    db.session.add(link)
            except (ValueError, TypeError):
                continue

        db.session.commit()
        flash(f"Command Group '{group.name}' created.", "success")
        return redirect(url_for("remote_exec.dashboard"))

    return render_template("command_group_form.html", group=None, servers=connectable_servers, available_items=available_items, can_add_item=can_add_item, can_edit_item=can_edit_item)


@bp.route("/groups/<int:group_id>/edit", methods=["GET", "POST"])
@remote_exec_required
def group_edit(group_id: int):
    """Edit Command Group details, reorder items, ADD, CLEAR, REMOVE."""
    group = CommandGroup.query.get_or_404(group_id)
    if not user_can_edit_group(current_user, group):
        flash("You do not have permission to edit this Command Group.", "error")
        return redirect(url_for("remote_exec.dashboard"))

    connectable_servers = get_connectable_servers_for_user(current_user)
    # Available Command Items for ADD: server-independent, all viewable by user
    available_items = [
        i for i in CommandItem.query.order_by(CommandItem.name).all()
        if user_can_view_item(current_user, i)
    ]
    can_add_item = user_can_add_item(current_user)
    can_edit_item = lambda i: user_can_edit_item(current_user, i)

    if request.method == "POST":
        group.name = request.form.get("name", group.name).strip()
        group.description = request.form.get("description", "").strip()
        group.run_in_parallel = bool(request.form.get("run_in_parallel"))
        group.stop_on_error = bool(request.form.get("stop_on_error"))

        # Reorder / sync group items if item_ids submitted
        item_ids = request.form.getlist("item_ids[]") or request.form.getlist("item_ids")
        if "item_ids[]" in request.form or "item_ids" in request.form:
            CommandGroupItem.query.filter_by(group_id=group.id).delete()
            for idx, item_id_str in enumerate(item_ids, start=1):
                try:
                    c_item_id = int(item_id_str)
                    c_item = CommandItem.query.get(c_item_id)
                    if c_item and user_can_view_item(current_user, c_item):
                        link = CommandGroupItem(
                            group_id=group.id,
                            command_item_id=c_item.id,
                            sequence_order=idx,
                        )
                        db.session.add(link)
                except (ValueError, TypeError):
                    continue

        db.session.commit()
        flash("Command Group updated.", "success")
        return redirect(url_for("remote_exec.dashboard"))

    return render_template(
        "command_group_form.html",
        group=group,
        servers=connectable_servers,
        available_items=available_items,
        can_add_item=can_add_item,
        can_edit_item=can_edit_item,
    )


@bp.post("/groups/<int:group_id>/add-item")
@remote_exec_required
def group_add_item(group_id: int):
    """ADD button: Adds a Command Item into the Command Group."""
    group = CommandGroup.query.get_or_404(group_id)
    if not user_can_edit_group(current_user, group):
        return jsonify(error="Unauthorized"), 403

    item_id = request.form.get("item_id", type=int)
    item = CommandItem.query.get_or_404(item_id)
    if not user_can_view_item(current_user, item):
        return jsonify(error="You do not have permission to view or add this Command Item."), 403

    max_order = max([i.sequence_order for i in group.items] + [-1])
    link = CommandGroupItem(
        group_id=group.id,
        command_item_id=item.id,
        sequence_order=max_order + 1,
    )
    db.session.add(link)
    db.session.commit()
    flash(f"Added '{item.name}' to group.", "success")
    return redirect(url_for("remote_exec.group_edit", group_id=group.id))


@bp.post("/groups/<int:group_id>/clear")
@remote_exec_required
def group_clear_items(group_id: int):
    """CLEAR button: Clears all Command Items in the group."""
    group = CommandGroup.query.get_or_404(group_id)
    if not user_can_edit_group(current_user, group):
        return jsonify(error="Unauthorized"), 403

    CommandGroupItem.query.filter_by(group_id=group.id).delete()
    db.session.commit()
    flash("All Command Items cleared from this group.", "info")
    return redirect(url_for("remote_exec.group_edit", group_id=group.id))


@bp.post("/groups/<int:group_id>/remove-item/<int:link_id>")
@remote_exec_required
def group_remove_item(group_id: int, link_id: int):
    """REMOVE button: Removes an item from the group."""
    group = CommandGroup.query.get_or_404(group_id)
    if not user_can_edit_group(current_user, group):
        return jsonify(error="Unauthorized"), 403

    link = CommandGroupItem.query.get_or_404(link_id)
    db.session.delete(link)
    db.session.commit()
    flash("Item removed from group.", "info")
    return redirect(url_for("remote_exec.group_edit", group_id=group.id))


@bp.post("/groups/<int:group_id>/move/<int:link_id>/<direction>")
@remote_exec_required
def group_move_item(group_id: int, link_id: int, direction: str):
    """MOVE UP / MOVE DOWN button: Changes item order in the group."""
    group = CommandGroup.query.get_or_404(group_id)
    if not user_can_edit_group(current_user, group):
        return jsonify(error="Unauthorized"), 403

    items = sorted(group.items, key=lambda x: x.sequence_order)
    idx = next((i for i, item in enumerate(items) if item.id == link_id), None)

    if idx is not None:
        if direction == "up" and idx > 0:
            items[idx].sequence_order, items[idx - 1].sequence_order = (
                items[idx - 1].sequence_order,
                items[idx].sequence_order,
            )
        elif direction == "down" and idx < len(items) - 1:
            items[idx].sequence_order, items[idx + 1].sequence_order = (
                items[idx + 1].sequence_order,
                items[idx].sequence_order,
            )
        db.session.commit()

    return redirect(url_for("remote_exec.group_edit", group_id=group.id))


@bp.post("/groups/<int:group_id>/delete")
@remote_exec_required
def group_delete(group_id: int):
    """Users with edit can also delete a Command Group."""
    group = CommandGroup.query.get_or_404(group_id)
    if not user_can_edit_group(current_user, group):
        flash("You do not have permission to delete this Command Group.", "error")
        return redirect(url_for("remote_exec.dashboard"))

    db.session.delete(group)
    db.session.commit()
    flash(f"Command Group '{group.name}' deleted.", "info")
    return redirect(url_for("remote_exec.dashboard"))


# ─── Admin Permissions Matrix ─────────────────────────────────────────────────

@bp.route("/groups/<int:group_id>/permissions", methods=["GET", "POST"])
@remote_exec_required
def group_permissions(group_id: int):
    """Admin UI to assign run, view logs, edit, create, and duplicate access per member."""
    if not current_user.is_admin:
        abort(403)

    group = CommandGroup.query.get_or_404(group_id)
    members = Member.query.order_by(Member.name).all()

    if request.method == "POST":
        for member in members:
            can_run = bool(request.form.get(f"can_run_{member.id}"))
            can_view_logs = bool(request.form.get(f"can_view_logs_{member.id}"))
            can_edit = bool(request.form.get(f"can_edit_{member.id}"))
            can_duplicate = bool(request.form.get(f"can_duplicate_{member.id}"))

            perm = CommandGroupPermission.query.filter_by(group_id=group.id, user_id=member.id).first()
            if not perm and (can_run or can_view_logs or can_edit or can_duplicate):
                perm = CommandGroupPermission(group_id=group.id, user_id=member.id)
                db.session.add(perm)

            if perm:
                perm.can_run = can_run
                perm.can_view_logs = can_view_logs
                perm.can_edit = can_edit
                perm.can_duplicate = can_duplicate

        db.session.commit()
        flash("Permissions updated.", "success")
        return redirect(url_for("remote_exec.group_permissions", group_id=group.id))

    perms_by_user = {p.user_id: p for p in group.permissions}
    return render_template(
        "command_group_permissions.html",
        group=group,
        members=members,
        perms_by_user=perms_by_user,
    )
