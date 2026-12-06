# -*- coding: utf-8 -*-
"""计划计算的后台任务。

同一时间只允许一个计划在算：源文件解析是 CPU/内存密集型，串行更稳。
状态落在 plan_run，页面轮询 progress；服务重启由 schema.recover 兜底。
"""
import json
import threading

from backend.core import db
from backend.planning import engine, repo, schema

_LOCK = threading.Lock()
_ACTIVE = {"run_id": None, "thread": None}


def active_run():
    thread = _ACTIVE.get("thread")
    if thread and thread.is_alive():
        return _ACTIVE.get("run_id")
    return None


def start(run_id, config, conn=None):
    """把 run 置 computing 并起线程；返回 run_id。

    HTTP 层传入请求连接，避免 db.connect() 复用并关闭线程本地连接。
    """
    own_conn = conn is None
    with _LOCK:
        running = active_run()
        if running:
            raise ValueError("已有计划正在计算（#%s），请等它结束" % running)
        if conn is None:
            conn = db.connect(timeout=30)
        try:
            run = repo.get_run(conn, run_id)
            if not run:
                raise ValueError("计划不存在")
            if run["status"] not in ("draft", "ready", "failed"):
                raise ValueError("当前状态（%s）不能计算" % run["status"])
            if run["status"] == "ready":
                has_override = conn.execute(
                    "SELECT COUNT(*) FROM plan_line WHERE run_id=? AND override_qty IS NOT NULL",
                    (run_id,),
                ).fetchone()[0]
                if has_override:
                    raise ValueError("该计划已有 %d 条人工调整，重算会清空；请先复制新计划" % has_override)
            conn.execute(
                "UPDATE plan_run SET status='computing', progress=1, error=NULL, "
                "started_at=?, finished_at=NULL WHERE id=?",
                (db.now_str(), run_id),
            )
            conn.commit()
        finally:
            if own_conn:
                conn.close()
        thread = threading.Thread(target=_worker, args=(run_id, dict(config or {})), daemon=True)
        _ACTIVE["run_id"] = run_id
        _ACTIVE["thread"] = thread
        thread.start()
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
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        with _LOCK:
            if _ACTIVE.get("run_id") == run_id:
                _ACTIVE["run_id"] = None
                _ACTIVE["thread"] = None


def recover(conn):
    return schema.recover(conn)
