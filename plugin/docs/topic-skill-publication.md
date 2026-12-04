# Public skill proposals

This is a separate candidate adapter. Private `topics share` retains its existing private-repository invariant. The public target allowlist currently contains only `Timothy-kira/relax-agent`, an independent community library rather than an official redai-studio/Relax implementation. No public skill has been uploaded by this implementation as acceptance evidence.

Prepare an exact audited, applicable generic skill first. Imported skills must have been locally reviewed and selected. The public native name is the stable managed name shown by `native-status`/`native-export`; arbitrary paths and names are rejected. The repository and branch are explicit, and an authenticated GitHub actor is recorded. Preparation only reads the provider and writes a local immutable proposal with the complete three-file diff.

```text
kaggle-cli topics public-prepare --json '{"reference":"bounded-transport@1","repo":"Timothy-kira/relax-agent","branch":"main","public_name":"relax-topic-bounded-transport","reviewer":"public-reviewer-alias","findings":"Reviewed the complete generic method, privacy, dependencies, conditions and counterexamples; no private source coordinates or logs.","expected_reference":null}'
```

Read and approve the full returned diff before publishing. `expected_reference` is null for a new public skill or the exact public base revision for an update. Existing unmanaged folders, dirty bodies/audits, mismatching source ownership and changed branch heads are rejected. No automatic three-way content merge is attempted. A new proposal is required after a concurrent branch update.

```text
kaggle-cli topics public-publish --authorize-public-publish --json '{"proposal":"exact-64-character-proposal-sha256"}'
kaggle-cli topics public-reconcile --json '{"proposal":"exact-64-character-proposal-sha256"}'
```

The authorization flag is outside JSON. A review note, `{"authorized":true}` or an editable proposal does not authorize a remote write. At publication the adapter rechecks proposal and source hashes, the repository identity/public visibility, the authenticated actor and repository write permission. Changing collaborators, publishing a new repository, pushing code outside `skills/<managed-name>/`, merging a PR and modifying workflow permissions are outside this operation.

Only these files are submitted:

- `SKILL.md`: standard frontmatter, generic method, observed cause, conditions, counterexamples and tested context. It explicitly identifies the implementation as unofficial.
- `relax-source.json`: fixed source/native names, revision and hashes binding the source skill, audit and rendered public files.
- `audit.json`: an explicitly written public reviewer alias and privacy/limitations summary, distinct from the original private audit.

The public renderer omits private source IDs, task/run coordinates, notebook/account identities, raw logs and the original audit text. Evidence hashes remain as witnesses and are explicitly described as insufficient to independently rerun the private experiment. Common credential/path/email and old task-material checks reject familiar accidents, but cannot prove absence of all sensitive material. A human/agent must review the actual diff. Use a new generalized candidate rather than trying to publish an old task package.

The nominal remote transaction is one tree creation with the existing base tree, one commit with a single parent, and one non-force branch-reference update. Author/committer addresses use the authenticated account's GitHub noreply form. Final exact Git blob readback at the new commit establishes success and yields a fixed-version URL. Existing unrelated files remain in the base tree. Publishing again does not repeat writes.

Unknown writes are durable before the request. A lost tree or commit reply never triggers another create request; without a known resulting object the adapter reports manual reconciliation. A lost branch-update reply can succeed through exact head/file readback. If it cannot be confirmed, reconciliation stays read-only. Explicit API rejection and concurrency conflicts are recorded separately from unknown transport outcomes. No background model polling, automatic retry, force update or automatic merge is performed.

The diagnostic candidate preserves separate bounded records for the latest write
observation, a caught publication failure and the most recent failed readback.
They contain a fixed operation/endpoint template, method, observed HTTP status,
allowlisted exception type names and a validated GitHub request ID. No exception
message, response body, complete URL, Authorization header or other response
headers are stored in these records. The underlying three-element API tuple and
its string error field remain compatible. A successful PATCH followed by a failed
GET therefore retains distinct evidence instead of reporting only a generic
request error. Historical failed-read diagnostics can remain after a later
successful reconciliation; `ok`, `phase` and exact fixed-commit readback determine
the current outcome.

If an unknown reference update left a known commit while a read still observes
the exact approved base, reconciliation returns a **read-only recovery candidate**,
not a retry. Its preconditions are explicitly unverified: before a separately
authorized known-commit fast-forward, recheck repository identity/public visibility,
actor write access, that commit's tree/single approved parent/exact reviewed diff,
and the branch head immediately before writing. A third head is a conflict. The
adapter performs no recovery PATCH and never recreates a tree or commit. A failed
or unavailable observation does not prove the original write was never processed.
Old publication proposals and fixed receipts retain their existing renderer and
hashes; new diagnostics do not rewrite either.

The candidate's provider-isolated CPU tests cover actual production rendering/proposal/publication code, CLI authorization, permissions, visibility, exact files, preserved unrelated content, private-coordinate removal, conflict/dirty protection, noreply identity and unknown-write recovery. They are not a live GitHub publication or a real second-user installation. Consult the frozen cloud result before claiming the candidate passed.

The implementation follows GitHub's documented [tree creation](https://docs.github.com/en/rest/git/trees#create-a-tree), [commit creation](https://docs.github.com/en/rest/git/commits#create-a-commit) and [reference updates](https://docs.github.com/en/rest/git/refs#update-a-reference). It does not weaken private archive visibility checks or install public instructions automatically.
