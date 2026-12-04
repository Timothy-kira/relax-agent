# Independent review brief: public skill publication candidate

Review `mcp/topic_skill_publication.py`, the `public-*` routing in `mcp/topic_skills.py`, and `tests/test_topic_skill_publication.py`. The implementation author prepared the tests and this brief; neither is an independent review. No live public push was performed. Review outcomes and cloud results must be recorded separately against the frozen file hashes.

## Transaction and concurrency

- The proposal records the exact allowlisted public repository ID, authenticated actor, explicit branch/native name, base commit/tree, reviewed skill source/audit hashes, three public files and their reviewable diff. Its canonical SHA256 identifies immutable local bytes.
- Publication rechecks the actor/repository/public visibility/write permission, actual branch head and base commit's tree. It reconstructs public files from the exact audited local source. Prepared source selection/deprecation is checked before a new write; a historical verified receipt remains readable after source deprecation.
- A single tree is based on the approved base tree; a single-parent commit uses the approved base commit. Before changing a reference, the created commit is read back to verify both tree and its only parent.
- GitHub's `force:false` reference update **is not an atomic compare(expectedHEAD)**. The initial head read detects changes before object creation. If another writer advances from the same base before our reference update, the new sibling commit is not a descendant of that writer's head, so GitHub rejects the non-fast-forward update. A branch rewind to an ancestor may still permit a fast-forward; this is not claimed to be a strict reference CAS or a global branch lock. Review whether the documented concurrency scope is sufficient for the target branch policy.
- Readback checks all three exact files at the resulting commit, including Git blob witnesses. A fixed-version URL identifies the result; current branch divergence is reported separately. No force update or PR merge occurs.

## Authorization and target binding

- Public publication is CLI-only behind `--authorize-public-publish`. JSON flags and reviewer text do not provide authorization. The immutable proposal identifies the exact target; `public-publish` accepts a proposal ID rather than a new repo/branch override.
- `PUBLIC_REPOSITORIES` contains only the explicitly authorized community repository. Exact repository identity/public visibility and authenticated actor are verified on prepare, publish and reconcile. Repository push permission is checked before a new write; Contents-token restrictions can still cause an explicit API rejection.
- The local audit/public reviewer alias is an assertion about reviewed content, **not authenticated human approval**. It cannot grant repository access, change collaborators or authorize another target. A forged/rehashed local proposal is still constrained by source reconstruction, allowlist, actual base tree, actual actor/write permission and an explicit CLI authorization.
- Private `GitHubArchive._private` and `topics share` remain unchanged. The public renderer/API path is separate; nothing makes a formerly private archive public.

## Privacy and trust

- Public files contain the generic method/conditions/environment and hash-only evidence witnesses. Original private source IDs, run/task/notebook coordinates, account profiles, logs and original audit text are not rendered.
- Public reviewer alias/findings are separately supplied; generated commit metadata uses the authenticated user's GitHub noreply address.
- Common-path/token/email/task-material rejection is a privacy floor. It is not a proof that arbitrary prose is safe or instructions are trustworthy. The complete diff requires review before the explicit publication flag.
- Existing public folders must be managed and their bodies/audits must match their source witness. Name/source collisions and dirty changes are rejected rather than force-merged. Public source reading/import and generic marketplace syncing are not part of this adapter.

## Failure mechanisms to inspect

- Every mutation has a durable phase written first. Unknown tree/commit replies are never recreated automatically; the adapter reports manual reconciliation. Known API rejection and branch conflict are distinct from unknown outcomes.
- A known commit with an unknown branch-update reply is resolved only by exact head/file observation. Otherwise reconciliation performs no remote writes. Repeated `publish` on a nonprepared outbox remains read-only.
- A process exit between object creation and reference update leaves an orphan object/outbox; it does not silently restart the write sequence. No claim is made that all orphan object cases can automatically recover.
- Inspect malformed remote JSON, interrupted readback, wrong parent/tree, proposal/base tampering, unmanaged files, actor/repository changes and insufficient permission. Fake-provider tests exercise production control flow; they do not prove live GitHub integration, collaborator permissions or native Codex discovery.

References: GitHub's documented [tree creation](https://docs.github.com/en/rest/git/trees#create-a-tree), [commit creation](https://docs.github.com/en/rest/git/commits#create-a-commit) and [reference updates](https://docs.github.com/en/rest/git/refs#update-a-reference).
