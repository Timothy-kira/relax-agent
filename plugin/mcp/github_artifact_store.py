"""Explicit private GitHub archives with immutable references and a bounded cache.

This is a blob transport, not another task or skill index. Callers keep the returned
references in their existing index. Importing or inspecting this module is local-only.
Unknown mutations are reconciled by reads and are never silently sent again.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable
from urllib.parse import quote, urlparse
import urllib.error
import urllib.request

import credentials
import github_sync
from stage_watch import _owner_lock
from team_tasks import canonical_repo, _branch

SCHEMA = "kaggle-agent-archive/v1"
SMALL_BYTES = 512 * 1024
DEFAULT_CACHE_BYTES = 64 * 1024 * 1024
MAX_OBJECT_BYTES = 512 * 1024 * 1024
MAX_CACHE_OBJECTS = 256
RELEASE_TAG = "kaggle-agent-archive-v1"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_REVISION = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}@[1-9][0-9]{0,8}")
KINDS = {"topic_skill", "metadata", "evidence", "log"}


class ArchiveError(ValueError):
    """A rejected archive operation; no remote body or credential is disclosed."""


class ArchiveUnavailable(ArchiveError):
    def __init__(self, status: int):
        super().__init__("Archive GitHub read is unavailable")
        self.status = status


class _VerifiedWriter:
    def __init__(self, expected_size: int, output=None):
        self.expected_size = expected_size
        self.output = output
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, chunk: bytes) -> int:
        self.size += len(chunk)
        if self.size > self.expected_size or self.size > MAX_OBJECT_BYTES:
            raise ArchiveError("Archive content exceeds its immutable reference size")
        self.digest.update(chunk)
        if self.output is not None:
            self.output.write(chunk)
        return len(chunk)


def _hash_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _hash_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_OBJECT_BYTES:
                raise ArchiveError("Object exceeds the configured archive limit")
            digest.update(chunk)
    return digest.hexdigest(), size


def _json_hash(value: Any) -> str:
    return _hash_bytes(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def _save(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".archive-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _load(path: Path, default: Any) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def configured_archives(root: str | Path | None = None) -> dict[str, Any]:
    """Discover saved private mappings locally; do not silently choose among several."""
    home = Path(root) if root is not None else credentials.home_dir()
    mappings = []
    invalid = 0
    limit_reached = False
    for count, path in enumerate((home / "github-archive").glob("*/config.json")):
        if count >= 100:
            limit_reached = True
            break
        try:
            item = _load(path, {})
            repo = canonical_repo(item["repo"])
            if (set(item) != {"schema", "repo", "branch", "actor", "repository_id", "cache_max_bytes"}
                    or item["schema"] != SCHEMA or path.parent.name != _hash_bytes(repo.encode())
                    or type(item["repository_id"]) is not int or not isinstance(item["actor"], str)):
                raise ArchiveError("Invalid local archive mapping")
            _branch(item["branch"])
            mappings.append(item)
        except (KeyError, TypeError, ValueError, OSError):
            invalid += 1
    return {"configured": bool(mappings), "profiles": sorted(mappings, key=lambda row: row["repo"]),
            "selected": mappings[0] if len(mappings) == 1 and not limit_reached else None,
            "needs_setup": len(mappings) != 1 or limit_reached,
            "invalid_profiles": invalid, "limit_reached": limit_reached,
            "provider_calls": 0, "model_calls": 0}


class _PrivateAssetRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlparse(newurl)
        if target.scheme != "https" or target.hostname not in {
                "api.github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}:
            raise ArchiveError("Unexpected archive download redirect")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and target.hostname != urlparse(req.full_url).hostname:
            redirected.remove_header("Authorization")
        return redirected


class GitHubAssetTransfer:
    """Binary-only extension to the existing JSON GitHub transport."""

    @staticmethod
    def _headers() -> dict[str, str]:
        token, _ = github_sync.resolve_token()
        if not token:
            raise ArchiveError("GitHub authentication is unavailable")
        return {"Authorization": "Bearer " + token, "User-Agent": "kaggle-agent-archive",
                "X-GitHub-Api-Version": "2022-11-28"}

    def upload(self, repo: str, release_id: int, path: Path, name: str) -> tuple[Any, str, int]:
        headers = self._headers()
        headers.update({"Accept": "application/vnd.github+json", "Content-Type": "application/octet-stream",
                        "Content-Length": str(path.stat().st_size)})
        url = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={quote(name, safe='')}"
        try:
            with path.open("rb") as stream:
                request = urllib.request.Request(url, data=stream, headers=headers, method="POST")
                with urllib.request.urlopen(request, timeout=60) as response:
                    raw = response.read(256 * 1024 + 1)
                    if len(raw) > 256 * 1024:
                        raise ArchiveError("Unexpected archive upload response size")
                    return json.loads(raw), "", response.getcode()
        except urllib.error.HTTPError as error:
            return None, "HTTPError", error.code
        except (OSError, ValueError) as error:
            # Save may already have happened, including when its reply was malformed.
            return None, type(error).__name__, 0

    def download(self, repo: str, asset_id: int, destination, expected_size: int) -> None:
        self._download(f"/repos/{repo}/releases/assets/{asset_id}", "application/octet-stream",
                       destination, expected_size)

    def download_blob(self, repo: str, blob_sha: str, destination, expected_size: int) -> None:
        self._download(f"/repos/{repo}/git/blobs/{blob_sha}", "application/vnd.github.raw+json",
                       destination, expected_size)

    def _download(self, path: str, accept: str, destination, expected_size: int) -> None:
        headers = self._headers()
        headers["Accept"] = accept
        request = urllib.request.Request("https://api.github.com" + path, headers=headers)
        opener = urllib.request.build_opener(_PrivateAssetRedirect())
        total = 0
        try:
            with opener.open(request, timeout=60) as response:
                if response.getcode() != 200:
                    raise ArchiveError("Archive asset was not returned")
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    if total > expected_size or total > MAX_OBJECT_BYTES:
                        raise ArchiveError("Archive download exceeds its immutable reference size")
                    destination.write(chunk)
        except (OSError, urllib.error.URLError) as error:
            raise ArchiveError("Archive download failed: " + type(error).__name__) from None
        if total != expected_size:
            raise ArchiveError("Archive download is incomplete")


class GitHubArchive:
    def __init__(self, repo: str, branch: str = "main", root: str | Path | None = None,
                 *, api: Callable | None = None, transfer: Any = None,
                 cache_max_bytes: int = DEFAULT_CACHE_BYTES):
        if type(cache_max_bytes) is not int or not 1 <= cache_max_bytes <= MAX_OBJECT_BYTES:
            raise ArchiveError("cache_max_bytes must be between 1 and the archive limit")
        self.repo = canonical_repo(repo)
        self.branch = _branch(branch)
        home = Path(root) if root is not None else credentials.home_dir()
        self.directory = home / "github-archive" / _hash_bytes(self.repo.encode())
        self.cache = self.directory / "cache"
        self.api = api or github_sync.api
        self.transfer = transfer or GitHubAssetTransfer()
        self.cache_max_bytes = cache_max_bytes

    def _lock(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        return _owner_lock(self.directory)

    def _private(self, *, write: bool = False) -> dict[str, Any]:
        config = _load(self.directory / "config.json", {})
        if not config:
            raise ArchiveError("Configure the explicit private repository first")
        if config["branch"] != self.branch:
            raise ArchiveError("Archive branch differs from its explicit saved mapping")
        data, error, status = self.api("GET", f"/repos/{self.repo}")
        if status != 200:
            raise ArchiveUnavailable(status)
        if (not isinstance(data, dict) or data.get("private") is not True
                or data.get("id") != config["repository_id"]
                or data.get("full_name", "").lower() != self.repo):
            raise ArchiveError("Archive repository identity or privacy changed")
        if write:
            identity, error, status = self.api("GET", "/user")
            if status != 200:
                raise ArchiveUnavailable(status)
            if not isinstance(identity, dict) or identity.get("login", "").lower() != config["actor"]:
                raise ArchiveError("Authenticated archive writer differs from the configured identity")
        return config

    def configure(self, *, actor: str, authorized: bool = False) -> dict[str, Any]:
        if authorized is not True:
            raise ArchiveError("Private archive configuration requires explicit remote-storage authorization")
        data, error, status = self.api("GET", f"/repos/{self.repo}")
        identity, error, identity_status = self.api("GET", "/user")
        if (status != 200 or not isinstance(data, dict) or data.get("private") is not True
                or data.get("full_name", "").lower() != self.repo or type(data.get("id")) is not int):
            raise ArchiveError("The target must be an existing private GitHub repository")
        if (identity_status != 200 or not isinstance(identity, dict)
                or identity.get("login", "").lower() != actor.lower()):
            raise ArchiveError("Archive actor must match the authenticated GitHub identity")
        config = {"schema": SCHEMA, "repo": self.repo, "branch": self.branch, "actor": actor.lower(),
                  "repository_id": data["id"], "cache_max_bytes": self.cache_max_bytes}
        with self._lock():
            path = self.directory / "config.json"
            previous = _load(path, None)
            if previous is not None and previous != config:
                raise ArchiveError("Archive configuration differs; review the saved mapping before changing it")
            _save(path, config)
        return config

    def _object_path(self, digest: str) -> str:
        return f"objects/sha256/{digest[:2]}/{digest}.blob"

    def _release(self, record: dict[str, Any], state_path: Path, *, create: bool) -> dict[str, Any] | None:
        release, error, status = self.api("GET", f"/repos/{self.repo}/releases/tags/{RELEASE_TAG}")
        if status == 200:
            if (not isinstance(release, dict) or type(release.get("id")) is not int
                    or release.get("tag_name") != RELEASE_TAG):
                raise ArchiveError("Archive release identity is invalid")
            return release
        if status != 404:
            return None
        if not create or record["phase"] == "container_write_unknown":
            return None
        record["phase"] = "container_write_unknown"
        _save(state_path, record)
        release, error, status = self.api("POST", f"/repos/{self.repo}/releases", body={
            "tag_name": RELEASE_TAG, "target_commitish": self.branch,
            "name": "Kaggle Agent private archive", "body": "Content-addressed plugin artifacts.",
            "draft": False, "prerelease": False})
        if status == 201 and isinstance(release, dict) and type(release.get("id")) is int:
            record["phase"] = "prepared"
            _save(state_path, record)
            return release
        return None

    def _asset(self, release_id: int, digest: str) -> dict[str, Any] | None:
        found = []
        for page in range(1, 11):
            rows, error, status = self.api("GET", f"/repos/{self.repo}/releases/{release_id}/assets?per_page=100&page={page}")
            if status != 200 or not isinstance(rows, list):
                raise ArchiveError("Archive asset listing is unavailable")
            if any(not isinstance(item, dict) for item in rows):
                raise ArchiveError("Archive asset listing is malformed")
            found.extend(item for item in rows if item.get("name") == digest + ".bin")
            if len(rows) < 100:
                break
        else:
            raise ArchiveError("Archive asset listing requires explicit reconciliation")
        if len(found) > 1:
            raise ArchiveError("Duplicate archive asset identity")
        return found[0] if found else None

    def _reference(self, base: dict[str, Any], remote: dict[str, Any], storage: str) -> dict[str, Any]:
        if not isinstance(remote, dict):
            raise ArchiveError("Archive object metadata is malformed")
        ref = {key: base[key] for key in ("schema", "repo", "repository_id", "kind", "revision",
                                          "source_version", "sha256", "bytes")}
        if storage == "git":
            if not re.fullmatch(r"[0-9a-f]{40}", remote.get("sha", "")):
                raise ArchiveError("Archive Git blob identity is unavailable")
            ref.update(storage="git", blob_sha=remote["sha"], path=self._object_path(base["sha256"]))
        else:
            if (type(remote.get("id")) is not int or remote.get("state") != "uploaded"
                    or remote.get("name") != base["sha256"] + ".bin" or remote.get("size") != base["bytes"]
                    or remote.get("digest") not in (None, "sha256:" + base["sha256"])):
                raise ArchiveError("Archive release asset identity, size or digest differs")
            ref.update(storage="release", asset_id=remote["id"], asset_name=remote["name"])
        return ref

    def archive_file(self, path: str | Path, *, kind: str, revision: str, source_version: str,
                     authorized: bool = False, content_reviewed: bool = False) -> dict[str, Any]:
        if authorized is not True or content_reviewed is not True:
            raise ArchiveError("Archive writes require explicit authorization and reviewed content")
        if kind not in KINDS or not _REVISION.fullmatch(revision) or not _VERSION.fullmatch(source_version):
            raise ArchiveError("Archive kind, immutable revision or source version is invalid")
        requested = Path(path)
        if requested.is_symlink():
            raise ArchiveError("Archive source must not be a symbolic link")
        source = requested.resolve(strict=True)
        if not source.is_file():
            raise ArchiveError("Archive source must be a regular reviewed file")
        digest, size = _hash_file(source)
        identity = {"kind": kind, "revision": revision, "source_version": source_version, "sha256": digest}
        state_path = self.directory / "outbox" / (_json_hash(identity) + ".json")
        with self._lock():
            config = _load(self.directory / "config.json", {})
            if not config:
                raise ArchiveError("Configure the explicit private repository first")
            record = _load(state_path, {"schema": SCHEMA, "repo": self.repo,
                "repository_id": config["repository_id"], **identity, "bytes": size,
                "phase": "prepared", "source_path": str(source)})
            if record["phase"] == "verified":
                return {"ok": True, "reference": record["reference"], "already_archived": True}
            unknown = record["phase"] in {"object_write_unknown", "container_write_unknown"}
            _save(state_path, record)
            try:
                self._private(write=True)
            except ArchiveUnavailable as error:
                return {"ok": False, "phase": record["phase"], "pending_archive": True,
                        "needs_online": error.status == 0, "status": error.status,
                        "mutation_replayed": False}
            storage = "git" if kind in {"metadata", "topic_skill"} and size <= SMALL_BYTES else "release"
            if storage == "git":
                remote, error, status = self.api("GET", f"/repos/{self.repo}/contents/{self._object_path(digest)}?ref={quote(self.branch, safe='')}")
                if status == 404 and not unknown:
                    raw = source.read_bytes()
                    if _hash_bytes(raw) != digest or len(raw) != size:
                        raise ArchiveError("Reviewed archive source changed before upload")
                    record["phase"] = "object_write_unknown"
                    _save(state_path, record)
                    remote, error, status = self.api("PUT", f"/repos/{self.repo}/contents/{self._object_path(digest)}", body={
                        "message": "Archive immutable plugin content " + digest[:12], "branch": self.branch,
                        "content": base64.b64encode(raw).decode()})
                    remote = remote.get("content", {}) if isinstance(remote, dict) else {}
                if status not in {200, 201}:
                    return {"ok": False, "phase": record["phase"], "needs_reconciliation": True,
                            "status": status, "needs_online": status == 0, "mutation_replayed": False}
            else:
                release = self._release(record, state_path, create=not unknown)
                if release is None:
                    return {"ok": False, "phase": record["phase"], "needs_reconciliation": True,
                            "mutation_replayed": False}
                remote = self._asset(release["id"], digest)
                if remote is None:
                    if record["phase"] == "object_write_unknown":
                        return {"ok": False, "phase": "object_write_unknown", "needs_reconciliation": True,
                                "mutation_replayed": False}
                    record["phase"] = "object_write_unknown"
                    _save(state_path, record)
                    remote, error, status = self.transfer.upload(self.repo, release["id"], source, digest + ".bin")
                    if status != 201:
                        return {"ok": False, "phase": record["phase"], "needs_reconciliation": True,
                                "status": status, "mutation_replayed": False}
            ref = self._reference(record, remote, storage)
            self._restore_verified(ref, retain=False)
            record.update(phase="verified", reference=ref, verified_restore_at=time.time())
            # Only this private local outbox holds the original local path.
            _save(state_path, record)
            return {"ok": True, "reference": ref, "restoration_verified": True, "source_deleted": False}

    def _validate_reference(self, ref: dict[str, Any]) -> None:
        if not isinstance(ref, dict):
            raise ArchiveError("Archive reference must be an object")
        fields = {"schema", "repo", "repository_id", "kind", "revision", "source_version", "sha256", "bytes", "storage"}
        fields |= {"blob_sha", "path"} if ref.get("storage") == "git" else {"asset_id", "asset_name"}
        config = _load(self.directory / "config.json", {})
        if (set(ref) != fields or ref.get("schema") != SCHEMA or ref.get("repo") != self.repo
                or ref.get("repository_id") != config.get("repository_id")
                or not _DIGEST.fullmatch(str(ref.get("sha256", "")))
                or type(ref.get("bytes")) is not int or not 0 <= ref["bytes"] <= MAX_OBJECT_BYTES
                or ref.get("kind") not in KINDS or not _REVISION.fullmatch(str(ref.get("revision", "")))
                or not _VERSION.fullmatch(str(ref.get("source_version", "")))):
            raise ArchiveError("Archive reference schema or repository identity is invalid")
        if ref["storage"] == "git":
            if (not re.fullmatch(r"[0-9a-f]{40}", str(ref["blob_sha"]))
                    or ref["path"] != self._object_path(ref["sha256"]) or ref["bytes"] > SMALL_BYTES):
                raise ArchiveError("Archive Git reference is invalid")
        elif (ref["storage"] != "release" or type(ref["asset_id"]) is not int or ref["asset_id"] <= 0
              or ref["asset_name"] != ref["sha256"] + ".bin"):
            raise ArchiveError("Archive asset reference is invalid")

    def _restore_verified(self, ref: dict[str, Any], *, retain: bool) -> Path | None:
        self._validate_reference(ref)
        if self.cache.is_symlink():
            raise ArchiveError("Archive cache directory must not be a symbolic link")
        self.cache.mkdir(exist_ok=True)
        if self.cache.resolve().parent != self.directory.resolve():
            raise ArchiveError("Archive cache differs from its owned directory")
        destination = None
        stream = None
        if retain:
            descriptor, temporary = tempfile.mkstemp(prefix=".restore-", dir=self.cache)
            stream = os.fdopen(descriptor, "wb")
            destination = Path(temporary)
        writer = _VerifiedWriter(ref["bytes"], stream)
        try:
            if ref["storage"] == "git":
                self.transfer.download_blob(self.repo, ref["blob_sha"], writer, ref["bytes"])
            else:
                self.transfer.download(self.repo, ref["asset_id"], writer, ref["bytes"])
            if stream is not None:
                stream.close()
            digest, size = writer.digest.hexdigest(), writer.size
            if digest != ref["sha256"] or size != ref["bytes"]:
                raise ArchiveError("Restored archive content hash or size differs")
            if retain:
                path = self.cache / digest
                if path.is_symlink():
                    raise ArchiveError("Archive cache path must not be a symbolic link")
                os.replace(destination, path)
                return path
            return None
        finally:
            if stream is not None:
                stream.close()
            if destination is not None:
                destination.unlink(missing_ok=True)

    def hydrate(self, reference: dict[str, Any], *, offline: bool = False) -> dict[str, Any]:
        with self._lock():
            self._validate_reference(reference)
            if self.cache.is_symlink():
                raise ArchiveError("Archive cache directory must not be a symbolic link")
            index_path = self.directory / "cache-index.json"
            index = _load(index_path, {})
            digest = reference["sha256"]
            path = self.cache / digest
            if path.is_symlink():
                raise ArchiveError("Archive cache path must not be a symbolic link")
            if path.exists():
                if _hash_file(path) != (digest, reference["bytes"]):
                    raise ArchiveError("Cached archive content is corrupt; reconcile explicitly")
            else:
                if offline:
                    return {"ok": False, "phase": "offline_cache_miss", "provider_calls": 0}
                config = self._private()
                cap = config["cache_max_bytes"]
                files = [item for item in self.cache.glob("*") if item.is_file()] if self.cache.exists() else []
                used = sum(item.stat().st_size for item in files)
                if used + reference["bytes"] > cap or len(files) >= MAX_CACHE_OBJECTS:
                    return {"ok": False, "phase": "cache_full", "cache_bytes": used,
                            "max_bytes": cap, "max_objects": MAX_CACHE_OBJECTS, "needs_eviction_plan": True}
                self._restore_verified(reference, retain=True)
            index[digest] = {"reference": reference, "bytes": reference["bytes"],
                             "last_access": time.time(), "restoration_verified": True,
                             "pinned": index.get(digest, {}).get("pinned", False)}
            _save(index_path, index)
            return {"ok": True, "cache_path": str(path), "sha256": digest,
                    "offline": offline, "provider_calls": 0 if offline else None}

    def pin(self, digest: str, *, pinned: bool = True) -> None:
        if not _DIGEST.fullmatch(digest) or type(pinned) is not bool:
            raise ArchiveError("Invalid cache pin")
        with self._lock():
            path = self.directory / "cache-index.json"
            index = _load(path, {})
            if digest not in index:
                raise ArchiveError("Only indexed cache content can be pinned")
            index[digest]["pinned"] = pinned
            _save(path, index)

    def eviction_plan(self, *, target_bytes: int = 0) -> dict[str, Any]:
        if type(target_bytes) is not int or target_bytes < 0:
            raise ArchiveError("Eviction target must be a nonnegative byte count")
        with self._lock():
            index = _load(self.directory / "cache-index.json", {})
            if self.cache.is_symlink():
                raise ArchiveError("Archive cache directory must not be a symbolic link")
            pending = {_load(p, {}).get("sha256") for p in (self.directory / "outbox").glob("*.json")
                       if _load(p, {}).get("phase") != "verified"}
            total = sum(p.stat().st_size for p in self.cache.glob("*") if p.is_file()) if self.cache.exists() else 0
            selected = []
            for digest, item in sorted(index.items(), key=lambda entry: entry[1]["last_access"]):
                path = self.cache / digest
                if target_bytes > 0 and total <= target_bytes:
                    break
                if (not _DIGEST.fullmatch(digest) or item.get("pinned") or digest in pending
                        or not item.get("restoration_verified") or not path.is_file() or path.is_symlink()):
                    continue
                if path.resolve().parent != self.cache.resolve() or _hash_file(path) != (digest, item["bytes"]):
                    raise ArchiveError("Cache entry differs from the owned verified content")
                selected.append({"sha256": digest, "bytes": item["bytes"]})
                total -= item["bytes"]
            plan = {"schema": SCHEMA, "repo": self.repo, "cache_index_sha256": _json_hash(index),
                    "target_bytes": target_bytes, "remaining_bytes": total, "files": selected}
            digest = _json_hash(plan)
            _save(self.directory / "eviction-plan.json", {"sha256": digest, "plan": plan})
            return {"plan_sha256": digest, **plan, "source_files_deleted": False}

    def evict(self, plan_sha256: str, *, authorized: bool = False) -> dict[str, Any]:
        if authorized is not True:
            raise ArchiveError("Cache deletion requires an explicit reviewed eviction plan")
        with self._lock():
            saved = _load(self.directory / "eviction-plan.json", {})
            plan = saved.get("plan", {})
            index_path = self.directory / "cache-index.json"
            index = _load(index_path, {})
            if (saved.get("sha256") != plan_sha256 or _json_hash(plan) != plan_sha256
                    or plan.get("cache_index_sha256") != _json_hash(index)):
                raise ArchiveError("Eviction plan is stale or differs from the reviewed plan")
            self._private()
            if self.cache.is_symlink():
                raise ArchiveError("Archive cache directory must not be a symbolic link")
            pending = {_load(p, {}).get("sha256") for p in (self.directory / "outbox").glob("*.json")
                       if _load(p, {}).get("phase") != "verified"}
            # Verify every deletion before deleting any cache file.
            for item in plan["files"]:
                digest = item["sha256"]
                entry = index.get(digest, {})
                path = self.cache / digest
                if (not _DIGEST.fullmatch(digest) or digest in pending or entry.get("pinned")
                        or path.is_symlink() or path.resolve().parent != self.cache.resolve()
                        or _hash_file(path) != (digest, item["bytes"])):
                    raise ArchiveError("Eviction target is no longer eligible")
                self._restore_verified(entry["reference"], retain=False)
            deleted = []
            for item in plan["files"]:
                digest = item["sha256"]
                (self.cache / digest).unlink()
                del index[digest]
                deleted.append(digest)
            _save(index_path, index)
            return {"ok": True, "deleted_cache_objects": deleted,
                    "deleted_bytes": sum(item["bytes"] for item in plan["files"]), "source_files_deleted": False}

    def status(self) -> dict[str, Any]:
        config = _load(self.directory / "config.json", None)
        states = [_load(path, {}) for path in (self.directory / "outbox").glob("*.json")]
        return {"configured": config is not None, "config": config,
                "cache_bytes": sum(p.stat().st_size for p in self.cache.glob("*") if p.is_file()) if self.cache.exists() else 0,
                "pending_archives": sum(row.get("phase") != "verified" for row in states),
                "provider_calls": 0, "model_calls": 0}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("configure", "archive", "read", "status", "pin", "plan", "evict"))
    parser.add_argument("--repo", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--root")
    parser.add_argument("--json", help="JSON object or @UTF-8 file")
    parser.add_argument("--authorize-remote-write", action="store_true")
    parser.add_argument("--authorize-cache-eviction", action="store_true")
    options = parser.parse_args(argv)
    try:
        if options.json and options.json.startswith("@"):
            with Path(options.json[1:]).open("rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
        else:
            raw = (options.json or "{}").encode()
        if len(raw) > 1024 * 1024:
            raise ArchiveError("Archive request exceeds its bounded size")
        payload = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(payload, dict):
            raise ArchiveError("Archive request must be a JSON object")
        if "authorized" in payload:
            raise ArchiveError("An input file cannot grant its own write permission")
        store = GitHubArchive(options.repo, options.branch, options.root)
        actions = {"configure": lambda: store.configure(**payload, authorized=options.authorize_remote_write),
                   "archive": lambda: store.archive_file(**payload, authorized=options.authorize_remote_write),
                   "read": lambda: store.hydrate(**payload), "status": lambda: store.status(),
                   "pin": lambda: store.pin(**payload) or {"ok": True},
                   "plan": lambda: store.eviction_plan(**payload),
                   "evict": lambda: store.evict(**payload, authorized=options.authorize_cache_eviction)}
        result = actions[options.action]()
    except (OSError, ValueError, TypeError, KeyError) as error:
        result = {"ok": False, "error_type": type(error).__name__, "error": str(error)}
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result.get("ok") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
