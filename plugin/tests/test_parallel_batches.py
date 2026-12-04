from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import experiment_tree as rsi
import parallel_batches as batches


COMP = "batch-tests"


def experiment(node_id, parent, verdict="keep", value=2):
    node = {
        "id": node_id, "kind": "experiment", "parent": parent, "verdict": verdict,
        "change": f"Evaluate variant {node_id}", "hypothesis": "The variant improves the reference score.",
        "reason": "Audited result on the frozen evaluation set", "operator": "improve", "family": "variants",
        "metric": {"name": "score", "parent": 1, "result": value, "delta": value - 1,
                   "rank": 1, "rankSource": "paired evaluation"},
        "artifacts": {"recipe": "frozen-artifact"}, "evidence": "local-only",
    }
    if verdict == "revert":
        node["failureLayer"] = "metric"
    return node


@pytest.fixture(autouse=True)
def isolated_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("KAGGLE_AGENT_HOME", str(tmp_path))
    tree = rsi.empty_tree()
    inner = rsi._current(tree)
    inner["base"]["id"] = "root"
    inner["nodes"]["root"] = experiment("root", None)
    rsi.save(COMP, tree)


def revision():
    return rsi.read(COMP)["readRevision"]


def open_batch(name, members):
    tree = rsi.load(COMP)
    inner = rsi._current(tree)
    parent = inner["base"]["id"]
    for member in members:
        declaration = experiment(member, parent)
        declaration.pop("metric")
        declaration.pop("verdict")
        declaration["status"] = "planned"
        inner["nodes"][member] = declaration
    rsi.save(COMP, tree)
    return batches.dispatch({"action": "open", "competition": COMP, "batch_id": name,
                             "members": ",".join(members), "read_revision": revision()})


def settle(member, verdict, value=2, rev=None):
    reply = rsi.settle(COMP, member, experiment(f"{member}-result", member, verdict, value),
                       revision() if rev is None else rev)
    assert reply["ok"], reply
    return reply["parallelBatch"]


def test_two_generations_and_rollback_keep_the_history():
    opened = open_batch("wave-1", ["a", "b"])
    assert settle("a", "keep")["state"] == "pending"
    assert rsi.base_node(rsi.load(COMP))["id"] == "root"
    winner = settle("b", "revert", 0, rev=opened["readRevision"])
    assert (winner["state"], winner["nextBase"]) == ("selected", "a-result")

    open_batch("wave-2", ["c", "d", "e"])
    settle("d", "revert", 0)
    settle("e", "revert", 0)
    assert settle("c", "keep")["nextBase"] == "c-result"

    open_batch("wave-3", ["f", "g"])
    settle("g", "revert", 0)
    failed = settle("f", "revert", 0)
    assert (failed["state"], failed["nextBase"]) == ("rolled_back", "c-result")
    tree = rsi.load(COMP)
    assert rsi.select_next(tree)["batch"] == ["c-result"]
    assert rsi._current(tree)["nodes"]["b-result"]["verdict"] == "revert"
    assert len(rsi._current(tree)["parallelBatches"]) == 3


def test_multiple_keeps_require_a_fresh_reviewed_choice():
    open_batch("wave", ["a", "b"])
    settle("a", "keep", 2)
    unresolved = settle("b", "keep", 3)
    assert (unresolved["state"], unresolved["nextBase"]) == ("needs_choice", "root")
    args = {"action": "choose", "competition": COMP, "batch_id": "wave", "winner": "b-result",
            "reason": "Higher audited score on the same frozen input", "read_revision": revision() - 1}
    with pytest.raises(ValueError, match="readRevision"):
        batches.dispatch(args)
    args["read_revision"] = revision()
    assert batches.dispatch(args)["base"] == "b-result"
    tree = rsi.load(COMP)
    assert rsi._current(tree)["nodes"]["a-result"]["verdict"] == "keep"
    assert rsi.select_next(tree)["batch"] == ["b-result"]


def test_setup_failure_keeps_parent_and_competing_batch_cannot_overwrite_it():
    open_batch("setup", ["a", "b"])
    settle("a", "inconclusive")
    assert settle("b", "revert", 0)["state"] == "inconclusive"

    open_batch("earlier", ["c", "d"])
    open_batch("later", ["e", "f"])
    settle("e", "keep")
    settle("f", "revert", 0)
    settle("c", "keep")
    assert settle("d", "revert", 0)["state"] == "superseded"
    assert rsi.base_node(rsi.load(COMP))["id"] == "e-result"
