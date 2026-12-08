"""Colab account metadata. Credentials remain in user-owned ADC files.

``--config`` isolates CLI session metadata, not the OAuth2 keyring. Every
profile therefore uses explicit ADC and its own session/config paths.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import tempfile
import threading
import time
import uuid
from typing import Iterator


NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_THREAD_LOCK = threading.RLock()
_PUBLIC_FIELDS = ("name", "id", "credential_file", "config_path", "transport", "distribution",
                  "executable", "verified_email", "expected_email", "added_at", "verified_at",
                  "network_route_spec", "network_route_sha256")
SCOPES = ("openid", "https://www.googleapis.com/auth/cloud-platform",
          "https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/colaboratory")


class AccountError(ValueError):
    pass


def home_dir() -> Path:
    value = os.environ.get("KAGGLE_AGENT_HOME", "").strip()
    return (Path(value).expanduser() if value else Path.home() / ".kaggle-agent") / "colab"


def store_path() -> Path:
    return home_dir() / "accounts.json"


def _read() -> dict:
    path = store_path()
    if not path.exists():
        return {"schema": 1, "active": "", "accounts": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise AccountError("Colab account metadata is unreadable; no migration or overwrite attempted") from error
    if data.get("schema") != 1 or not isinstance(data.get("accounts"), dict):
        raise AccountError("Unsupported Colab account metadata schema")
    return data


@contextmanager
def _transaction() -> Iterator[dict]:
    with _THREAD_LOCK:
        root = home_dir()
        root.mkdir(parents=True, exist_ok=True)
        lock = root / "accounts.lock"
        limit = time.monotonic() + 5
        saw_exists = False
        while True:
            try:
                descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                break
            except FileExistsError:
                saw_exists = True
                if time.monotonic() >= limit:
                    raise AccountError("Colab account metadata is locked; inspect before retrying")
                time.sleep(0.025)
            except PermissionError:
                # Windows reports an exclusive create against a lock file the previous holder has
                # only just removed as access denied rather than "already exists", so retry it
                # like any other contention; at the limit a store never seen as contended
                # surfaces the permission failure itself instead of a locked error.
                if time.monotonic() >= limit:
                    if saw_exists:
                        raise AccountError("Colab account metadata is locked; inspect before retrying")
                    raise
                time.sleep(0.025)
        try:
            os.close(descriptor)
            data = _read()
            yield data
            descriptor, temporary = tempfile.mkstemp(prefix=".accounts-", dir=root)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(data, stream, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, store_path())
            finally:
                Path(temporary).unlink(missing_ok=True)
        finally:
            lock.unlink(missing_ok=True)


def _name(value: object) -> str:
    value = str(value or "").strip()
    if not NAME_RE.fullmatch(value):
        raise AccountError("Use a nonempty Colab account alias or email without whitespace")
    return value


def _path(value: object) -> str:
    value = str(value or "").strip()
    if not value or any(character in value for character in ("\x00", "\n", "\r")):
        raise AccountError("An absolute credential/config file path is required")
    windows = PureWindowsPath(value)
    if windows.is_absolute():
        if str(windows).startswith("\\\\"):
            raise AccountError("Network credential/config paths are not supported")
        return str(windows)
    if PurePosixPath(value).is_absolute():
        return str(PurePosixPath(value))
    raise AccountError("Credential/config paths must be absolute, not shell expressions")


def _public(profile: dict) -> dict:
    return {key: profile.get(key, "") for key in _PUBLIC_FIELDS}


def _has_claim(profile_id: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{32}", profile_id):
        raise AccountError("Invalid Colab profile identity")
    if (home_dir() / "experiments" / "account-claims" / (profile_id + ".json")).exists():
        return True
    import resource_pool
    return bool(resource_pool.status(provider="colab", account_id=profile_id, active_only=True)["claims"])


def _network_route(value: object) -> dict:
    if value in (None, ""):
        return {"network_route_spec": "", "network_route_sha256": ""}
    import colab_network
    path = _path(value)
    spec = colab_network.load_spec(path)
    return {"network_route_spec": path, "network_route_sha256": spec["sha256"]}


def resolve(name: str = "") -> dict:
    data = _read()
    selected = name or data.get("active") or ""
    if selected not in data["accounts"]:
        raise AccountError("Select a saved Colab account; browser login is not ADC authorization")
    profile = _public(data["accounts"][selected])
    if profile["name"] != selected or not re.fullmatch(r"[0-9a-f]{32}", profile["id"]):
        raise AccountError("Colab profile metadata identity is invalid")
    return profile


def parse_whoami(stdout: str) -> dict:
    """Keep only the official whoami Email/Scopes fields; never Audience/token."""
    email = re.findall(r"(?mi)^\s*Email:\s*([^\s<>]+)\s*$", stdout)
    if len(email) != 1 or not EMAIL_RE.fullmatch(email[0]):
        raise AccountError("Official Colab whoami did not return exactly one verifiable email")
    scopes = []
    in_scopes = False
    for line in stdout.splitlines():
        if line.strip() == "Scopes:":
            in_scopes = True
        elif in_scopes and line.strip().startswith("- "):
            scope = line.strip()[2:]
            if scope == "openid" or re.fullmatch(r"https://www\.googleapis\.com/auth/[A-Za-z0-9._-]+", scope):
                scopes.append(scope)
        elif line.strip():
            in_scopes = False
    return {"email": email[0].lower(), "scopes": sorted(set(scopes))}


def manage(args: dict) -> dict:
    action = str(args.get("action") or "list")
    if action == "list":
        data = _read()
        return {"active": data.get("active", ""), "accounts": [_public(value) for value in data["accounts"].values()],
                "authentication": "explicit ADC files; OAuth2 keyring is not used"}
    if action == "network":
        profile = resolve(str(args.get("name") or args.get("account") or ""))
        route = _network_route(args.get("network_route_spec"))
        import colab_transport
        colab_transport._validate_profile({**profile, **route})
        with _transaction() as data:
            current = data["accounts"].get(profile["name"])
            if not current or current["id"] != profile["id"]:
                raise AccountError("Colab profile changed while network metadata was validated")
            if _has_claim(profile["id"]):
                raise AccountError("Cannot change network routing with an in-flight or ambiguous experiment")
            current.update(route)
        return {"status": "network_configured", "account": profile["name"], **route,
                "system_settings_changed": False, "cloud_action_performed": False}
    if action in ("doctor", "verify", "whoami"):
        import colab_transport

        name = str(args.get("name") or args.get("account") or "")
        if action == "doctor":
            return colab_transport.doctor(name)
        profile = resolve(name)
        result = colab_transport.run_colab(profile["name"], ["whoami"], timeout_seconds=45)
        if result["exit_code"]:
            return {"status": "needs_setup", "verified": False, "account": profile["name"],
                    "exit_code": result["exit_code"], "reason": result["stderr"]}
        identity = parse_whoami(result["stdout"])
        if profile.get("expected_email") and profile["expected_email"].lower() != identity["email"]:
            raise AccountError("ADC identity does not match the profile's expected email")
        with _transaction() as data:
            current = data["accounts"].get(profile["name"])
            if not current or current["id"] != profile["id"] or any(
                    current.get(key, "") != profile.get(key, "") for key in ("credential_file", "config_path", "transport", "distribution", "executable", "network_route_spec", "network_route_sha256")):
                raise AccountError("Profile changed while identity was being verified")
            if any(value.get("verified_email") == identity["email"] and value["id"] != profile["id"]
                   for value in data["accounts"].values()):
                raise AccountError("This Google identity is already registered; reuse its existing profile")
            if _has_claim(profile["id"]) and current.get("verified_email") != identity["email"]:
                raise AccountError("Cannot change an identity with an in-flight experiment claim")
            current.update(verified_email=identity["email"], verified_at=datetime.now(timezone.utc).isoformat())
        return {"status": "verified", "account": profile["name"], **identity}
    if action == "auth":
        import colab_transport

        profile = resolve(str(args.get("name") or args.get("account") or ""))
        cloud_config = str(home_dir() / "profiles" / profile["id"] / "cloudsdk")
        command = ["gcloud", "auth", "application-default", "login", "--no-launch-browser", "--scopes=" + ",".join(SCOPES)]
        command, _ = colab_transport.build_process(profile, command, authentication=False,
                                                   additional_env={"CLOUDSDK_CONFIG": colab_transport.target_path(profile, cloud_config)})
        return {"status": "needs_setup", "account": profile["name"], "authentication": "adc",
                "command_argv": command, "credential_file": profile["credential_file"],
                "environment": {"CLOUDSDK_CONFIG": colab_transport.target_path(profile, cloud_config)},
                "gcloud_adc_file": str(Path(cloud_config) / "application_default_credentials.json"),
                "human_authorization_required": True, "executed": False,
                "note": "Install official gcloud/Colab CLI if missing. Run the official login yourself, then verify with Colab whoami. A browser Colab login does not authorize ADC."}
    if action == "add":
        if any(key in args for key in ("token", "access_token", "refresh_token", "private_key", "credential_json")):
            raise AccountError("Only ADC file paths are accepted; never submit credential contents")
        name = _name(args.get("name") or args.get("account"))
        profile_id = uuid.uuid4().hex
        root = home_dir().resolve() / "profiles" / profile_id
        transport = str(args.get("transport") or ("wsl" if os.name == "nt" else "native"))
        if transport not in ("native", "wsl"):
            raise AccountError("Colab transport must be native or wsl")
        if transport == "wsl" and not args.get("config_path"):
            raise AccountError("WSL needs an explicit private Linux config_path outside /mnt (use the actual Linux home, then mkdir -m0700 its parent). Windows ADC paths remain supported; no profile was added.")
        expected_email = str(args.get("expected_email") or (name if "@" in name else "")).lower()
        if expected_email and not EMAIL_RE.fullmatch(expected_email):
            raise AccountError("Invalid expected Google email")
        profile = {"name": name, "id": profile_id, "credential_file": _path(args.get("credential_file") or root / "cloudsdk" / "application_default_credentials.json"),
                   "config_path": _path(args.get("config_path") or root / "sessions.json"), "transport": transport,
                   "distribution": str(args.get("distribution") or "Ubuntu-24.04") if transport == "wsl" else "",
                   "executable": str(args.get("executable") or "colab"), "verified_email": "", "expected_email": expected_email,
                   "added_at": datetime.now(timezone.utc).isoformat(), "verified_at": ""}
        profile.update(_network_route(args.get("network_route_spec")))
        # Validate argv/path metadata without probing or opening the ADC file.
        import colab_transport

        colab_transport.build_process(profile, ["version"], authentication=False)
        with _transaction() as data:
            if name in data["accounts"]:
                raise AccountError("A Colab account with this name already exists")
            for value in data["accounts"].values():
                if (value["transport"], value["distribution"]) == (transport, profile["distribution"]):
                    for key in ("credential_file", "config_path"):
                        if colab_transport.target_path(value, value[key]) == colab_transport.target_path(profile, profile[key]):
                            raise AccountError("Colab profiles must not share ADC or session-state files")
            data["accounts"][name] = profile
            if not data.get("active"):
                data["active"] = name
        return {"status": "added", "account": _public(profile), "verified": False, "browser_login_is_adc": False}
    if action not in ("use", "rename", "remove"):
        raise AccountError("Unknown Colab account action")
    name = str(args.get("name") or args.get("account") or "")
    with _transaction() as data:
        name = name or data.get("active") or ""
        if name not in data["accounts"]:
            raise AccountError("Unknown saved Colab account")
        profile = data["accounts"][name]
        if action in ("rename", "remove") and _has_claim(profile["id"]):
            raise AccountError("Account has an in-flight experiment claim; rename/remove refused")
        if action == "use":
            data["active"] = name
        elif action == "rename":
            replacement = _name(args.get("new_name"))
            if replacement in data["accounts"]:
                raise AccountError("Replacement Colab account name already exists")
            profile["name"] = replacement
            data["accounts"][replacement] = data["accounts"].pop(name)
            if data.get("active") == name:
                data["active"] = replacement
            name = replacement
        else:
            del data["accounts"][name]
            if data.get("active") == name:
                data["active"] = ""
    return {"status": {"use": "selected", "rename": "renamed", "remove": "removed"}[action],
            "account": name, "credential_files_deleted": False}
