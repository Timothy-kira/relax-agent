"""Bounded official Colab CLI transport with explicit per-profile ADC.

Windows invokes Linux Colab through WSL argv, never a shell. Python source is
only piped to ``colab exec`` or read by its official --file implementation.
"""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import signal
import subprocess
import sys
import threading
from typing import Callable

import colab_accounts


MAX_RETURN_CHARS = 262144
MAX_LINE_BYTES = 65536
MAX_STDIN_BYTES = 16 * 1024 * 1024
_URL = re.compile(r"https?://[^\s<>\"']+")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SECRET = re.compile(r"(?i)([\"']?(?:access[_ ]token|refresh[_ ]token|id[_ ]token|session[_ ]token|token|client_secret|private_key|password|authorization)[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,}]+)")


def is_windows() -> bool:
    return os.name == "nt"


def redact(value: str) -> str:
    value = _ANSI.sub("", value)
    value = _URL.sub(lambda found: found[0] if re.fullmatch(
        r"https://www\.googleapis\.com/auth/[A-Za-z0-9._-]+", found[0]) else "[REDACTED_URL]", value)
    value = re.sub(r"(?i)\bBearer\s+[^\s\"',}]+", "Bearer [REDACTED]", value)
    value = _SECRET.sub(lambda found: found[1] + "[REDACTED]", value)
    value = re.sub(r"\bya29\.[A-Za-z0-9._~-]+", "[REDACTED_GOOGLE_TOKEN]", value)
    value = re.sub(r"\b1/[A-Za-z0-9/._~-]{15,}", "[REDACTED_GOOGLE_REFRESH]", value)
    value = re.sub(r"\bAIza[A-Za-z0-9_-]{20,}", "[REDACTED_GOOGLE_KEY]", value)
    value = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[REDACTED_JWT]", value)
    return value


def target_path(profile: dict, value: str) -> str:
    value = str(value)
    if any(character in value for character in ("\x00", "\n", "\r")):
        raise ValueError("Invalid Colab local path")
    windows = PureWindowsPath(value)
    if profile["transport"] == "wsl":
        if windows.is_absolute():
            if not re.fullmatch(r"[A-Za-z]:", windows.drive):
                raise ValueError("WSL paths must use a drive letter or absolute Linux path")
            return "/mnt/" + windows.drive[0].lower() + "/" + "/".join(windows.parts[1:])
        if PurePosixPath(value).is_absolute():
            return str(PurePosixPath(value))
        return target_path(profile, str(Path(value).resolve()))
    return str(Path(value).expanduser().resolve())


def _validate_profile(profile: dict) -> None:
    if profile.get("transport") not in ("native", "wsl"):
        raise ValueError("Unsupported Colab transport")
    if not re.fullmatch(r"[0-9a-f]{32}", str(profile.get("id", ""))):
        raise ValueError("Invalid Colab profile identity")
    if profile["transport"] == "native" and is_windows():
        raise ValueError("Official Colab CLI does not support Windows; use an explicit WSL profile")
    if profile["transport"] == "wsl" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", str(profile.get("distribution", ""))):
        raise ValueError("An explicit WSL distribution is required")
    if profile["transport"] == "wsl":
        config = str(profile.get("config_path") or "")
        path = PurePosixPath(config)
        if (not path.is_absolute() or ".." in path.parts or config == "/mnt" or config.startswith("/mnt/")
                or PureWindowsPath(config).drive or "\\" in config):
            raise ValueError("WSL needs an explicit private Linux config_path outside /mnt; official filelock rejects Windows/DrvFS session directories. Choose a path under the actual Linux home and create its parent mode0700; ADC may stay on Windows. No automatic migration was attempted.")
    executable = str(profile.get("executable") or "colab")
    if any(character in executable for character in ("\x00", "\n", "\r")) or PurePosixPath(executable).name != "colab":
        raise ValueError("Configure only the official colab executable, not an interpreter or shell")
    if executable != "colab" and not PurePosixPath(executable).is_absolute():
        raise ValueError("Colab executable must be a basename or an absolute Linux path")
    if profile.get("network_route_spec"):
        if not PurePosixPath(executable).is_absolute() or PurePosixPath(executable).parent.name != "bin":
            raise ValueError("A routed Colab profile needs the explicit official venv/bin/colab path")
        if not re.fullmatch(r"[0-9a-f]{64}", str(profile.get("network_route_sha256") or "")):
            raise ValueError("Colab network route must have its frozen content hash")


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(("GOOGLE_", "GCLOUD_", "CLOUDSDK_")) or key == "WSLENV":
            env.pop(key, None)
    # This only affects the child; HOME, the global default and keyring are untouched.
    env["PYTHONUNBUFFERED"] = "1"
    env["NO_COLOR"] = "1"
    return env


def _profile_process(profile: dict, command: list[str], authentication: bool,
                     additional_env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    env = _base_env()
    assignments = {"CLOUDSDK_CONFIG": target_path(profile, str(colab_accounts.home_dir() / "profiles" / profile["id"] / "cloudsdk")),
                   "PYTHONUNBUFFERED": "1", "NO_COLOR": "1"}
    if authentication:
        assignments["GOOGLE_APPLICATION_CREDENTIALS"] = target_path(profile, profile["credential_file"])
    assignments.update(additional_env or {})
    if profile["transport"] == "wsl":
        return ["wsl.exe" if is_windows() else "wsl", "--distribution", profile["distribution"], "--exec",
                "/usr/bin/env", *[key + "=" + value for key, value in assignments.items()], *command], env
    env.update(assignments)
    return command, env


def build_process(profile: dict, argv: list[str], *, authentication: bool = True,
                  additional_env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    _validate_profile(profile)
    if argv and argv[0] == "gcloud" and not authentication:
        command = list(argv)
    else:
        command = [str(profile.get("executable") or "colab")]
        if authentication:
            command += ["--auth", "adc", "--config", target_path(profile, profile["config_path"])]
        command += list(argv)
        if profile.get("network_route_spec"):
            import colab_network
            colab_network.load_spec(profile["network_route_spec"], profile["network_route_sha256"])
            executable = str(profile["executable"])
            command = [str(PurePosixPath(executable).with_name("python")), "-B",
                target_path(profile, str(Path(__file__).with_name("colab_network.py"))),
                "--route-spec", target_path(profile, profile["network_route_spec"]),
                "--expected-route-sha256", profile["network_route_sha256"],
                "--official-cli", executable, "--", *command[1:]]
    return _profile_process(profile, command, authentication, additional_env)


def _validate_argv(profile: dict, argv: list[str], stdin: str | None) -> list[str]:
    if not isinstance(argv, list) or not argv or any(not isinstance(value, str) or "\x00" in value for value in argv):
        raise ValueError("Colab CLI arguments must be a nonempty argv list")
    command = argv[0]
    specs = {
        "whoami": {}, "version": {}, "sessions": {}, "usage": {},
        "new": {"-s": 1, "--session": 1, "--gpu": 1, "--tpu": 1, "--high-mem": 0},
        "status": {"-s": 1, "--session": 1}, "stop": {"-s": 1, "--session": 1},
        "exec": {"-s": 1, "--session": 1, "-f": 1, "--file": 1, "--timeout": 1, "--env": 1},
        "log": {"-s": 1, "--session": 1, "-n": 1, "--lines": 1, "-t": 1, "--type": 1, "-o": 1, "--output": 1},
        "upload": {"-s": 1, "--session": 1}, "download": {"-s": 1, "--session": 1},
    }
    if command not in specs:
        raise ValueError("Unsupported Colab command; no fallback or implicit runtime is allowed")
    result = [command]
    positionals: list[int] = []
    values: dict[str, str] = {}
    index = 1
    while index < len(argv):
        value = argv[index]
        if value.startswith("-"):
            if value not in specs[command]:
                raise ValueError("Unsupported Colab option; no accelerator/config/auth fallback is allowed")
            count = specs[command][value]
            if index + count >= len(argv):
                raise ValueError("Colab option value missing")
            result.append(value)
            if count:
                parameter = argv[index + 1]
                if value != "--env" and (not parameter or parameter.startswith("-")):
                    raise ValueError("Invalid Colab option value")
                if value in values and value != "--env":
                    raise ValueError("Duplicate Colab option")
                values[value] = parameter
                if value in ("-f", "--file", "-o", "--output"):
                    parameter = target_path(profile, parameter)
                result.append(parameter)
            index += 1 + count
        else:
            positionals.append(len(result))
            result.append(value)
            index += 1
    expected = 2 if command in ("upload", "download") else 0
    if len(positionals) != expected:
        raise ValueError("Unexpected Colab positional arguments")
    if command in ("new", "status", "stop", "exec", "upload", "download", "log"):
        session = values.get("-s") or values.get("--session")
        if not session or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", session):
            raise ValueError("An explicit unambiguous Colab session name is required")
        if "-s" in values and "--session" in values:
            raise ValueError("Duplicate Colab session options")
    if "--gpu" in values and values["--gpu"] not in ("T4", "L4", "G4", "H100", "A100"):
        raise ValueError("Unknown GPU request; CPU substitution is forbidden")
    if "--tpu" in values and values["--tpu"] not in ("v5e1", "v6e1"):
        raise ValueError("Unknown TPU request; CPU substitution is forbidden")
    if "--gpu" in values and "--tpu" in values:
        raise ValueError("GPU and TPU are mutually exclusive")
    if command == "exec":
        if ("-f" in values and "--file" in values) or (stdin is not None and ("-f" in values or "--file" in values)):
            raise ValueError("Choose stdin or one file for remote execution")
        if stdin is None and "-f" not in values and "--file" not in values:
            raise ValueError("Noninteractive Colab exec requires stdin or --file")
        if "--timeout" in values:
            try:
                valid = 0 < float(values["--timeout"]) <= 43200
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("Invalid remote execution timeout")
    elif stdin is not None:
        raise ValueError("Stdin is accepted only for remote Colab exec")
    if "-n" in values or "--lines" in values:
        if not re.fullmatch(r"[1-9][0-9]{0,6}", values.get("-n") or values["--lines"]):
            raise ValueError("Log line limit must be a positive integer")
    if command in ("upload", "download"):
        local_index = positionals[0 if command == "upload" else 1]
        result[local_index] = target_path(profile, result[local_index])
    return result


def _wsl_probe(profile: dict, argv: list[str]) -> bool:
    command = ["wsl.exe" if is_windows() else "wsl", "--distribution", profile["distribution"], "--exec", *argv]
    try:
        result = subprocess.run(command, env=_base_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=10, check=False,
                                creationflags=subprocess.CREATE_NO_WINDOW if is_windows() else 0)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _credential_present(profile: dict) -> bool:
    value = profile.get("credential_file", "")
    if not value:
        return False
    if profile["transport"] == "native" or PureWindowsPath(value).is_absolute():
        return Path(value).is_file()
    return _wsl_probe(profile, ["/usr/bin/test", "-f", target_path(profile, value)])


class _LineRedactor:
    """Never flush an unterminated oversized line (a secret may cross chunks)."""
    def __init__(self, emit: Callable[[str], None], *, whoami: bool = False, wsl_stderr: bool = False):
        self.emit = emit
        self.pending = bytearray()
        self.dropping = False
        self.private_key = False
        self.whoami = whoami
        self.dropped_tail = b""
        self.wsl_prefix = b"" if wsl_stderr else None
        self.wsl_prefix_dropped = False

    def _wsl_startup(self, chunk: bytes, final: bool) -> bytes:
        # wsl.exe can prefix the Linux program's UTF-8 stderr with one native UTF-16LE diagnostic.
        data = self.wsl_prefix + chunk
        prefix = b"w\0s\0l\0:\0"
        if not self.wsl_prefix_dropped and not data.startswith(prefix):
            if prefix.startswith(data) and not final:
                self.wsl_prefix = data
                return b""
            self.wsl_prefix = None
            return data
        end = data.find(b"\n\0")
        while end >= 0 and end % 2:
            end = data.find(b"\n\0", end + 1)
        if end < 0 and not final:
            if len(data) > MAX_LINE_BYTES or self.wsl_prefix_dropped:
                # Keep an aligned suffix for a split UTF-16 newline.
                self.wsl_prefix_dropped = True
                cut = max(0, len(data) - (2 + len(data) % 2))
                self._scan_dropped_markers(data[:cut].decode("utf-16le", errors="replace").encode("utf-8"))
                self.wsl_prefix = data[cut:]
            else:
                self.wsl_prefix = data
            return b""
        boundary = len(data) if end < 0 else end + 2
        self.wsl_prefix = None
        normalized = data[:boundary].decode("utf-16le", errors="replace").encode("utf-8")
        if self.wsl_prefix_dropped or boundary > MAX_LINE_BYTES:
            self._scan_dropped_markers(normalized)
            self.dropped_tail = b""
            normalized = b"[OUTPUT_LINE_REDACTED_LENGTH]\n"
        return normalized + data[boundary:]

    def _scan_dropped_markers(self, body: bytes) -> None:
        # An oversized line can contain a PEM header that _line never sees.
        # Retain only a bounded marker tail, not any key material or whole line.
        scan = self.dropped_tail + body
        for marker in re.finditer(rb"-----(BEGIN|END) [A-Z0-9 ]{0,48}PRIVATE KEY-----", scan):
            self.private_key = marker[1] == b"BEGIN"
        self.dropped_tail = scan[-128:]

    def _line(self, body: bytes) -> None:
        text = body.decode("utf-8", errors="replace")
        if "-----BEGIN " in text and "PRIVATE KEY-----" in text:
            self.private_key = True
            self.emit("[REDACTED_PRIVATE_KEY]\n")
        if self.private_key:
            if "-----END " in text and "PRIVATE KEY-----" in text:
                self.private_key = False
            return
        text = redact(text)
        if self.whoami and not (text.lstrip().startswith(("Email:", "Scopes:", "- https://www.googleapis.com/auth/", "- openid"))):
            return
        self.emit(text)

    def feed(self, chunk: bytes, *, final: bool = False) -> None:
        if self.wsl_prefix is not None:
            chunk = self._wsl_startup(chunk, final)
        for piece in chunk.splitlines(keepends=True):
            ended = piece.endswith(b"\n")
            if not self.dropping:
                if len(self.pending) + len(piece) > MAX_LINE_BYTES:
                    self._scan_dropped_markers(bytes(self.pending) + piece)
                    self.pending.clear()
                    self.dropping = True
                else:
                    self.pending.extend(piece)
            else:
                self._scan_dropped_markers(piece)
            if ended:
                if self.dropping:
                    self.emit("[OUTPUT_LINE_REDACTED_LENGTH]\n")
                else:
                    self._line(bytes(self.pending))
                self.pending.clear()
                self.dropping = False
                self.dropped_tail = b""
        if final:
            if self.dropping:
                self.emit("[OUTPUT_LINE_REDACTED_LENGTH]\n")
            elif self.pending:
                self._line(bytes(self.pending))
            self.pending.clear()
            self.dropping = False
            self.dropped_tail = b""


def run_colab(account: str, argv: list[str], timeout_seconds: int = 60,
              stdin: str | None = None, on_output: Callable[[str], None] | None = None,
              allocation_id: str | None = None) -> dict:
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 43200:
        raise ValueError("Colab CLI timeout must be an integer from 1 to 43200 seconds")
    if stdin is not None and (not isinstance(stdin, str) or len(stdin.encode()) > MAX_STDIN_BYTES):
        raise ValueError("Remote stdin must be text within the fixed 16 MiB bound")
    profile = colab_accounts.resolve(account)
    _validate_profile(profile)
    if allocation_id is not None:
        if not re.fullmatch(r"[0-9a-f]{32}", allocation_id) or not argv or argv[0] not in ("new", "inspect-assignment"):
            raise ValueError("Invalid managed Colab allocation identity or operation")
        arguments = _validate_argv(profile, ["new", *argv[1:]], stdin)
        arguments[0] = argv[0]
    else:
        arguments = _validate_argv(profile, argv, stdin)
    if not _credential_present(profile):
        return {"exit_code": 78, "stdout": "", "stderr": "Colab ADC file is missing or inaccessible; browser login is not CLI authorization"}
    if arguments[0] in ("new", "exec", "upload") and not profile.get("verified_email"):
        return {"exit_code": 78, "stdout": "", "stderr": "Verify this profile with official Colab whoami before cloud mutation"}
    if allocation_id is None:
        command, env = build_process(profile, arguments)
    else:
        helper = target_path(profile, str(Path(__file__).with_name("colab_allocation.py")))
        bootstrap = sys.executable if profile["transport"] == "native" else "python3"
        managed = [bootstrap, "-B", helper, "--official-cli", str(profile.get("executable") or "colab"),
                   arguments[0], target_path(profile, profile["config_path"]), allocation_id, *arguments[1:]]
        if profile.get("network_route_spec"):
            managed.extend(["--route-spec", target_path(profile, profile["network_route_spec"]),
                            "--route-sha256", profile["network_route_sha256"]])
        command, env = _profile_process(profile, managed, True)
    return _run_process(profile, arguments, command, env, timeout_seconds, stdin, on_output)


def stage_input(profile: dict, session: str, local: Path, item: dict, timeout_seconds: int,
                on_output: Callable[[str], None] | None = None) -> dict:
    _validate_profile(profile)
    if not profile.get("verified_email") or not re.fullmatch(r"ka-[0-9a-f]{20}", session):
        raise ValueError("Input transfer requires the verified profile and its owned session")
    helper = target_path(profile, str(Path(__file__).with_name("colab_inputs.py")))
    argv = ["python3", "-B", helper, "--official-cli", str(profile.get("executable") or "colab"),
            target_path(profile, profile["config_path"]), session, target_path(profile, str(local)),
            item["remote"], str(item["bytes"]), item["sha256"]]
    if profile.get("network_route_spec"):
        argv.extend(["--route-spec", target_path(profile, profile["network_route_spec"]),
                     "--route-sha256", profile["network_route_sha256"]])
    command, env = _profile_process(profile, argv, True)
    return _run_process(profile, ["stage-input"], command, env, timeout_seconds, None, on_output)


def _run_process(profile: dict, arguments: list[str], command: list[str], env: dict[str, str],
                 timeout_seconds: int, stdin: str | None, on_output: Callable[[str], None] | None) -> dict:
    if profile["transport"] == "wsl":
        index = command.index("--exec") + 1
        command[index:index] = ["/usr/bin/timeout", "--signal=TERM", "--kill-after=5s", str(timeout_seconds) + "s"]
    options = {"env": env, "stdin": subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
               "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "shell": False}
    if is_windows():
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    try:
        process = subprocess.Popen(command, **options)
    except OSError:
        return {"exit_code": 127, "stdout": "", "stderr": "Official Colab CLI/WSL executable is unavailable; setup is required"}
    outputs = {"stdout": [], "stderr": []}
    lengths = {"stdout": 0, "stderr": 0}
    truncated = {"stdout": False, "stderr": False}
    callback_lock = threading.Lock()
    failures = []

    def emit(channel: str, text: str) -> None:
        remaining = MAX_RETURN_CHARS - lengths[channel]
        if remaining > 0:
            outputs[channel].append(text[:remaining])
            lengths[channel] += len(text[:remaining])
        if len(text) > remaining:
            truncated[channel] = True
        if on_output is not None:
            try:
                with callback_lock:
                    on_output(text)
            except Exception:
                failures.append("OutputCallbackFailed")
                process.kill()

    def read_stream(channel: str) -> None:
        stream = getattr(process, channel)
        redactor = _LineRedactor(lambda text: emit(channel, text),
            whoami=arguments[0] == "whoami" and channel == "stdout",
            wsl_stderr=profile["transport"] == "wsl" and channel == "stderr")
        try:
            while True:
                chunk = stream.read1(4096)
                if not chunk:
                    break
                redactor.feed(chunk)
            redactor.feed(b"", final=True)
        except (OSError, ValueError):
            failures.append("OutputReadFailed")
        finally:
            stream.close()

    readers = [threading.Thread(target=read_stream, args=(channel,), daemon=True) for channel in outputs]
    for reader in readers:
        reader.start()
    writer = None
    if stdin is not None:
        def write_stdin() -> None:
            try:
                process.stdin.write(stdin.encode("utf-8"))
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                process.stdin.close()
        writer = threading.Thread(target=write_stdin, daemon=True)
        writer.start()
    try:
        code = process.wait(timeout=timeout_seconds + (8 if profile["transport"] == "wsl" else 0))
    except subprocess.TimeoutExpired:
        if not is_windows():
            try:
                os.killpg(process.pid, getattr(signal, "SIGKILL", 9))
            except ProcessLookupError:
                pass
        else:
            process.kill()
        process.wait(timeout=5)
        code = 124
    for reader in readers:
        reader.join(timeout=2)
    if writer:
        writer.join(timeout=1)
    if any(reader.is_alive() for reader in readers):
        failures.append("OutputPipeDidNotClose")
    if failures and code == 0:
        code = 70
    result = {channel: "".join(values) + ("\n[OUTPUT_TRUNCATED]\n" if truncated[channel] else "")
              for channel, values in outputs.items()}
    if failures:
        result["stderr"] += "\n" + ",".join(sorted(set(failures)))
    return {"exit_code": code, **result}


def doctor(account: str = "") -> dict:
    try:
        profile = colab_accounts.resolve(account)
        _validate_profile(profile)
    except (colab_accounts.AccountError, ValueError) as error:
        return {"status": "needs_setup", "account": account, "cli_authenticated": False,
                "reason": redact(str(error))}
    executable = str(profile.get("executable") or "colab")
    if profile["transport"] == "wsl":
        present = _wsl_probe(profile, ["/usr/bin/which", executable]) if executable == "colab" else _wsl_probe(profile, ["/usr/bin/test", "-x", executable])
        gcloud = _wsl_probe(profile, ["/usr/bin/which", "gcloud"])
    else:
        present = bool(shutil.which(executable))
        gcloud = bool(shutil.which("gcloud"))
    adc = _credential_present(profile)
    return {"status": "ready_for_identity_check" if present and adc else "needs_setup", "account": profile["name"],
            "transport": profile["transport"], "distribution": profile["distribution"], "cli_installed": present,
            "gcloud_installed": gcloud, "adc_file_exists": adc, "credential_file": profile["credential_file"],
            "verified_email": profile["verified_email"], "cli_authenticated": False,
            "note": "File presence/cached metadata are not authentication proof; use official whoami. No login/runtime was started."}
