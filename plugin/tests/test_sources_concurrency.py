"""Offline evidence-store races: only temporary metadata, no network or Relax."""

import json
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
MCP = Path(__file__).resolve().parents[1] / "mcp"
sys.path.insert(0, str(MCP))

import experiment_tree as tree
import sources


WORKER = r'''
import json, os, sys, time
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import sources
import experiment_tree as tree
task = json.loads(sys.argv[2])
deadline = time.monotonic() + 10
while not os.path.exists(task['gate']):
    if time.monotonic() >= deadline:
        raise TimeoutError('test start gate')
    time.sleep(.005)
if task['action'] == 'add':
    original = sources._new_id
    def delayed(*args, **kwargs):
        value = original(*args, **kwargs)
        time.sleep(.05)
        return value
    sources._new_id = delayed
    result = sources.add(**task['args'])
elif task['action'] == 'extract':
    original = sources.get
    def delayed(*args, **kwargs):
        value = original(*args, **kwargs)
        time.sleep(.05)
        return value
    sources.get = delayed
    result = sources.add_extract(**task['args'])
elif task['action'] in ('link', 'unlink'):
    original = tree.load
    def delayed(*args, **kwargs):
        value = original(*args, **kwargs)
        time.sleep(.05)
        return value
    tree.load = delayed
    function = sources.link_to_node if task['action'] == 'link' else sources.unlink
    result = function(**task['args'])
else:
    raise ValueError('unknown test action')
print(json.dumps(result))
'''


class SourceConcurrencyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ka-source-test-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        environment = patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.batch_number = 0

    def concurrent(self, tasks):
        self.batch_number += 1
        gate = self.home / f"start-{self.batch_number}"
        children = []
        for task in tasks:
            task = dict(task, gate=str(gate))
            children.append(subprocess.Popen(
                [sys.executable, "-B", "-c", WORKER, str(MCP), json.dumps(task)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        gate.write_text("ready", encoding="utf-8")
        results = []
        try:
            for child in children:
                stdout, stderr = child.communicate(timeout=20)
                self.assertEqual(child.returncode, 0, stderr)
                result = json.loads(stdout)
                self.assertTrue(result["ok"], result)
                results.append(result)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate()
        return results

    def assert_clean(self):
        self.assertFalse(list(self.home.rglob("*.tmp")))
        self.assertFalse(list(self.home.rglob("*.lock")))

    def source(self, index):
        return sources.add("doc", f"source-{index}", url=f"https://example.test/{index}")["source"]["id"]

    def document(self):
        document = tree.empty_tree()
        document["tree"]["nodes"]["n1"] = {"id": "n1", "kind": "research"}
        document["revision"] = 1
        tree.save("fixture", document)

    def test_concurrent_new_ids_do_not_overwrite_distinct_sources(self):
        results = self.concurrent([
            {"action": "add", "args": {
                "kind": "code" if index < 3 else "doc", "title": f"source-{index}",
                "url": f"https://example.test/{index}",
            }} for index in range(6)
        ])
        self.assertEqual(len({result["source"]["id"] for result in results}), 6)
        self.assertEqual(len(sources.load_all()), 6)
        self.assertEqual({record["title"] for record in sources.load_all().values()},
                         {f"source-{index}" for index in range(6)})
        self.assert_clean()

    def test_parallel_url_arxiv_and_doi_deduplication(self):
        for key, value in (("url", "https://example.test/shared"),
                           ("arxiv", "2601.00001"), ("doi", "10.1234/shared")):
            with self.subTest(key=key):
                results = self.concurrent([
                    {"action": "add", "args": {"kind": "paper", "title": f"{key}-{index}", key: value}}
                    for index in range(4)
                ])
                self.assertEqual(len({result["source"]["id"] for result in results}), 1)
                self.assertEqual(sum(not result.get("duplicate", False) for result in results), 1)
        self.assertEqual(len(sources.load_all()), 3)
        self.assert_clean()

    def test_threads_cannot_treat_another_thread_as_reentrant_owner(self):
        original = sources._new_id

        def delayed(*args, **kwargs):
            value = original(*args, **kwargs)
            time.sleep(.01)
            return value

        with patch.object(sources, "_new_id", side_effect=delayed), ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda index: self.source(index), range(6)))
        self.assertEqual(len(set(results)), 6)
        self.assertEqual(len(sources.load_all()), 6)
        self.assert_clean()

    def test_parallel_extracts_preserve_all_quotes_and_revisions(self):
        source_id = self.source(0)
        self.concurrent([
            {"action": "extract", "args": {"source_id": source_id, "quote": f"quote-{index}"}}
            for index in range(6)
        ])
        record = sources.get(source_id)
        self.assertEqual(record["revision"], 7)
        self.assertEqual({extract["quote"] for extract in record["extracts"]},
                         {f"quote-{index}" for index in range(6)})
        self.assert_clean()

    def test_parallel_links_preserve_all_tree_changes_and_quotes(self):
        source_ids = [self.source(index) for index in range(6)]
        self.document()
        self.concurrent([
            {"action": "link", "args": {"competition": "fixture", "node_id": "n1",
                                          "source_id": source_id, "quote": f"quote-{index}"}}
            for index, source_id in enumerate(source_ids)
        ])
        document = tree.load("fixture")
        refs = document["tree"]["nodes"]["n1"]["sources"]
        self.assertEqual(document["revision"], 7)
        self.assertEqual({ref["sourceId"] for ref in refs}, set(source_ids))
        self.assertTrue(all(len(sources.get(source_id)["extracts"]) == 1 for source_id in source_ids))
        self.assert_clean()

    def test_parallel_unlink_and_link_do_not_restore_removed_reference(self):
        removed = self.source(0)
        added = [self.source(index) for index in range(1, 5)]
        self.document()
        sources.link_to_node("fixture", "n1", removed)
        self.concurrent([
            {"action": "unlink", "args": {"competition": "fixture", "node_id": "n1", "source_id": removed}},
            *[{"action": "link", "args": {"competition": "fixture", "node_id": "n1", "source_id": sid}}
              for sid in added],
        ])
        document = tree.load("fixture")
        self.assertEqual({ref["sourceId"] for ref in document["tree"]["nodes"]["n1"]["sources"]},
                         set(added))
        self.assertEqual(document["revision"], 7)
        self.assert_clean()

    @unittest.skipUnless(os.name == "nt", "requires a Windows reader that denies delete sharing")
    def test_link_waits_for_tree_handle_opened_before_another_process_obtains_the_lock(self):
        source_id = self.source(0)
        self.document()
        path = Path(tree.tree_path("fixture"))
        held, release = self.home / "reader-held", self.home / "release-reader"
        reader_code = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import experiment_tree as tree
path, held, release = map(Path, sys.argv[2:])
load = json.load
def hold_first_read(stream, *args, **kwargs):
    document = load(stream, *args, **kwargs)
    if Path(stream.name) == path and not held.exists():
        pending = held.with_suffix(".tmp")
        pending.write_text(str(document["revision"]))
        pending.replace(held)
        deadline = time.monotonic() + 10
        while not release.exists():
            if time.monotonic() > deadline:
                raise TimeoutError("reader release")
            time.sleep(.01)
    return document
json.load = hold_first_read
with tree.tree_lock("fixture"):
    pass
"""
        reader = subprocess.Popen([sys.executable, "-B", "-c", reader_code,
                                   str(MCP), str(path), str(held), str(release)],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        original_replace = os.replace
        sharing_errors = []

        def observe_replace(source, destination):
            try:
                return original_replace(source, destination)
            except PermissionError as error:
                if Path(destination) == path:
                    sharing_errors.append(error.winerror)
                    release.touch()
                raise

        try:
            deadline = time.monotonic() + 8
            while not held.exists() and time.monotonic() < deadline and reader.poll() is None:
                time.sleep(.01)
            self.assertEqual(held.read_text(), "1")
            with patch.object(os, "replace", side_effect=observe_replace):
                result = sources.link_to_node("fixture", "n1", source_id)
        finally:
            release.touch()
            try:
                _, stderr = reader.communicate(timeout=5)
            finally:
                if reader.poll() is None:
                    reader.kill()
                    reader.communicate()
        self.assertEqual(reader.returncode, 0, stderr)
        self.assertTrue(result["ok"], result)
        self.assertTrue(sharing_errors)
        self.assertTrue(set(sharing_errors) <= {5, 32, 33}, sharing_errors)
        saved = tree.load("fixture")
        self.assertEqual(saved["revision"], 2)
        self.assertEqual([r["sourceId"] for r in saved["tree"]["nodes"]["n1"]["sources"]], [source_id])
        self.assert_clean()

    def test_failed_tree_commit_keeps_original_and_cleans_temporary_file(self):
        self.document()
        path = Path(tree.tree_path("fixture"))
        original = path.read_bytes()
        edited = tree.load("fixture")
        edited["revision"] += 1
        with patch.object(os, "replace", side_effect=PermissionError("fixture permanent denial")):
            with self.assertRaises(PermissionError):
                tree.save("fixture", edited)
        self.assertEqual(path.read_bytes(), original)
        self.assert_clean()

    def test_unique_temporary_files_and_cleanup_after_replace_failure(self):
        actual_replace = os.replace
        temporary_paths = []

        def capture(source, destination):
            temporary_paths.append(source)
            return actual_replace(source, destination)

        source_id = self.source(0)
        with patch.object(sources.os, "replace", side_effect=capture):
            sources.add_extract(source_id, "first")
            sources.add_extract(source_id, "second")
        self.assertEqual(len(set(temporary_paths)), 2)
        original = Path(sources.path_for(source_id)).read_bytes()
        with patch.object(sources.os, "replace", side_effect=PermissionError("fixture failure")):
            with self.assertRaises(PermissionError):
                sources.add_extract(source_id, "must not replace")
        self.assertEqual(Path(sources.path_for(source_id)).read_bytes(), original)
        self.assert_clean()

    def test_bounded_lock_wait_and_stale_lock_recovery(self):
        directory = Path(sources.store_dir())
        directory.mkdir(parents=True)
        lock = directory / ".write.lock"
        lock.write_text("fixture owner", encoding="utf-8")
        with patch.object(sources, "LOCK_WAIT_SECONDS", .01):
            with self.assertRaises(TimeoutError):
                self.source(0)
        self.assertTrue(lock.exists())
        old_time = time.time() - sources.LOCK_STALE_SECONDS - 1
        os.utime(lock, (old_time, old_time))
        self.source(0)
        self.assert_clean()

    def test_failed_lock_owner_record_does_not_leave_owned_lock(self):
        with patch.object(sources.os, "write", side_effect=OSError("fixture owner-write failure")):
            with self.assertRaises(OSError):
                self.source(0)
        self.assert_clean()

    def test_thread_lock_contention_has_a_bounded_wait(self):
        for lock, operation in (
            (sources._thread_lock, lambda: self.source(0)),
            (sources._tree_thread_lock, lambda: sources.unlink("fixture", "n1", "s1")),
        ):
            with self.subTest(lock=lock):
                ready = threading.Event()
                release = threading.Event()

                def hold():
                    with lock:
                        ready.set()
                        release.wait(timeout=2)

                child = threading.Thread(target=hold, daemon=True)
                child.start()
                try:
                    self.assertTrue(ready.wait(timeout=1))
                    with patch.object(sources, "LOCK_WAIT_SECONDS", .01):
                        with self.assertRaisesRegex(TimeoutError, "thread lock"):
                            operation()
                finally:
                    release.set()
                    child.join(timeout=2)
                self.assertFalse(child.is_alive())
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
