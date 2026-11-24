# -*- coding: utf-8 -*-
"""业务服务：孔与统计段维护、按样号换交的原子版本化重算。

换交语义：一次上传的 CSV 代表该孔当前全套化验。以样号为主键与上一生效
版本比对，得到新增/消失/变更样号；化验行、逐段核查结果、底表结果在同一
事务内写入新版本，全部成功后才把 hole.effective_version_id 指向新版本，
旧版本保持只读快照，任何一步失败则整体回滚，旧底表照常可下载。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from .csvio import CsvError
from .db import get_db, open_db
from .tiling import Assay, SegmentVerdict, dumps_samples, evaluate_all


class ServiceError(ValueError):
    pass


@dataclass
class RecomputeResult:
    """手动重算请求的最终归宿（含并发去重后的复用/等待结果）。

    status:
      succeeded  本次核算成功（或复用了同版已有成功结果），version_id 为新版
      stale      提交时化验已换版或统计段已变更，结果已放弃，需要页面刷新
      failed     核算或保存失败，旧底表保留，原输入仍有效可重新提交
      pending    同版任务仍在其它进程执行且等待超时，旧底表不受影响
    """
    status: str
    version_id: Optional[int] = None
    message: str = ""
    reused: bool = False


# ---------------------------------------------------------------- 孔与统计段

def create_hole(code: str, name: str = "") -> int:
    conn = get_db()
    code = (code or "").strip()
    if not code:
        raise ServiceError("孔号不能为空")
    try:
        cur = conn.execute(
            "INSERT INTO hole(code, name) VALUES (?, ?)", (code, name.strip())
        )
        conn.commit()
        return cur.lastrowid
    except sqlite3.IntegrityError:
        raise ServiceError(f"孔号 {code} 已存在")


def list_holes() -> List[sqlite3.Row]:
    return get_db().execute(
        """
        SELECT h.*, (
            SELECT COUNT(*) FROM segment_def s WHERE s.hole_id = h.id
        ) AS segment_count, (
            SELECT COUNT(*) FROM assay_row r
            JOIN assay_version v ON v.id = r.version_id
            WHERE v.id = h.effective_version_id
        ) AS assay_count
        FROM hole h ORDER BY h.code
        """
    ).fetchall()


def get_hole(hole_id: int) -> Optional[sqlite3.Row]:
    return get_db().execute("SELECT * FROM hole WHERE id = ?", (hole_id,)).fetchone()


def list_segments(hole_id: int) -> List[sqlite3.Row]:
    return get_db().execute(
        "SELECT * FROM segment_def WHERE hole_id = ? ORDER BY seq", (hole_id,)
    ).fetchall()


def replace_segments(hole_id: int, segments: Sequence[Tuple[int, int]]) -> None:
    """整体替换统计段定义：(start_cm, end_cm) 列表，自动编号并校验。"""
    hole = get_hole(hole_id)
    if hole is None:
        raise ServiceError("钻孔不存在")
    cleaned: List[Tuple[int, int]] = []
    for i, (s, e) in enumerate(segments, start=1):
        if not isinstance(s, int) or not isinstance(e, int):
            raise ServiceError(f"第 {i} 段：厘米值必须是整数")
        if e <= s:
            raise ServiceError(f"第 {i} 段：止厘米必须大于起厘米")
        cleaned.append((s, e))
    # 段间不允许重叠（底表深度段应互斥；相邻相接允许）。
    ordered = sorted(cleaned)
    for (s1, e1), (s2, e2) in zip(ordered, ordered[1:]):
        if s2 < e1:
            raise ServiceError(f"统计段重叠：[{s1},{e1}) 与 [{s2},{e2})")

    from flask import current_app
    conn = open_db(current_app.config["DATABASE"])
    try:
        conn.execute("BEGIN IMMEDIATE")  # 独立连接写锁，避免多线程共享连接串事务
        conn.execute("DELETE FROM segment_def WHERE hole_id = ?", (hole_id,))
        conn.executemany(
            "INSERT INTO segment_def(hole_id, seq, start_cm, end_cm) VALUES (?,?,?,?)",
            [(hole_id, i, s, e) for i, (s, e) in enumerate(ordered, start=1)],
        )
        conn.commit()
    except sqlite3.DatabaseError as exc:  # pragma: no cover - 兜底
        conn.rollback()
        raise ServiceError(f"统计段保存失败：{exc}")
    finally:
        conn.close()

    # 段定义变了，基于当前生效化验重算一版（若无化验则跳过）。
    rows = latest_assays(hole_id)
    if rows:
        recompute(hole_id, change_note="统计段调整后重算")

# ---------------------------------------------------------------- 版本与化验

def latest_version(hole_id: int) -> Optional[sqlite3.Row]:
    hole = get_hole(hole_id)
    if hole is None or hole["effective_version_id"] is None:
        return None
    return get_db().execute(
        "SELECT * FROM assay_version WHERE id = ?", (hole["effective_version_id"],)
    ).fetchone()


def list_versions(hole_id: int) -> List[sqlite3.Row]:
    return get_db().execute(
        "SELECT * FROM assay_version WHERE hole_id = ? ORDER BY seq DESC", (hole_id,)
    ).fetchall()


def latest_assays(hole_id: int) -> List[Assay]:
    hole = get_hole(hole_id)
    if hole is None or hole["effective_version_id"] is None:
        return []
    rows = get_db().execute(
        "SELECT * FROM assay_row WHERE version_id = ? ORDER BY start_cm, sample_no",
        (hole["effective_version_id"],),
    ).fetchall()
    return [
        Assay(r["sample_no"], r["start_cm"], r["end_cm"], r["grade_ppm"], bool(r["recheck"]))
        for r in rows
    ]


def list_results(version_id: int) -> List[sqlite3.Row]:
    return get_db().execute(
        "SELECT * FROM segment_result WHERE version_id = ? ORDER BY seq", (version_id,)
    ).fetchall()


def _next_version_seq(conn: sqlite3.Connection, hole_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM assay_version WHERE hole_id = ?",
        (hole_id,),
    ).fetchone()
    return row["next_seq"]


def _diff_by_sample(old: Sequence[Assay], new: Sequence[Assay]) -> Tuple[int, int, int]:
    """按样号比对两套化验：返回 (新增, 消失, 变更) 计数。"""
    old_map = {a.sample_no: a for a in old}
    new_map = {a.sample_no: a for a in new}
    added = [k for k in new_map if k not in old_map]
    removed = [k for k in old_map if k not in new_map]
    changed = [
        k for k in (old_map.keys() & new_map.keys())
        if (
            old_map[k].start_cm != new_map[k].start_cm
            or old_map[k].end_cm != new_map[k].end_cm
            or old_map[k].grade_ppm != new_map[k].grade_ppm
            or old_map[k].recheck != new_map[k].recheck
        )
    ]
    return len(added), len(removed), len(changed)


def _persist_version(
    conn: sqlite3.Connection,
    hole_id: int,
    assays: Sequence[Assay],
    verdicts: Sequence[SegmentVerdict],
    change_note: str,
    diff: Tuple[int, int, int],
) -> int:
    """在调用方事务内写入版本快照并翻转生效指针，返回新版本 id。"""
    seq = _next_version_seq(conn, hole_id)
    cur = conn.execute(
        """
        INSERT INTO assay_version(hole_id, seq, status, change_note,
                                  added_count, removed_count, changed_count)
        VALUES (?, ?, 'effective', ?, ?, ?, ?)
        """,
        (hole_id, seq, change_note, diff[0], diff[1], diff[2]),
    )
    version_id = cur.lastrowid
    conn.executemany(
        """
        INSERT INTO assay_row(version_id, sample_no, start_cm, end_cm, grade_ppm, recheck)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [(version_id, a.sample_no, a.start_cm, a.end_cm, a.grade_ppm, 1 if a.recheck else 0)
         for a in assays],
    )
    seg_rows = conn.execute(
        "SELECT id, seq, start_cm, end_cm FROM segment_def WHERE hole_id = ? ORDER BY seq",
        (hole_id,),
    ).fetchall()
    seg_by_seq = {r["seq"]: r for r in seg_rows}
    for v in verdicts:
        sd = seg_by_seq.get(v.seq)
        if sd is None:
            continue
        conn.execute(
            """
            INSERT INTO segment_result(
                version_id, segment_def_id, seq, start_cm, end_cm, status,
                grade_num, grade_den, recheck_cover_cm, covered_cm,
                sample_path_min, sample_path_max, grade_num_min, grade_num_max)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                version_id, sd["id"], v.seq, v.start_cm, v.end_cm, v.status,
                v.grade_num, v.grade_den, v.recheck_cover_cm, v.covered_cm,
                dumps_samples(v.samples_min), dumps_samples(v.samples_max),
                v.grade_num_min, v.grade_num_max,
            ),
        )
    # 旧生效版本降级；翻转指针——同一事务内原子完成。
    conn.execute(
        "UPDATE assay_version SET status = 'superseded' "
        "WHERE hole_id = ? AND id <> ? AND status = 'effective'",
        (hole_id, version_id),
    )
    conn.execute(
        "UPDATE hole SET effective_version_id = ? WHERE id = ?",
        (version_id, hole_id),
    )
    return version_id


def _cfg(name: str, default: float) -> float:
    """读 Flask 配置（测试可注入），否则读环境变量，再退回默认值。"""
    from flask import current_app
    try:
        return float(current_app.config.get(name, os.environ.get(name, default)))
    except (TypeError, ValueError):  # pragma: no cover - 兜底
        return float(default)


def _segments_fingerprint(segments: Sequence[sqlite3.Row]) -> str:
    """统计段定义指纹：任一段增删/改界都会变化，用于提交时的乐观复验。"""
    payload = "|".join(
        f"{r['seq']}:{r['start_cm']}:{r['end_cm']}" for r in segments
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class _Heartbeat(threading.Thread):
    """守护线程：核算期间定期刷新任务心跳。

    用独立连接短事务写心跳；线程随进程消失而消失，心跳停更即代表进程中断，
    其它进程可在超时后接管同一任务行。
    """

    def __init__(self, db_path: str, job_id: int, worker_id: str, interval: float):
        super().__init__(daemon=True, name=f"recompute-hb-{job_id}")
        self._db_path = db_path
        self._job_id = job_id
        self._worker_id = worker_id
        self._interval = interval
        self._stop = threading.Event()

    def run(self) -> None:
        conn = open_db(self._db_path)
        try:
            while not self._stop.is_set():
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "UPDATE recompute_job SET heartbeat_at = datetime('now'), "
                        "updated_at = datetime('now') WHERE id = ? AND worker_id = ?",
                        (self._job_id, self._worker_id),
                    )
                    conn.commit()
                except sqlite3.DatabaseError:
                    conn.rollback()
                # 首次立即续约，之后按间隔续约；被 stop 立即唤醒退出。
                if self._stop.wait(self._interval):
                    break
        finally:
            conn.close()

    def stop(self) -> None:
        self._stop.set()


def _worker_alive(worker_id: str) -> bool:
    """探测任务执行进程是否存活（worker_id 形如 '<pid>-<uuid>'）。

    进程存活时绝不接管其任务，避免调度抖动导致心跳暂时停更被误杀；
    只有进程确实消失（容器/worker 被杀死）才允许孤儿接管。
    线程级并发同处一个进程，PID 相同 -> 恒为存活，天然不会互相接管。
    """
    try:
        pid = int(worker_id.split("-", 1)[0])
    except (ValueError, IndexError):
        return True  # 无法解析时按存活处理，宁可等待也不误接管
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 进程存在但无权发信号
    except OSError:
        return True
    return True


def _claim_recompute_job(
    conn: sqlite3.Connection,
    hole_id: int,
    base_version_id: int,
    base_version_seq: int,
    fingerprint: str,
    worker_id: str,
    orphan_seconds: float,
) -> Optional[sqlite3.Row]:
    """在立即事务内认领 (孔, 依据版本) 对应的任务行。

    依赖 recompute_job(hole_id, base_version_id) 唯一约束与 SQLite 单写锁，
    多进程同时调用也只会有一个插入/接管成功，其余读到 running 行等待。
    返回 None 表示任务已被其它进程占用（调用方进入等待）。
    """
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        "SELECT * FROM recompute_job WHERE hole_id = ? AND base_version_id = ?",
        (hole_id, base_version_id),
    ).fetchone()
    now = "datetime('now')"
    if row is None:
        try:
            cur = conn.execute(
                "INSERT INTO recompute_job(hole_id, base_version_id, base_version_seq, "
                "status, segment_fingerprint, worker_id, heartbeat_at, updated_at) "
                f"VALUES (?, ?, ?, 'running', ?, ?, {now}, {now})",
                (hole_id, base_version_id, base_version_seq, fingerprint, worker_id),
            )
        except sqlite3.IntegrityError:
            # 并发竞争：另一进程已在同一写锁窗口内插入同键任务行，转为等待。
            conn.rollback()
            return None
        job_id = cur.lastrowid
        conn.commit()
        return conn.execute("SELECT * FROM recompute_job WHERE id = ?", (job_id,)).fetchone()

    if row["status"] == "running":
        age = conn.execute(
            "SELECT (julianday(?) - julianday(heartbeat_at)) * 86400 AS age, "
            "(julianday(?) - julianday(created_at)) * 86400 AS age_created "
            "FROM recompute_job WHERE id = ?",
            ("now", "now", row["id"]),
        ).fetchone()
        heartbeat_stale = (
            age["age"] is not None and age["age"] > orphan_seconds
            and age["age_created"] is not None
            and age["age_created"] > orphan_seconds
        )
        # 三重条件才接管：心跳停更 + 已过宽限期 + 执行进程确实不在了。
        if not (heartbeat_stale and not _worker_alive(row["worker_id"])):
            conn.rollback()
            return None
        # 原子条件更新：仅当仍是原 worker、状态未变且心跳停更时才易主。
        cur = conn.execute(
            f"UPDATE recompute_job SET status = 'running', result_version_id = NULL, "
            "error = NULL, segment_fingerprint = ?, worker_id = ?, "
            f"heartbeat_at = {now}, updated_at = {now} "
            "WHERE id = ? AND status = 'running' AND worker_id = ? "
            "AND (julianday(?) - julianday(heartbeat_at)) * 86400 > ?",
            (fingerprint, worker_id, row["id"], row["worker_id"], "now", orphan_seconds),
        )
        if cur.rowcount == 0:
            conn.rollback()
            return None  # 已被其它接管者抢先或原 worker 恢复心跳
        conn.commit()
        return conn.execute("SELECT * FROM recompute_job WHERE id = ?", (row["id"],)).fetchone()
    if row["status"] == "succeeded" or row["status"] == "stale":
        # 终态行不可重置：交给上层复用成功结果或提示刷新，避免重复核算。
        conn.rollback()
        return row
    # 仅 failed 允许同版重试：重置为本进程的 running 任务（复用任务行/幂等键）。
    conn.execute(
        f"UPDATE recompute_job SET status = 'running', result_version_id = NULL, "
        "error = NULL, segment_fingerprint = ?, worker_id = ?, "
        f"heartbeat_at = {now}, updated_at = {now} WHERE id = ? AND status = 'failed'",
        (fingerprint, worker_id, row["id"]),
    )
    conn.commit()
    return conn.execute("SELECT * FROM recompute_job WHERE id = ?", (row["id"],)).fetchone()


def recompute(
    hole_id: int,
    base_seq: Optional[int] = None,
    change_note: str = "手动重算",
) -> RecomputeResult:
    """手动重算入口（跨进程幂等）。

    请求必须带上页面显示的生效版号 base_seq：
    - 同孔同版的并发请求共享同一任务行，只核算一次，成功后返回同一个新版；
    - 该新版仍生效时，再用原版号提交直接复用该结果；
    - 提交时若化验已换版或统计段已变更，放弃结果并提示刷新；
    - 核算/保存失败或进程中断，保留当时生效底表，原输入有效即可重新提交。

    所有写事务与等待轮询都走独立连接（open_db），避免 gthread 多线程下
    共享请求连接时事务状态互相穿插。
    """
    from flask import current_app

    db_path = current_app.config["DATABASE"]
    # 只读前置检查：用短生命周期独立连接，读完即关。
    conn = open_db(db_path)
    try:
        hole = conn.execute("SELECT * FROM hole WHERE id = ?", (hole_id,)).fetchone()
        if hole is None:
            raise ServiceError("钻孔不存在")
        if hole["effective_version_id"] is None:
            raise ServiceError("尚无化验数据，无法重算；请先上传化验 CSV")
        if base_seq is not None:
            # 任务键解析为页面提交的那个版本本身（可能已不是当前生效版）。
            base = conn.execute(
                "SELECT * FROM assay_version WHERE hole_id = ? AND seq = ?",
                (hole_id, int(base_seq)),
            ).fetchone()
            if base is None:
                return RecomputeResult(
                    "stale",
                    message=f"页面版号 #{base_seq} 不存在，请刷新页面后重试",
                )
        else:
            base = conn.execute(
                "SELECT * FROM assay_version WHERE id = ?",
                (hole["effective_version_id"],),
            ).fetchone()
        segments = conn.execute(
            "SELECT * FROM segment_def WHERE hole_id = ? ORDER BY seq", (hole_id,)
        ).fetchall()
        if not segments:
            raise ServiceError("尚未定义统计段")

        # 已完成且结果仍生效的同版任务：直接复用，不再产生新版本。
        # 即使页面版号已被换交取代，只要那次重算的结果就是当前生效版，也直接返回它。
        existing = conn.execute(
            "SELECT * FROM recompute_job WHERE hole_id = ? AND base_version_id = ?",
            (hole_id, base["id"]),
        ).fetchone()
        if (
            existing is not None
            and existing["status"] == "succeeded"
            and existing["result_version_id"] == hole["effective_version_id"]
        ):
            return RecomputeResult(
                "succeeded",
                version_id=existing["result_version_id"],
                reused=True,
                message="同版重算已完成，直接返回已生效的核算结果",
            )

        if base["id"] != hole["effective_version_id"]:
            # 页面版号已过期，且没有可复用的成功结果：拒绝沿用旧上下文核算。
            cur_seq = conn.execute(
                "SELECT seq FROM assay_version WHERE id = ?",
                (hole["effective_version_id"],),
            ).fetchone()["seq"]
            return RecomputeResult(
                "stale",
                message=f"页面版号 #{base_seq} 已不是当前生效版本（当前 #{cur_seq}），请刷新页面后重试",
            )
        fingerprint = _segments_fingerprint(segments)
    finally:
        conn.close()

    worker_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    orphan_seconds = _cfg("RECOMPUTE_ORPHAN_SECONDS", 30.0)
    wait_seconds = _cfg("RECOMPUTE_WAIT_SECONDS", 55.0)
    poll_seconds = _cfg("RECOMPUTE_POLL_SECONDS", 0.1)
    hb_seconds = _cfg("RECOMPUTE_HEARTBEAT_SECONDS", 2.0)

    claim_conn = open_db(db_path)
    try:
        job = _claim_recompute_job(
            claim_conn, hole_id, base["id"], base["seq"],
            fingerprint, worker_id, orphan_seconds,
        )
        if job is None:
            # 同版任务正在其它进程执行：等待其结束并返回同一结果。
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                time.sleep(poll_seconds)
                cur = claim_conn.execute(
                    "SELECT * FROM recompute_job WHERE hole_id = ? AND base_version_id = ?",
                    (hole_id, base["id"]),
                ).fetchone()
                if cur is not None and cur["status"] != "running":
                    return _result_from_job(claim_conn, hole_id, cur)
            return RecomputeResult(
                "pending",
                message="同版重算正在其它进程执行，本次未重复核算；当前底表仍可正常下载，请稍后刷新查看",
            )
        if job["status"] != "running":
            # 认领时任务已是终态（成功复用 / 已失效）：直接翻译，不重复核算。
            return _result_from_job(claim_conn, hole_id, job)
    finally:
        claim_conn.close()

    return _run_recompute_job(
        db_path, job, hole_id, base, fingerprint, worker_id, hb_seconds, change_note,
    )


def _result_from_job(
    conn: sqlite3.Connection, hole_id: int, job: sqlite3.Row
) -> RecomputeResult:
    """把已结束的任务行翻译成调用方结果（成功结果失效时转为 stale）。"""
    hole = conn.execute("SELECT * FROM hole WHERE id = ?", (hole_id,)).fetchone()
    if job["status"] == "succeeded":
        if job["result_version_id"] == hole["effective_version_id"]:
            return RecomputeResult(
                "succeeded",
                version_id=job["result_version_id"],
                reused=True,
                message="同版重算已完成，直接返回已生效的核算结果",
            )
        return RecomputeResult(
            "stale",
            message="核算完成前化验已换版，该结果未生效，请刷新页面查看最新版本",
        )
    if job["status"] == "stale":
        return RecomputeResult("stale", message=job["error"] or "核算依据已变化，请刷新页面后重试")
    return RecomputeResult(
        "failed",
        message=job["error"] or "重算失败，旧底表仍有效，原输入可重新提交",
    )


def _mark_job(
    db_path: str,
    job_id: int,
    worker_id: str,
    status: str,
    error: Optional[str] = None,
    result_version_id: Optional[int] = None,
) -> None:
    """短事务更新任务终态；自身失败不应掩盖原始异常。"""
    conn = open_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE recompute_job SET status = ?, error = ?, result_version_id = ?, "
            "updated_at = datetime('now') WHERE id = ? AND worker_id = ?",
            (status, error, result_version_id, job_id, worker_id),
        )
        conn.commit()
    except sqlite3.DatabaseError:  # pragma: no cover - 兜底
        conn.rollback()
    finally:
        conn.close()


def _run_recompute_job(
    db_path: str,
    job: sqlite3.Row,
    hole_id: int,
    base: sqlite3.Row,
    fingerprint: str,
    worker_id: str,
    hb_seconds: float,
    change_note: str,
) -> RecomputeResult:
    """执行一次核算：计算在写事务外完成，提交时做乐观复验。"""
    hb = _Heartbeat(db_path, job["id"], worker_id, max(hb_seconds, 0.05))
    hb.start()
    try:
        # 快照读取走独立连接：拿当前生效化验与统计段，随后纯计算不持写锁。
        read_conn = open_db(db_path)
        try:
            row = read_conn.execute(
                "SELECT effective_version_id FROM hole WHERE id = ?", (hole_id,)
            ).fetchone()
            assay_rows = read_conn.execute(
                "SELECT * FROM assay_row WHERE version_id = ? "
                "ORDER BY start_cm, sample_no",
                (row["effective_version_id"],),
            ).fetchall()
            seg_rows = read_conn.execute(
                "SELECT * FROM segment_def WHERE hole_id = ? ORDER BY seq", (hole_id,)
            ).fetchall()
        finally:
            read_conn.close()
        if not assay_rows:
            msg = "尚无化验数据，无法重算；请先上传化验 CSV"
            _mark_job(db_path, job["id"], worker_id, "failed", error=msg)
            return RecomputeResult("failed", message=msg)
        assays = [
            Assay(r["sample_no"], r["start_cm"], r["end_cm"], r["grade_ppm"], bool(r["recheck"]))
            for r in assay_rows
        ]
        seg_tuples = [(r["seq"], r["start_cm"], r["end_cm"]) for r in seg_rows]
        try:
            # 纯计算，不持有写锁：期间同孔换交、底表下载都不受阻塞。
            verdicts = evaluate_all(seg_tuples, assays)
        except Exception as exc:  # 核算失败：旧底表原样保留
            msg = f"核算失败：{exc}"
            _mark_job(db_path, job["id"], worker_id, "failed", error=msg)
            return RecomputeResult("failed", message=msg)

        # 提交用独立写连接，与请求连接/其它线程完全隔离。
        conn = open_db(db_path)
        try:
            # 立即写事务：原子完成「复验 + 落库 + 翻转版本 + 任务终态」。
            # 复验读取全部发生在 BEGIN 之后的本连接内，读到的必然是已提交最新值。
            conn.execute("BEGIN IMMEDIATE")
            # 所有权复验：核算期间本任务行可能已被心跳超时接管（owner 易主）。
            # 失去所有权的执行者必须放弃结果，否则会与新 owner 各写一版。
            owner = conn.execute(
                "SELECT worker_id FROM recompute_job WHERE id = ?", (job["id"],)
            ).fetchone()
            if owner is None or owner["worker_id"] != worker_id:
                conn.rollback()
                return RecomputeResult(
                    "stale",
                    message="任务已被其它进程接管，本次核算结果已放弃，请刷新页面后重试",
                )
            hole = conn.execute(
                "SELECT * FROM hole WHERE id = ?", (hole_id,)
            ).fetchone()
            now_segments = conn.execute(
                "SELECT * FROM segment_def WHERE hole_id = ? ORDER BY seq", (hole_id,)
            ).fetchall()
            changed = (
                hole["effective_version_id"] != base["id"]
                or _segments_fingerprint(now_segments) != fingerprint
            )
            if changed:
                # 化验已换版或统计段与核算时不同：放弃本次结果。
                reason = (
                    "核算期间化验已换版"
                    if hole["effective_version_id"] != base["id"]
                    else "核算期间统计段已调整"
                )
                msg = f"{reason}，本次核算结果已放弃，请刷新页面后重试"
                conn.execute(
                    "UPDATE recompute_job SET status = 'stale', error = ?, "
                    "updated_at = datetime('now') WHERE id = ? AND worker_id = ?",
                    (msg, job["id"], worker_id),
                )
                conn.commit()
                return RecomputeResult("stale", message=msg)

            version_id = _persist_version(conn, hole_id, assays, verdicts, change_note, (0, 0, 0))
            conn.execute(
                "UPDATE recompute_job SET status = 'succeeded', error = NULL, "
                "result_version_id = ?, updated_at = datetime('now') "
                "WHERE id = ? AND worker_id = ?",
                (version_id, job["id"], worker_id),
            )
            conn.commit()
            return RecomputeResult(
                "succeeded", version_id=version_id, message="已基于当前化验重算并生成新版本"
            )
        except Exception as exc:
            conn.rollback()
            msg = f"重算结果保存失败：{exc}；旧底表仍有效，原输入可重新提交"
            _mark_job(db_path, job["id"], worker_id, "failed", error=msg)
            return RecomputeResult("failed", message=msg)
        finally:
            conn.close()
    finally:
        hb.stop()


def upload_assays(hole_id: int, assays: Sequence[Assay], change_note: str = "按样号换交化验") -> dict:
    """换交入口：校验 -> 比对样号 -> 核算 -> 单事务落库并翻转版本。

    写事务走独立连接并立即加写锁；并发换交时 version seq 由事务内
    MAX(seq)+1 串行分配，极端冲突下重试，保证不残留半成品、不撞唯一约束。
    """
    from flask import current_app

    # 校验与核算用只读快照（独立短连接），不与写锁相互阻塞。
    read_conn = open_db(current_app.config["DATABASE"])
    try:
        hole = read_conn.execute("SELECT * FROM hole WHERE id = ?", (hole_id,)).fetchone()
        if hole is None:
            raise ServiceError("钻孔不存在")
        segments = read_conn.execute(
            "SELECT * FROM segment_def WHERE hole_id = ? ORDER BY seq", (hole_id,)
        ).fetchall()
        if not segments:
            raise ServiceError("请先为该孔定义统计段，再上传化验 CSV")
        sample_nos = [a.sample_no for a in assays]
        if len(set(sample_nos)) != len(sample_nos):
            raise CsvError("样号存在重复")
        old_rows = read_conn.execute(
            "SELECT * FROM assay_row WHERE version_id = ? ORDER BY start_cm, sample_no",
            (hole["effective_version_id"],),
        ).fetchall() if hole["effective_version_id"] is not None else []
    finally:
        read_conn.close()

    old_assays = [
        Assay(r["sample_no"], r["start_cm"], r["end_cm"], r["grade_ppm"], bool(r["recheck"]))
        for r in old_rows
    ]
    diff = _diff_by_sample(old_assays, assays)
    seg_tuples = [(r["seq"], r["start_cm"], r["end_cm"]) for r in segments]
    verdicts = evaluate_all(seg_tuples, assays)

    db_path = current_app.config["DATABASE"]
    last_exc: Optional[Exception] = None
    for _attempt in range(5):  # 并发 seq 冲突时重试，每次重新在事务内取号
        conn = open_db(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            version_id = _persist_version(conn, hole_id, assays, verdicts, change_note, diff)
            conn.commit()
            break
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            last_exc = exc
            time.sleep(0.05 * (_attempt + 1))
        finally:
            conn.close()
    else:  # pragma: no cover - 重试耗尽的兜底
        raise ServiceError(f"换交保存失败（并发冲突），旧底表仍有效：{last_exc}")

    counts = {
        "version_id": version_id,
        "added": diff[0],
        "removed": diff[1],
        "changed": diff[2],
        "ok": sum(1 for v in verdicts if v.status == "ok"),
        "diverged": sum(1 for v in verdicts if v.status == "diverged"),
        "incomplete": sum(1 for v in verdicts if v.status == "incomplete"),
    }
    return counts
