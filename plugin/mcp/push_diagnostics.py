"""Bounded, redacted SaveKernel errors through the installed Kaggle CLI parser.

No Save retries, HTTP debug, headers, request values, or notebook content are emitted.
Only this subprocess is instrumented; the upstream Save request is unchanged.
HTTP failures remain unknown submissions, even when the response describes validation.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
import urllib.parse

MAX_BODY_BYTES = 32768
MAX_BODY_CHARS = 4096
MAX_SOURCE_UTF8_BYTES = 1000000
PREFIX = "KAGGLE_SAVE_KERNEL_DIAGNOSTIC "
ENDPOINT = "kernels.KernelsApiService/SaveKernel"
REQUEST_FIELDS = frozenset("id slug newTitle text language kernelType datasetDataSources kernelDataSources competitionDataSources categoryIds isPrivate enableGpu enableInternet dockerImagePinningType modelDataSources enableTpu sessionTimeoutSeconds priority dockerImage kernelExecutionType machineShape".split())
RESPONSE_FIELDS = frozenset("error errors message status code details fieldViolations field description reason @type".split())


def handles(args):
    return len(args) >= 2 and args[0] in ("kernels", "k") and args[1] == "push"


def request_summary(request):
    data = request.to_dict()
    if not isinstance(data, dict):
        return {"unavailable": True}
    fields = {}
    for key, value in data.items():
        if key not in REQUEST_FIELDS:
            continue
        row = {"type": type(value).__name__, "jsonBytes": len(json.dumps(value, allow_nan=False).encode("utf-8"))}
        if isinstance(value, str):
            row.update(characters=len(value), utf8Bytes=len(value.encode("utf-8")))
        elif isinstance(value, list):
            row["items"] = len(value)
        fields[key] = row
    return {"fields": fields, "otherFieldCount": len(data) - len(fields),
            "serializedJsonBytes": len(json.dumps(data, allow_nan=False).encode("utf-8"))}


def _safe_text(value):
    # Suppress echoed notebook/source objects and HTML rather than trying to clean code.
    if (re.search(r'''["'](?:cells|nbformat|source|outputs)["']\s*:''', value, re.I)
            or value.lstrip().startswith("<")):
        return "[echoed payload or HTML omitted]"
    for name in ("KAGGLE_API_TOKEN", "KAGGLE_KEY", "KAGGLE_USERNAME"):
        secret = os.environ.get(name, "")
        if secret:
            for form in {secret, urllib.parse.quote(secret, safe=""), json.dumps(secret)[1:-1]}:
                value = value.replace(form, "[REDACTED]")
    if re.search(r"(?i)\b[\w-]*(?:authorization|cookie|token|secret|password|api[_-]?key|header)[\w-]*\b|\b(?:bearer|basic)\b", value):
        return "[sensitive diagnostic text omitted]"
    value = re.sub(r"[A-Za-z0-9_+/=-]{64,}", "[opaque data omitted]", value)
    value = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", value)
    return value[:1024] + (" [truncated]" if len(value) > 1024 else "")


def _safe_json(value, depth=0):
    if depth > 8:
        return "[nested content omitted]"
    if isinstance(value, dict):
        # Unknown keys can themselves contain sensitive data. Do not print them.
        return {key: _safe_json(item, depth + 1) for key, item in value.items() if key in RESPONSE_FIELDS}
    if isinstance(value, list):
        return [_safe_json(item, depth + 1) for item in value[:8]]
    if isinstance(value, str):
        return _safe_text(value)
    if value is None or type(value) in (bool, int, float):
        return value
    return "[unsupported response value]"


def diagnostic(exc, request):
    report = {"endpoint": ENDPOINT, "submissionStatus": "unknown", "retryAllowed": False}
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    report["httpStatus"] = status if type(status) is int else None
    # Never access request/response headers, URL, exception message, .json(), or .text.
    # _content is already buffered by requests; an unread streaming body is not fetched.
    raw = getattr(response, "_content", None)
    if isinstance(raw, bytes):
        report["responseBytes"] = len(raw)
        if len(raw) > MAX_BODY_BYTES:
            report["response"] = "[body omitted: exceeds diagnostic size limit]"
        else:
            text = raw.decode("utf-8", errors="replace")
            try:
                body = json.loads(text)
            except (ValueError, RecursionError):
                report["response"] = "[malformed JSON omitted]" if text.lstrip().startswith(("{", "[")) else _safe_text(text)
            else:
                safe = _safe_json(body)
                rendered = json.dumps(safe, ensure_ascii=True)
                report["response"] = safe if len(rendered) <= MAX_BODY_CHARS else "[body omitted: redacted JSON exceeds display limit]"
    else:
        report["response"] = "[response body unavailable; no additional request made]"
    try:
        report["requestSummary"] = request_summary(request)
    except Exception:
        report["requestSummary"] = {"unavailable": True}
    return report


@contextlib.contextmanager
def capture_errors(client_class, http_error_class, witness=None):
    original = client_class.save_kernel

    def save(client, request=None):
        text = getattr(request, "text", None)
        if isinstance(text, str) and len(text.encode("utf-8")) >= MAX_SOURCE_UTF8_BYTES:
            # Fail at the real typed request boundary, before any Save RPC.
            report = {"endpoint": ENDPOINT, "submissionStatus": "not_sent",
                      "retryAllowed": False, "preflightRejected": True,
                      "symbolicCode": "KAGGLE_NOTEBOOK_SOURCE_TOO_LARGE",
                      "sourceLimitUtf8Bytes": MAX_SOURCE_UTF8_BYTES,
                      "requestSummary": request_summary(request)}
            raise http_error_class(PREFIX + json.dumps(report, ensure_ascii=True))
        if witness is not None:
            witness.enter_save()
        try:
            result = original(client, request)
            if witness is not None:
                witness.write("save_returned")
            return result
        except http_error_class as exc:
            if witness is not None:
                witness.write("save_error", type(exc).__name__)
            try:
                report = diagnostic(exc, request)
            except Exception:
                report = {"endpoint": ENDPOINT, "submissionStatus": "unknown", "retryAllowed": False,
                          "response": "[diagnostic unavailable; original error suppressed]"}
            if witness is not None and witness.response_metadata is not None:
                report["responseMetadata"] = witness.response_metadata
            # CLI prints str(error). Detach the original response so neither current nor
            # newer CLI formatters can print its body/headers a second time without redaction.
            raise http_error_class(PREFIX + json.dumps(report, ensure_ascii=True)) from None
        except Exception as exc:
            if witness is not None:
                witness.write("save_error", type(exc).__name__)
            report = {"endpoint": ENDPOINT, "submissionStatus": "unknown", "retryAllowed": False,
                      "exceptionType": type(exc).__name__}
            if witness is not None and witness.response_metadata is not None:
                report["responseMetadata"] = witness.response_metadata
            raise http_error_class(PREFIX + json.dumps(report, ensure_ascii=True)) from None

    client_class.save_kernel = save
    try:
        yield
    finally:
        client_class.save_kernel = original


def main(argv):
    if not handles(argv):
        print("SaveKernel diagnostics accepts only kernels push", file=sys.stderr)
        return 2
    from kagglesdk.kernels.services.kernels_api_service import KernelsApiClient
    from requests.exceptions import HTTPError
    import push_transport
    witness = push_transport.PushWitness.from_environment()
    deadline = witness.deadline if witness is not None else time.monotonic() + 900
    if witness is not None:
        witness.write("started")
    original_argv = sys.argv
    sys.argv = ["kaggle", *argv]
    try:
        # Kaggle's package import authenticates, so instrument before importing it.
        with push_transport.recover_sdk_reads(deadline, witness=witness), capture_errors(KernelsApiClient, HTTPError, witness):
            from kaggle.cli import main as cli_main
            cli_main()
        if witness is not None:
            witness.write("finished")
    except BaseException as exc:
        success_exit = isinstance(exc, SystemExit) and exc.code in (None, 0)
        if witness is not None:
            phase = "finished" if success_exit else ("save_error" if witness.save_calls else "pre_save_error")
            # The CLI often converts a caught SDK error into SystemExit. Preserve
            # the first real Save cause and record the exit wrapper separately.
            exception_type = None if success_exit or witness.exception_type else type(exc).__name__
            witness.write(phase, exception_type,
                          exit_type=type(exc).__name__ if isinstance(exc, SystemExit) else None)
        if isinstance(exc, (SystemExit, KeyboardInterrupt)):
            raise
        # Suppress unredacted transport traceback chains from CLI authentication.
        print("Kaggle push failed: " + type(exc).__name__, file=sys.stderr)
        return 1
    finally:
        sys.argv = original_argv
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
