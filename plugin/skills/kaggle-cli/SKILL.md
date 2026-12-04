---
name: kaggle-cli
description: Use when working with Kaggle from this machine - signing in, listing, checking, pushing or downloading notebooks, and searching competitions; or when a Kaggle call fails with 401/403 and the active account or credential source needs identifying. Tools are prefixed kaggle_ (kaggle_auth_status, kaggle_config_view, kaggle_kernels_list, kaggle_kernels_status, kaggle_kernels_push, kaggle_kernels_output, kaggle_kernels_logs, kaggle_competitions_list).
---

# Kaggle Agent

## Task checklists

Use the same local checklist through CLI or the `kaggle_task_checklist` MCP tool.

```text
kaggle-cli task-checklist save <tree> <task-id> requirements.json --expected-revision 0
kaggle-cli task-checklist list <tree>
kaggle-cli task-checklist read <tree> <task-id> --revision 1
kaggle-cli task-checklist read <tree> --declaration <node>
```

The JSON has a `title`, `sources` (each with `id`, `locator` and optional `revision` and
`label`), and `items` (each with `id`, `requirement`, `source`, optional `kind`, `role`
and `applies_to`). Use `role: "constraint"` for working or delivery constraints;
its source must have a revision and its stages must be explicit. Supported stages are
planning, implementation, validation, review and delivery. Omitted role retains the
original requirement meaning; omitted stages on legacy items apply throughout the task.
The locator can be a GitHub URL, any other source URL, or a local document path.
Use `kind: "guidance"` for recommendations. To save revised requirements, pass the
latest revision read as `--expected-revision`. Existing versions remain readable.
The checklist records requirements and constraints; pass and fail findings belong in the
run review. It grants no execution or publication permission and cannot override current
user instructions. See [the task contract reference](../../docs/task-checklists.md) for
the schema, examples and immutable declaration/review pins.

Kaggle is driven through MCP tools, not through a shell. Each tool runs the real Kaggle CLI in a
subprocess, so the behaviour and the output match what a human sees typing the same command.

## Colab

Use `kaggle-cli colab` for Colab. The plugin calls Google's official Colab CLI with the saved ADC
profile. On Windows use `bin/kaggle-cli.cmd`. On macOS/Linux use `python3 bin/kaggle-cli.sh`.
`kaggle-cli colab --help` lists the available commands.

For installation or an explicit upgrade, use the latest stable `google-colab-cli` from PyPI
in the profile's existing Linux, macOS or WSL environment. Use that environment's
`python -m pip install --upgrade google-colab-cli` for a pip installation, or
`uv tool upgrade google-colab-cli` for an existing uv tool. Keep the profile's ADC and session
config paths, then verify its Google identity using `kaggle-cli colab accounts verify NAME`.
Routine plans and launches reuse the installed CLI.

```text
kaggle-cli colab accounts list
kaggle-cli colab accounts auth <profile>
kaggle-cli colab accounts verify <profile>
kaggle-cli colab doctor --account <profile>
kaggle-cli colab plan --account <profile> --script <file> --competition <tree> --declares <node> --accelerator T4
kaggle-cli colab launch --account <profile> --script <file> --competition <tree> --declares <node> --accelerator T4 --run-id <run> --expected-plan-sha256 <hash> --thread-id <chat> --authorization-receipt <receipt>
kaggle-cli colab status <run>
kaggle-cli colab logs <run> --max-characters 12000
kaggle-cli colab stop <run>
```

Use `--input LOCAL /content/path` for each local file the project needs before startup. Plan and
launch bind its destination, byte count and SHA-256. The owner snapshots the file, transfers it
to its allocated session, and reads back every byte before starting the project. Large inputs
use 8 MiB Contents API chunks. Check `input-receipts.json` alongside the run's status file.

Keep the plan options identical at launch. Supply the hash returned by `plan` and a user-authorized
watch receipt bound to the exact run's progress path and current chat. Repeat `--artifact` for
each `/content` file the owner should collect. The shared resource registry, background watcher,
and owned-runtime cleanup still apply. `accounts auth` prints official login instructions for the
user to run. See `accounts add --help` for profile registration and Windows WSL paths.

Pass the same `--log-keyword <literal>` to `plan` and `launch` for each milestone or error to
watch. The owner matches each keyword once, case-insensitively, against the streamed log. A
keyword wakes the chat without stopping the run. The final event retains all matched flags.
Use `kaggle-cli colab review --help` for RSI evidence, audit ownership, verdicts and verification.

## Signing in (once per user)

The plugin stores credentials per user, so this works on any machine for any account.

**The normal path is a tool call, not a terminal.** Ask the user for their access token and
save it directly:

```
kaggle_accounts
  action   = "add"
  name     = <account name>
  token    = <ACCESS_TOKEN>
  username = <optional Kaggle username label>
```

A token is created at <https://www.kaggle.com/settings/account>.

If the user would rather not paste a token into the conversation, the command line writes to
the same store and is offered as an alternative, not as a requirement:

```
kaggle-cli login --as <name> <ACCESS_TOKEN> [kaggle-username]
kaggle-cli whoami           # which account is active, and where the token came from
kaggle-cli logout           # forget the stored token
```

On macOS/Linux the entry point is `python3 bin/kaggle-cli.sh`; on Windows it is
`bin/kaggle-cli.cmd`. Both run the same code, so the commands and output are identical.
`bin/kaggle-cli.sh` is a Python file with a shebang, not a shell script, and it is
committed without the executable bit on purpose: a package that depends on the mode bit
survives only the checkout it was built on. Calling it through the interpreter also means
one line works whether or not the bit was kept.

Credentials are resolved in this order, so an existing setup keeps working:

1. `KAGGLE_API_TOKEN` environment variable
2. this plugin's store, `~/.kaggle-agent/accounts.json` (a store at the previous
   `~/.kaggle-cli/accounts.json` is copied across verbatim on first read, and left in place)
3. `KAGGLE_KEY` environment variable

`KAGGLE_AGENT_HOME` moves the store, so a probe or a second install does not read the real one.

The token lives in one of those places only. It is never written into the plugin package and never
printed by a tool. A token pasted into the conversation is still saved - that is what the user
asked for - but it is also now in the transcript, so say so once and offer rotation as a known
option, not a lecture.

**Requirement:** Python 3 with the CLI installed (`pip install kaggle`), reachable under the name
`python` - that is the name `servers.mcp.json` launches, and a machine that ships `python3` only
has no `python`. The symptom of that is an install that succeeds and then exposes **no tools at
all**; `python --version` is the check, and the fix is a `python` on PATH rather than an edit to
the installed manifest, which the next update overwrites. If that interpreter has no `kaggle`,
the server reports it rather than failing silently.

The host launches the server through the bootstrap in `servers.mcp.json`, which finds this package
under any known plugin root - `~/.minimax/plugins/kaggle-agent` for a local install, or
`~/.minimax/v2/plugin-cache/official/sha256-tree-<hash>` for a Marketplace one - and runs
`mcp/agent_server.py`, which resolves this server from there.

## When no tool answers at all

A skill loads from the package on disk, not from the running server, so this section is readable
even when the server never started - which is exactly when it is needed.

Find out which of the two things is missing before proposing anything. The host prints a startup
error naming the interpreter it tried to run, and that name is the answer.

| What you see | What it means | What to do |
|---|---|---|
| Tool list empty, and the host mentions `python` not found | `servers.mcp.json` launches the server as `python`; this machine only has `python3` | macOS/Linux: `mkdir -p ~/.local/bin && ln -sf "$(command -v python3)" ~/.local/bin/python`, then start a new session. Windows: nothing to do, a normal Python install provides `python`. |
| Server starts, every call returns 127 | The interpreter was found and the Kaggle CLI is not installed for it | `kaggle_sources action="doctor"`; if the CLI is what is missing, ask the user before installing it |
| `kaggle_auth_status` answers | Nothing is wrong | - |

Do not edit the installed `servers.mcp.json` to make the error go away. The next update rewrites
it. The fix that survives is the one on the machine.

`python3 -B mcp/agent_server.py` starts the server by hand and prints whatever the startup error
is, which beats reading it out of a panel.


## Tools

| Tool | Use it for |
|---|---|
| `kaggle_auth_status` | Is Kaggle signed in, from where, as whom. **Start here on any 401/403.** |
| `kaggle_accounts` | Manage accounts: `action` is list / add / use / remove / status. |
| `kaggle_config_view` | The CLI's resolved config: username, auth method, path. |
| `kaggle_quota` | Remaining GPU and TPU hours, and the refresh date. Check before a long run. |
| `kaggle_accelerators` | Which accelerators can be requested, and what the quota allows. |
| `kaggle_kernel_launch` | Push a run with an explicit time limit, accelerator and account. |
| `kaggle_kernel_batch` | Plan or submit private CPU and GPU notebooks across named accounts and inspect each job's version, accelerator and monitor. |
| `kaggle_kernel_verify` | Did it actually get the accelerator it asked for? Run right after a launch. |
| `kaggle_kernel_retire` | Back up, delete and confirm deletion of a kernel that keeps burning quota. |
| `kaggle_kernels_list` | See notebooks. `mine=true` lists only this account's. |
| `kaggle_kernels_status` | Is a run idle / running / complete / error? Ref is `username/slug`. |
| `kaggle_kernels_push` | Create or update a notebook from a folder. **Starts a run.** |
| `kaggle_kernels_output` | Download the output files of a finished run. |
| `kaggle_kernels_logs` | Read one snapshot of a run's logs. Use `username/slug/version` for a specific run. When the saved log is empty, current CLIs use a bounded `--follow` read. |
| `kaggle_competitions_list` | Search competitions. |
| `kaggle_competitions_forums` | Read a competition's discussion topics and messages. |
| `kaggle_competitions_leaderboard` | Read a competition's leaderboard. |

The team relay commands (`relax-agent team handoff-status`, `relax-agent team handoff-write`, `relax-agent team handoff-read`, `relax-agent team handoff-sync`,
`github_auth`) are documented in the `team-collaboration` and `github-auth` skills.

## Adding an account from inside the conversation

`kaggle_accounts` with `action: "add"` takes a name and a token directly, so signing in
never requires leaving the conversation:

```
kaggle_accounts action="add" name="work" token="<ACCESS_TOKEN>" username="<kaggle username>"
```

Offer the terminal form as an alternative, not as a correction:

```
kaggle-cli login --as <name> <ACCESS_TOKEN> [username]
```

Both reach the same store. The choice is the user's: past it in the conversation and it
stays in the transcript, or run it in a terminal and it does not. If a token does arrive in
chat, save it - that is what was asked for - and mention once that it is now in the
transcript, so rotating it later is a known option rather than a surprise.

## The normal loop

1. `kaggle_auth_status` — signed in and as whom.
2. `kaggle_kernels_status` — is it running, or did it already finish?
3. Running → wait, then ask again. Do not push a new version while a run is live.
4. Complete → `kaggle_kernels_output` into a local folder, then read the result files.
5. Error → `kaggle_kernels_logs`, read the traceback, fix, push again.

## Pushing a notebook

The folder must contain **both** `notebook.ipynb` and `kernel-metadata.json`:

```
build/api/
  notebook.ipynb
  kernel-metadata.json     <- holds "id": "username/slug", gpu/internet flags
```

The `id` in `kernel-metadata.json` decides which notebook is written. Its owner must match the
explicit `account`, or the active account when no account was named. The folder is uploaded as-is,
so stage any code the notebook needs into it before pushing.

## Canceling a public Kaggle notebook run without a browser

A public notebook's run ID can be resolved from the terminal. Cancellation still
requires the notebook owner or another account authorized to stop that run.

1. Verify the exact owner, slug, notebook ID, and version with the public API.
   Open an HTTP session on Kaggle, retain its `XSRF-TOKEN` cookie, and send
   `X-XSRF-TOKEN` on the request to
   `https://www.kaggle.com/api/i/kernels.KernelsService/ListKernelVersions`.
   Query by `kernelId` and match exactly one `items[].version.versionNumber`.
   Its `run.id` is the `kernel_session_id`. The notebook ID, version number,
   and `scriptVersionId` cannot substitute for it. If lookup fails, stop.
2. For an authorized cancellation, call the official Kaggle Python SDK
   `cancel_kernel_session` with that ID, using the authorized account. Inspect
   the response for `error_message`. The official CLI has no cancel subcommand.
3. Recheck the exact version via `GetKernelSessionStatus`. A successful request
   or `CANCEL_REQUESTED` is pending. Record `CANCEL_ACKNOWLEDGED` before reporting
   that cancellation completed and releasing the resource claim.

Public run ID lookup was verified. Private version lookup with a saved Kaggle
API token returned HTTP 403 even though public API status worked for the same
private notebook. Keep its visibility intact and report the missing run ID.
Never use notebook deletion to cancel a version.

[Official Kaggle API](https://www.kaggle.com/docs/mcp) ·
[Version lookup example](https://github.com/NVIDIA/nvidia-kaggle/blob/main/skills/nvidia-kaggle-skill/scripts/kernels/archive.py)

## Parallel CPU and GPU notebooks across accounts

Declare each experiment separately first. Each job needs its own source folder, owner/slug and
declaration. The batch tool defaults to local-only planning:

```json
{
  "action": "plan",
  "max_parallel": 2,
  "jobs": [
    {"id":"candidate-a","account":"account-a","folder":"/path/a","competition":"example-task","declares":"decl-a","timeout_seconds":1800},
    {"id":"candidate-b","account":"account-b","folder":"/path/b","competition":"example-task","declares":"decl-b","accelerator":"gpu","timeout_seconds":7200}
  ]
}
```

Call `kaggle_kernel_batch` again with those same fields, `action="launch"`, a fresh `batch_id`,
and `expected_plan_sha256` from the plan. Set each notebook to private with explicit
`enable_gpu` and `enable_tpu` booleans. CPU is the default. For a GPU job set
`enable_gpu: true`, `enable_tpu: false` and supply `accelerator: "gpu"` or the exact
Kaggle NVIDIA shape. With `"gpu"` and `machine_shape: "NvidiaL4"` in metadata,
the single-launch path sends `NvidiaL4`. Each job's `timeout_seconds` defaults to 3600
and accepts 1–43200. The plan records the request before launching.
Batch limits are 8 jobs and 4 concurrent submissions. `max_parallel` limits in-flight
submission requests, not running cloud notebooks: all 8 jobs can eventually run concurrently.
Each job retains the existing
declaration, account-owner, duplicate-run and ambiguous-push guards. No active account switch,
force push, automatic retry or formal evaluation rerun is performed.

`action="status", batch_id="..."` reads durable local submission state. `submissions_complete`
means pushes were accepted, not that notebooks passed. `submitting` after a crash or
`needs_inspection` requires inspection of the per-job receipt and remote state with its explicit
account. An existing batch id can never be relaunched. Do not delete receipts or invent a new
batch id to retry an unknown submission.

The tool records `<KAGGLE_AGENT_HOME>/kernel-batches/<batch_id>/status.json` and `events.jsonl`,
including each accepted version's account, accelerator readback, time limit and RSI hook
progress under `monitor_targets`. A provider record showing only `gpu` leaves a named
device unconfirmed. Check the notebook's hardware log for the physical model and count.
The single-launch hook starts an independent log subscription for each accepted job.
Pass `review_thread_id` only when the user authorizes automatic review in that chat.
Long submission calls should be invoked by a background owner script with a bounded lifetime.
Read cloud state with `kaggle_kernels_status ref="owner/slug/version" account="account-a"`; use the same account for logs,
output and `kaggle_kernel_verify`. On different Kaggle machines, compare each candidate against
its own same-notebook baseline rather than ranking raw cross-account timings.

## Notes

- Output is truncated. If a listing looks cut off, narrow it (`mine=true`, a `search` string, or a
  specific `ref`) rather than re-running the same broad query.
- A push that is accepted still has to be started; confirm with `kaggle_kernels_status`.
- `kaggle auth login` in the upstream CLI is browser-based and interactive; this plugin's
  `kaggle-cli.cmd login` (Windows) and `python3 bin/kaggle-cli.sh login` (macOS, Linux)
  are the non-interactive paths for a token.
