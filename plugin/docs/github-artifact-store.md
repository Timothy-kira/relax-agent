# Private GitHub archive and bounded local cache

`mcp/github_artifact_store.py` stores reviewed plugin artifacts in an explicitly
configured private GitHub repository. The existing skill/task index owns the
returned reference; the archive does not create a second topic index. Credentials,
local workspace mappings and running-task state are not automatically collected.

Small `topic_skill` and `metadata` objects (up to 512 KiB) use immutable,
SHA-addressed Git blobs. `log` and `evidence` objects use release assets even when
small, keeping experiment output out of source history. An archive object is
limited to 512 MiB. This is deliberately below GitHub's platform limits.
The caller should package a run's related evidence into one reviewed artifact.

GitHub's [Contents API](https://docs.github.com/en/rest/repos/contents) has different
behavior above 1 MiB and does not support files above 100 MiB.
[Release assets](https://docs.github.com/en/rest/releases/assets) expose immutable
asset IDs, sizes and SHA-256 digests. The archive also restores and hashes the
actual bytes; a successful POST alone is not proof of a complete backup.

## Setup and invocation

Use the native CLI from the source checkout:

```text
python -B mcp/kaggle_cli.py archive configure --repo owner/private-store --authorize-remote-write --json '{"actor":"owner"}'
python -B mcp/kaggle_cli.py archive status --repo owner/private-store
python -B mcp/kaggle_cli.py archive archive --repo owner/private-store --authorize-remote-write --json @reviewed-upload.json
python -B mcp/kaggle_cli.py archive read --repo owner/private-store --json @reference-request.json
python -B mcp/kaggle_cli.py archive plan --repo owner/private-store
python -B mcp/kaggle_cli.py archive evict --repo owner/private-store --authorize-cache-eviction --json @reviewed-plan.json
```

The module can also be invoked directly. `configure` requires an existing private
repository and verifies the authenticated writer. It does not create repositories,
publish source code, configure credentials or change the GitHub handoff target.
An archive setup is saved under the existing user home, in
`github-archive/<repository-hash>/config.json`. `configured_archives()` discovers
these mappings locally. A single mapping is selected; multiple mappings require
an explicit choice rather than silently changing an active task's repository.

An upload request contains:

```json
{
  "path": "/local/reviewed/SKILL.md",
  "kind": "topic_skill",
  "revision": "cuda-environment@1",
  "source_version": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "content_reviewed": true
}
```

The local file path remains in the local outbox. Returned references contain only
repository identity, kind/revision, exact source SHA, content SHA-256 and size,
plus the immutable Git blob SHA or release asset ID. The original source file is
never deleted. `source_version` must be a full Git or content SHA, not a moving
branch name. Review content before uploading: private repository access is not a
redaction service, and the plugin does not infer that an arbitrary input file is
safe to share. Shared request files cannot grant their own write authorization.

`read` accepts `{"reference": <returned-reference>, "offline": false}`.
`pin` accepts `{"digest": "<sha256>", "pinned": true}` for content an active
task needs. `status`, `configured_archives`, cached offline reads and cache plans
make no provider or model calls. `configure`, archive and a cache miss are explicit
network operations; no scheduled model or cloud-account scan is started.

## Offline and ambiguous writes

The outbox is written before a remote mutation. A configured archive requested
while offline remains pending without losing the original local file. Existing
objects are content-addressed and verified rather than uploaded again. A lost
create/upload reply is not treated as proof of failure: subsequent calls only
read back that exact object/container. If it remains absent or differs, the
operation pauses for explicit reconciliation. There is no force overwrite,
blind POST/PUT retry or last-write-wins update. A race returns a conflict rather
than replacing a different object. This immutable-creation rule is the archive's
CAS boundary; mutable topic metadata retains its existing version/CAS mechanism.

## Cache and cleanup

The payload cache is limited to 64 MiB by default and at most 256 objects, including
partial downloads. Constructor configuration can select a byte budget up to the
512 MiB object limit. Hydration refuses a cache miss that would exceed the budget;
it does not silently grow it or delete unrelated material. Archive verification
streams through a hash sink, so verifying a large uploaded object does not keep
a second local copy.

Only `cache/<sha256>` files can be selected for eviction. Pinned content and
objects with pending/unknown outbox records are excluded. A plan binds the exact
cache index and content hashes. `evict` requires that reviewed plan hash, verifies
every remote object by actual restore/hash before deleting any cache file, and
rejects stale plans, changed files and symlink escapes. An offline or corrupt
remote copy blocks eviction. It never recursively removes directories, task
state, locks, unknown receipts, pending outboxes, original source files or a
project checkout. `target_bytes: 0` selects all eligible cache objects.

Small local configuration, receipt/reference metadata and the outbox remain
persistent for restart safety. This release does not scan or automatically migrate
all historical project directories. Reclaiming a project folder requires its own
reviewed migration scope; the archive's cache plan is not permission to delete it.

## Validation boundaries

Behavior tests isolate only GitHub I/O and cover actual store logic, default JSON
transport, native CLI routing, privacy, offline pending state, write ambiguity,
idempotence, hash verification, bounded caching, pins and safe eviction. Run these
in the authorized cloud CPU suite. A private tiny-canary run additionally verifies
real GitHub Git-blob and release-asset upload, restore, offline read, idempotence
and deletion of its own synthetic cache. It uploads no project code or old task
results. Full cloud regression results and actual host-loading status are recorded
by the parent task; source presence and static parsing are not test passes.
