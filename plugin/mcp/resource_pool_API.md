# Shared resource-pool adapter contract

`resource_pool.py` is metadata coordination, with no provider calls, credentials,
runtime cancellation, automatic expiry or external-task deletion. Storage is
`$KAGGLE_AGENT_HOME/resource-pool/claims.json`, defaulting to
`~/.kaggle-agent/resource-pool/claims.json`. Every reader/writer uses a bounded
thread lock plus an O_EXCL process lock; successful mutations atomically replace
complete JSON. A crash/stale lock requires inspection, never automatic stealing.
Claims and history remain after explicit release.

Capacity is per `(provider, account_id)`: at most two CPU tasks and two total
tasks. `none` normalizes to `cpu`; `gpu` and `tpu` retain their real category and
consume the total limit. These units count tasks, not physical devices or quota
hours. The provider still must verify actual capacity, visibility and requested
accelerator; admission is not a guarantee that the cloud will allocate a runtime.

Resolve identities before calling. Kaggle uses verified lowercase username,
never a saved alias. Colab uses the saved32hex `profile.id`; its email/alias must
resolve to that same ID in all sessions, including manual registration. An alias
rename cannot create a new pool namespace. Account metadata changes and Colab
admission/registration must use this lock order:

1. Provider accounts transaction, revalidate the profile identity/fingerprint.
2. Resource-pool admission/registration.
3. Release both locks before any network, provider CLI or worker startup.

The pool never acquires a provider lock. Colab `accounts._has_claim` must consult
pool active claims as well as any legacy sentinel, because manual external
registrations need not have a jobs-created sentinel.

## Calls

```python
claim = resource_pool.admit(
    provider="kaggle", account_id="demo_researcher",
    notebook_ref="demo_researcher/owned-notebook", run_id="unique-batch-job-id",
    accelerator="cpu", thread_id=current_chat_id,
)["claim"]

# Persist BEFORE the first request that can allocate, submit or execute work.
resource_pool.update(claim["id"], "submitting", current_chat_id)

# Only after an exact accepted provider identity is known:
resource_pool.update(claim["id"], "running", current_chat_id,
                     run_ref="demo_researcher/owned-notebook/v46")

# Any ambiguous outcome remains occupied indefinitely; never reset to submitting.
resource_pool.update(claim["id"], "unknown", current_chat_id)
```

`admit` returns `status`, `claim`, `usage`, `revision`, and
`remote_action_performed=False`. `claim.id` is the immutable pool identity.
`run_id` cannot be reused even after release. `run_ref` may be filled once, never
changed. A notebook/session with an active or ambiguous claim cannot be admitted
again. Existing real sessions with the same notebook but different exact run
refs can be explicitly registered, without authorizing another submission.

`update(claim_id, state, thread_id, *, run_ref=None, evidence=None,
manual_override=False)` accepts active states only: reserved, submitting,
queued, running, stopping, unknown. It cannot make a terminal claim active or
turn unknown/running/queued back into a fresh submission. Terminal states use
the explicit release operation.

```python
# After an authenticated provider response or explicitly confirmed manual
# observation actually proves the task is terminal:
resource_pool.release(
    claim["id"], "completed", current_chat_id,
    evidence={"confirmed": True, "source": "provider",
              "reference": "metadata/exact-provider-status.json",
              "observed_state": "completed"},
)
```

Final states are completed, failed, cancelled, not_submitted. Evidence requires
`confirmed=True`, source provider/manual/owner, a nonsecret canonical reference
or receipt path, and `observed_state` matching the requested final state. Optional
fields are `sha256` and boolean `remote_request_issued`. The registry records
provided provenance; the adapter must verify it before calling. A local process
exit or timeout is not provider completion evidence.

`not_submitted` is restricted to a nonexternal claim still reserved, source
owner, and `remote_request_issued=False`. This flag refers to resource-mutating
allocation/submission/execution, not read-only whoami/status/quota requests.
Persist `allocation_attempted=False` in the referenced owner receipt. Once a
mutating request may have begun, keep submitting/unknown until provider/manual
terminal observation; never free it as not_submitted.

Manual existing task registration:

```python
resource_pool.register_external(
    provider="kaggle", account_id="demo_researcher",
    notebook_ref="demo_researcher/existing-gpu-task", run_id="external-marker-001",
    run_ref="v7", accelerator="gpu", thread_id=current_chat_id, state="running",
)
```

This records existing reality even if already over capacity. Subsequent
admission is then blocked. It is not an alternate launcher. Unknown external
tasks never expire. Releasing an external claim additionally requires
`confirm_external=True`. Updating/releasing another chat's claim requires
`manual_override=True` and confirmed manual evidence. Neither operation stops
or deletes a cloud task, nor deletes the claim history.

`status(provider="", account_id="", active_only=False)` returns claims, per-ID
usage, limits and `automatic_expiry=False`; a filtered call must supply both
provider and account_id. All methods accept `lock_timeout` (default5seconds,
maximum30). No callback/network is invoked while locked.

`handle(args)` / `manage(args)` is a thin dict adapter with actions admit,
register, update, release, list/status. It deliberately exports no server schema;
the caller owns the native tool's schema and account-alias resolution.

Errors are `ResourcePoolError`, `PoolBusyError`, `CapacityError`, `ConflictError`,
`OwnershipError`. They are refusals, not permission to retry an unknown cloud
submission. Inspect persisted status after an ambiguous API call. Do not force,
silently reuse a claim, infer completion from time, or clear external tasks as a
side effect of listing/launching.

Tests isolate `KAGGLE_AGENT_HOME` in a temporary directory. Six spawned processes
simultaneously contend for one account; exactly two admissions succeed. Tests
also cover cross-chat manual GPU occupancy, TPU total occupancy, overbooking
registration, immutable identities/tombstones, unknown retention, explicit
terminal evidence, external release, corrupt metadata and bounded locks. No
provider, real credential or Relax project is involved.
