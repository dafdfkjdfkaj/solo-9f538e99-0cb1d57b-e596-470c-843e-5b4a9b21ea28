"""Tests for the recovery verification (PITR drill).

Pure unit tests run anywhere.  The end-to-end tests need the real assets
(base backup + WAL archive + manifest + PostgreSQL 16 binaries) and are
enabled with ``RECOVERY_E2E=1`` — inside the compose web container:

    docker compose exec web env RECOVERY_E2E=1 python -m pytest tests/test_recovery.py -q
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import time

import pytest

SEG = 16 * 1024 * 1024  # 16MB default WAL segment size


@pytest.fixture()
def recovery_module(tmp_path, monkeypatch):
    """A fresh app.recovery with all paths redirected into tmp_path."""
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "backup"))
    monkeypatch.setenv("WAL_ARCHIVE_DIR", str(tmp_path / "walarchive"))
    monkeypatch.setenv("RECOVERY_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("RECOVERY_PG_BIN", "/nonexistent")
    for name in list(sys.modules):
        if name.startswith("app."):
            del sys.modules[name]
    import app.config
    import app.recovery

    importlib.reload(app.config)
    recovery = importlib.reload(app.recovery)
    return recovery


def _write_manifest(recovery, tmp_path, points=None):
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / "base").mkdir(exist_ok=True)
    manifest = {
        "version": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "base_backup": "base",
        "wal_archive": str(tmp_path / "walarchive"),
        "wal_segment_size": SEG,
        "database": "drill",
        "user": "drill",
        "restore_points": points
        or [
            {"name": "before_miswrite_1", "lsn": "0/1F00028", "expected_count": 100},
            {"name": "before_miswrite_2", "lsn": "0/2A00080", "expected_count": 200},
        ],
        "post_point_count": 999,
        "final_lsn": "0/2B00000",
        "final_segment": "000000010000000000000002",
    }
    (backup_dir / "manifest.json").write_text(json.dumps(manifest))
    return manifest


# ---------------------------------------------------------------------------
# LSN helpers
# ---------------------------------------------------------------------------


def test_lsn_roundtrip(recovery_module):
    r = recovery_module
    assert r.parse_lsn("0/0") == 0
    assert r.parse_lsn("1/0") == 0x100000000
    assert r.parse_lsn("0/1F00028") == 0x1F00028
    assert r.format_lsn(0x1F00028) == "0/1F00028"
    assert r.format_lsn(r.parse_lsn("3/ABC123")) == "3/ABC123"
    with pytest.raises(ValueError):
        r.parse_lsn("not-an-lsn")


def test_wal_segment_name(recovery_module):
    r = recovery_module
    assert r.wal_segment_name(0, SEG) == "000000010000000000000000"
    assert r.wal_segment_name(SEG - 1, SEG) == "000000010000000000000000"
    assert r.wal_segment_name(SEG, SEG) == "000000010000000000000001"
    assert r.wal_segment_name(256 * SEG, SEG) == "000000010000000100000000"
    assert r.wal_segment_name(0x1F00028, SEG) == "000000010000000000000001"
    # non-default segment size
    assert r.wal_segment_name(0, 1024 * 1024 * 1024) == "000000010000000000000000"
    assert (
        r.wal_segment_name(1024 * 1024 * 1024, 1024 * 1024 * 1024)
        == "000000010000000000000001"
    )


# ---------------------------------------------------------------------------
# Verdict logic
# ---------------------------------------------------------------------------


def _point(recovery_module, lsn=0x1F00028, expected=100):
    return recovery_module.RestorePoint(
        name="before_miswrite_1", lsn=lsn, expected_count=expected
    )


def test_evaluate_pass(recovery_module):
    r = recovery_module
    problems = r.evaluate_run(
        _point(r),
        SEG,
        in_recovery=True,
        paused=True,
        replay_lsn=0x1F00028,
        count=100,
    )
    assert problems == []


def test_evaluate_tolerates_record_boundary_offset(recovery_module):
    r = recovery_module
    # pg_create_restore_point's LSN and pg_last_wal_replay_lsn can differ by
    # the restore-point record length; same segment is what matters.
    problems = r.evaluate_run(
        _point(r),
        SEG,
        in_recovery=True,
        paused=True,
        replay_lsn=0x1F00028 - 48,
        count=100,
    )
    assert problems == []


def test_evaluate_rejects_wrong_segment(recovery_module):
    r = recovery_module
    problems = r.evaluate_run(
        _point(r),
        SEG,
        in_recovery=True,
        paused=True,
        replay_lsn=0x1F00028 + SEG,  # one segment too far
        count=100,
    )
    assert any("WAL 段" in p for p in problems)


def test_evaluate_rejects_wrong_count_and_not_paused(recovery_module):
    r = recovery_module
    problems = r.evaluate_run(
        _point(r),
        SEG,
        in_recovery=False,
        paused=False,
        replay_lsn=0x1F00028,
        count=999,  # the post-miswrite value must not show up at the point
    )
    assert any("恢复状态" in p for p in problems)
    assert any("暂停" in p for p in problems)
    assert any("999" in p for p in problems)


def test_evaluate_rejects_missing_observations(recovery_module):
    r = recovery_module
    problems = r.evaluate_run(
        _point(r),
        SEG,
        in_recovery=True,
        paused=True,
        replay_lsn=None,
        count=None,
    )
    assert any("重放位置" in p for p in problems)
    assert any("计数" in p for p in problems)


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_load_and_point_lookup(recovery_module, tmp_path):
    r = recovery_module
    _write_manifest(r, tmp_path)
    manifest = r.load_manifest()
    assert [p.name for p in manifest.restore_points] == [
        "before_miswrite_1",
        "before_miswrite_2",
    ]
    assert manifest.restore_points[0].lsn == 0x1F00028
    assert manifest.restore_points[0].lsn_text == "0/1F00028"
    assert manifest.restore_points[1].expected_count == 200
    assert manifest.post_point_count == 999
    assert manifest.point("before_miswrite_2").expected_count == 200
    with pytest.raises(r.RecoveryError):
        manifest.point("nope")


def test_manifest_missing_is_not_ready(recovery_module):
    r = recovery_module
    with pytest.raises(r.RecoveryNotReady):
        r.load_manifest()


def test_manifest_rejects_unsafe_point_name(recovery_module, tmp_path):
    r = recovery_module
    _write_manifest(
        r,
        tmp_path,
        points=[{"name": "bad'\nlisten_addresses='x", "lsn": "0/10", "expected_count": 1}],
    )
    with pytest.raises(r.RecoveryError):
        r.load_manifest()


# ---------------------------------------------------------------------------
# One-at-a-time lock and preclean
# ---------------------------------------------------------------------------


def test_only_one_verification_at_a_time(recovery_module, tmp_path):
    r = recovery_module
    _write_manifest(r, tmp_path)
    verifier = r.RecoveryVerifier()
    # Hold the run lock: a new verification must be refused.
    assert verifier._run_lock.acquire(blocking=False)
    try:
        with pytest.raises(r.RecoveryBusy):
            verifier.start("before_miswrite_1", False)
    finally:
        verifier._run_lock.release()


def test_preclean_removes_leftover_workdir(recovery_module, tmp_path):
    r = recovery_module
    workdir = tmp_path / "work"
    (workdir / "data").mkdir(parents=True)
    (workdir / "data" / "PG_VERSION").write_text("16\n")
    verifier = r.RecoveryVerifier()
    assert verifier.preclean() is True
    assert not workdir.exists()
    # Idempotent: nothing left to clean.
    assert verifier.preclean() is False


# ---------------------------------------------------------------------------
# End-to-end against the real assets (compose environment)
# ---------------------------------------------------------------------------

E2E = pytest.mark.skipif(
    os.environ.get("RECOVERY_E2E") != "1",
    reason="RECOVERY_E2E=1 not set; needs base backup + WAL archive + PG16 binaries",
)


@pytest.fixture()
def e2e_recovery():
    """Fresh app.recovery configured from the real environment.

    The unit tests above reload app.* with tmp_path settings; purge those
    leftovers so the e2e tests see the real BACKUP_DIR/WAL_ARCHIVE_DIR/...
    """
    for name in list(sys.modules):
        if name.startswith("app."):
            del sys.modules[name]
    import app.recovery as recovery

    return recovery


@E2E
def test_e2e_verify_both_restore_points(e2e_recovery):
    recovery = e2e_recovery

    manifest = recovery.load_manifest()
    assert len(manifest.restore_points) == 2
    assert (
        manifest.restore_points[0].expected_count
        != manifest.restore_points[1].expected_count
    )
    for point in manifest.restore_points:
        run = recovery.verifier.start(point.name, False)
        recovery.verifier.wait(run.id, timeout=240)
        snap = run.snapshot()
        assert snap["status"] == "passed", snap
        assert snap["result"]["count"] == point.expected_count
        assert snap["result"]["paused"] is True
        assert snap["result"]["in_recovery"] is True
        assert snap["result"]["replay_lsn"]
        # The throwaway instance is cleaned up after each run.
        assert not os.path.exists(recovery.settings.recovery_work_dir)


@E2E
def test_e2e_missing_wal_segment_fails_with_reason(e2e_recovery):
    recovery = e2e_recovery

    manifest = recovery.load_manifest()
    point = manifest.restore_points[0]
    run = recovery.verifier.start(point.name, True)
    recovery.verifier.wait(run.id, timeout=240)
    snap = run.snapshot()
    assert snap["status"] == "failed"
    assert "WAL" in snap["reason"]
    assert any("模拟缺档" in s["text"] for s in snap["steps"])
    # The real archive is untouched: the segment is still there.
    seg = recovery.wal_segment_name(
        point.lsn, manifest.wal_segment_size, manifest.timeline
    )
    assert (recovery.Path(recovery.settings.wal_archive_dir) / seg).exists()
    assert not os.path.exists(recovery.settings.recovery_work_dir)


@E2E
def test_e2e_restart_cleanup_before_retry(e2e_recovery):
    """A leftover throwaway instance (as after a mid-verification restart)
    must be cleaned before the next run starts from the original backup."""
    recovery = e2e_recovery

    manifest = recovery.load_manifest()
    point = manifest.restore_points[0]
    run = recovery.verifier.start(point.name, False)
    recovery.verifier.wait(run.id, timeout=240)
    assert run.status == "passed"

    # Simulate a restart that left the work dir (and its instance) behind.
    workdir = recovery.Path(recovery.settings.recovery_work_dir)
    (workdir / "data").mkdir(parents=True)
    (workdir / "data" / "PG_VERSION").write_text("16\n")
    assert recovery.verifier.preclean() is True
    assert not workdir.exists()

    again = recovery.verifier.start(point.name, False)
    recovery.verifier.wait(again.id, timeout=240)
    assert again.status == "passed"
    assert again.snapshot()["result"]["count"] == point.expected_count
