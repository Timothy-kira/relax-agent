"""Assign once with a durable notebook UUID, then reconcile through official Colab GETs."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import hashlib
import json
import os
import re
import sys
import uuid


# The official client performs one GET followed by at most one POST with retries disabled.
REQUEST_SECONDS = 240
CREATE_SECONDS = 2 * REQUEST_SECONDS + 30
INSPECT_SECONDS = 85


def _bind(store, name, assignment, variant, accelerator, shape):
    from colab_cli.client import Shape
    from colab_cli.state import SessionState

    proxy = assignment.runtime_proxy_info
    if not (assignment.endpoint and proxy.token and proxy.url):
        raise ValueError("Incomplete assignment")
    record = SessionState(name=name, endpoint=assignment.endpoint, token=proxy.token,
        url=proxy.url, token_expires_at=proxy.expires_at(), variant=variant.value,
        accelerator=accelerator.value, machine_shape=(shape or Shape.STANDARD).name)
    # Compare and save under the same lock used by the official StateStore.
    with store._lock_exclusive() as stream:
        stream.seek(0)
        raw = json.loads(stream.read().strip() or "{}")
        sessions = {key: SessionState.model_validate(row) for key, row in raw.items()}
        if any((key == name) != (row.endpoint == record.endpoint) for key, row in sessions.items()):
            raise ValueError("Session name or endpoint is already bound to a different session")
        sessions[name] = record
        store._save_raw(stream, sessions)
    return hashlib.sha256(assignment.endpoint.encode()).hexdigest()


def observe(client, store, notebook, name, variant, accelerator, shape):
    assignments = client.list_assignments()
    proof = {"status": "unknown", "server_count": len(assignments)}
    if not assignments:
        usage = client.get_consumption_user_info()
        proof.update(usage_assignments=usage.assignments_count, usage_rate_hourly=usage.consumption_rate_hourly)
        if usage.assignments_count == 0 and usage.consumption_rate_hourly == 0:
            proof["status"] = "empty"
        return proof

    # The GET returns either an existing assignment or an XSRF challenge. Never POST here.
    exact = client._get_assignment(notebook, variant, accelerator, shape)
    endpoint = getattr(exact, "endpoint", None)
    matched = [row for row in assignments if endpoint and row.endpoint == endpoint]
    if len(matched) == 1:
        row = matched[0]
        if (row.accelerator == accelerator and row.variant.name == variant.name
                and (shape is None or row.machine_shape == shape)):
            proof["endpoint_sha256"] = _bind(store, name, row, variant, accelerator, row.machine_shape)
            proof["status"] = "owned"
    return proof


def main():
    if sys.argv[1:2] == ["--official-cli"]:
        from colab_inputs import _cli_interpreter
        interpreter = _cli_interpreter(sys.argv[2])
        os.execvp(interpreter[0], [*interpreter, "-B", __file__, "--cli-entrypoint", sys.argv[2], *sys.argv[3:]])
    parser = argparse.ArgumentParser()
    parser.add_argument("--cli-entrypoint", required=True)
    parser.add_argument("action", choices=("new", "inspect-assignment"))
    parser.add_argument("config")
    parser.add_argument("notebook_id", type=uuid.UUID)
    parser.add_argument("-s", "--session", required=True)
    parser.add_argument("--gpu")
    parser.add_argument("--tpu")
    parser.add_argument("--high-mem", action="store_true")
    parser.add_argument("--route-spec")
    parser.add_argument("--route-sha256")
    args = parser.parse_args()

    from colab_inputs import use_official_modules
    scope = nullcontext()
    if args.route_spec:
        import colab_network
    use_official_modules()
    if args.route_spec:
        colab_network.official_entrypoint(args.cli_entrypoint)
        scope = colab_network.installed_route(colab_network.load_spec(args.route_spec, args.route_sha256))
    from colab_cli.auth import AuthProvider
    from colab_cli.common import state
    from colab_cli.commands.session import resolve_runtime_options
    os.environ["COLAB_CLI_ASSIGN_RETRIES"] = "0"
    os.environ["COLAB_CLI_REQUEST_TIMEOUT"] = str(REQUEST_SECONDS if args.action == "new" else 20)
    state.auth_provider = AuthProvider.ADC
    state.config_path = args.config
    variant, accelerator, shape = resolve_runtime_options(args.gpu, args.tpu, high_mem=args.high_mem)
    with scope:
        if args.action == "new":
            if state.store.get(args.session) is not None:
                raise ValueError("Session name is already bound")
            assignment = state.client.assign(args.notebook_id, variant, accelerator, shape)
            digest = _bind(state.store, args.session, assignment, variant, accelerator, shape)
            state.history.log_event(args.session, "session_created", {"endpoint": assignment.endpoint,
                "variant": variant.value, "accelerator": accelerator.value, "machine_shape": (shape.name if shape else "STANDARD")})
            proof = {"status": "owned", "endpoint_sha256": digest}
        else:
            proof = observe(state.client, state.store, args.notebook_id, args.session, variant, accelerator, shape)
    print(json.dumps({**proof, "notebook_id": args.notebook_id.hex, "session": args.session}, allow_nan=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        # HTTP errors and provider validation failures may carry credentials or endpoints.
        response = getattr(error, "response", None)
        req = getattr(error, "request", None)
        from urllib.parse import urlsplit
        method = getattr(req, "method", None)
        path = urlsplit(getattr(req, "url", "") or "").path
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after is not None and not re.fullmatch(r"[0-9]{1,9}|[A-Za-z]{3}, [0-9]{2} [A-Za-z]{3} [0-9]{4} [0-9:]{8} GMT", retry_after):
            retry_after = None
        print(json.dumps({"failure_type": type(error).__name__, "http_status": getattr(response, "status_code", None),
            "http_method": method if method in ("GET", "POST") else None,
            "http_path": path if path in ("/tun/m/assign", "/tun/m/assignments", "/tun/m/ccu-info") else None,
            "retry_after": retry_after}))
        sys.exit(1)
