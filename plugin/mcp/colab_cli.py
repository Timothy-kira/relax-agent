"""CLI entry point for the plugin's Colab accounts and owned experiments."""
from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any


_SENSITIVE_KEY = re.compile(r"(?i)(?:^|_)(?:token|secret|password|private_key|authorization)$")


def _clean(value: Any) -> Any:
    from colab_transport import redact

    if isinstance(value, dict):
        return {key: "[REDACTED]" if _SENSITIVE_KEY.search(key) else _clean(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, str):
        # Keep the fixed public gcloud scope argv usable in login instructions.
        if value.startswith("--scopes=") and all(
                scope == "openid" or re.fullmatch(r"https://www\.googleapis\.com/auth/[A-Za-z0-9._-]+", scope)
                for scope in value[len("--scopes="):].split(",")):
            return value
        return redact(value)
    return value


def _required_text(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be blank")
    return value


def _plan_arguments(parser: argparse.ArgumentParser) -> None:
    from colab_jobs import ACCELERATORS

    parser.add_argument("--account", required=True, type=_required_text)
    parser.add_argument("--script", required=True, type=_required_text)
    parser.add_argument("--competition", required=True, type=_required_text)
    parser.add_argument("--declares", required=True, type=_required_text)
    parser.add_argument("--timeout-seconds", type=int, default=1800)
    parser.add_argument("--accelerator", choices=sorted(ACCELERATORS), default="none")
    parser.add_argument("--high-mem", action="store_true")
    parser.add_argument("--script-arg", dest="script_args", action="append", default=[],
                        help="repeat for each argument; use --script-arg=--flag for option-like arguments")
    parser.add_argument("--artifact", dest="artifacts", action="append", default=[],
                        help="repeat for each explicit /content path to collect")
    parser.add_argument("--input", dest="inputs", action="append", nargs=2, metavar=("LOCAL", "REMOTE"),
                        default=[], help="repeat to stage a local file at /content/... before the project runs")
    parser.add_argument("--log-keyword", dest="log_keywords", action="append", default=[],
                        help="wake the authorized chat once on each literal case-insensitive log match")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kaggle-cli colab", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    accounts = commands.add_parser("accounts", help="manage saved Colab ADC profiles", allow_abbrev=False)
    account_actions = accounts.add_subparsers(dest="action", required=True)
    account_actions.add_parser("list", allow_abbrev=False)
    add = account_actions.add_parser("add", allow_abbrev=False)
    add.add_argument("name", type=_required_text)
    for option in ("credential-file", "config-path", "expected-email", "distribution", "executable", "network-route-spec"):
        add.add_argument("--" + option)
    add.add_argument("--transport", choices=("native", "wsl"))
    for action in ("use", "rename", "remove", "auth", "verify", "whoami", "doctor", "network"):
        sub = account_actions.add_parser(action, allow_abbrev=False)
        sub.add_argument("name", type=_required_text, nargs="?" if action in ("auth", "verify", "whoami", "doctor") else None)
        if action == "rename":
            sub.add_argument("new_name", type=_required_text)
        if action == "network":
            route = sub.add_mutually_exclusive_group(required=True)
            route.add_argument("--network-route-spec", type=_required_text)
            route.add_argument("--clear", dest="network_route_spec", action="store_const", const="")

    doctor = commands.add_parser("doctor", help="check CLI and ADC setup", allow_abbrev=False)
    doctor.add_argument("--account", type=_required_text)
    for command, help_text in (("plan", "freeze an experiment plan"), ("launch", "start a reviewed plan")):
        sub = commands.add_parser(command, help=help_text, allow_abbrev=False)
        _plan_arguments(sub)
        if command == "launch":
            sub.add_argument("--run-id", required=True, type=_required_text)
            sub.add_argument("--expected-plan-sha256", required=True, type=_required_text)
            sub.add_argument("--thread-id", required=True, type=_required_text)
            sub.add_argument("--authorization-receipt", required=True, type=_required_text)
            sub.add_argument("--interval-seconds", type=int, default=180)
            sub.add_argument("--max-events", type=int)
    for command, help_text in (("status", "read persistent run state"), ("logs", "read a bounded captured log tail"),
                               ("stop", "request a stop for one owned run")):
        sub = commands.add_parser(command, help=help_text, allow_abbrev=False)
        sub.add_argument("run_id", type=_required_text)
        if command == "logs":
            sub.add_argument("--max-characters", type=int, default=12000)
    review = commands.add_parser("review", help="audit terminal RSI evidence and bind verification", allow_abbrev=False)
    actions = review.add_subparsers(dest="action", required=True)
    for action in ("status", "sync", "claim", "record", "bind"):
        sub = actions.add_parser(action, allow_abbrev=False)
        sub.add_argument("run_id", type=_required_text)
        if action == "claim":
            sub.add_argument("--event-id", required=True, type=_required_text)
            sub.add_argument("--assigned-to", required=True, type=_required_text)
        elif action == "record":
            sub.add_argument("--decision", required=True, choices=("accepted", "needs_changes", "blocked"))
            for field in ("reviewer", "summary", "acceptance"):
                sub.add_argument("--" + field, required=True, type=_required_text)
        elif action == "bind":
            sub.add_argument("--next-declaration", required=True, type=_required_text)
    return parser


def _run(command: str, options: dict) -> dict:
    if command == "accounts":
        from colab_accounts import manage

        return manage(options)
    if command == "doctor":
        from colab_transport import doctor

        return doctor(options.get("account", ""))

    import colab_jobs

    if command == "plan":
        return colab_jobs.plan(options)
    if command == "launch":
        watch_keys = ("thread_id", "authorization_receipt", "interval_seconds", "max_events")
        watch = {key: options.pop(key) for key in watch_keys if key in options}
        watch.setdefault("max_events", max(3, len(options["log_keywords"]) + 2))
        if not re.fullmatch(r"[0-9a-f]{64}", options["expected_plan_sha256"]):
            raise ValueError("expected plan SHA256 must be 64 lowercase hexadecimal characters")
        if not 1 <= watch["interval_seconds"] <= 3600 or not 1 <= watch["max_events"] <= 20:
            raise ValueError("watch interval must be 1..3600 seconds and max events 1..20")
        return colab_jobs.launch({**options, "watch": watch})
    if command == "review":
        return colab_jobs.review(options.pop("run_id"), options.pop("action"), options)
    return {"status": colab_jobs.status, "logs": colab_jobs.logs, "stop": colab_jobs.stop}[command](**options)


def main(argv: list[str]) -> int:
    parser = _parser()
    if not argv:
        parser.print_help()
        return 0
    options = {key: value for key, value in vars(parser.parse_args(argv)).items() if value is not None}
    command = options.pop("command")
    try:
        result = _clean(_run(command, options))
    except Exception as error:
        print(json.dumps(_clean({"error": type(error).__name__, "message": str(error)})), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 1 if result.get("exit_code") else 0
