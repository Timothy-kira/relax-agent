"""Freeze experiment inputs locally and stage them through the owned Colab session."""
from __future__ import annotations

import argparse
import base64
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sys
from urllib.parse import quote


CHUNK_BYTES = 8 * 1024 * 1024
PROGRESS = "COLAB_INPUT_BYTES "


class InputTransferError(ValueError):
    """Safe static error text for local transfer receipts."""

    def __init__(self, message: str, proof: dict | None = None):
        super().__init__(message)
        self.proof = proof or {}


def _local_digest(source: Path, output=None) -> tuple[int, str]:
    count = 0
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            if output is not None:
                output.write(block)
            digest.update(block)
            count += len(block)
    return count, digest.hexdigest()


def plan_inputs(pairs: list) -> list[dict]:
    if not isinstance(pairs, list):
        raise ValueError("inputs must be a list of local/remote path pairs")
    result = []
    destinations = set()
    for pair in pairs:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                or not all(isinstance(value, str) and value for value in pair)):
            raise ValueError("Each input needs a local file and an absolute /content destination")
        local = Path(pair[0]).expanduser().resolve()
        remote = PurePosixPath(pair[1])
        if not local.is_file():
            raise ValueError(f"Input is not a regular file: {local}")
        if (str(remote) != pair[1] or not pair[1].startswith("/content/")
                or ".." in remote.parts or "\\" in pair[1] or not pair[1].isprintable()):
            raise ValueError("Use a canonical absolute /content file path without parent traversal")
        if (remote in destinations or any(parent in destinations for parent in remote.parents)
                or any(remote in previous.parents for previous in destinations)):
            raise ValueError(f"Conflicting Colab input destinations: {remote}")
        destinations.add(remote)
        size, digest = _local_digest(local)
        result.append({"local": str(local), "remote": str(remote), "bytes": size, "sha256": digest})
    return result


def frozen_input(directory: Path, index: int) -> Path:
    return directory / "inputs" / str(index)


def snapshot_inputs(directory: Path, inputs: list[dict]) -> None:
    if inputs:
        (directory / "inputs").mkdir()
    for index, item in enumerate(inputs):
        with frozen_input(directory, index).open("xb") as output:
            actual = _local_digest(Path(item["local"]), output)
        if actual != (item["bytes"], item["sha256"]):
            raise ValueError("Colab input changed during snapshot; prepare a new plan")


def verify_snapshots(directory: Path, inputs: list[dict]) -> None:
    for index, item in enumerate(inputs):
        if _local_digest(frozen_input(directory, index)) != (item["bytes"], item["sha256"]):
            raise ValueError("Frozen Colab input differs from the plan; no allocation was requested")


def _ensure_parents(contents, remote: str) -> None:
    for parent in reversed(PurePosixPath(remote).parents):
        if parent == PurePosixPath("/") or parent == PurePosixPath("/content"):
            continue
        try:
            info = contents._request("GET", str(parent), params={"content": "0"})
        except FileNotFoundError:
            info = contents._request("PUT", str(parent), json_data={"type": "directory"})
        if info.get("type") != "directory":
            raise InputTransferError("A remote input parent is not a directory")


def _upload(contents, local: Path, remote: str, size: int) -> int:
    if size <= CHUNK_BYTES:
        contents.upload(str(local), remote)
        print(f"{PROGRESS}upload {size}", file=sys.stderr, flush=True)
        return 1
    sent = 0
    parts = 0
    with local.open("rb") as stream:
        while block := stream.read(CHUNK_BYTES):
            sent += len(block)
            parts += 1
            contents._request("PUT", remote, json_data={"type": "file", "name": PurePosixPath(remote).name,
                "path": remote, "format": "base64", "content": base64.b64encode(block).decode("ascii"),
                "chunk": -1 if sent == size else parts})
            print(f"{PROGRESS}upload {sent}", file=sys.stderr, flush=True)
    if sent != size:
        raise InputTransferError("Frozen input size changed during upload")
    return parts


def _readback(contents, remote: str, size: int) -> dict:
    import requests

    url = contents.base_url + "/files/" + quote(remote.lstrip("/"), safe="/")
    received = 0
    count = 0
    digest = hashlib.sha256()
    with requests.Session() as client:
        while received < size or count == 0:
            start = received
            end = min(start + CHUNK_BYTES, size)
            headers = {"X-Colab-Runtime-Proxy-Token": contents.token, "Accept-Encoding": "identity"}
            if size:
                headers["Range"] = f"bytes={start}-{end - 1}"
            options = {"params": {"authuser": "0"}, "headers": headers, "stream": True,
                       "allow_redirects": False, "timeout": (12, 55)}
            response = client.get(url, **options)
            if response.status_code in (401, 403, 404):
                response.close()
                options["params"]["colab-runtime-proxy-token"] = contents.token
                response = client.get(url, **options)
            with response:
                response.raise_for_status()
                if response.status_code == 206 and size:
                    if response.headers.get("Content-Range") != f"bytes {start}-{end - 1}/{size}":
                        raise InputTransferError("Remote Content-Range differs from the frozen input")
                elif response.status_code == 200 and start == 0:
                    end = size
                else:
                    raise InputTransferError("Unexpected Colab input readback status")
                for block in response.iter_content(256 * 1024):
                    before = received
                    received += len(block)
                    if received > end:
                        raise InputTransferError("Remote input exceeds the expected byte count")
                    digest.update(block)
                    if received < end and received // CHUNK_BYTES > before // CHUNK_BYTES:
                        print(f"{PROGRESS}readback {received}", file=sys.stderr, flush=True)
                if received != end:
                    raise InputTransferError("Incomplete Colab input readback")
                count += 1
                print(f"{PROGRESS}readback {received}", file=sys.stderr, flush=True)
    return {"bytes": received, "sha256": digest.hexdigest(), "readback_requests": count}


def use_official_modules() -> None:
    # The plugin has its own colab_cli.py. The helper process needs Google's package.
    here = Path(__file__).resolve().parent
    sys.path[:] = [entry for entry in sys.path if Path(entry).resolve() != here]


def _stage(args: argparse.Namespace) -> None:
    scope = nullcontext()
    if args.route_spec:
        import colab_network
        scope = colab_network.installed_route(colab_network.load_spec(args.route_spec, args.route_sha256))
    use_official_modules()
    from colab_cli.auth import AuthProvider
    from colab_cli.common import state
    from colab_cli.contents import ContentsClient
    import requests

    class BoundedContents(ContentsClient):
        # The official client's upload calls _request without socket timeouts.
        # Keep its Contents payload contract and bound every network operation.
        def _request(self, method, path, params=None, json_data=None):
            url = self.base_url + "/api/contents/" + quote(path.strip("/"), safe="/")
            query = {"authuser": "0", "colab-runtime-proxy-token": self.token, **(params or {})}
            with requests.request(method, url, params=query, json=json_data, timeout=(12, 55),
                                  allow_redirects=False) as response:
                if response.status_code == 404:
                    raise FileNotFoundError(path)
                response.raise_for_status()
                if not 200 <= response.status_code < 300:
                    raise InputTransferError("Unexpected Colab Contents response status")
                return response.json()

    state.config_path = args.config
    state.auth_provider = AuthProvider.ADC
    with scope:
        contents = BoundedContents(state.get_session(args.session))
        _ensure_parents(contents, args.remote)
        parts = _upload(contents, args.local, args.remote, args.size)
        proof = _readback(contents, args.remote, args.size)
    if (proof["bytes"], proof["sha256"]) != (args.size, args.sha256):
        raise InputTransferError("Remote input bytes or SHA256 differ from the frozen plan", proof)
    print(json.dumps({**proof, "session": args.session, "remote": args.remote, "upload_parts": parts}))


def _cli_interpreter(executable: str) -> list[str]:
    selected = shutil.which(executable)
    if not selected:
        raise InputTransferError("Official Colab CLI executable unavailable")
    cli = Path(selected).resolve()
    with cli.open("rb") as stream:
        line = stream.readline(4096).decode("utf-8")
    words = shlex.split(line.removeprefix("#!").strip())
    if words and PurePosixPath(words[0]).name == "env":
        words = words[1:]
        if words[:1] == ["-S"]:
            words = words[1:]
    if line.startswith("#!") and words and re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", PurePosixPath(words[0]).name):
        return words
    # pip generates a sh trampoline when a venv's path is too long for a shebang.
    adjacent = cli.with_name("python")
    if words == ["/bin/sh"] and cli.parent.name == "bin" and adjacent.is_file():
        return [str(adjacent)]
    raise InputTransferError("Cannot identify the selected Colab CLI's Python interpreter")


def main() -> int:
    if sys.argv[1:2] == ["--official-cli"]:
        command = _cli_interpreter(sys.argv[2])
        os.execvp(command[0], [*command, "-B", __file__, *sys.argv[3:]])
    parser = argparse.ArgumentParser()
    parser.add_argument("config")
    parser.add_argument("session")
    parser.add_argument("local", type=Path)
    parser.add_argument("remote")
    parser.add_argument("size", type=int)
    parser.add_argument("sha256")
    parser.add_argument("--route-spec")
    parser.add_argument("--route-sha256")
    _stage(parser.parse_args())
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        # HTTP exceptions can include a signed proxy URL. Report only safe diagnostics.
        detail = {"error": type(error).__name__, "http_status": getattr(getattr(error, "response", None), "status_code", None)}
        if isinstance(error, InputTransferError):
            detail["reason"] = str(error)
            if error.proof:
                detail.update(observed_bytes=error.proof["bytes"], observed_sha256=error.proof["sha256"])
        if isinstance(error, ModuleNotFoundError) and re.fullmatch(r"[\w.]+", error.name or ""):
            detail["reason"] = "Missing module in the selected Colab CLI environment: " + error.name
        print(json.dumps(detail))
        sys.exit(1)
