"""Tests for Command Group Import / Export (copying groups between Mizalla instances)."""

import json

import pytest
from mizalla.command_group_transfer import (
    BUNDLE_FORMAT,
    BUNDLE_VERSION,
    UPLOAD_PLACEHOLDER,
    BundleError,
    export_group,
    import_group,
    parse_bundle,
)
from mizalla.extensions import db
from mizalla.feature_access import sync_member_features
from mizalla.models import (
    COMMAND_TYPE_LOCAL,
    COMMAND_TYPE_REMOTE,
    COMMAND_TYPE_UPLOAD,
    FEATURE_REMOTE_EXEC,
    CommandGroup,
    CommandGroupItem,
    CommandGroupPermission,
    CommandItem,
    Member,
    Server,
)


@pytest.fixture
def transfer_data(app):
    with app.app_context():
        admin = Member(name="Xfer Admin", email="xfer_admin@example.com", is_admin=True)
        admin.set_password("AdminPass123!")
        user = Member(name="Xfer User", email="xfer_user@example.com", is_admin=False)
        user.set_password("UserPass123!")
        src = Server(name="Source Srv", ip="10.0.0.1", os_type="ubuntu", ssh_port=22, status="available")
        dst = Server(name="Target Srv", ip="10.0.0.2", os_type="ubuntu", ssh_port=22, status="available")
        db.session.add_all([admin, user, src, dst])
        db.session.flush()

        group = CommandGroup(
            server_id=src.id, name="Deploy App", description="Deploys it",
            run_in_parallel=False, stop_on_error=True, created_by_id=admin.id,
        )
        db.session.add(group)
        db.session.flush()

        i1 = CommandItem(name="Pull", command_type=COMMAND_TYPE_REMOTE, target_os="ubuntu",
                         command_content="git pull origin @@ Branch @@", created_by_id=admin.id)
        i2 = CommandItem(name="Upload cfg", command_type=COMMAND_TYPE_UPLOAD,
                         command_content="Uploaded Files: app.conf", created_by_id=admin.id)
        i3 = CommandItem(name="Local note", command_type=COMMAND_TYPE_LOCAL,
                         command_content="echo done", created_by_id=admin.id)
        db.session.add_all([i1, i2, i3])
        db.session.flush()
        i1.sync_inferred_variables({"Branch": {"var_type": "text", "default_value": "main", "description": "Git branch"}})
        # Deliberately non-sequential order values; export must follow sequence_order
        db.session.add_all([
            CommandGroupItem(group_id=group.id, command_item_id=i3.id, sequence_order=30),
            CommandGroupItem(group_id=group.id, command_item_id=i1.id, sequence_order=10),
            CommandGroupItem(group_id=group.id, command_item_id=i2.id, sequence_order=20),
        ])
        db.session.add(CommandGroupPermission(group_id=group.id, user_id=user.id, can_run=True))
        db.session.commit()
        sync_member_features(admin, [FEATURE_REMOTE_EXEC])
        sync_member_features(user, [FEATURE_REMOTE_EXEC])
        return {"admin_id": admin.id, "user_id": user.id, "src_id": src.id, "dst_id": dst.id, "group_id": group.id}


def _login(client, member_id):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(member_id)


# ─── Module-level tests ────────────────────────────────────────────────────

def test_export_shape_has_no_ids(app, transfer_data):
    with app.app_context():
        bundle = export_group(db.session.get(CommandGroup, transfer_data["group_id"]))
    assert bundle["format"] == BUNDLE_FORMAT
    assert bundle["version"] == BUNDLE_VERSION
    g = bundle["group"]
    assert g["name"] == "Deploy App"
    assert [i["name"] for i in g["items"]] == ["Pull", "Upload cfg", "Local note"]
    assert g["items"][0]["variables"] == [
        {"name": "Branch", "var_type": "text", "default_value": "main", "description": "Git branch"}
    ]
    text = json.dumps(bundle)
    for forbidden in ('"id"', '"server_id"', '"created_by_id"', '"permissions"', '"user_id"'):
        assert forbidden not in text


def test_round_trip_import(app, transfer_data):
    with app.app_context():
        bundle = export_group(db.session.get(CommandGroup, transfer_data["group_id"]))
        raw = json.dumps(bundle)
        parsed = parse_bundle(raw)
        dst = db.session.get(Server, transfer_data["dst_id"])
        admin = db.session.get(Member, transfer_data["admin_id"])
        group, needs_files = import_group(parsed, server=dst, name="  Deploy Copy  ", creator=admin)
        db.session.commit()

        assert group.name == "Deploy Copy"
        assert group.server_id == dst.id
        assert group.created_by_id == admin.id
        assert group.description == "Deploys it"
        assert group.stop_on_error is True and group.run_in_parallel is False
        assert group.permissions == []
        items = [link.command_item for link in group.items]
        assert [i.name for i in items] == ["Pull", "Upload cfg", "Local note"]
        assert [link.sequence_order for link in group.items] == [1, 2, 3]
        # Brand-new items, never linked to the source ones
        assert all(i.id not in (None,) for i in items)
        assert CommandItem.query.count() == 6
        pull = items[0]
        assert pull.command_content == "git pull origin @@ Branch @@"
        assert pull.target_os == "ubuntu"
        assert pull.server_id is None
        var = pull.variables[0]
        assert (var.name, var.default_value, var.description) == ("Branch", "main", "Git branch")
        assert items[1].command_content == UPLOAD_PLACEHOLDER
        assert items[1].variables == []
        assert needs_files == ["Upload cfg"]


@pytest.mark.parametrize("raw, msg", [
    ("", "empty"),
    ("{not json", "valid JSON"),
    ("[1, 2]", "Mizalla Command Group export"),
    (json.dumps({"format": "other", "version": 1, "group": {}}), "Mizalla Command Group export"),
    (json.dumps({"format": BUNDLE_FORMAT, "version": 99, "group": {"items": []}}), "version"),
    (json.dumps({"format": BUNDLE_FORMAT, "version": 1, "group": {"items": [{"name": "x", "command_type": "rm-rf"}]}}), "command type"),
    (json.dumps({"format": BUNDLE_FORMAT, "version": 1, "group": {"items": [{"command_type": "remote"}]}}), "name"),
    (json.dumps({"format": BUNDLE_FORMAT, "version": 1, "group": {"items": "nope"}}), "items"),
])
def test_parse_bundle_rejects_bad_input(raw, msg):
    with pytest.raises(BundleError) as exc:
        parse_bundle(raw)
    assert msg.lower() in str(exc.value).lower()


def test_parse_bundle_rejects_oversize():
    with pytest.raises(BundleError):
        parse_bundle(" " * (1_048_576 + 1))


def test_import_requires_name(app, transfer_data):
    with app.app_context():
        bundle = export_group(db.session.get(CommandGroup, transfer_data["group_id"]))
        with pytest.raises(BundleError):
            import_group(bundle, server=db.session.get(Server, transfer_data["dst_id"]), name="   ",
                         creator=db.session.get(Member, transfer_data["admin_id"]))


# ─── Endpoint tests ────────────────────────────────────────────────────────

def test_export_endpoint_admin(client, transfer_data):
    _login(client, transfer_data["admin_id"])
    resp = client.get(f"/apps/remote-exec/groups/{transfer_data['group_id']}/export")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert json.loads(data["json"])["group"]["name"] == "Deploy App"


def test_endpoints_forbidden_for_non_admin(client, transfer_data):
    _login(client, transfer_data["user_id"])
    assert client.get(f"/apps/remote-exec/groups/{transfer_data['group_id']}/export").status_code == 403
    resp = client.post("/apps/remote-exec/groups/import", data={
        "bundle_json": "{}", "server_id": transfer_data["dst_id"], "name": "x"})
    assert resp.status_code == 403


def test_import_endpoint_creates_group(client, app, transfer_data):
    _login(client, transfer_data["admin_id"])
    raw = client.get(f"/apps/remote-exec/groups/{transfer_data['group_id']}/export").get_json()["json"]
    resp = client.post("/apps/remote-exec/groups/import", data={
        "bundle_json": raw, "server_id": transfer_data["dst_id"], "name": "Imported Deploy"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["needs_files"] == ["Upload cfg"]
    with app.app_context():
        g = db.session.get(CommandGroup, data["group_id"])
        assert g.name == "Imported Deploy"
        assert g.server_id == transfer_data["dst_id"]
        assert len(g.items) == 3


@pytest.mark.parametrize("form", [
    {"bundle_json": "{bad", "name": "A"},
    {"bundle_json": "VALID", "name": ""},
    {"bundle_json": "VALID", "name": "A", "server_id": 999999},
    {"bundle_json": "VALID", "name": "A", "server_id": ""},
])
def test_import_endpoint_rejects_and_writes_nothing(client, app, transfer_data, form):
    _login(client, transfer_data["admin_id"])
    raw = client.get(f"/apps/remote-exec/groups/{transfer_data['group_id']}/export").get_json()["json"]
    form = dict(form)
    form.setdefault("server_id", transfer_data["dst_id"])
    if form["bundle_json"] == "VALID":
        form["bundle_json"] = raw
    resp = client.post("/apps/remote-exec/groups/import", data=form)
    assert resp.status_code == 400
    assert resp.get_json()["success"] is False
    with app.app_context():
        assert CommandGroup.query.count() == 1
        assert CommandItem.query.count() == 3


def test_dashboard_modals_admin_only(client, transfer_data):
    _login(client, transfer_data["admin_id"])
    html = client.get("/apps/remote-exec/").get_data(as_text=True)
    assert 'id="export-modal"' in html and 'id="import-modal"' in html
    assert "Target Srv" in html

    _login(client, transfer_data["user_id"])
    html = client.get("/apps/remote-exec/").get_data(as_text=True)
    assert 'id="export-modal"' not in html and 'id="import-modal"' not in html
