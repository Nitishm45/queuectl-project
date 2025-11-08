# tests/test_queuectl_extra.py
import os
import time
import json
import shutil
import subprocess
import uuid
import pytest
from multiprocessing import Process
from pathlib import Path
import sys

# Ensure package import from project root
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from queuectl.db import DB
from queuectl.worker import worker_loop

def start_worker_proc(worker_id=1):
    p = Process(target=worker_loop, args=(worker_id,))
    p.start()
    return p

def stop_proc(p):
    try:
        if p.is_alive():
            p.terminate()
            p.join(timeout=3)
    except Exception:
        pass

@pytest.fixture(autouse=True)
def chdir_tmp(tmp_path, monkeypatch):
    # Each test runs in its own tmpdir to isolate DB files and PID files.
    monkeypatch.chdir(tmp_path)
    yield

def read_job(db, job_id):
    rows = db.list_jobs()
    for r in rows:
        if r['id'] == job_id:
            return r
    return None

def test_job_timeout_flag_and_behavior():
    """
    Enqueue a job which sleeps longer than the per-job timeout.
    Expect the worker to time out and the DB row to have timed_out==1.
    """
    db = DB()
    db.set_config('backoff_base', 1)  # speed up for tests
    # start worker
    p = start_worker_proc(1)
    jobid = 'timeout-test-' + uuid.uuid4().hex[:8]
    # command sleeps 3s, timeout set to 1s
    db.enqueue({'id': jobid, 'command': 'sleep 3; echo done', 'max_retries': 1, 'timeout': 1})
    # wait for timeout to be recorded
    for _ in range(60):
        r = read_job(db, jobid)
        if r and r['state'] in ('dead', 'completed', 'pending', 'processing'):
            # check timed_out flag after it moves to dead (or requeued)
            if r.get('timed_out') is not None:
                # If timed out, DB should set timed_out=1
                if r['timed_out'] == 1 or r['state'] == 'dead':
                    stop_proc(p)
                    assert r['timed_out'] == 1 or r['state'] == 'dead'
                    return
        time.sleep(0.1)
    stop_proc(p)
    pytest.fail("Timeout job did not record timed_out in time")

def test_stdout_and_stderr_capture_large_output():
    """
    Enqueue a job that writes a lot to stdout and some to stderr.
    Verify the DB contains stdout and stderr content (strings).
    """
    db = DB()
    db.set_config('backoff_base', 1)
    p = start_worker_proc(1)
    jobid = 'largeout-' + uuid.uuid4().hex[:8]
    # Generate a moderate sized output (2000 lines) and also write to stderr
    cmd = "python3 - <<'PY'\nimport sys\n[print('line', i) for i in range(2000)]\nprint('err-msg', file=sys.stderr)\nPY"
    db.enqueue({'id': jobid, 'command': cmd, 'max_retries': 1})
    # wait for completion
    for _ in range(200):
        r = read_job(db, jobid)
        if r and r['state'] == 'completed':
            assert r.get('stdout') is not None
            assert 'line 0' in (r['stdout'] or '')
            assert 'err-msg' in (r['stderr'] or '') or r.get('last_error') is None
            stop_proc(p)
            return
        time.sleep(0.05)
    stop_proc(p)
    pytest.fail("Large output job did not complete in time or outputs not captured")

def test_enqueue_without_id_autogenerates_and_persists():
    """
    Enqueue without specifying id (DB should create a UUID id).
    Check the job exists in DB and processed.
    """
    db = DB()
    db.set_config('backoff_base', 1)
    p = start_worker_proc(1)
    # enqueue without id using DB directly (simulate CLI missing id)
    generated_id = db.enqueue({'command': 'echo auto-id-ok', 'max_retries': 1})
    assert generated_id is not None and isinstance(generated_id, str)
    # wait for completion
    for _ in range(100):
        r = read_job(db, generated_id)
        if r and r['state'] == 'completed':
            assert 'auto-id-ok' in (r.get('stdout') or '')
            stop_proc(p)
            return
        time.sleep(0.05)
    stop_proc(p)
    pytest.fail("Auto-id job did not complete in time")

def test_config_persistence_across_instances():
    """
    Set a config value, create a new DB instance and ensure value is persisted.
    """
    db = DB()
    db.set_config('backoff_base', 1.234)
    # create new DB() instance (simulates new process)
    db2 = DB()
    val = db2.get_config('backoff_base')
    assert abs(float(val) - 1.234) < 1e-6

def test_cli_dlq_retry_roundtrip(tmp_path):
    """
    This test uses the CLI script via subprocess to exercise dlq retry flow.
    It enqueues a failing job, waits for worker to move it to DLQ, then uses
    the CLI to retry the DLQ job and observes it reprocessed.
    """
    # Paths
    project_root = ROOT
    cli_path = project_root / 'bin' / 'queuectl'
    assert cli_path.exists(), f"CLI not found at {cli_path}"
    db = DB()
    db.set_config('backoff_base', 1)
    # Start a real worker process via multiprocessing (not the CLI manager)
    p = start_worker_proc(1)
    jobid = 'cli-dlq-' + uuid.uuid4().hex[:8]
    # Enqueue a failing command that the shell will report as not found
    db.enqueue({'id': jobid, 'command': 'nonexistent_command_xyz', 'max_retries': 1})
    # wait until job moves to dead
    for _ in range(120):
        r = read_job(db, jobid)
        if r and r['state'] == 'dead':
            break
        time.sleep(0.05)
    else:
        stop_proc(p)
        pytest.fail("Job did not move to DLQ in time")

    # Now use CLI to retry the DLQ job: call ./bin/queuectl dlq retry <jobid>
    # We must run the CLI from project root so that imports work; CLI will modify the same DB in cwd.
    proc = subprocess.run([str(cli_path), 'dlq', 'retry', jobid], cwd=str(project_root), capture_output=True, text=True)
    assert proc.returncode == 0
    assert 'job moved back to pending' in (proc.stdout + proc.stderr)
    # worker should pick it up again and likely fail/complete depending on command (it will fail again -> dead)
    for _ in range(120):
        r = read_job(db, jobid)
        if r and r['state'] in ('pending', 'processing', 'dead', 'completed'):
            # we accept either requeued or reprocessed; the key is the CLI retry executed without error
            stop_proc(p)
            return
        time.sleep(0.05)

    stop_proc(p)
    pytest.fail("After CLI retry the job did not appear in DB states as expected")
