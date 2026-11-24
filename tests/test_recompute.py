# -*- coding: utf-8 -*-
"""手动重算的并发去重、幂等复用、乐观失效、中断接管与失败保留测试。

跨进程协调由 SQLite 行级唯一约束 + 写锁保证；测试以多线程 + 独立连接模拟
多进程（锁与事务均在数据库层，线程与进程行为一致），另见 README 的
gunicorn 多 worker 手测步骤。
"""
import io
import threading
import time

import pytest

from app import services
from app import create_app


CSV_HEADER = "样号,起厘米,止厘米,品位ppm,复验标记\n"


@pytest.fixture()
def app(tmp_path):
    app = create_app({
        "TESTING": True,
        "DATABASE": str(tmp_path / "test.db"),
        "RECOMPUTE_POLL_SECONDS": 0.02,
        "RECOMPUTE_HEARTBEAT_SECONDS": 0.05,
        "RECOMPUTE_ORPHAN_SECONDS": 1.0,
        "RECOMPUTE_WAIT_SECONDS": 5.0,
    })
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


def _make_hole(app, client, code="ZK001"):
    client.post("/holes", data={"code": code, "name": "一号孔"}, follow_redirects=True)
    with app.app_context():
        from app.db import get_db
        return get_db().execute("SELECT id FROM hole WHERE code = ?", (code,)).fetchone()["id"]


def _prepare(app, client, hole_id, segments="0 100\n", rows="S1,0,100,300,否\n"):
    client.post(f"/holes/{hole_id}/segments",
                data={"segments_text": segments}, follow_redirects=True)
    _upload_rows(client, hole_id, rows)


def _upload_rows(client, hole_id, rows):
    data = {"assay_csv": (io.BytesIO((CSV_HEADER + rows).encode("utf-8")), "a.csv")}
    return client.post(f"/holes/{hole_id}/upload", data=data,
                       content_type="multipart/form-data", follow_redirects=True)


def _version_count(app, hole_id):
    with app.app_context():
        from app.db import get_db
        return get_db().execute(
            "SELECT COUNT(*) c FROM assay_version WHERE hole_id = ?", (hole_id,)
        ).fetchone()["c"]


def _effective_id(app, hole_id):
    with app.app_context():
        from app.db import get_db
        return get_db().execute(
            "SELECT effective_version_id FROM hole WHERE id = ?", (hole_id,)
        ).fetchone()["effective_version_id"]


class TestRecomputeIdempotency:
    def test_base_seq_success_then_reuse_same_result(self, app, client):
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        assert _version_count(app, hole_id) == 1

        resp = client.post(f"/holes/{hole_id}/recompute",
                           data={"base_seq": "1"}, follow_redirects=True)
        body = resp.get_data(as_text=True)
        assert "新版本 #2" in body
        assert _version_count(app, hole_id) == 2

        # 新版仍生效：再提交原版号 #1，直接复用，不产生第三个版本。
        resp2 = client.post(f"/holes/{hole_id}/recompute",
                            data={"base_seq": "1"}, follow_redirects=True)
        body2 = resp2.get_data(as_text=True)
        assert "复用" in body2 and "#2" in body2
        assert _version_count(app, hole_id) == 2

        with app.app_context():
            from app.db import get_db
            job = get_db().execute(
                "SELECT * FROM recompute_job WHERE hole_id = ?", (hole_id,)
            ).fetchone()
            assert job["status"] == "succeeded"
            assert job["result_version_id"] == _effective_id(app, hole_id)

    def test_stale_base_seq_prompts_refresh_no_new_version(self, app, client):
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        # 再换交一次（不重存统计段），生效版推进到 #2；页面仍拿着 #1 提交。
        _upload_rows(client, hole_id, "S1,0,100,320,否\n")
        assert _version_count(app, hole_id) == 2

        resp = client.post(f"/holes/{hole_id}/recompute",
                           data={"base_seq": "1"}, follow_redirects=True)
        body = resp.get_data(as_text=True)
        assert "刷新" in body and "#2" in body
        assert _version_count(app, hole_id) == 2  # 未核算、未建行
        with app.app_context():
            from app.db import get_db
            assert get_db().execute(
                "SELECT COUNT(*) c FROM recompute_job WHERE hole_id = ?", (hole_id,)
            ).fetchone()["c"] == 0

    def test_invalid_base_seq_flashes_error(self, app, client):
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        resp = client.post(f"/holes/{hole_id}/recompute",
                           data={"base_seq": "abc"}, follow_redirects=True)
        assert "版号无效" in resp.get_data(as_text=True)
        assert _version_count(app, hole_id) == 1

    def test_missing_base_seq_still_works(self, app, client):
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        resp = client.post(f"/holes/{hole_id}/recompute",
                           data={}, follow_redirects=True)
        assert "新版本 #2" in resp.get_data(as_text=True)


class TestConcurrentRecompute:
    def test_same_version_two_threads_only_computed_once(self, app, client, monkeypatch):
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        real_evaluate = services.evaluate_all
        entered = threading.Event()
        release = threading.Event()
        calls = {"n": 0}
        lock = threading.Lock()

        def slow_evaluate(segments, assays):
            with lock:
                calls["n"] += 1
            entered.set()
            assert release.wait(timeout=5)
            return real_evaluate(segments, assays)

        monkeypatch.setattr(services, "evaluate_all", slow_evaluate)
        results = []

        def worker():
            with app.app_context():
                results.append(services.recompute(hole_id, base_seq=1))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        assert entered.wait(timeout=5)  # 第一个线程已进入核算
        t2.start()
        time.sleep(0.3)  # 第二个线程应在轮询等待，不会进入 evaluate_all
        assert calls["n"] == 1
        release.set()
        t1.join(timeout=5)
        t2.join(timeout=5)

        assert len(results) == 2
        assert {r.status for r in results} == {"succeeded"}
        vids = {r.version_id for r in results}
        assert len(vids) == 1  # 两个请求拿到同一个新版号
        assert calls["n"] == 1  # 只核算一次
        assert _version_count(app, hole_id) == 2

    def test_concurrent_http_requests_share_one_job(self, app, client, monkeypatch):
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        real_evaluate = services.evaluate_all
        entered = threading.Event()
        release = threading.Event()
        blocker = threading.local()

        def slow_evaluate(segments, assays):
            if getattr(blocker, "armed", False):
                entered.set()
                assert release.wait(timeout=5)
            return real_evaluate(segments, assays)

        monkeypatch.setattr(services, "evaluate_all", slow_evaluate)
        responses = []

        def post():
            blocker.armed = True  # 只阻塞重算工作线程，不挡换交路径
            c = app.test_client()
            resp = c.post(f"/holes/{hole_id}/recompute",
                          data={"base_seq": "1"}, follow_redirects=True)
            responses.append(resp.get_data(as_text=True))

        t1 = threading.Thread(target=post)
        t2 = threading.Thread(target=post)
        t1.start()
        assert entered.wait(timeout=5)
        t2.start()
        time.sleep(0.3)
        # 核算进行中，底表下载照常（WAL 读不阻塞）。
        dl = client.get(f"/holes/{hole_id}/supply.csv")
        assert dl.status_code == 200
        release.set()
        t1.join(timeout=5)
        t2.join(timeout=5)
        assert len(responses) == 2
        assert all("#2" in b for b in responses)
        assert sum("已基于当前化验重算并生成新版本" in b for b in responses) == 1
        assert sum("复用已有核算结果" in b for b in responses) == 1

    def test_wait_timeout_returns_pending_without_duplicate_compute(self, app, client, monkeypatch):
        app.config["RECOMPUTE_WAIT_SECONDS"] = 0.3
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        real_evaluate = services.evaluate_all
        release = threading.Event()

        def slow_evaluate(segments, assays):
            assert release.wait(timeout=5)
            return real_evaluate(segments, assays)

        monkeypatch.setattr(services, "evaluate_all", slow_evaluate)
        outcomes = []

        def slow_worker():
            with app.app_context():
                outcomes.append(("slow", services.recompute(hole_id, base_seq=1)))

        def waiter():
            time.sleep(0.15)
            with app.app_context():
                outcomes.append(("wait", services.recompute(hole_id, base_seq=1)))

        threads = [threading.Thread(target=slow_worker), threading.Thread(target=waiter)]
        for t in threads:
            t.start()
        time.sleep(0.6)
        release.set()
        for t in threads:
            t.join(timeout=5)

        labels = {tag: res for tag, res in outcomes}
        assert labels["wait"].status == "pending"
        assert labels["slow"].status == "succeeded"
        assert _version_count(app, hole_id) == 2  # 等待方没有另起核算


class TestOptimisticInvalidation:
    def test_upload_during_recompute_result_abandoned(self, app, client, monkeypatch):
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id, rows="S1,0,100,300,否\n")
        real_evaluate = services.evaluate_all
        inside = threading.Event()
        release = threading.Event()
        blocker = threading.local()

        def slow_evaluate(segments, assays):
            if getattr(blocker, "armed", False):
                inside.set()
                assert release.wait(timeout=5)
            return real_evaluate(segments, assays)

        monkeypatch.setattr(services, "evaluate_all", slow_evaluate)
        outcome = []

        def worker():
            blocker.armed = True  # 只阻塞重算线程；换交请求的核算不受影响
            with app.app_context():
                outcome.append(services.recompute(hole_id, base_seq=1))

        t = threading.Thread(target=worker)
        t.start()
        assert inside.wait(timeout=5)

        # 核算期间同孔完成化验换交。
        data = {"assay_csv": (io.BytesIO(
            (CSV_HEADER + "S1,0,100,999,是\n").encode("utf-8")), "a.csv")}
        up = client.post(f"/holes/{hole_id}/upload", data=data,
                         content_type="multipart/form-data", follow_redirects=True)
        assert "换交成功" in up.get_data(as_text=True)
        # 核算期间底表下载照常，且反映已提交的换交版。
        dl = client.get(f"/holes/{hole_id}/supply.csv")
        assert dl.status_code == 200 and b"999" in dl.data
        release.set()
        t.join(timeout=5)

        assert outcome[0].status == "stale"
        assert "换版" in outcome[0].message
        # 生效版本仍是换交版（#2），被放弃的核算没有翻转指针。
        assert _version_count(app, hole_id) == 2
        with app.app_context():
            from app.db import get_db
            job = get_db().execute(
                "SELECT * FROM recompute_job WHERE hole_id = ?", (hole_id,)
            ).fetchone()
            assert job["status"] == "stale" and job["result_version_id"] is None

    def test_segment_change_during_recompute_result_abandoned(self, app, client, monkeypatch):
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        real_evaluate = services.evaluate_all
        inside = threading.Event()
        release = threading.Event()

        def slow_evaluate(segments, assays):
            inside.set()
            assert release.wait(timeout=5)
            return real_evaluate(segments, assays)

        monkeypatch.setattr(services, "evaluate_all", slow_evaluate)
        outcome = []

        def worker():
            with app.app_context():
                outcome.append(services.recompute(hole_id, base_seq=1))

        t = threading.Thread(target=worker)
        t.start()
        assert inside.wait(timeout=5)
        # 直接改段定义（绕过服务层自动重算），模拟核算期间统计段被调整。
        with app.app_context():
            from app.db import get_db
            conn = get_db()
            with conn:
                conn.execute(
                    "UPDATE segment_def SET end_cm = 90 WHERE hole_id = ? AND seq = 1",
                    (hole_id,),
                )
        release.set()
        t.join(timeout=5)
        assert outcome[0].status == "stale"
        assert "统计段" in outcome[0].message
        assert _version_count(app, hole_id) == 1  # 旧底表保留，无新版翻转


class TestFailureAndInterruption:
    def test_failed_compute_keeps_old_table_and_retry_succeeds(self, app, client, monkeypatch):
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        effective_before = _effective_id(app, hole_id)
        real_evaluate = services.evaluate_all
        calls = {"n": 0}

        def flaky(segments, assays):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return real_evaluate(segments, assays)

        monkeypatch.setattr(services, "evaluate_all", flaky)

        with app.app_context():
            r1 = services.recompute(hole_id, base_seq=1)
        assert r1.status == "failed" and "boom" in r1.message
        assert _effective_id(app, hole_id) == effective_before  # 旧底表保留
        dl = client.get(f"/holes/{hole_id}/supply.csv")
        assert dl.status_code == 200 and b"300" in dl.data

        # 原输入仍有效：重新提交同版号 -> 任务行复用、重算成功。
        with app.app_context():
            r2 = services.recompute(hole_id, base_seq=1)
        assert r2.status == "succeeded"
        assert _version_count(app, hole_id) == 2
        with app.app_context():
            from app.db import get_db
            job = get_db().execute(
                "SELECT * FROM recompute_job WHERE hole_id = ?", (hole_id,)
            ).fetchone()
            assert job["status"] == "succeeded" and job["error"] is None

    def test_interrupted_worker_job_taken_over(self, app, client):
        import os as _os
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        base_id = _effective_id(app, hole_id)
        # 选一个当前不存在的 PID，模拟执行进程已被杀死。
        dead_pid = 32768
        while dead_pid > 2:
            try:
                _os.kill(dead_pid, 0)
                dead_pid -= 1
            except ProcessLookupError:
                break
            except PermissionError:
                dead_pid -= 1
        with app.app_context():
            from app.db import get_db
            conn = get_db()
            with conn:
                conn.execute(
                    "INSERT INTO recompute_job(hole_id, base_version_id, base_version_seq, "
                    "status, segment_fingerprint, worker_id, heartbeat_at, created_at) "
                    "VALUES (?, ?, 1, 'running', 'fp-old', ?, "
                    "datetime('now', '-100 seconds'), datetime('now', '-100 seconds'))",
                    (hole_id, base_id, f"{dead_pid}-deadbeef"),
                )
        with app.app_context():
            result = services.recompute(hole_id, base_seq=1)
        assert result.status == "succeeded"
        assert _version_count(app, hole_id) == 2
        with app.app_context():
            from app.db import get_db
            job = get_db().execute(
                "SELECT * FROM recompute_job WHERE hole_id = ?", (hole_id,)
            ).fetchone()
            assert job["status"] == "succeeded"
            assert not job["worker_id"].startswith(f"{dead_pid}-")

    def test_fresh_running_job_is_not_taken_over(self, app, client, monkeypatch):
        app.config["RECOMPUTE_WAIT_SECONDS"] = 0.3
        hole_id = _make_hole(app, client)
        _prepare(app, client, hole_id)
        base_id = _effective_id(app, hole_id)
        with app.app_context():
            from app.db import get_db
            conn = get_db()
            with conn:
                conn.execute(
                    "INSERT INTO recompute_job(hole_id, base_version_id, base_version_seq, "
                    "status, segment_fingerprint, worker_id) "
                    "VALUES (?, ?, 1, 'running', 'fp', 'live-worker')",
                    (hole_id, base_id),
                )
        with app.app_context():
            result = services.recompute(hole_id, base_seq=1)
        assert result.status == "pending"
        assert _version_count(app, hole_id) == 1  # 没有接管、没有核算
