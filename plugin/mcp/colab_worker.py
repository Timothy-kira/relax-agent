"""Background Colab owner: remote execution only, bounded cleanup, no retry."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid

import colab_accounts
import colab_allocation
import colab_inputs
import colab_transport
import resource_pool
from colab_jobs import (ARCHIVE_GRACE_SECONDS, CLEANUP_SECONDS, IDENTITY_RECHECK_SECONDS, WATCH_OVERHEAD_SECONDS,
                        _owns_declaration, _profile_fingerprint, _read, _release_claim, _save)
from experiment_run_review import archive_colab

PROGRESS = "KAGGLE_AGENT_COLAB_PROGRESS "


def _confirmed_stop(result: dict) -> bool:
    stdout, stderr = result.get("stdout", ""), result.get("stderr", "")
    return (result.get("exit_code") == 0
        and [line.strip() for line in stdout.splitlines()].count("[colab] Session terminated.") == 1
        and re.search(r"not\s+found", stdout + "\n" + stderr, re.I) is None)


def remote_program(manifest: dict, source: bytes) -> str:
    """Serialize a program for Colab, without evaluating any supplied source."""
    config = {key: manifest[key] for key in ("run_id", "script_args", "timeout_seconds", "event_nonce")}
    config["source_base64"] = base64.b64encode(source).decode("ascii")
    return "import json\nCONFIG=json.loads(" + repr(json.dumps(config)) + ")\n" + r'''
import base64, os, signal, subprocess, sys, time
from pathlib import Path
root=Path('/content/kaggle-agent-runs')/CONFIG['run_id']
root.mkdir(parents=True,exist_ok=False)
script=root/'script.py'
script.write_bytes(base64.b64decode(CONFIG['source_base64']))
state_path=root/'remote-state.json'
def report(phase, **fields):
    value={'run_id':CONFIG['run_id'],'event_nonce':CONFIG['event_nonce'],'phase':phase,**fields}
    temporary=state_path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value));temporary.replace(state_path)
    print('KAGGLE_AGENT_COLAB_PROGRESS '+json.dumps(value),flush=True)
started=time.monotonic()
deadline=started+CONFIG['timeout_seconds']
log_path=root/'project.log'
offset=0
with log_path.open('wb') as log:
    child=subprocess.Popen([sys.executable,str(script),*CONFIG['script_args']],
        cwd=root,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    # An independent cloud process bounds the project even if the kernel/client
    # disconnects. Only this dedicated child process group is signalled.
    guard_code="""import os,signal,sys,time
pid=int(sys.argv[1]);budget=float(sys.argv[2]);end=time.monotonic()+budget
try:
    original=open('/proc/%s/stat'%pid).read().split(') ',1)[1].split()[19]
except OSError:sys.exit(0)
while time.monotonic()<end:
    try:
        current=open('/proc/%s/stat'%pid).read().split(') ',1)[1].split()[19]
    except OSError:sys.exit(0)
    if current!=original:sys.exit(0)
    time.sleep(1)
try:
    current=open('/proc/%s/stat'%pid).read().split(') ',1)[1].split()[19]
    if current==original and os.getpgid(pid)==pid:os.killpg(pid,signal.SIGKILL)
except ProcessLookupError:pass
"""
    guard=subprocess.Popen([sys.executable,'-c',guard_code,str(child.pid),
        str(CONFIG['timeout_seconds']+10)],stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,start_new_session=True)
    timed_out=False
    try:
        while child.poll() is None:
            elapsed=time.monotonic()-started
            if time.monotonic()>=deadline:
                timed_out=True
                try:os.killpg(child.pid,signal.SIGTERM)
                except ProcessLookupError:pass
                try:child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:os.killpg(child.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    child.wait(timeout=5)
                break
            with log_path.open('rb') as stream:
                stream.seek(offset);chunk=stream.read(65536);offset=stream.tell()
            if chunk:
                print(chunk.decode('utf-8',errors='replace'),end='',flush=True)
            try:
                fields=Path('/proc/%s/stat'%child.pid).read_text().split(') ',1)[1].split()
                cpu_ticks=int(fields[11])+int(fields[12])
            except (OSError,ValueError,IndexError):cpu_ticks=0
            report('running',elapsed_seconds=round(elapsed,2),log_bytes=log_path.stat().st_size,
                child_pid=child.pid,progress_counter=log_path.stat().st_size+cpu_ticks)
            time.sleep(2)
        with log_path.open('rb') as stream:
            stream.seek(offset);chunk=stream.read()
        if chunk:print(chunk.decode('utf-8',errors='replace'),end='',flush=True)
        report('timeout' if timed_out else 'complete' if child.returncode==0 else 'error',
            exit_code=child.returncode,timed_out=timed_out,
            elapsed_seconds=round(time.monotonic()-started,2),
            log_bytes=log_path.stat().st_size,cloud_watchdog_pid=guard.pid,
            automatic_retries=0)
    finally:
        if child.poll() is None:
            try:os.killpg(child.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            child.wait(timeout=5)
        if guard.poll() is None:guard.terminate()
        guard.wait(timeout=5)
'''


def work(manifest_path: Path) -> None:
    manifest = _read(manifest_path)
    directory = manifest_path.parent
    intent_path = directory / "allocation-intent.json"
    if intent_path.exists():
        # A resumed observer may inspect receipts. It must never dispatch the owner a second time.
        return
    run_id, account, session = (manifest[key] for key in ("run_id", "account", "session"))
    base = {"run_id": run_id, "account": account, "engine": "colab", "session": session,
        "local_project_execution": False, "automatic_retries": 0, "owner_pid": os.getpid()}
    last = {**base, "phase": "starting", "progress_counter": 0}
    lock = threading.RLock()
    finished = threading.Event()
    watchdog_stopped = threading.Event()
    stop_reason = []
    remote_terminal = []
    allocated = False
    allocation_attempted = False
    duplicate_dispatch = False
    observation = {}
    cleanup_ok = False
    project_result = None
    output_pending = ""
    terminal_invalid = False
    keywords = {f"hit_{i}": word.casefold() for i, word in enumerate(manifest.get("log_keywords", []), 1)}
    keyword_hits = {}
    owner_deadline = time.monotonic() + manifest["timeout_seconds"] + WATCH_OVERHEAD_SECONDS - CLEANUP_SECONDS - ARCHIVE_GRACE_SECONDS

    def publish(phase: str, **more) -> None:
        with lock:
            last.update(phase=phase, checked_at=time.time(), **more)
            _save(directory / "status.json", last)

    def publish_terminal(phase: str, **more) -> None:
        try:
            path = archive_colab(directory, manifest, {**last, **more, "phase": phase})
        except (OSError, ValueError, RuntimeError) as error:
            publish("review_archive_error", evidence_phase=phase, archive_failure_type=type(error).__name__, **more)
        else:
            publish(phase, review_pending=True, review_progress_file=str(path), **more)

    def invoke(argv: list[str], timeout: int = 60, *, stdin=None, on_output=None,
               cleanup=False, allocation_id=None) -> dict:
        remaining = int(owner_deadline - time.monotonic())
        if not cleanup and remaining < 1:
            raise TimeoutError("Colab owner total budget exhausted; only bounded cleanup remains")
        timeout = min(timeout, CLEANUP_SECONDS if cleanup else remaining)
        return colab_transport.run_colab(account, argv, timeout_seconds=timeout,
            stdin=stdin, on_output=on_output, **({"allocation_id": allocation_id} if allocation_id else {}))

    def watchdog() -> None:
        while not finished.wait(2):
            reason = ("stopped" if (directory / "stop-request.json").exists()
                      else "timeout" if time.monotonic() >= owner_deadline else None)
            if reason:
                stop_reason.append(reason)
                if allocated:
                    try:
                        result = invoke(["stop", "-s", session], CLEANUP_SECONDS, cleanup=True)
                        _save(directory / "watchdog-stop.json", {"reason": reason,
                            "exit_code": result["exit_code"], "stdout": result.get("stdout", ""),
                            "stderr": result.get("stderr", ""), "official_stop_confirmed": _confirmed_stop(result),
                            "at": time.time()})
                        if _confirmed_stop(result):
                            watchdog_stopped.set()
                    except Exception as error:
                        _save(directory / "watchdog-stop.json", {"reason": reason,
                            "failure_type": type(error).__name__, "at": time.time()})
                return

    monitor = threading.Thread(target=watchdog, daemon=True)
    monitor.start()

    def output(text: str) -> None:
        nonlocal output_pending, terminal_invalid
        with lock:
            with (directory / "execution.log").open("a", encoding="utf-8") as stream:
                stream.write(text)
            output_pending += text
            lines = output_pending.split("\n")
            output_pending = lines.pop()
        for line in lines:
            if not line.startswith(PROGRESS):
                with lock:
                    found = {key: True for key, keyword in keywords.items()
                             if key not in keyword_hits and keyword in line.casefold()}
                    if found:
                        keyword_hits.update(found)
                        publish("running", log_keyword_hits=dict(keyword_hits))
                continue
            try:
                value = json.loads(line[len(PROGRESS):])
                if (not isinstance(value, dict) or value.get("run_id") != run_id
                        or value.get("event_nonce") != manifest["event_nonce"]):
                    continue
                phase = value.get("phase")
                if phase in ("complete", "error", "timeout"):
                    code = value.get("exit_code")
                    valid = (type(code) is int and type(value.get("timed_out")) is bool
                        and (phase == "complete" and code == 0 and value["timed_out"] is False
                             or phase == "error" and code != 0 and value["timed_out"] is False
                             or phase == "timeout" and value["timed_out"] is True))
                    terminal_invalid = terminal_invalid or not valid or bool(remote_terminal)
                    if valid:
                        remote_terminal.append(value)
                if phase in ("running", "complete", "error", "timeout"):
                    publish("running", remote_phase=phase,
                        progress_counter=value.get("progress_counter", last.get("progress_counter", 0)),
                        remote_elapsed_seconds=value.get("elapsed_seconds"),
                        remote_log_bytes=value.get("log_bytes"))
            except (ValueError, TypeError):
                continue

    try:
        gate_deadline = time.monotonic() + 90
        while not (directory / "go").exists():
            if time.monotonic() >= gate_deadline:
                raise TimeoutError("Stage watcher was not ready; no remote command issued")
            time.sleep(.1)
        if (directory / "go").read_bytes() != b"go":
            raise ValueError("Invalid owner start gate")
        if stop_reason:
            raise RuntimeError("Experiment was stopped before allocation")
        profile = colab_accounts.resolve(account)
        if profile["id"] != manifest["profile_id"]:
            raise ValueError("Colab profile changed before execution")
        if _profile_fingerprint(profile) != manifest["profile_fingerprint"]:
            raise ValueError("Colab profile configuration differs from the frozen plan")
        with colab_accounts._transaction():
            claim = _read(Path(manifest["account_claim"]))
            if any(claim.get(key) != manifest.get(key) for key in ("run_id", "profile_id", "claim_token")):
                raise ValueError("Colab experiment does not own this account claim")
            if not _owns_declaration(manifest):
                raise ValueError("Colab experiment does not own its declaration claim")
        publish("verifying_identity")
        identity = invoke(["whoami"])
        _save(directory / "identity-check.json", {"exit_code": identity["exit_code"],
            "stderr": identity.get("stderr", ""), "runtime_allocation_attempted": False})
        if identity["exit_code"]:
            raise RuntimeError("Colab authentication needs setup; no runtime allocated")
        identity_value = colab_accounts.parse_whoami(identity["stdout"])
        if identity_value["email"] != manifest.get("verified_email"):
            raise ValueError("Google identity does not match the frozen plan")
        source = Path(manifest["frozen_script"]).read_bytes()
        if hashlib.sha256(source).hexdigest() != manifest["script_sha256"]:
            raise ValueError("Frozen script changed; no runtime allocated")
        inputs = manifest.get("inputs", [])
        colab_inputs.verify_snapshots(directory, inputs)
        argv = ["new", "-s", session]
        accelerator = manifest["accelerator"]
        if accelerator != "none":
            argv += ["--tpu" if accelerator.startswith("v") else "--gpu", accelerator]
        if manifest["high_mem"]:
            argv.append("--high-mem")
        notebook_id = uuid.uuid4().hex
        intent = {"run_id": run_id, "session": session, "notebook_id": notebook_id,
            "profile_id": manifest["profile_id"], "profile_fingerprint": manifest["profile_fingerprint"],
            "accelerator": accelerator, "high_mem": manifest["high_mem"], "created_at": time.time(),
            "request_timeout_seconds": colab_allocation.REQUEST_SECONDS,
            "allocation_timeout_seconds": colab_allocation.CREATE_SECONDS, "automatic_retries": 0}
        try:
            with intent_path.open("x", encoding="utf-8") as stream:
                json.dump(intent, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            duplicate_dispatch = True
            return
        publish("allocating", allocation_attempted=False)
        resource_pool.update(manifest["resource_claim_id"], "submitting", manifest["thread_id"], run_ref=session)
        allocation_attempted = True
        publish("allocating", allocation_attempted=True)
        try:
            created = invoke(argv, colab_allocation.CREATE_SECONDS, allocation_id=notebook_id)
        except Exception as error:
            created = {"exit_code": None, "failure_type": type(error).__name__}
        _save(directory / "allocation-receipt.json", {**created, "session": session,
            "notebook_id": notebook_id, "automatic_retries": 0})
        def allocation_proof(result):
            if result.get("exit_code") != 0:
                return {}
            try:
                proof = json.loads(result["stdout"])
            except (ValueError, KeyError, TypeError):
                return {}
            if not isinstance(proof, dict) or (proof.get("session"), proof.get("notebook_id")) != (session, notebook_id):
                return {}
            return proof

        proof = allocation_proof(created)
        allocated = proof.get("status") == "owned" and bool(re.fullmatch("[0-9a-f]{64}", str(proof.get("endpoint_sha256"))))
        if not allocated:
            publish("reconciling_allocation")
            observation = {"run_id": run_id, "session": session, "notebook_id": notebook_id,
                "profile_id": manifest["profile_id"], "profile_fingerprint": manifest["profile_fingerprint"],
                "status": "unknown", "observed_at": time.time()}
            try:
                current = colab_accounts.resolve(account)
                if current["id"] != manifest["profile_id"] or _profile_fingerprint(current) != manifest["profile_fingerprint"]:
                    raise ValueError("Allocation reconciliation profile changed")
                identity = invoke(["whoami"], IDENTITY_RECHECK_SECONDS)
                if identity["exit_code"] or colab_accounts.parse_whoami(identity["stdout"])["email"] != manifest["verified_email"]:
                    raise ValueError("Allocation reconciliation identity changed")
                inspected = invoke(["inspect-assignment", *argv[1:]], colab_allocation.INSPECT_SECONDS,
                                   allocation_id=notebook_id)
                proof = allocation_proof(inspected)
                observation.update({key: proof[key] for key in ("server_count", "usage_assignments", "usage_rate_hourly",
                    "endpoint_sha256") if key in proof}, exit_code=inspected.get("exit_code"))
                if (proof.get("status") == "owned" and type(proof.get("server_count")) is int and proof["server_count"] > 0
                        and re.fullmatch("[0-9a-f]{64}", str(proof.get("endpoint_sha256")))):
                    allocated = True
                    observation["status"] = "owned"
                elif (proof.get("status") == "empty" and type(proof.get("server_count")) is int and proof["server_count"] == 0
                        and type(proof.get("usage_assignments")) is int and proof["usage_assignments"] == 0
                        and type(proof.get("usage_rate_hourly")) in (int, float) and proof["usage_rate_hourly"] == 0):
                    observation["status"] = "empty"
            except Exception as error:
                observation["failure_type"] = type(error).__name__
            _save(directory / "allocation-observation.json", observation)
            if not allocated:
                return
        if stop_reason:
            project_result = stop_reason[0]
            return
        resource_pool.update(manifest["resource_claim_id"], "running", manifest["thread_id"])
        hardware = invoke(["status", "-s", session])
        _save(directory / "hardware-verification.json", {"requested": accelerator,
            "exit_code": hardware["exit_code"], "stdout": hardware["stdout"], "stderr": hardware["stderr"]})
        expected = "CPU" if accelerator == "none" else accelerator
        if hardware["exit_code"] or not re.search(r"Hardware:\s*" + re.escape(expected) + r"\b", hardware["stdout"]):
            raise RuntimeError("Allocated hardware did not verify; project was not executed")
        if inputs:
            def transfer_progress(line: str) -> None:
                if match := re.fullmatch(re.escape(colab_inputs.PROGRESS) + r"(upload|readback) (\d+)\s*", line):
                    publish("staging_inputs", input_transfer_phase=match[1], input_bytes=int(match[2]),
                        progress_counter=last.get("progress_counter", 0) + 1)

            proofs = []
            receipt = {"run_id": run_id, "session": session, "account": account,
                       "profile_id": manifest["profile_id"], "plan_sha256": manifest["plan_sha256"], "files": proofs}
            for index, item in enumerate(inputs):
                if stop_reason:
                    raise RuntimeError("Colab input staging was stopped")
                publish("staging_inputs", hardware_verified=True, input_index=index, input_count=len(inputs))
                row = {"remote": item["remote"], "expected_bytes": item["bytes"],
                       "expected_sha256": item["sha256"], "verified": False}
                proofs.append(row)
                _save(directory / "input-receipts.json", receipt)
                remaining = int(owner_deadline - time.monotonic())
                if remaining < 1:
                    raise TimeoutError("Colab input staging exceeded the owner deadline")
                transferred = colab_transport.stage_input(profile, session, colab_inputs.frozen_input(directory, index),
                    item, remaining, on_output=transfer_progress)
                row["exit_code"] = transferred["exit_code"]
                try:
                    proof = json.loads(transferred["stdout"])
                except (ValueError, TypeError):
                    proof = {}
                if not isinstance(proof, dict):
                    proof = {}
                if (row["exit_code"] != 0 or proof.get("session") != session or proof.get("remote") != item["remote"]
                        or type(proof.get("bytes")) is not int
                        or (proof.get("bytes"), proof.get("sha256")) != (item["bytes"], item["sha256"])
                        or any(type(proof.get(key)) is not int or proof[key] < 1
                               for key in ("upload_parts", "readback_requests"))):
                    row.update({key: proof[key] for key in ("error", "http_status", "reason", "observed_bytes",
                                                           "observed_sha256") if key in proof})
                    _save(directory / "input-receipts.json", receipt)
                    raise RuntimeError("Colab input transfer did not verify; project was not executed")
                row.update({key: proof[key] for key in ("bytes", "sha256", "upload_parts", "readback_requests")})
                row["verified"] = True
                row["verified_at"] = time.time()
                _save(directory / "input-receipts.json", receipt)
            if stop_reason:
                raise RuntimeError("Colab input staging was stopped before execution")
        publish("running", hardware_verified=True)
        execution = {"cli_exit_code": None, "local_project_execution": False}
        try:
            executed = invoke(["exec", "-s", session, "--timeout", str(manifest["timeout_seconds"] + 30)],
                manifest["timeout_seconds"] + 90, stdin=remote_program(manifest, source), on_output=output)
            execution["cli_exit_code"] = executed["exit_code"]
        except Exception as error:
            execution["failure_type"] = type(error).__name__
            raise
        finally:
            if output_pending:
                output("\n")
            _save(directory / "execution-receipt.json", {**execution, "remote_terminal": remote_terminal,
                "terminal_invalid": terminal_invalid})
        if stop_reason:
            project_result = stop_reason[0]
        elif (not terminal_invalid and executed["exit_code"] == 0 and len(remote_terminal) == 1
                and remote_terminal[0]["phase"] == "complete" and remote_terminal[0]["exit_code"] == 0):
            project_result = "complete"
        elif remote_terminal and not terminal_invalid:
            project_result = "timeout" if remote_terminal[-1]["phase"] == "timeout" else "error"
        else:
            project_result = "error"
        publish("collecting", project_result=project_result)
        artifacts = directory / "artifacts"
        artifacts.mkdir(exist_ok=True)
        requested = ["/content/kaggle-agent-runs/" + run_id + "/remote-state.json", *manifest["artifacts"]]
        receipts = []
        for index, remote in enumerate(requested):
            target = artifacts / (str(index).zfill(2) + "-" + remote.rsplit("/", 1)[-1])
            item = {"remote": remote, "local": str(target), "exit_code": None}
            try:
                result = invoke(["download", "-s", session, remote, str(target)], 90)
                item["exit_code"] = result["exit_code"]
            except Exception as error:
                item["failure_type"] = type(error).__name__
            receipts.append(item)
            _save(directory / "artifact-receipts.json", {"files": receipts, "expected_count": len(requested)})
        if any(item["exit_code"] != 0 for item in receipts):
            project_result = "error"
    except BaseException as error:
        publish("cleaning", failure_phase=last["phase"], failure_type=type(error).__name__)
        project_result = stop_reason[0] if stop_reason else "error"
    finally:
        if duplicate_dispatch:
            finished.set()
            return
        if watchdog_stopped.is_set() and allocated:
            cleanup_ok = True
        elif allocated:
            publish("cleaning", project_result=project_result)
            try:
                stopped = invoke(["stop", "-s", session], CLEANUP_SECONDS, cleanup=True)
                cleanup_ok = _confirmed_stop(stopped)
                _save(directory / "cleanup.json", {"exit_code": stopped["exit_code"],
                    "stdout": stopped.get("stdout", ""), "stderr": stopped.get("stderr", ""),
                    "official_stop_confirmed": cleanup_ok, "session": session})
            except BaseException as error:
                _save(directory / "cleanup.json", {"failure_type": type(error).__name__, "session": session})
        elif not allocation_attempted:
            cleanup_ok = True
        else:
            _save(directory / "cleanup.json", {"session": session, "allocation_still_unknown": True,
                "official_stop_confirmed": False, "stop_attempted": False,
                "current_occupancy": observation.get("status", "unknown")})
        finished.set()
        if cleanup_ok:
            try:
                if allocated:
                    final_state = ("completed" if project_result == "complete" else
                                   "cancelled" if project_result == "stopped" else "failed")
                    released = _release_claim(manifest, final_state=final_state,
                        evidence={"confirmed": True, "source": "provider", "reference": str(directory /
                            ("watchdog-stop.json" if watchdog_stopped.is_set() else "cleanup.json")),
                            "observed_state": final_state})
                else:
                    publish("cleaning", allocation_attempted=False)
                    released = _release_claim(manifest)
            except (OSError, ValueError):
                released = False
            if released:
                publish_terminal(project_result or "error", cleanup_confirmed=True)
            else:
                publish_terminal("cleanup_unknown", retry_allowed=False, project_result=project_result,
                        reason="Account claim identity changed or could not be released")
        elif allocated:
            try:
                resource_pool.update(manifest["resource_claim_id"], "unknown", manifest["thread_id"])
                registry_error = None
            except (OSError, ValueError) as error:
                registry_error = type(error).__name__
            publish_terminal("cleanup_unknown", retry_allowed=False, project_result=project_result, resource_registry_error=registry_error)
        elif allocation_attempted:
            try:
                released = False
                if observation.get("status") == "empty":
                    released = _release_claim(manifest, final_state="failed", evidence={"confirmed": True,
                        "source": "provider", "reference": str(directory / "allocation-observation.json"),
                        "observed_state": "failed"})
                if not released:
                    resource_pool.update(manifest["resource_claim_id"], "unknown", manifest["thread_id"])
                registry_error = None
            except (OSError, ValueError) as error:
                registry_error = type(error).__name__
            publish_terminal("allocation_unknown", retry_allowed=False, project_result=project_result,
                resource_registry_error=registry_error, capacity_released=released,
                current_occupancy=observation.get("status", "unknown"))


if __name__ == "__main__":
    work(Path(sys.argv[1]))
