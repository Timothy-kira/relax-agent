"""Task ownership guards and read-only closure diagnostics for RSI records.

Provider completion, optional review and tree settlement are separate observations.
Nothing in this module rewrites history or turns a successful run into a kept result.
"""

from __future__ import annotations

from collections import Counter
import re


_NUMBERED_TASK = re.compile(r"(?:^|[^a-z0-9])task[-_ ]?(\d+)(?=$|[^a-z0-9])", re.I)
_TERMINAL_PHASES = {"terminal", "complete", "error", "timeout", "stopped", "observer_error"}


def _task(value: object) -> str | None:
    match = _NUMBERED_TASK.search(str(value or ""))
    return str(int(match[1])) if match else None


def scope_error(tree: dict, node: dict) -> str:
    """Reject contradictory explicit task numbers, without guessing free-form task names."""
    recipe = node.get("recipe") or {}
    reference = recipe.get("taskChecklist") if isinstance(recipe, dict) else None
    identities = {
        "tree": tree.get("competition"),
        "node": node.get("id"),
        "checklist": str(reference or "").split("@", 1)[0],
    }
    numbered = {label: _task(value) for label, value in identities.items()}
    numbered = {label: value for label, value in numbered.items() if value is not None}
    if len(set(numbered.values())) > 1:
        detail = ", ".join(f"{label}=task-{number}" for label, number in numbered.items())
        return f"Task ownership mismatch ({detail}). Choose the matching task tree before writing or launching."
    return ""


def assert_declaration_scope(competition: str, declaration: str) -> None:
    """Recheck stored declarations before launch, including ones predating this guard."""
    import experiment_tree

    tree = experiment_tree.load(competition)
    node = (experiment_tree._current(tree).get("nodes") or {}).get(declaration) or {}
    if not node:
        raise ValueError(f"No declaration {declaration!r} in the named tree")
    error = scope_error(tree, node)
    if error:
        raise ValueError(error)


def summarize(tree: dict, runs: list[dict]) -> dict:
    """Explain record gaps using actual experiment children and optional review configuration."""
    import experiment_tree

    nodes = experiment_tree._current(tree).get("nodes") or {}
    results = {}
    for node_id, node in nodes.items():
        if experiment_tree.is_experiment_result(node):
            results.setdefault(node.get("parent"), []).append(node_id)
    by_declaration = {}
    for row in runs:
        by_declaration.setdefault(row.get("declaration"), []).append(row)
    declarations, gaps, observations = [], [], []
    scope_mismatches = []
    for node_id, node in nodes.items():
        error = scope_error(tree, node)
        if error:
            scope_mismatches.append({"node": node_id, "message": error})
        if not experiment_tree.is_planned(node):
            continue
        receipts = by_declaration.get(node_id, [])
        terminal = [row for row in receipts if row.get("outcome") or row.get("phase") in _TERMINAL_PHASES]
        settled = node_id in results
        state = ("settled" if settled else "terminal_unsettled" if terminal else
                 "execution_recorded" if receipts else "no_execution_receipt")
        declarations.append({"declaration": node_id, "state": state,
                             "resultNodes": results.get(node_id, []),
                             "refs": [row.get("ref") for row in receipts]})
        if terminal and not settled:
            gaps.append({"kind": "terminal_unsettled", "declaration": node_id,
                         "refs": [row.get("ref") for row in terminal],
                         "nextAction": "Read the saved evidence and record an explicit result with action=settle. "
                                       "Provider success alone does not establish a keep verdict."})
    for row in runs:
        terminal = bool(row.get("outcome") or row.get("phase") in _TERMINAL_PHASES)
        # A review outcome or watch is an explicit record. Older runs without either are
        # unknown/not configured, rather than retroactively failing a newer workflow rule.
        review = row.get("reviewDecision")
        configured = bool(row.get("reviewWatch") or row.get("audit") or review)
        review_state = ("recorded" if review else "pending" if configured and terminal else
                        "waiting" if configured else "not_recorded_or_not_configured")
        observation = {"declaration": row.get("declaration"), "ref": row.get("ref"),
                       "terminal": terminal, "outcome": row.get("outcome"),
                       "reviewState": review_state, "progressPath": row.get("progressPath")}
        observations.append(observation)
        if configured and terminal and not review:
            gaps.append({"kind": "configured_review_pending", **observation,
                         "nextAction": "Inspect the existing review route and use kaggle_run_review for this exact ref. "
                                       "Do not rerun the experiment or fabricate a review."})
        if row.get("declaration") not in nodes:
            gaps.append({"kind": "receipt_without_declaration", **observation,
                         "nextAction": "Locate the original task tree and declaration before repairing the reference."})
    return {"declarationStates": dict(Counter(row["state"] for row in declarations)),
            "declarations": declarations, "runs": observations, "gaps": gaps,
            "taskScopeMismatches": scope_mismatches,
            "readOnly": True, "automaticVerdicts": False,
            "historicalReviewPolicy": "Missing optional historical review records are observations, not failures. "
                                      "No execution receipt does not prove a declaration was never run."}
