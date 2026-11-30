"""Command Group Import / Export: copy a Command Group (and its Command Items + scripts)
between two Mizalla instances as a versioned, ID-free JSON bundle.

No database IDs, permissions, or creators are ever exported. Importing always creates
new Command Items owned by the importing Admin and attaches the group to a chosen server.
Upload-type items are imported without files (paths differ between instances).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from .extensions import db
from .models import (
    COMMAND_TYPE_LOCAL,
    COMMAND_TYPE_REMOTE,
    COMMAND_TYPE_UPLOAD,
    VAR_TYPE_BOOLEAN,
    VAR_TYPE_NUMBER,
    VAR_TYPE_TEXT,
    CommandGroup,
    CommandGroupItem,
    CommandItem,
    Member,
    Server,
)

BUNDLE_FORMAT = "mizalla.command_group"
BUNDLE_VERSION = 1
MAX_IMPORT_CHARS = 1_048_576  # 1 MB
MAX_ITEMS = 500
NAME_MAX = 180
UPLOAD_PLACEHOLDER = "(No files uploaded)"

_COMMAND_TYPES = (COMMAND_TYPE_REMOTE, COMMAND_TYPE_LOCAL, COMMAND_TYPE_UPLOAD)
_TARGET_OS = ("all", "linux", "ubuntu", "rhel", "windows")
_VAR_TYPES = (VAR_TYPE_TEXT, VAR_TYPE_NUMBER, VAR_TYPE_BOOLEAN)


class BundleError(ValueError):
    """Raised when an import bundle is invalid. The message is safe to show to users."""


def export_group(group: CommandGroup) -> dict:
    """Serialise a Command Group and its ordered Command Items into a portable dict."""
    items = []
    for link in sorted(group.items, key=lambda l: (l.sequence_order or 0, l.id or 0)):
        item = link.command_item
        if item is None:
            continue
        items.append({
            "name": item.name,
            "command_type": item.command_type,
            "target_os": item.target_os or "all",
            "command_content": item.command_content or "",
            "variables": [
                {
                    "name": v.name,
                    "var_type": v.var_type or VAR_TYPE_TEXT,
                    "default_value": v.default_value or "",
                    "description": v.description or "",
                }
                for v in item.variables
            ],
        })
    return {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "group": {
            "name": group.name,
            "description": group.description or "",
            "run_in_parallel": bool(group.run_in_parallel),
            "stop_on_error": bool(group.stop_on_error),
            "items": items,
        },
    }


def _str(value, field: str, *, required: bool = False, max_len: int | None = None) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise BundleError(f"'{field}' must be text.")
    if required and not value.strip():
        raise BundleError(f"'{field}' is required.")
    if max_len is not None and len(value.strip()) > max_len:
        raise BundleError(f"'{field}' must be at most {max_len} characters.")
    return value


def parse_bundle(raw: str) -> dict:
    """Decode and validate a pasted bundle. Returns a normalised dict or raises BundleError."""
    if raw is None or not raw.strip():
        raise BundleError("The import text is empty. Paste an exported Command Group JSON.")
    if len(raw) > MAX_IMPORT_CHARS:
        raise BundleError("The import text is too large (limit 1 MB).")
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise BundleError(f"The import text is not valid JSON ({exc}).") from None

    if not isinstance(data, dict) or data.get("format") != BUNDLE_FORMAT or not isinstance(data.get("group"), dict):
        raise BundleError("This JSON is not a Mizalla Command Group export.")
    if data.get("version") != BUNDLE_VERSION:
        raise BundleError(f"Unsupported export version {data.get('version')!r} (expected {BUNDLE_VERSION}).")

    g = data["group"]
    raw_items = g.get("items", [])
    if not isinstance(raw_items, list):
        raise BundleError("'items' must be a list.")
    if len(raw_items) > MAX_ITEMS:
        raise BundleError(f"Too many Command Items (limit {MAX_ITEMS}).")

    items = []
    for idx, it in enumerate(raw_items, start=1):
        if not isinstance(it, dict):
            raise BundleError(f"Command Item #{idx} is not an object.")
        name = _str(it.get("name"), f"Command Item #{idx} name", required=True, max_len=NAME_MAX).strip()
        ctype = it.get("command_type")
        if ctype not in _COMMAND_TYPES:
            raise BundleError(f"Command Item '{name}' has an unknown command type {ctype!r}.")
        target_os = it.get("target_os") if it.get("target_os") in _TARGET_OS else "all"
        content = _str(it.get("command_content"), f"Command Item '{name}' content")
        raw_vars = it.get("variables", []) or []
        if not isinstance(raw_vars, list):
            raise BundleError(f"Command Item '{name}' variables must be a list.")
        variables = {}
        for v in raw_vars:
            if not isinstance(v, dict):
                continue
            vname = _str(v.get("name"), "variable name").strip()
            if not vname:
                continue
            variables[vname] = {
                "var_type": v.get("var_type") if v.get("var_type") in _VAR_TYPES else VAR_TYPE_TEXT,
                "default_value": _str(v.get("default_value"), f"variable '{vname}' default"),
                "description": _str(v.get("description"), f"variable '{vname}' description")[:255],
            }
        items.append({
            "name": name,
            "command_type": ctype,
            "target_os": target_os,
            "command_content": content,
            "variables": variables,
        })

    return {
        "group": {
            "name": _str(g.get("name"), "group name", max_len=NAME_MAX).strip(),
            "description": _str(g.get("description"), "group description"),
            "run_in_parallel": bool(g.get("run_in_parallel", False)),
            "stop_on_error": bool(g.get("stop_on_error", True)),
            "items": items,
        }
    }


def import_group(bundle: dict, *, server: Server, name: str, creator: Member) -> tuple[CommandGroup, list[str]]:
    """Create a new Command Group (and new Command Items) from a parsed bundle.

    Adds to the session and flushes but does NOT commit. Returns the group and the
    names of upload-type items that need files re-attached.
    """
    name = (name or "").strip()
    if not name:
        raise BundleError("Command Group name is required.")
    if len(name) > NAME_MAX:
        raise BundleError(f"Command Group name must be at most {NAME_MAX} characters.")
    if server is None:
        raise BundleError("A target server must be selected.")

    g = bundle["group"]
    now = datetime.now(timezone.utc)
    group = CommandGroup(
        server_id=server.id,
        name=name,
        description=g.get("description", ""),
        run_in_parallel=bool(g.get("run_in_parallel", False)),
        stop_on_error=bool(g.get("stop_on_error", True)),
        created_by_id=creator.id,
        created_on=now,
    )
    db.session.add(group)
    db.session.flush()

    needs_files: list[str] = []
    for order, it in enumerate(g.get("items", []), start=1):
        is_upload = it["command_type"] == COMMAND_TYPE_UPLOAD
        item = CommandItem(
            server_id=None,
            name=it["name"],
            command_type=it["command_type"],
            target_os=it["target_os"],
            command_content=UPLOAD_PLACEHOLDER if is_upload else it["command_content"],
            created_by_id=creator.id,
            created_on=now,
        )
        db.session.add(item)
        db.session.flush()
        if is_upload:
            needs_files.append(item.name)
        else:
            item.sync_inferred_variables(it.get("variables") or {})
        db.session.add(CommandGroupItem(group_id=group.id, command_item_id=item.id, sequence_order=order))

    db.session.flush()
    return group, needs_files
