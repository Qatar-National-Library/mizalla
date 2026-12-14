"""Tests for Remote Exec server access scoping, Edit Member persistence,
General Command Groups, and Execution History filtering.
"""

from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import create_engine, text

from mizalla.extensions import db
from mizalla.models import (
    COMMAND_STATUS_COMPLETED,
    COMMAND_TYPE_REMOTE,
    FEATURE_REMOTE_EXEC,
    AppFeatureAccess,
    CommandAudit,
    CommandGroup,
    CommandGroupItem,
    CommandItem,
    Member,
    Server,
    ServerAccess,
)
from mizalla.remote_exec_client import (
    user_can_run_group,
    user_can_view_group,
    user_can_view_item,
    user_can_view_server,
)


def _create_user(email: str, *, is_admin: bool = False, remote_exec: bool = True) -> Member:
    m = Member(
        name=email.split("@")[0].title(),
        email=email,
        is_admin=is_admin,
        must_set_password=False,
    )
    m.set_password("StrongPassword123!")
    db.session.add(m)
    db.session.flush()
    if remote_exec and not is_admin:
        db.session.add(AppFeatureAccess(member_id=m.id, feature_key=FEATURE_REMOTE_EXEC))
    return m


def _create_server(name: str, ip: str) -> Server:
    s = Server(
        name=name,
        ip=ip,
        operating_system="Ubuntu 22.04",
        os_type="linux",
        ssh_port=22,
        agent_status="online",
    )
    db.session.add(s)
    db.session.flush()
    return s


def test_edit_member_form_binds_server_and_device_checkboxes_and_persists(app, client):
    with app.app_context():
        admin = _create_user("admin_edit@example.com", is_admin=True)
        user = _create_user("user_edit@example.com", remote_exec=True)
        srv_a = _create_server("Server Alpha", "10.0.0.10")
        srv_b = _create_server("Server Beta", "10.0.0.11")
        db.session.commit()
        admin_id, user_id, srv_a_id, srv_b_id = admin.id, user.id, srv_a.id, srv_b.id

    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)

    get_resp = client.get(f"/apps/admin/members/{user_id}/edit")
    assert get_resp.status_code == 200
    html = get_resp.get_data(as_text=True)
    assert 'name="server_ids"' in html
    assert 'form="member-edit-form"' in html

    post_resp = client.post(
        f"/apps/admin/members/{user_id}/edit",
        data={
            "designation": "Operator",
            "department_organization": "Ops",
            "features_submitted": "1",
            "feature_ids": [FEATURE_REMOTE_EXEC],
            "server_ids": [str(srv_a_id)],
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 302

    with app.app_context():
        u = db.session.get(Member, user_id)
        sa = db.session.get(Server, srv_a_id)
        sb = db.session.get(Server, srv_b_id)
        assert user_can_view_server(u, sa) is True
        assert user_can_view_server(u, sb) is False


def test_dashboard_scopes_servers_groups_items_and_history_by_server_access(app, client):
    with app.app_context():
        admin = _create_user("admin_scope@example.com", is_admin=True)
        user = _create_user("user_scope@example.com", remote_exec=True)
        srv_a = _create_server("Allowed Server", "10.1.1.1")
        srv_b = _create_server("Restricted Server", "10.1.1.2")

        db.session.add(ServerAccess(server_id=srv_a.id, member_id=user.id, can_view=True))

        item_a = CommandItem(name="Item Alpha", server_id=srv_a.id, command_type=COMMAND_TYPE_REMOTE, command_content="echo a", created_by_id=admin.id)
        item_b = CommandItem(name="Item Beta", server_id=srv_b.id, command_type=COMMAND_TYPE_REMOTE, command_content="echo b", created_by_id=admin.id)
        item_gen = CommandItem(name="Item General", server_id=None, command_type=COMMAND_TYPE_REMOTE, command_content="echo gen", created_by_id=admin.id)
        db.session.add_all([item_a, item_b, item_gen])

        grp_a = CommandGroup(name="Group Alpha", server_id=srv_a.id, created_by_id=admin.id)
        grp_b = CommandGroup(name="Group Beta", server_id=srv_b.id, created_by_id=admin.id)
        grp_gen = CommandGroup(name="Group General", server_id=None, created_by_id=admin.id)
        db.session.add_all([grp_a, grp_b, grp_gen])
        db.session.flush()

        audit_a = CommandAudit(
            task_id="t_a", user_id=admin.id, server_id=srv_a.id, group_id=grp_a.id,
            entry_type="group", title="Audit Alpha", command="echo a", executed_command="echo a",
            status=COMMAND_STATUS_COMPLETED, created_at=datetime.now(timezone.utc),
        )
        audit_b = CommandAudit(
            task_id="t_b", user_id=admin.id, server_id=srv_b.id, group_id=grp_b.id,
            entry_type="group", title="Audit Beta", command="echo b", executed_command="echo b",
            status=COMMAND_STATUS_COMPLETED, created_at=datetime.now(timezone.utc),
        )
        db.session.add_all([audit_a, audit_b])
        db.session.commit()

        user_id = user.id
        audit_b_id = audit_b.id
        ids = (srv_a.id, srv_b.id, item_a.id, item_b.id, item_gen.id, grp_a.id, grp_b.id, grp_gen.id)

    with app.app_context():
        u = db.session.get(Member, user_id)
        srv_a, srv_b = db.session.get(Server, ids[0]), db.session.get(Server, ids[1])
        item_a, item_b, item_gen = db.session.get(CommandItem, ids[2]), db.session.get(CommandItem, ids[3]), db.session.get(CommandItem, ids[4])
        grp_a, grp_b, grp_gen = db.session.get(CommandGroup, ids[5]), db.session.get(CommandGroup, ids[6]), db.session.get(CommandGroup, ids[7])

        assert user_can_view_server(u, srv_a) is True
        assert user_can_view_server(u, srv_b) is False
        assert user_can_view_item(u, item_a) is True
        assert user_can_view_item(u, item_b) is False
        assert user_can_view_item(u, item_gen) is True
        assert user_can_view_group(u, grp_a) is True
        assert user_can_run_group(u, grp_a) is True
        assert user_can_view_group(u, grp_b) is False
        assert user_can_run_group(u, grp_b) is False
        assert user_can_view_group(u, grp_gen) is True
        assert user_can_run_group(u, grp_gen) is True

    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)

    dash_resp = client.get("/apps/remote-exec/")
    assert dash_resp.status_code == 200
    html = dash_resp.get_data(as_text=True)
    assert "Allowed Server" in html
    assert "Restricted Server" not in html
    assert "Group Alpha" in html
    assert "Group General" in html
    assert "Group Beta" not in html
    assert "Audit Alpha" in html
    assert "Audit Beta" not in html

    # Command Item data endpoints respect server access + General items
    assert client.get(f"/apps/remote-exec/items/{ids[2]}/data").status_code == 200
    assert client.get(f"/apps/remote-exec/items/{ids[4]}/data").status_code == 200
    assert client.get(f"/apps/remote-exec/items/{ids[3]}/data").status_code == 403

    # Direct audit log endpoints for restricted server must be denied
    assert client.get(f"/apps/remote-exec/commands/{audit_b_id}/last-10").status_code == 403
    assert client.get(f"/apps/remote-exec/commands/{audit_b_id}/live-stream").status_code == 403
    assert client.get(f"/apps/remote-exec/commands/{audit_b_id}/full-log", follow_redirects=False).status_code == 302


def test_general_command_group_create_modal_and_dispatch(app, client):
    with app.app_context():
        admin = _create_user("admin_gen@example.com", is_admin=True)
        user = _create_user("user_gen@example.com", remote_exec=True)
        srv_a = _create_server("Accessible Box", "10.2.2.1")
        srv_b = _create_server("Forbidden Box", "10.2.2.2")
        db.session.add(ServerAccess(server_id=srv_a.id, member_id=user.id, can_view=True))
        item = CommandItem(name="General Echo", server_id=None, command_type=COMMAND_TYPE_REMOTE, command_content="echo hi", created_by_id=admin.id)
        db.session.add(item)
        db.session.commit()
        admin_id, user_id, srv_a_id, srv_b_id, item_id = admin.id, user.id, srv_a.id, srv_b.id, item.id

    # Admin creates a General Command Group (empty server_id)
    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)

    create_resp = client.post(
        "/apps/remote-exec/groups/new",
        data={
            "name": "Cross-Server Health Check",
            "server_id": "",
            "description": "Runs on any accessible server",
            "item_ids[]": [str(item_id)],
        },
        follow_redirects=False,
    )
    assert create_resp.status_code == 302

    with app.app_context():
        grp = CommandGroup.query.filter_by(name="Cross-Server Health Check").first()
        assert grp is not None
        assert grp.server_id is None
        grp_id = grp.id

    # Switch to non-admin user with access only to srv_a
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)

    modal_resp = client.get(f"/apps/remote-exec/run-modal/group/{grp_id}")
    assert modal_resp.status_code == 200
    modal_data = modal_resp.get_json()
    assert modal_data["is_general"] is True
    assert [s["id"] for s in modal_data["available_servers"]] == [srv_a_id]

    # Missing server_id -> 400
    assert client.post(f"/apps/remote-exec/run/group/{grp_id}", data={}).status_code == 400
    # Forbidden server_id -> 403
    assert client.post(f"/apps/remote-exec/run/group/{grp_id}", data={"server_id": str(srv_b_id)}).status_code == 403

    # Accessible server_id -> dispatches with server_id=srv_a_id
    with patch("mizalla.remote_exec.dispatch_command_group") as mock_dispatch:
        mock_dispatch.return_value = CommandAudit(id=999, task_id="t999")
        run_resp = client.post(f"/apps/remote-exec/run/group/{grp_id}", data={"server_id": str(srv_a_id)})
        assert run_resp.status_code == 200
        assert run_resp.get_json()["success"] is True
        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.kwargs["server_id"] == srv_a_id


def test_schema_upgrade_makes_command_group_server_id_nullable(tmp_path):
    from mizalla.schema import rebuild_command_group_nullable_server_id

    db_file = tmp_path / "legacy.db"
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE server (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE member (id INTEGER PRIMARY KEY)"))
        conn.execute(
            text(
                """
                CREATE TABLE command_group (
                    id INTEGER PRIMARY KEY,
                    server_id INTEGER NOT NULL REFERENCES server(id) ON DELETE CASCADE,
                    name VARCHAR(180) NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    run_in_parallel BOOLEAN NOT NULL DEFAULT 0,
                    stop_on_error BOOLEAN NOT NULL DEFAULT 1,
                    created_by_id INTEGER NOT NULL REFERENCES member(id) ON DELETE CASCADE,
                    created_on DATETIME NOT NULL
                )
                """
            )
        )
        conn.execute(
            text(
                "INSERT INTO command_group (id, server_id, name, created_by_id, created_on) "
                "VALUES (1, 10, 'Legacy Group', 1, '2026-01-01 00:00:00')"
            )
        )
        changed = rebuild_command_group_nullable_server_id(conn)
        assert changed is True

        cols = conn.execute(text("PRAGMA table_info('command_group')")).fetchall()
        srv_col = next(c for c in cols if c[1] == "server_id")
        assert srv_col[3] == 0  # nullable

        row = conn.execute(text("SELECT id, server_id, name FROM command_group WHERE id = 1")).fetchone()
        assert tuple(row) == (1, 10, "Legacy Group")
