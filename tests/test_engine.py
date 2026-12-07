import os
import time

import pytest

from ultracopy.engine import CopyJob, State


def make_tree(root, n=5, size=300_000):
    root.mkdir()
    for i in range(n):
        (root / f"f{i}.bin").write_bytes(os.urandom(size))
    (root / "sub").mkdir()
    (root / "sub" / "empty.txt").write_bytes(b"")


def run(job):
    job.start()
    assert job.join(30)
    return job.snapshot()


def test_copies_tree_and_verifies(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    make_tree(src)
    s = run(CopyJob(src, dst, chunk=65536))
    assert s.state == State.DONE and s.fraction == 1.0 and not s.errors
    for f in src.rglob("*.*"):
        assert (dst / "src" / f.relative_to(src)).read_bytes() == f.read_bytes()
    assert not list(dst.rglob("*.ucpart"))


def test_conflict_skip_and_rename(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    make_tree(src, n=2)
    run(CopyJob(src, dst))
    s = run(CopyJob(src, dst, conflict="skip"))
    assert s.skipped == 3 and s.state == State.DONE
    run(CopyJob(src, dst, conflict="rename"))
    assert (dst / "src" / "f0 (1).bin").exists()


def test_cancel_leaves_no_partial_files(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    make_tree(src, n=6, size=2_000_000)
    job = CopyJob(src, dst, workers=1, chunk=65536)
    job.start()
    job.cancel()
    assert job.join(30)
    assert job.snapshot().state == State.CANCELLED
    assert not list(dst.rglob("*.ucpart"))


def test_pause_stops_progress_then_resumes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    make_tree(src, n=4, size=3_000_000)
    job = CopyJob(src, dst, workers=1, chunk=65536)
    job.start()
    job.pause()
    time.sleep(0.4)
    a = job.snapshot().bytes_done
    time.sleep(0.4)
    assert job.snapshot().bytes_done == a
    job.resume()
    assert job.join(30) and job.snapshot().state == State.DONE


def test_copying_into_itself_does_not_recurse(tmp_path):
    src = tmp_path / "src"
    make_tree(src, n=2)
    s = run(CopyJob(src, src / "backup"))
    assert s.state == State.DONE and s.files_total == 3


def test_same_path_rejected_and_bad_policy(tmp_path):
    (tmp_path / "a").mkdir()
    with pytest.raises(ValueError):
        CopyJob(tmp_path / "a", tmp_path / "a").start()
    with pytest.raises(ValueError):
        CopyJob(tmp_path, tmp_path, conflict="nope")
