"""Backup recovery verification (PITR drill).

The on-duty operator picks a named restore point created *before* an
erroneous write.  Each verification run:

1. cleans up any leftover throwaway instance (also from a previous process,
   e.g. when the service was restarted mid-verification);
2. makes a **fresh copy of the original base backup** and of the WAL archive
   (the real archive is mounted read-only and is never modified — the
   "missing WAL segment" simulation deletes the segment from the copy only);
3. starts an isolated throwaway PostgreSQL instance from that copy
   (separate data dir, unix socket only, archiving disabled, replaying from
   its own archive copy) with ``recovery_target_name`` + ``pause``;
4. confirms recovery actually **paused at the selected point**, reads the
   drill count (``deploy_count``) from that instance, and only then reports
   通过, listing the count and the actual replay position;
5. reports 未通过 with the reason when the archive is short of the required
   WAL or the run times out, and always cleans the instance up afterwards.

Only one verification runs at a time; the online row-lock drill is
unaffected (the verification runs in a worker thread and never touches the
live database).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .config import settings
from .drill import iso, utcnow

logger = logging.getLogger("lockdrill.recovery")

DEPLOY_COUNT_TABLE = "deploy_count"
DEPLOY_COUNT_ROW_ID = 1
MANIFEST_NAME = "manifest.json"

_SAFE_POINT_NAME = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_.\-]*\Z")


class RecoveryError(Exception):
    """Base class for recovery-verification failures (shown as 未通过)."""

    status_code = 400

    def __init__(self, message: str, *, log_excerpt: str | None = None) -> None:
        super().__init__(message)
        self.log_excerpt = log_excerpt


class RecoveryBusy(RecoveryError):
    status_code = 409


class RecoveryNotReady(RecoveryError):
    """Backup assets (base backup / manifest) are not available yet."""

    status_code = 412


class RecoveryTimeout(RecoveryError):
    status_code = 504


# ---------------------------------------------------------------------------
# LSN helpers
# ---------------------------------------------------------------------------


def parse_lsn(text: str) -> int:
    """Parse a PostgreSQL LSN string (``X/YYYYYYYY``) into an integer."""
    hi, sep, lo = str(text).strip().partition("/")
    if not sep or not hi or not lo:
        raise ValueError(f"invalid LSN: {text!r}")
    return (int(hi, 16) << 32) + int(lo, 16)


def format_lsn(value: int) -> str:
    return f"{value >> 32:X}/{value & 0xFFFFFFFF:X}"


def wal_segment_name(lsn: int, seg_size: int, timeline: int = 1) -> str:
    """Name of the WAL segment file containing ``lsn``."""
    segno = lsn // seg_size
    per_id = 0x100000000 // seg_size
    return f"{timeline:08X}{segno // per_id:08X}{segno % per_id:08X}"


# ---------------------------------------------------------------------------
# Backup manifest (written by backup/provision.sh)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RestorePoint:
    name: str
    lsn: int
    expected_count: int

    @property
    def lsn_text(self) -> str:
        return format_lsn(self.lsn)


@dataclass(frozen=True)
class BackupManifest:
    path: Path
    created_at: str | None
    base_backup: str
    wal_archive: str | None
    wal_segment_size: int
    timeline: int
    database: str
    user: str
    restore_points: tuple[RestorePoint, ...]
    post_point_count: int | None
    final_lsn_text: str | None
    final_segment: str | None

    def point(self, name: str) -> RestorePoint:
        for point in self.restore_points:
            if point.name == name:
                return point
        known = "、".join(p.name for p in self.restore_points)
        raise RecoveryError(f"未知的恢复点 {name!r}（备份清单中只有：{known}）。")

    def summary(self) -> dict[str, Any]:
        return {
            "created_at": self.created_at,
            "base_backup": self.base_backup,
            "wal_archive": self.wal_archive,
            "wal_segment_size": self.wal_segment_size,
            "database": self.database,
            "post_point_count": self.post_point_count,
            "final_lsn": self.final_lsn_text,
            "final_segment": self.final_segment,
            "restore_points": [
                {
                    "name": p.name,
                    "lsn": p.lsn_text,
                    "expected_count": p.expected_count,
                }
                for p in self.restore_points
            ],
        }


def load_manifest() -> BackupManifest:
    path = Path(settings.backup_dir) / MANIFEST_NAME
    if not path.is_file():
        raise RecoveryNotReady(
            f"备份资产尚未生成（未找到 {path}）。"
            "请用 docker compose 启动，backup 服务会自动生成基础备份、WAL 归档与恢复点。"
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RecoveryError(f"备份清单 {path} 无法解析：{exc}") from exc

    points: list[RestorePoint] = []
    for item in raw.get("restore_points", []):
        name = str(item.get("name", ""))
        if not _SAFE_POINT_NAME.match(name):
            raise RecoveryError(f"备份清单中的恢复点名非法：{name!r}")
        try:
            points.append(
                RestorePoint(
                    name=name,
                    lsn=parse_lsn(str(item["lsn"])),
                    expected_count=int(item["expected_count"]),
                )
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise RecoveryError(f"备份清单中的恢复点记录不完整：{item!r}（{exc}）") from exc
    if not points:
        raise RecoveryError(f"备份清单 {path} 中没有任何恢复点。")

    return BackupManifest(
        path=path,
        created_at=raw.get("created_at"),
        base_backup=str(raw.get("base_backup", "base")),
        wal_archive=raw.get("wal_archive"),
        wal_segment_size=int(raw.get("wal_segment_size", 16 * 1024 * 1024)),
        timeline=int(raw.get("timeline", 1)),
        database=str(raw.get("database", "drill")),
        user=str(raw.get("user", "drill")),
        restore_points=tuple(points),
        post_point_count=raw.get("post_point_count"),
        final_lsn_text=raw.get("final_lsn"),
        final_segment=raw.get("final_segment"),
    )


def archive_file_count() -> int | None:
    """Number of files currently in the live WAL archive (best effort)."""
    try:
        return sum(1 for p in Path(settings.wal_archive_dir).iterdir() if p.is_file())
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Verdict (pure function, unit-tested)
# ---------------------------------------------------------------------------


def evaluate_run(
    point: RestorePoint,
    seg_size: int,
    *,
    in_recovery: bool,
    paused: bool,
    replay_lsn: int | None,
    count: int | None,
) -> list[str]:
    """Return the list of problems; empty means the verification passed."""
    problems: list[str] = []
    if not in_recovery:
        problems.append("临时实例已脱离恢复状态，未停在所选恢复点")
    if not paused:
        problems.append("恢复未在所选恢复点暂停")
    if replay_lsn is None:
        problems.append("读不到实际重放位置")
    elif replay_lsn // seg_size != point.lsn // seg_size:
        problems.append(
            f"实际重放位置 {format_lsn(replay_lsn)} 与恢复点 {point.lsn_text} 不在同一 WAL 段"
        )
    if count is None:
        problems.append("未能从临时实例读出演练计数")
    elif count != point.expected_count:
        problems.append(
            f"演练计数 {count} 与该恢复点应有值 {point.expected_count} 不一致"
        )
    return problems


# ---------------------------------------------------------------------------
# One verification run
# ---------------------------------------------------------------------------


@dataclass
class VerifyRun:
    id: str
    point_name: str
    simulate_missing_wal: bool
    status: str = "running"  # running | passed | failed
    reason: str | None = None
    started_at: dt.datetime = field(default_factory=utcnow)
    finished_at: dt.datetime | None = None
    steps: list[dict[str, str]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    done: threading.Event = field(default_factory=threading.Event)

    def step(self, text: str) -> None:
        self.steps.append({"ts": iso(utcnow()), "text": text})
        logger.info("verify %s: %s", self.id[:8], text)

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "point": self.point_name,
            "simulate_missing_wal": self.simulate_missing_wal,
            "status": self.status,
            "reason": self.reason,
            "started_at": iso(self.started_at),
            "finished_at": iso(self.finished_at),
            "steps": list(self.steps),
            "result": self.result,
        }


# ---------------------------------------------------------------------------
# Process / filesystem helpers
# ---------------------------------------------------------------------------


def _pg_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"  # deterministic server log messages for classification
    env["PATH"] = str(settings.recovery_pg_bin) + os.pathsep + env.get("PATH", "")
    return env


def _pg_ctl() -> str:
    return str(Path(settings.recovery_pg_bin) / "pg_ctl")


def _copy_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["cp", "-a", f"{src}/.", str(dst)],
            check=True,
            timeout=300,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RecoveryError(f"复制 {src} 失败：{exc.stderr or exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RecoveryTimeout(f"复制 {src} 超时") from exc


def _dir_size_mb(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return round(total / 1024 / 1024)


def _postmaster_pid(data_dir: Path) -> int | None:
    try:
        first = (data_dir / "postmaster.pid").read_text().splitlines()[0]
        return int(first.strip())
    except (OSError, ValueError, IndexError):
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pid_is_ours(pid: int, workdir: Path) -> bool:
    """True if /proc shows the process belongs to this work dir.

    Guards the kill fallback against pid reuse.  When /proc is unavailable
    we cannot prove otherwise and answer True (the pid file came from our
    own data directory).
    """
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return True
    return str(workdir).encode() in cmdline


def _log_tail(log_file: Path, limit: int = 8192) -> str:
    try:
        with log_file.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _classify_failure(workdir: Path) -> RecoveryError:
    """Build the failure reason from the throwaway instance's server log."""
    tail = _log_tail(workdir / "server.log")
    low = tail.lower()
    excerpt = tail.strip()[-3000:] or None
    if "recovery ended before configured recovery target was reached" in low:
        return RecoveryError(
            "归档缺少到达所选恢复点所需的 WAL 段，恢复在到达目标前结束。",
            log_excerpt=excerpt,
        )
    if "could not locate a valid checkpoint record" in low:
        return RecoveryError(
            "基础备份缺少达到一致状态所需的 WAL。",
            log_excerpt=excerpt,
        )
    if (
        "could not restore" in low
        or "cannot stat" in low
        or "no such file or directory" in low
    ):
        return RecoveryError(
            "restore_command 找不到所需的 WAL 段（归档缺档）。",
            log_excerpt=excerpt,
        )
    if excerpt:
        return RecoveryError("临时实例未能到达恢复点。", log_excerpt=excerpt)
    return RecoveryError("临时实例未能到达恢复点（没有可用的实例日志）。")


def _write_recovery_conf(data_dir: Path, workdir: Path, archive_dir: Path, point: RestorePoint) -> None:
    conf = data_dir / "postgresql.auto.conf"
    with conf.open("a", encoding="utf-8") as fh:
        fh.write("\n# --- lockdrill recovery verification instance ---\n")
        fh.write(f"restore_command = 'cp {archive_dir}/%f %p'\n")
        fh.write(f"recovery_target_name = '{point.name}'\n")
        fh.write("recovery_target_action = 'pause'\n")
        fh.write("archive_mode = off\n")
        fh.write("listen_addresses = ''\n")
        fh.write(f"unix_socket_directories = '{workdir}'\n")
        fh.write(f"port = {settings.recovery_instance_port}\n")
        fh.write("hot_standby = on\n")
        fh.write("fsync = off\n")
    (data_dir / "recovery.signal").touch()


def _cleanup_instance(workdir: Path, report=lambda _msg: None) -> None:
    """Stop the throwaway instance (if still alive) and remove the work dir.

    Best effort: never raises.  Used after every run and at startup, so a
    verification interrupted by a service restart is cleaned up before the
    next attempt starts again from the original backup.
    """
    data_dir = workdir / "data"
    pid = _postmaster_pid(data_dir)
    if pid is not None and _pid_alive(pid) and _pid_is_ours(pid, workdir):
        try:
            subprocess.run(
                [
                    _pg_ctl(),
                    "-D",
                    str(data_dir),
                    "-m",
                    "fast",
                    "-w",
                    "-t",
                    str(int(settings.recovery_stop_timeout_seconds)),
                    "stop",
                ],
                timeout=settings.recovery_stop_timeout_seconds + 15,
                capture_output=True,
                text=True,
                env=_pg_env(),
            )
        except Exception:
            logger.exception("pg_ctl stop failed for %s", data_dir)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            for _ in range(50):
                if not _pid_alive(pid):
                    break
                time.sleep(0.1)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            for _ in range(50):
                if not _pid_alive(pid):
                    break
                time.sleep(0.1)
        report("已停止临时实例")
    shutil.rmtree(workdir, ignore_errors=True)
    if workdir.exists():
        # Files may linger briefly after the postmaster exits; retry once.
        time.sleep(0.2)
        shutil.rmtree(workdir, ignore_errors=True)
    if workdir.exists():
        logger.warning("could not fully remove %s", workdir)


# ---------------------------------------------------------------------------
# The verifier: one run at a time
# ---------------------------------------------------------------------------


class RecoveryVerifier:
    def __init__(self) -> None:
        self._run_lock = threading.Lock()  # one verification at a time
        self._state_lock = threading.Lock()
        self._current: VerifyRun | None = None
        self._last: VerifyRun | None = None

    # -- registry ---------------------------------------------------------
    def get(self, run_id: str) -> VerifyRun | None:
        with self._state_lock:
            for run in (self._current, self._last):
                if run is not None and run.id == run_id:
                    return run
        return None

    def current_or_last(self) -> VerifyRun | None:
        with self._state_lock:
            return self._current or self._last

    def wait(self, run_id: str, timeout: float | None = None) -> VerifyRun | None:
        run = self.get(run_id)
        if run is not None:
            run.done.wait(timeout)
        return run

    # -- lifecycle ----------------------------------------------------------
    def start(self, point_name: str, simulate_missing_wal: bool) -> VerifyRun:
        manifest = load_manifest()
        point = manifest.point(point_name)
        if not self._run_lock.acquire(blocking=False):
            raise RecoveryBusy(
                "已有验证正在进行，一次只运行一项验证；请等待其完成后再试。"
            )
        run = VerifyRun(uuid.uuid4().hex, point.name, bool(simulate_missing_wal))
        with self._state_lock:
            self._current = run
        thread = threading.Thread(
            target=self._execute_guarded,
            args=(run, manifest, point),
            name=f"recovery-verify-{run.id[:8]}",
            daemon=True,
        )
        thread.start()
        return run

    def preclean(self, report=lambda _msg: None) -> bool:
        """Remove a leftover throwaway instance, if any. Returns True if one
        was found (used at startup and before every run)."""
        workdir = Path(settings.recovery_work_dir)
        if not workdir.exists():
            return False
        _cleanup_instance(workdir, report)
        return True

    def shutdown(self) -> None:
        self.preclean()

    # -- execution ----------------------------------------------------------
    def _execute_guarded(
        self, run: VerifyRun, manifest: BackupManifest, point: RestorePoint
    ) -> None:
        workdir = Path(settings.recovery_work_dir)
        try:
            self._execute(run, manifest, point)
        except RecoveryError as exc:
            run.status = "failed"
            run.reason = str(exc)
            if exc.log_excerpt:
                run.result = dict(run.result or {}, log_excerpt=exc.log_excerpt)
        except Exception as exc:  # defensive: never leak a stuck "running"
            logger.exception("verification %s crashed", run.id)
            run.status = "failed"
            run.reason = f"验证过程异常：{type(exc).__name__}: {exc}"
        finally:
            try:
                _cleanup_instance(workdir, run.step)
                run.step("临时实例已停止并清理")
            except Exception:
                logger.exception("cleanup failed for verification %s", run.id)
            run.finished_at = utcnow()
            run.done.set()
            with self._state_lock:
                self._last = run
                self._current = None
            self._run_lock.release()

    def _execute(
        self, run: VerifyRun, manifest: BackupManifest, point: RestorePoint
    ) -> None:
        deadline = time.monotonic() + settings.recovery_verify_timeout_seconds
        workdir = Path(settings.recovery_work_dir)
        data_dir = workdir / "data"
        archive_dir = workdir / "walarchive"

        # 1. Clean up any leftover instance (previous run or a restart).
        if self.preclean(report=run.step):
            run.step("已清理上次验证遗留的临时实例，本次从原备份重新开始")
        workdir.mkdir(parents=True, exist_ok=True)

        # 2. Fresh copy of the ORIGINAL base backup.
        src = Path(settings.backup_dir) / manifest.base_backup
        if not src.is_dir():
            raise RecoveryError(f"基础备份目录不存在：{src}")
        _copy_tree(src, data_dir)
        os.chmod(data_dir, 0o700)
        for sub in ("pg_wal", "pg_tblspc"):
            if (data_dir / sub).is_dir():
                os.chmod(data_dir / sub, 0o700)
        run.step(f"已从原备份复制数据目录（约 {_dir_size_mb(data_dir)} MB）")
        self._check_deadline(deadline)

        # 3. Copy the WAL archive; optionally drop the segment the target needs.
        archive_src = Path(settings.wal_archive_dir)
        if not archive_src.is_dir():
            raise RecoveryError(f"WAL 归档目录不存在：{archive_src}")
        _copy_tree(archive_src, archive_dir)
        seg_count = sum(1 for p in archive_dir.iterdir() if p.is_file())
        run.step(f"已复制 WAL 归档（{seg_count} 个文件，真实归档未改动）")
        if run.simulate_missing_wal:
            seg = wal_segment_name(point.lsn, manifest.wal_segment_size, manifest.timeline)
            victim = archive_dir / seg
            if victim.exists():
                victim.unlink()
                run.step(
                    f"模拟缺档：已从临时副本移除到达该点所需的 WAL 段 {seg}"
                )
            else:
                run.step(f"模拟缺档：归档副本中本就没有 {seg}（按缺档处理）")
        self._check_deadline(deadline)

        # 4. Recovery configuration for the isolated instance.
        _write_recovery_conf(data_dir, workdir, archive_dir, point)
        run.step(
            "已写入恢复配置："
            f"recovery_target_name='{point.name}'，recovery_target_action=pause，"
            "仅监听临时目录 socket，归档已关闭"
        )

        # 5. Start the throwaway instance from the copied backup.
        log_file = workdir / "server.log"
        start_timeout = settings.recovery_ready_timeout_seconds
        try:
            proc = subprocess.run(
                [
                    _pg_ctl(),
                    "-D",
                    str(data_dir),
                    "-l",
                    str(log_file),
                    "-w",
                    "-t",
                    str(int(start_timeout)),
                    "start",
                ],
                timeout=start_timeout + 15,
                capture_output=True,
                text=True,
                env=_pg_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise RecoveryTimeout(
                f"临时实例启动超时（>{int(start_timeout)}s）。",
                log_excerpt=_log_tail(log_file).strip()[-3000:] or None,
            ) from exc
        if proc.returncode != 0:
            raise _classify_failure(workdir)
        run.step(
            f"临时实例已启动（隔离数据目录，socket 端口 {settings.recovery_instance_port}），"
            "正在重放 WAL"
        )

        # 6. Wait until recovery pauses at the target, then read the count
        #    from that instance.
        observation = self._await_and_observe(run, workdir, manifest, deadline)

        # 7. Verdict: only "passed" once the stop position is confirmed and
        #    the count was read from the throwaway instance.
        problems = evaluate_run(
            point,
            manifest.wal_segment_size,
            in_recovery=observation["in_recovery"],
            paused=observation["paused"],
            replay_lsn=observation["replay_lsn"],
            count=observation["count"],
        )
        run.result = {
            "count": observation["count"],
            "expected_count": point.expected_count,
            "replay_lsn": (
                format_lsn(observation["replay_lsn"])
                if observation["replay_lsn"] is not None
                else None
            ),
            "point_lsn": point.lsn_text,
            "in_recovery": observation["in_recovery"],
            "paused": observation["paused"],
            "log_excerpt": _log_tail(log_file).strip()[-3000:] or None,
        }
        if problems:
            run.status = "failed"
            run.reason = "；".join(problems)
            run.step("判定：未通过 —— " + run.reason)
        else:
            run.status = "passed"
            run.step(
                f"判定：通过 —— 停在 {point.name}，演练计数 {observation['count']}，"
                f"实际重放位置 {run.result['replay_lsn']}"
            )

    def _check_deadline(self, deadline: float) -> None:
        if time.monotonic() > deadline:
            raise RecoveryTimeout(
                f"验证超时（>{int(settings.recovery_verify_timeout_seconds)}s）。"
            )

    def _await_and_observe(
        self,
        run: VerifyRun,
        workdir: Path,
        manifest: BackupManifest,
        deadline: float,
    ) -> dict[str, Any]:
        ready_deadline = min(
            deadline, time.monotonic() + settings.recovery_ready_timeout_seconds
        )
        dsn = (
            f"host={workdir} port={settings.recovery_instance_port} "
            f"dbname={manifest.database} user={manifest.user} connect_timeout=3"
        )
        last_note = "临时实例尚未接受连接"
        while True:
            if time.monotonic() > ready_deadline:
                raise RecoveryTimeout(
                    f"等待恢复到达恢复点超时（>"
                    f"{int(settings.recovery_ready_timeout_seconds)}s）。"
                    f"最后状态：{last_note}",
                    log_excerpt=_log_tail(workdir / "server.log").strip()[-3000:] or None,
                )
            pid = _postmaster_pid(workdir / "data")
            try:
                with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
                    row = conn.execute(
                        """
                        SELECT pg_is_in_recovery() AS in_recovery,
                               pg_is_wal_replay_paused() AS paused,
                               pg_last_wal_replay_lsn()::text AS replay_lsn
                        """
                    ).fetchone()
                    if row["paused"]:
                        try:
                            count_row = conn.execute(
                                f"SELECT value FROM {DEPLOY_COUNT_TABLE} WHERE id = %s",
                                (DEPLOY_COUNT_ROW_ID,),
                            ).fetchone()
                        except Exception as exc:
                            raise RecoveryError(
                                f"无法在临时实例中读出演练计数："
                                f"{type(exc).__name__}: {exc}"
                            ) from exc
                        count = count_row["value"] if count_row else None
                        run.step(
                            f"恢复已在目标点暂停，实际重放位置 {row['replay_lsn']}"
                        )
                        run.step(f"已从临时实例读出演练计数 = {count}")
                        return {
                            "in_recovery": row["in_recovery"],
                            "paused": row["paused"],
                            "replay_lsn": (
                                parse_lsn(row["replay_lsn"])
                                if row["replay_lsn"]
                                else None
                            ),
                            "count": count,
                        }
                    last_note = f"恢复尚未到达目标点（in_recovery={row['in_recovery']}）"
            except RecoveryError:
                raise
            except Exception as exc:
                last_note = f"{type(exc).__name__}: {exc}"
            if pid is None or not _pid_alive(pid):
                raise _classify_failure(workdir)
            time.sleep(0.3)


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

verifier = RecoveryVerifier()
