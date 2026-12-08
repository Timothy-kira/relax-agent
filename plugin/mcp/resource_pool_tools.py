"""Thin provider-aware MCP adapter for the single shared resource registry."""
from __future__ import annotations

import json
import os
import re
from typing import Any

import resource_pool


TOOL_NAME = "experiment_resource_pool"
TOOL_NAMES = frozenset({TOOL_NAME})
_EVIDENCE = {"type": "object", "additionalProperties": False, "properties": {
    "confirmed": {"type": "boolean"}, "source": {"type": "string", "enum": ["provider", "manual", "owner"]},
    "reference": {"type": "string", "description": "Nonsecret durable receipt path or canonical provider ref, never a signed URL."},
    "observed_state": {"type": "string"}, "remote_request_issued": {"type": "boolean"},
    "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"}},
    "required": ["confirmed", "source", "reference"]}
TOOL_SCHEMAS = [{"name": TOOL_NAME, "description": (
    "Shared cross-chat Kaggle+Colab task occupancy metadata, capped at two CPU and two total tasks "
    "per stable provider account. Resolve a saved alias/verified email consistently; never switches "
    "the active account. register records an already-existing external task, not permission to "
    "launch. Unknown claims never expire automatically. Release requires confirmed terminal "
    "evidence, external confirmation and explicit manual override for a different chat, and that "
    "override is refused unless evidence.source is 'manual' as well. These "
    "records are not cloud quota or proof that unregistered external tasks are absent."),
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
        "action": {"type": "string", "enum": ["list", "admit", "register", "update", "release"], "default": "list"},
        "provider": {"type": "string", "enum": ["kaggle", "colab"]},
        "account": {"type": "string", "description": "Saved provider account alias; Colab also accepts a unique verified email or saved profile ID. Both provider/account are required to filter. update and release identify their claim by claim_id and ignore this."},
        "notebook_ref": {"type": "string", "description": "Canonical Kaggle owner/slug or nonsecret Colab notebook/session identifier."},
        "run_id": {"type": "string", "description": "Unique persistent operation ID; cannot be reused even after completion."},
        "run_ref": {"type": "string", "description": "Exact provider version/session ref, bound once; no URL."},
        "accelerator": {"type": "string", "enum": ["cpu", "none", "gpu", "tpu"]},
        "thread_id": {"type": "string", "description": "Current owning/acting chat ID; process context or honest unknown if omitted."},
        "claim_id": {"type": "string"},
        "state": {"type": "string", "enum": sorted(resource_pool.ACTIVE_STATES)},
        "final_state": {"type": "string", "enum": sorted(resource_pool.FINAL_STATES)},
        "active_only": {"type": "boolean", "default": False}, "evidence": _EVIDENCE,
        "confirm_external": {"type": "boolean", "default": False},
        "manual_override": {"type": "boolean", "default": False},
    }}}]
_ALLOWED = {
    "list": {"provider", "account", "active_only"},
    "admit": {"provider", "account", "notebook_ref", "run_id", "accelerator", "thread_id", "run_ref"},
    "register": {"provider", "account", "notebook_ref", "run_id", "accelerator", "thread_id", "run_ref", "state"},
    # update and release resolve their target by claim_id, so provider/account are accepted
    # and discarded here: the published schema offers both for every action, and a caller
    # that follows it must not be refused for an argument this action cannot use.
    "update": {"claim_id", "state", "thread_id", "run_ref", "evidence", "manual_override",
               "provider", "account"},
    "release": {"claim_id", "final_state", "thread_id", "evidence", "confirm_external",
                "manual_override", "provider", "account"},
}


def _colab_profile(data: dict, account: str) -> dict:
    profile = data["accounts"].get(account)
    if profile is None:
        matches = [value for value in data["accounts"].values()
                   if value.get("id") == account or (value.get("verified_email") and value["verified_email"].lower() == account.lower())]
        if len(matches) != 1:
            raise ValueError("Select one saved Colab alias, profile ID or uniquely verified email")
        profile = matches[0]
    return profile


def _account_id(server: Any, provider: str, account: str) -> str:
    if not account:
        raise ValueError("Supply an explicit saved account; active defaults are not resource identities")
    if provider == "kaggle":
        username = server._account_username(account)
        if not username:
            raise ValueError("Saved Kaggle account has no canonical username; do not infer it from the alias")
        return username.lower()
    import colab_accounts
    return _colab_profile(colab_accounts._read(), account)["id"]


def _validate(spec: dict, value: Any, label: str) -> None:
    kind = spec["type"]
    value_type = {"object": dict, "string": str, "boolean": bool}[kind]
    if not isinstance(value, value_type):
        raise ValueError("Invalid resource-pool argument type: " + label)
    if "enum" in spec and value not in spec["enum"]:
        raise ValueError("Unknown resource-pool argument value: " + label)
    if "pattern" in spec and not re.fullmatch(spec["pattern"], value):
        raise ValueError("Invalid resource-pool argument format: " + label)
    if kind == "object":
        properties = spec["properties"]
        if set(value) - set(properties):
            raise ValueError("Unknown resource-pool argument: " + label)
        if set(spec.get("required", ())) - set(value):
            raise ValueError("Missing required resource-pool arguments in " + label)
        for key, item in value.items():
            _validate(properties[key], item, label + "." + key)


def _handle(server: Any, args: dict) -> dict:
    _validate(TOOL_SCHEMAS[0]["inputSchema"], args, "arguments")
    values = dict(args)
    action = values.pop("action", "list")
    if set(values) - _ALLOWED[action]:
        raise ValueError("Argument is not used by the selected resource-pool action")
    provider, account = values.pop("provider", ""), values.pop("account", "")
    if action != "list":
        values.setdefault("thread_id", os.environ.get("CODEX_THREAD_ID") or "unknown")
    if action in ("admit", "register"):
        if not provider or not account:
            raise ValueError("Admission/registration requires an explicit provider and saved account")
        if provider == "colab":
            import colab_accounts
            # Same lock order as jobs and account rename/remove. A manual
            # external registration must not race removal/recreation of its ID.
            with colab_accounts._transaction() as data:
                profile = _colab_profile(data, account)
                return resource_pool.handle({"action": action, "provider": provider,
                    "account_id": profile["id"], **values})
        account_id = _account_id(server, provider, account)
        ref = str(values.get("notebook_ref") or "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", ref) or ref.split("/")[0].lower() != account_id:
            raise ValueError("Kaggle notebook ref must match the saved canonical account owner")
        values["notebook_ref"] = ref.lower()
        return resource_pool.handle({"action": action, "provider": provider, "account_id": account_id, **values})
    if action == "list":
        if bool(provider) != bool(account):
            raise ValueError("Filter requires both provider and saved account")
        if provider:
            values.update(provider=provider, account_id=_account_id(server, provider, account))
    return resource_pool.handle({"action": action, **values})


def tool(server: Any, args: dict) -> dict:
    try:
        result = _handle(server, args)
        return {"content": [{"type": "text", "text": json.dumps(result, indent=2)}],
                "structuredContent": result, "isError": False}
    except (OSError, ValueError, TypeError) as error:
        return server.text_response(TOOL_NAME, 2, "", str(error))
