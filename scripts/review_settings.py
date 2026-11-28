#!/usr/bin/env python3
"""Build session-only Antigravity permissions for a read-only review."""

import json
from pathlib import Path
import sys


def settings_object(value, name):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object or null.")
    return value


def read_settings(path):
    try:
        return settings_object(json.loads(path.read_text(encoding="utf-8")), str(path))
    except FileNotFoundError:
        return {}


def permission_rules(permissions, key):
    value = permissions.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(rule, str) for rule in value):
        raise ValueError(f"Permission {key!r} rules must be a JSON array of strings or null.")
    return value


def session_settings(home):
    project = read_settings(home / ".gemini/config/projects/default-cli-project.json")
    resources = project.get("projectResources")
    if resources not in (None, {}, []):
        raise ValueError("The default Antigravity project must have no attached resources.")
    local = read_settings(home / ".gemini/antigravity-cli/settings.json")
    shared = read_settings(home / ".gemini/config/config.json")
    cli_permissions = settings_object(local.get("permissions"), "permissions")
    user_settings = settings_object(shared.get("userSettings"), "userSettings")
    grants = settings_object(user_settings.get("globalPermissionGrants"), "globalPermissionGrants")
    deny = {"command(*)", "mcp(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "write_file(*)"}
    ask = set()
    for permissions in (cli_permissions, grants):
        ask.update(permission_rules(permissions, "ask"))
        deny.update(permission_rules(permissions, "deny"))
    return json.dumps({"allowNonWorkspaceAccess": False, "permissions": {"deny": sorted(deny), "ask": sorted(ask)}})


if __name__ == "__main__":
    try:
        print(session_settings(Path.home()))
    except (OSError, ValueError) as error:
        print(f"Hydrogen Review: {error}", file=sys.stderr)
        sys.exit(1)
