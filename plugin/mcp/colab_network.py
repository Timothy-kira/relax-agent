"""Optional one-process DNS route for the profile's installed official Colab CLI.

URLs, HTTP Host and TLS SNI remain the original hostname. This module never
loads user project code, changes system settings, or accepts an insecure TLS mode.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import importlib.metadata
import ipaddress
import json
import math
from pathlib import Path
import re
import socket
import sys
import time
from urllib.parse import urlsplit

HOST = "colab.research.google.com"
SCHEMA = "colab-process-network-route/v1"
MAX_SPEC_BYTES = 8192
SPEC_KEYS = {"schema", "host", "port", "addresses", "created_at", "expires_at"}


def load_spec(path: Path | str, expected_sha256: str | None = None) -> dict:
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_SPEC_BYTES + 1)
    if len(raw) > MAX_SPEC_BYTES:
        raise ValueError("Colab network route exceeds bounded metadata size")
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and (not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
                                        or digest != expected_sha256):
        raise ValueError("Colab network route differs from the frozen profile hash")
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != SPEC_KEYS:
        raise ValueError("Colab network route accepts only its fixed nonsecret metadata schema")
    if value["schema"] != SCHEMA or value["host"] != HOST or type(value["port"]) is not int or value["port"] != 443:
        raise ValueError("Colab network route permits only the fixed HTTPS host and port443")
    for key in ("created_at", "expires_at"):
        if type(value[key]) not in (int, float) or not math.isfinite(value[key]):
            raise ValueError("Colab route times must be finite numeric timestamps")
    now = time.time()
    if not value["created_at"] <= now + 30 or not 0 < value["expires_at"] - value["created_at"] <= 7200 or value["expires_at"] <= now:
        raise ValueError("Colab network route is expired or exceeds its two-hour lifetime")
    addresses = value["addresses"]
    if (not isinstance(addresses, list) or not 1 <= len(addresses) <= 4
            or not all(isinstance(address, str) for address in addresses) or len(addresses) != len(set(addresses))):
        raise ValueError("Colab network route needs one to four distinct public IPv4 addresses")
    for address in addresses:
        if not isinstance(address, str):
            raise ValueError("Colab network addresses must be text")
        parsed = ipaddress.ip_address(address)
        if parsed.version != 4 or not parsed.is_global:
            raise ValueError("Colab network route rejects non-public or non-IPv4 addresses")
    return {**value, "sha256": digest}


def _target(url: str) -> bool:
    parsed = urlsplit(url)
    if parsed.hostname != HOST:
        return False
    if parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.username or parsed.password:
        raise ValueError("The Colab route requires the original HTTPS hostname on port443 without credentials")
    return True


@contextmanager
def installed_route(spec: dict):
    """Patch only this official CLI process, restoring everything on return."""
    import requests.sessions
    original_dns = socket.getaddrinfo
    original_settings = requests.sessions.Session.merge_environment_settings
    original_send = requests.sessions.Session.send

    def live():
        if time.time() >= spec["expires_at"]:
            raise ValueError("Colab process-only route expired; no stale route reuse")

    def resolve(host, port, *args, **kwargs):
        name = host.decode("ascii") if isinstance(host, bytes) else host
        if isinstance(name, str) and name.lower() == HOST:
            if port not in (443, "443", "https"):
                raise ValueError("Colab route refuses non-HTTPS socket ports")
            live()
            rows = []
            for address in spec["addresses"]:
                rows.extend(original_dns(address, port, *args, **kwargs))
            return rows
        return original_dns(host, port, *args, **kwargs)

    def settings(session, url, proxies, stream, verify, cert):
        routed = _target(url)
        if routed:
            live()
            if verify is False or session.verify is False:
                raise ValueError("Disabling Colab TLS certificate verification is forbidden")
        result = original_settings(session, url, proxies, stream, verify, cert)
        if routed:
            result.update(proxies={}, verify=True)
        return result

    def send(session, request, **kwargs):
        if _target(request.url):
            live()
            if kwargs.get("verify") is False or session.verify is False:
                raise ValueError("Disabling Colab TLS certificate verification is forbidden")
            kwargs.update(proxies={}, verify=True)
            request.headers["Host"] = HOST
        return original_send(session, request, **kwargs)

    socket.getaddrinfo = resolve
    requests.sessions.Session.merge_environment_settings = settings
    requests.sessions.Session.send = send
    try:
        yield
    finally:
        socket.getaddrinfo = original_dns
        requests.sessions.Session.merge_environment_settings = original_settings
        requests.sessions.Session.send = original_send


def official_entrypoint(executable: str):
    """Load the official console entry point belonging to the selected venv."""
    cli = Path(executable)
    if (not cli.is_absolute() or cli.name != "colab" or cli.parent.name != "bin"
            or cli.parent != Path(sys.executable).parent or not cli.is_file()
            or cli.parent.parent.resolve() != Path(sys.prefix).resolve()):
        raise ValueError("The routed CLI must be the official colab entrypoint beside this venv Python")
    distribution = importlib.metadata.distribution("google-colab-cli")
    if (distribution.metadata.get("Name") != "google-colab-cli"
            or not Path(distribution.locate_file("")).resolve().is_relative_to(Path(sys.prefix).resolve())):
        raise ValueError("The selected venv must contain the official google-colab-cli distribution")
    entries = [entry for entry in distribution.entry_points if entry.group == "console_scripts" and entry.name == "colab"]
    if len(entries) != 1 or entries[0].value != "colab_cli.cli:main":
        raise ValueError("The installed Colab console entrypoint is unknown or ambiguous")
    return entries[0].load()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--route-spec", type=Path, required=True)
    parser.add_argument("--expected-route-sha256", required=True)
    parser.add_argument("--official-cli", required=True)
    parser.add_argument("cli_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    spec = load_spec(args.route_spec, args.expected_route_sha256)
    from colab_inputs import use_official_modules
    use_official_modules()
    entry = official_entrypoint(args.official_cli)
    cli_args = args.cli_args[1:] if args.cli_args[:1] == ["--"] else args.cli_args
    original_argv = sys.argv
    try:
        sys.argv = [args.official_cli, *cli_args]
        with installed_route(spec):
            raise SystemExit(entry())
    finally:
        sys.argv = original_argv


if __name__ == "__main__":
    main()
