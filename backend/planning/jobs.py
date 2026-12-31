# -*- coding: utf-8 -*-
"""计划计算的后台任务。

同一时间只允许一个计划在算（全局单并发 FIFO 队列）：源文件解析与计算是
CPU/内存/写锁密集型，串行执行避免多名计划员同时重算互相争抢 SQLite 写锁。
后提交的任务先进入 queued 状态排队，前一个结束后自动出队并置 computing；
状态落在 plan_run，页面轮询 progress；服务重启由 schema.recover 兜底。
"""
import collections
import json
import threading

from backend.core import db
from backend.planning import engine, repo, schema

_LOCK = threading.Lock()
_ACTIVE = {"run_id": None, "thread": None}
#: 排队中的 (run_id, config)，FIFO；同一 run 不允许重复入队（状态校验兜底）。
_QUEUE = collections.deque()


def active_run():
    thread = _ACTIVE.get("thread")
    if thread and thread.is_alive():
        return _ACTIVE.get("run_id")
    return None


def queued_runs():
    with _LOCK:
        return [item[0] for item in _QUEUE]


def _close_thread_conn(conn):
    try:
        if conn is not None:
            conn.close()
    except Exception:  # noqa: BLE001
        pass
    try:
        if getattr(db._local, "conn", None) is conn:
            db._local.conn = None
    except Exception:  # noqa: BLE001
        pass


def _launch_locked(run_id, config):
    """调用方需持有 _LOCK：把 run 置 computing 并起工作线程。"""
    thread = threading.Thread(target=_worker, args=(run_id, dict(config or {})), daemon=True)
    _ACTIVE["run_id"] = run_id
    _ACTIVE["thread"] = thread
    thread.start()


def _dispatch_next_locked():
    """当前任务结束后出队下一个；调用方需持有 _LOCK。"""
    while _QUEUE:
        next_id, next_config = _QUEUE.popleft()
        conn = None
        try:
            conn = db.connect(timeout=30)
            cur = conn.execute(
                "UPDATE plan_run SET status='computing', progress=1, progress_message='', "
                "error=NULL, started_at=?, finished_at=NULL WHERE id=? AND status='queued'",
                (db.now_str(), next_id),
            )
            conn.commit()
            if cur.rowcount != 1:
                continue
        except Exception:  # noqa: BLE001 - 出队失败跳过，继续下一个
            try:
                if conn is not None:
                    conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            continue
        finally:
            _close_thread_conn(conn)
        _launch_locked(next_id, next_config)
        return next_id
    _ACTIVE["run_id"] = None
    _ACTIVE["thread"] = None
    return None


def start(run_id, config, conn=None):
    """提交计算：空闲则立即 computing，否则置 queued 排队；返回 run_id。"""
    own_conn = conn is None
    with _LOCK:
        if conn is None:
            conn = db.connect(timeout=30)
        try:
            run = repo.get_run(conn, run_id)
            if not run:
                raise ValueError("计划不存在")
            if run["status"] not in ("draft", "ready", "failed"):
                if run["status"] == "queued":
                    raise ValueError("该计划已在排队中，请稍候")
                raise ValueError("当前状态（%s）不能计算" % run["status"])
            if run["status"] == "ready":
                has_override = conn.execute(
                    "SELECT COUNT(*) FROM plan_line WHERE run_id=? AND override_qty IS NOT NULL",
                    (run_id,),
                ).fetchone()[0]
                if has_override:
                    raise ValueError("该计划已有 %d 条人工调整，重算会清空；请先复制新计划" % has_override)
            running = active_run()
            busy = bool(running) or bool(_QUEUE)
            if not busy:
                conn.execute(
                    "UPDATE plan_run SET status='computing', progress=1, error=NULL, "
                    "progress_message='', started_at=?, finished_at=NULL WHERE id=?",
                    (db.now_str(), run_id),
                )
                conn.commit()
                _launch_locked(run_id, config)
            else:
                ahead = len(_QUEUE) + (1 if running else 0)
                conn.execute(
                    "UPDATE plan_run SET status='queued', progress=0, error=NULL, "
                    "progress_message=?, started_at=NULL, finished_at=NULL WHERE id=?",
                    ("排队中，前面还有 %d 个任务" % ahead, run_id),
                )
                conn.commit()
                _QUEUE.append((run_id, dict(config or {})))
        finally:
            if own_conn:
                conn.close()
    return run_id


def _worker(run_id, config):
    conn = db.connect(timeout=60)
    last_progress = [0]

    def progress(pct, message=""):
        pct = max(0, min(100, int(pct)))
        if pct - last_progress[0] < 2 and pct < 100:
            return
        last_progress[0] = pct
        try:
            conn.execute(
                "UPDATE plan_run SET progress=?, progress_message=? WHERE id=?",
                (pct, str(message or "")[:200], run_id),
            )
            conn.commit()
        except Exception:  # noqa: BLE001
            conn.rollback()

    try:
        run = repo.get_run(conn, run_id)
        if not run:
            raise ValueError("计划不存在")
        summary = engine.compute_run(conn, run, config, progress=progress)
        conn.execute(
            "UPDATE plan_run SET status='ready', progress=100, progress_message='', "
            "summary_json=?, error=NULL, finished_at=? WHERE id=?",
            (json.dumps(summary, ensure_ascii=False), db.now_str(), run_id),
        )
        conn.commit()
        actor = {"id": run.get("created_by"), "username": run.get("created_by_name") or "系统"}
        db.audit(conn, actor, "", "plan.run.compute", str(run_id), "parts=%s" % summary.get("parts"))
        try:
            from api.runtime import HUB

            HUB.broadcast(db.get_version(conn))
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        try:
            conn.execute(
                "UPDATE plan_run SET status='failed', progress=0, error=?, finished_at=? WHERE id=?",
                (str(exc)[:1000], db.now_str(), run_id),
            )
            conn.commit()
        except Exception:  # noqa: BLE001
            pass
    finally:
        _close_thread_conn(conn)
        with _LOCK:
            if _ACTIVE.get("run_id") == run_id:
                _ACTIVE["run_id"] = None
                _ACTIVE["thread"] = None
            _dispatch_next_locked()


def recover(conn):
    return schema.recover(conn)
