"""Crash recovery: real SIGKILL on a real subprocess mid-run, then resume in
a fresh process. Final kv state must equal the uninterrupted reference run,
and the final log's recorded action sequence must be identical."""
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from checkpoint_replay import log as logmod
from checkpoint_replay import runner
from checkpoint_replay.replay import action_sequence_from_log

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _step_seqs(path):
    seqs = []
    try:
        with open(path) as f:
            content = f.read()
    except FileNotFoundError:
        return seqs
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue  # torn tail line: unreadable by design
        if rec.get("type") == "step":
            seqs.append(rec["seq"])
    return seqs


def test_crash_resume_matches_reference(tmp_path):
    # Uninterrupted reference run, in-process.
    ref_log = str(tmp_path / "ref.jsonl")
    ref = runner.run(ref_log, checkpoint_every=5)
    ref_actions = action_sequence_from_log(ref_log)
    assert len(ref_actions) == 20
    assert ref["kv"]["answer"] is not None

    # Victim run: real subprocess, --slow so we can kill it mid-run.
    victim_log = str(tmp_path / "victim.jsonl")
    proc = subprocess.Popen(
        [sys.executable, "-m", "checkpoint_replay.runner",
         victim_log, "--slow", "--checkpoint-every", "5"],
        cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 60
        while time.time() < deadline:
            if any(s >= 10 for s in _step_seqs(victim_log)):
                break
            if proc.poll() is not None:
                pytest.fail("victim exited before reaching step seq 10")
            time.sleep(0.05)
        else:
            pytest.fail("victim never reached step seq 10 in 60s")
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    # Resume in a FRESH process.
    resumed = subprocess.run(
        [sys.executable, "-m", "checkpoint_replay.runner",
         victim_log, "--resume"],
        cwd=REPO, capture_output=True, text=True, timeout=120)
    assert resumed.returncode == 0, "resume failed:\n" + resumed.stderr

    # The recovered log must be fully valid...
    assert logmod.fsck(victim_log) == []
    # ...with exactly the recorded reference action sequence.
    final_actions = action_sequence_from_log(victim_log)
    assert final_actions == ref_actions
    # ...and the final kv state must equal the uninterrupted run.
    final_kv = runner.store_from_log(victim_log)
    assert final_kv == ref["kv"]
    assert final_kv["answer"] == ref["kv"]["answer"]


@pytest.mark.parametrize("terminator", [b"\n", b""])
def test_resume_on_completed_log_is_noop(tmp_path, terminator):
    path = tmp_path / "run.jsonl"
    p = str(path)
    runner.run(p, checkpoint_every=5)
    before = path.read_bytes().rstrip(b"\n") + terminator
    path.write_bytes(before)
    # A rewrite can preserve bytes while changing mtime.
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    stat = path.stat()
    out = subprocess.run(
        [sys.executable, "-m", "checkpoint_replay.runner", p, "--resume"],
        cwd=REPO, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == stat.st_mtime_ns
    assert path.stat().st_ino == stat.st_ino


@pytest.mark.parametrize("suffix", [b"", b'{"output": ["12', b'{"output": tru'])
def test_resume_removes_orphan_intent_and_torn_suffix(tmp_path, suffix):
    ref_path = tmp_path / "reference.jsonl"
    ref = runner.run(ref_path)
    path = tmp_path / "run.jsonl"
    lines = ref_path.read_bytes().splitlines(keepends=True)
    prefix = b"".join(lines[:2])
    path.write_bytes(prefix + lines[2] + suffix)

    resumed = runner.run(path, resume=True)

    assert resumed["kv"] == ref["kv"]
    assert len(resumed["actions"]) == 19
    assert path.read_bytes().startswith(prefix)
    assert logmod.fsck(path) == []
    assert action_sequence_from_log(path) == action_sequence_from_log(ref_path)


def test_resume_preserves_complete_result_without_final_newline(tmp_path, monkeypatch):
    ref_path = tmp_path / "reference.jsonl"
    ref = runner.run(ref_path)
    path = tmp_path / "run.jsonl"
    step, result, *_ = ref_path.read_bytes().splitlines(keepends=True)
    path.write_bytes(step + result[:-1])
    call_tool = runner.call_tool

    def reject_reexecuted_search(tool, args, store):
        assert tool != "search"
        return call_tool(tool, args, store)

    monkeypatch.setattr(runner, "call_tool", reject_reexecuted_search)
    resumed = runner.run(path, resume=True)
    assert resumed["kv"] == ref["kv"]
    assert path.read_bytes().startswith(step + result)
    assert logmod.fsck(path) == []


@pytest.mark.parametrize("content", [
    b'{"type": "check\n',  # newline-terminated corruption
    b'{"x": }',  # malformed JSON even without a newline
    b'{"type":"done","seq":4}',  # complete object with a sequence gap
    b'{"type":[],"seq":0}',  # complete object with invalid type
    b'{"type":"step","seq":0}',  # malformed orphan intent
    b'{"type":"step","seq":0,"tool":"calc","args":[],"rng_state":[]}',
    b'{"type":"done","seq":0}\n{"type":"done","seq":1}\n',
    b'{"type":"done","seq":0}\n{"type":',  # writer cannot append after done
    b'{"type":"step","seq":0,"tool":"calc","args":{},"rng_state":[]}\n'
    b'{"type":"checkpoint","seq":1,"snapshot":{}}\n',
    b'{"type":"checkpoint","seq":4,"snapshot":{}}\n{"type":',
    b'{"seq":0}\n{"type":',
])
def test_rejected_resume_leaves_log_unchanged(tmp_path, content):
    path = tmp_path / "run.jsonl"
    path.write_bytes(content)
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    stat = path.stat()

    with pytest.raises(RuntimeError, match="failed fsck"):
        runner.run(path, resume=True)

    assert path.read_bytes() == content
    assert path.stat().st_mtime_ns == stat.st_mtime_ns



def test_invalid_checkpoint_leaves_torn_suffix_untouched(tmp_path):
    path = tmp_path / "run.jsonl"
    content = b'{"type":"checkpoint","seq":0,"snapshot":{"pc":0,"scratch":{}}}\n{"type":'
    path.write_bytes(content)

    with pytest.raises(RuntimeError, match="invalid agent checkpoint state"):
        runner.run(path, resume=True)

    assert path.read_bytes() == content


def test_torn_candidate_classifies_each_byte_cut_of_a_json_record():
    record = json.dumps({"args": [True, False, None, -42, 1.1e-10, "Ω", "café"]})
    for end in range(1, len(record)):
        assert logmod._looks_torn(record[:end].encode()), record[:end]
    assert not logmod._looks_torn(record.encode())
