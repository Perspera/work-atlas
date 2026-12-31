# -*- coding: utf-8 -*-
"""S3 大导出异步任务：超阈值转后台构建、状态/文件下载、任务归属隔离。"""
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from api import export_mixin, runtime  # noqa: E402
from backend import export_jobs  # noqa: E402


class FakeApi(export_mixin.ExportMixin):
    def __init__(self):
        self.user = {"id": 7}
        self.json_out_payload = None
        self.json_out_status = None
        self.sent = None

    def require(self, *codes):
        return None

    def json_out(self, obj, status=200, headers=None):
        self.json_out_payload = obj
        self.json_out_status = status

    def _send(self, status, body=b"", content_type="application/json", headers=None, **kw):
        self.sent = (status, body, content_type, headers or {})


def main():
    # 1. 任务模块：提交 → 完成 → 按 owner 隔离
    job_id = export_jobs.submit(lambda: b"hello-bytes", "a.csv", "text/csv", user_id=1)
    deadline = time.time() + 5
    st = None
    while time.time() < deadline:
        st = export_jobs.status(job_id, 1)
        if st and st["status"] == "done":
            break
        time.sleep(0.02)
    assert st and st["status"] == "done" and st["size"] == len(b"hello-bytes"), st
    assert export_jobs.status(job_id, 2) is None
    assert export_jobs.fetch(job_id, 2) is None
    fetched = export_jobs.fetch(job_id, 1)
    assert fetched and fetched["body"] == b"hello-bytes"

    # 2. ExportMixin：超阈值（此处阈值设为 1）走后台任务并返回 202 JSON
    api = FakeApi()
    old = runtime.CONFIG.get("export_async_rows")
    runtime.CONFIG["export_async_rows"] = 1
    try:
        api._table_export("测试导出", "Sheet1", ["列1"], [["a"], ["b"]])
        assert api.json_out_status == 202 and api.json_out_payload.get("job_id"), api.json_out_payload
        jid = api.json_out_payload["job_id"]
        deadline = time.time() + 10
        status = None
        while time.time() < deadline:
            status = export_jobs.status(jid, 7)
            if status and status["status"] == "done":
                break
            time.sleep(0.03)
        assert status and status["status"] == "done", status
        api.api_export_job_file(type("M", (), {"group": lambda self, i: jid})(), {})
        code, body, content_type, headers = api.sent
        assert code == 200 and body[:2] == b"PK", (code, body[:4])
        assert "attachment" in headers.get("Content-Disposition", "")

        # 3. 低于阈值保持同步二进制下载
        runtime.CONFIG["export_async_rows"] = 100
        api2 = FakeApi()
        api2._table_export("小导出", "Sheet1", ["列1"], [["a"]])
        assert api2.json_out_payload is None and api2.sent and api2.sent[0] == 200
        assert api2.sent[1][:2] == b"PK"
    finally:
        if old is None:
            runtime.CONFIG.pop("export_async_rows", None)
        else:
            runtime.CONFIG["export_async_rows"] = old
    print("test_export_async: passed")


if __name__ == "__main__":
    main()
