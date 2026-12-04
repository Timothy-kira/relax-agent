"""Bounded SDK read recovery and parent-verified push boundary evidence.

SaveKernel is never retried. Evidence files contain identities and hashes only.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import tempfile
import time
import urllib.parse

READ_METHODS = frozenset({
    "security.OAuthService/IntrospectToken",
    "kernels.KernelsApiService/GetKernel",
    "kernels.KernelsApiService/GetKernelSessionStatus",
    "kernels.KernelsApiService/ListKernels",
})
CONTEXT_ENV = "KAGGLE_AGENT_PUSH_CONTEXT"
CONTEXT_SHA_ENV = "KAGGLE_AGENT_PUSH_CONTEXT_SHA256"
_READ = contextvars.ContextVar("kaggle_push_read_deadline", default=None)
MAX_RESPONSE_JSON_BYTES = 65536


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _read_json(path):
    raw = Path(path).read_bytes()
    if len(raw) > 32768:
        raise ValueError("push evidence exceeds its size limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("push evidence must be an object")
    return raw, value


def parent_context(args, timeout_seconds, *, claim_id=""):
    """Freeze the actual CLI input and a nonce before starting its subprocess."""
    folder = Path(args[args.index("-p") + 1]).resolve()
    metadata_path = folder / "kernel-metadata.json"
    metadata = metadata_path.read_bytes()
    document = json.loads(metadata)
    source_path = (folder / document["code_file"]).resolve()
    home = Path(os.environ.get("KAGGLE_AGENT_HOME", str(Path.home() / ".kaggle-agent")))
    directory = home / "push-witness"
    directory.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix="attempt-", dir=directory))
    context = {
        "schema": "kaggle-push-context/v1", "nonce": secrets.token_hex(24),
        "parent_pid": os.getpid(), "deadline": time.monotonic() + float(timeout_seconds),
        "claim_id": claim_id,
        "metadata_path": str(metadata_path), "metadata_sha256": _sha(metadata),
        "source_path": str(source_path), "source_sha256": _sha(source_path.read_bytes()),
        "witness_path": str(attempt / "witness.json"),
    }
    raw = (json.dumps(context, sort_keys=True) + "\n").encode("utf-8")
    context_path = attempt / "context.json"
    with context_path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    expected = {**context, "context_path": str(context_path), "context_sha256": _sha(raw)}
    return {CONTEXT_ENV: str(context_path), CONTEXT_SHA_ENV: _sha(raw)}, expected


def _checked_context(expected):
    raw, context = _read_json(expected["context_path"])
    if _sha(raw) != expected["context_sha256"]:
        raise ValueError("push context hash changed")
    if {k: expected.get(k) for k in context} != context:
        raise ValueError("push context identity changed")
    return context


def verify_witness(expected, child_pid, returncode):
    """Only completed evidence from this exact child can establish not_sent."""
    try:
        context = _checked_context(expected)
        raw, witness = _read_json(context["witness_path"])
        if (witness.get("schema") != "kaggle-push-witness/v1"
                or type(child_pid) is not int or child_pid <= 0
                or witness.get("child_pid") != child_pid
                or witness.get("parent_pid") != context["parent_pid"]
                or witness.get("nonce") != context["nonce"]
                or witness.get("context_sha256") != expected["context_sha256"]
                or witness.get("claim_id") != context["claim_id"]
                or any(witness.get(k) != context[k] for k in ("metadata_sha256", "source_sha256"))
                or type(witness.get("save_calls")) is not int
                or witness["save_calls"] not in (0, 1)
                or witness.get("phase") not in {
                    "started", "save_entered", "save_response_received", "save_returned",
                    "save_error", "pre_save_error", "finished"}):
            return {"verified": False}
        if witness["phase"] == "pre_save_error" and (
                witness["save_calls"] != 0 or returncode in (None, 0) or not witness.get("exception_type")):
            return {"verified": False}
        return {"verified": True, "phase": witness["phase"], "save_calls": witness["save_calls"],
                "child_pid": child_pid, "returncode": returncode,
                "witness_path": context["witness_path"], "witness_sha256": _sha(raw),
                "expected": expected}
    except (OSError, ValueError, KeyError, TypeError):
        return {"verified": False}


def recorded_witness_is_not_sent(proof):
    """Revalidate stored proof rather than trusting its cached verified flag."""
    try:
        if not isinstance(proof, dict):
            return False
        checked = verify_witness(proof["expected"], proof["child_pid"], proof["returncode"])
        return (checked == proof and checked.get("verified") is True
                and checked.get("phase") == "pre_save_error" and checked.get("save_calls") == 0)
    except (KeyError, TypeError):
        return False


class PushWitness:
    def __init__(self, context, context_sha256):
        self.context = context
        self.context_sha256 = context_sha256
        self.save_calls = 0
        self.exception_type = None
        self.exit_type = None
        self.response_metadata = None

    @classmethod
    def from_environment(cls):
        path, digest = os.environ.get(CONTEXT_ENV), os.environ.get(CONTEXT_SHA_ENV)
        if not path and not digest:
            return None
        if not path or not digest:
            raise ValueError("push context is incomplete")
        raw, context = _read_json(path)
        if (context.get("schema") != "kaggle-push-context/v1" or _sha(raw) != digest
                or context.get("parent_pid") != os.getppid()
                or not isinstance(context.get("nonce"), str)):
            raise ValueError("push context identity does not match this child")
        return cls(context, digest)

    @property
    def deadline(self):
        return self.context["deadline"]

    def write(self, phase, exception_type=None, *, exit_type=None):
        if phase in ("started", "save_entered"):
            for prefix in ("metadata", "source"):
                if _sha(Path(self.context[prefix + "_path"]).read_bytes()) != self.context[prefix + "_sha256"]:
                    raise ValueError("push input changed before its boundary witness")
        if exception_type and self.exception_type is None:
            self.exception_type = exception_type
        if exit_type:
            self.exit_type = exit_type
        row = {"schema": "kaggle-push-witness/v1", "phase": phase,
               "save_calls": self.save_calls, "child_pid": os.getpid(),
               "context_sha256": self.context_sha256,
               **{k: self.context[k] for k in ("nonce", "parent_pid", "claim_id", "metadata_sha256", "source_sha256")}}
        if self.exception_type:
            row["exception_type"] = self.exception_type
        if self.exit_type:
            row["exit_type"] = self.exit_type
        if self.response_metadata is not None:
            row["response_metadata"] = self.response_metadata
        path = Path(self.context["witness_path"])
        temp = path.with_suffix(".writing")
        with temp.open("w", encoding="utf-8") as stream:
            json.dump(row, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)

    def enter_save(self):
        if self.save_calls:
            raise RuntimeError("a push child may enter SaveKernel at most once")
        self.save_calls = 1
        self.write("save_entered")  # Fail closed before the original SDK method.

    def record_response(self, response):
        if self.save_calls != 1:
            return
        self.response_metadata = safe_response_metadata(response)
        self.write("save_response_received")


def safe_response_metadata(response):
    """Observe buffered response shape only; never read a stream or expose values."""
    status = getattr(response, "status_code", None)
    media_type = response.headers.get("Content-Type", "")
    media_type = media_type.partition(";")[0].strip().lower() if isinstance(media_type, str) else ""
    category = media_type if media_type in {"application/json", "text/html", "text/plain"} else (
        "other" if media_type else "missing")
    raw = getattr(response, "_content", None)
    result = {"stage": "save_response_received_before_decode",
              "http_status": status if type(status) is int else None,
              "content_type_category": category,
              "response_bytes": len(raw) if isinstance(raw, bytes) else None,
              "json_parseable": None, "json_type": "not_checked", "json_check": "not_buffered"}
    if not isinstance(raw, bytes):
        return result
    if len(raw) > MAX_RESPONSE_JSON_BYTES:
        result["json_check"] = "too_large"
        return result
    result["json_check"] = "buffered_bounded"
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        result.update(json_parseable=False, json_type="invalid")
        return result
    kinds = {dict: "object", list: "array", str: "string", bool: "boolean",
             int: "number", float: "number", type(None): "null"}
    result.update(json_parseable=True, json_type=kinds[type(parsed)])
    return result


class SDKReadError(RuntimeError):
    pass


def _transient(exc):
    """Inspect typed causes; never classify a free-form proxy/SSL message."""
    import requests
    pending, seen, transient = [exc], set(), False
    while pending and len(seen) < 32:
        item = pending.pop()
        if not isinstance(item, BaseException) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (requests.exceptions.HTTPError, ssl.SSLCertVerificationError, socket.gaierror)):
            return False
        if isinstance(item, (TimeoutError, ConnectionResetError, http.client.RemoteDisconnected,
                             http.client.IncompleteRead, ssl.SSLEOFError, requests.exceptions.Timeout)):
            transient = True
        pending.extend(x for x in (getattr(item, "reason", None), item.__cause__, item.__context__)
                       if isinstance(x, BaseException))
        pending.extend(x for x in item.args if isinstance(x, BaseException))
    return transient


@contextlib.contextmanager
def recover_sdk_reads(deadline, client_class=None, session_class=None, *, witness=None):
    """Wrap only exact typed reads; the official request and parser stay intact."""
    if client_class is None:
        from kagglesdk.kaggle_http_client import KaggleHttpClient
        client_class = KaggleHttpClient
    if session_class is None:
        import requests
        session_class = requests.Session
    original_call, original_send = client_class.call, session_class.send

    def send(session, request, **kwargs):
        active = _READ.get()
        parsed = urllib.parse.urlsplit(request.url)
        if (active is not None and parsed.scheme == "https" and parsed.hostname == "api.kaggle.com"
                and parsed.port in (None, 443) and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment
                and parsed.path == "/v1/" + active[1]):
            remaining = active[0] - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("SDK read deadline exhausted")
            kwargs["timeout"] = min(15.0, remaining)
        response = original_send(session, request, **kwargs)
        if (witness is not None and witness.save_calls == 1
                and parsed.scheme == "https" and parsed.hostname == "api.kaggle.com"
                and parsed.port in (None, 443) and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment
                and parsed.path == "/v1/kernels.KernelsApiService/SaveKernel"):
            try:
                witness.record_response(response)
            except Exception:
                # Optional diagnostics must not replace a valid SDK response.
                pass
        return response

    def call(client, service_name, request_name, request, response_type):
        method = service_name + "/" + request_name
        if method not in READ_METHODS:
            return original_call(client, service_name, request_name, request, response_type)
        parsed = urllib.parse.urlsplit(client._get_request_url(service_name, request_name))
        if (parsed.scheme != "https" or parsed.hostname != "api.kaggle.com"
                or parsed.port not in (None, 443) or parsed.username is not None
                or parsed.password is not None or parsed.path != "/v1/" + method
                or parsed.query or parsed.fragment):
            return original_call(client, service_name, request_name, request, response_type)
        for attempt in (1, 2):
            if time.monotonic() >= deadline:
                raise SDKReadError(f"{request_name}; attempts={attempt - 1}; deadline exhausted") from None
            active = _READ.set((deadline, method))
            try:
                return original_call(client, service_name, request_name, request, response_type)
            except Exception as exc:
                if attempt == 1 and _transient(exc) and time.monotonic() < deadline:
                    continue
                raise SDKReadError(f"{request_name}; attempts={attempt}; {type(exc).__name__}") from None
            finally:
                _READ.reset(active)

    client_class.call, session_class.send = call, send
    try:
        yield
    finally:
        client_class.call, session_class.send = original_call, original_send
