# -*- coding: utf-8 -*-
"""大导出异步任务：超阈值导出的 XLSX/CSV 构建放到后台线程，前端轮询后下载。

- 任务只存在进程内存（单进程 ThreadingHTTPServer 部署；多 Worker 时需 Redis/共享盘，
  见部署说明）；完成后保留 10 分钟供下载，自动清理；
- 同时最多 2 个构建线程，避免大导出吃满 CPU 拖慢在线请求；
- 任务归属发起用户，状态/下载接口校验 owner。
"""
import threading
import time
import uuid

_LOCK = threading.Lock()
_JOBS = {}
_JOB_TTL = 600.0
_MAX_JOBS = 32
_SEM = threading.BoundedSemaphore(2)


def _cleanup_locked(now):
    for job_id, job in list(_JOBS.items()):
        if now - float(job.get("created_at") or 0) > _JOB_TTL:
            _JOBS.pop(job_id, None)


def submit(builder, filename, content_type, user_id=None):
    """提交后台构建任务；builder() 返回 bytes。返回 job_id。"""
    job_id = uuid.uuid4().hex
    now = time.time()
    with _LOCK:
        _cleanup_locked(now)
        if len(_JOBS) >= _MAX_JOBS:
            for jid, job in sorted(_JOBS.items(), key=lambda kv: kv[1].get("created_at") or 0):
                if job.get("status") in ("done", "failed"):
                    _JOBS.pop(jid, None)
                    break
        _JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "created_at": now,
            "finished_at": None,
            "error": "",
            "filename": filename,
            "content_type": content_type,
            "user_id": user_id,
            "body": None,
            "size": 0,
        }

    def worker():
        with _SEM:
            with _LOCK:
                job = _JOBS.get(job_id)
                if job is None:
                    return
                job["status"] = "running"
            try:
                data = builder()
                with _LOCK:
                    job = _JOBS.get(job_id)
                    if job is not None:
                        job["body"] = data
                        job["size"] = len(data)
                        job["status"] = "done"
                        job["finished_at"] = time.time()
            except Exception as exc:  # noqa: BLE001
                with _LOCK:
                    job = _JOBS.get(job_id)
                    if job is not None:
                        job["status"] = "failed"
                        job["error"] = str(exc)[:500]
                        job["finished_at"] = time.time()

    threading.Thread(target=worker, name="export-job", daemon=True).start()
    return job_id


def _owned(job, user_id):
    return job is not None and (user_id is None or job.get("user_id") in (None, user_id))


def status(job_id, user_id=None):
    with _LOCK:
        job = _JOBS.get(job_id)
        if not _owned(job, user_id):
            return None
        return {
            "id": job["id"],
            "status": job["status"],
            "filename": job["filename"],
            "content_type": job["content_type"],
            "size": job["size"],
            "error": job["error"],
            "created_at": job["created_at"],
            "finished_at": job["finished_at"],
        }


def fetch(job_id, user_id=None):
    with _LOCK:
        job = _JOBS.get(job_id)
        if not _owned(job, user_id):
            return None
        return dict(job)
