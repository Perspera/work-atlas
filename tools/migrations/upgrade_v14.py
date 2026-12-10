# -*- coding: utf-8 -*-
"""v14 升级：取消审批发布流程，批次状态与表结构归一。

审批发布流程删除后，状态机只剩 草稿 → 计算中 → 计算完成（可改量）→ 已归档：

1. 历史批次状态归一：`reviewing` / `approved` 回到 `ready`（还能继续改量、归档），
   `published` 归到 `archived`（已经定稿）。
2. 删除只服务于审批发布的列：reject_reason / reject_code / submitted_hash /
   approved_hash / published_hash / submitted_at / reviewed_at / reviewed_by /
   reviewed_by_name / published_at / published_by / published_by_name。
3. 删除只服务于审批发布的表：plan_run_snapshot（发布快照）、plan_run_event（审核事件时间线）。

可重复执行（幂等）。执行前自动备份数据库。

用法：
    python tools/migrations/upgrade_v14.py              # 生产库
    python tools/migrations/upgrade_v14.py --db 副本.db  # 先在副本上验证
"""
import os
import sqlite3
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

#: 旧状态 → 新状态
STATUS_MAP = {"reviewing": "ready", "approved": "ready", "published": "archived"}

#: 要从 plan_run 删掉的列
DROP_COLUMNS = (
    "reject_reason", "reject_code", "submitted_hash", "approved_hash", "published_hash",
    "submitted_at", "reviewed_at", "reviewed_by", "reviewed_by_name",
    "published_at", "published_by", "published_by_name",
)

#: 要整表删除的表
DROP_TABLES = ("plan_run_snapshot", "plan_run_event")


def _columns(conn, table):
    return {row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)}


def main(argv=None):
    from backend.core import db

    argv = argv if argv is not None else sys.argv[1:]
    db_path = os.path.join(BASE, "data", "dashboard.db")
    if "--db" in argv:
        db_path = os.path.abspath(argv[argv.index("--db") + 1])
    if not os.path.exists(db_path):
        print("数据库不存在，请先启动一次服务：", db_path)
        return 1

    backup_dir = os.path.join(os.path.dirname(db_path), "backup")
    os.makedirs(backup_dir, exist_ok=True)
    backup = os.path.join(
        backup_dir, "pre_upgrade_v14_%s.db" % datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    # 必须用 sqlite3.backup()：库是 WAL 模式且服务可能在写，只复制主文件会拿到
    # 撕裂的副本（丢掉 -wal 里未 checkpoint 的事务），备份就不可用了。
    src = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
    dst = sqlite3.connect(backup)
    src.backup(dst)
    dst.close()
    src.close()
    print("已备份：", backup)

    conn = db.connect()
    if os.path.abspath(conn.execute("PRAGMA database_list").fetchone()[2]) != db_path:
        # --db 指向副本时，db.connect() 的线程连接仍是生产库，必须自己开
        conn.close()
        conn = sqlite3.connect(db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row

    with db.transaction(conn):
        # 1) 状态归一
        for old, new in STATUS_MAP.items():
            cur = conn.execute("UPDATE plan_run SET status=? WHERE status=?", (new, old))
            if cur.rowcount:
                print("plan_run.status：%s → %s 共 %d 行" % (old, new, cur.rowcount))

        # 2) 删列（SQLite 3.35+ 支持 DROP COLUMN；已删过的列跳过）
        existing = _columns(conn, "plan_run")
        for column in DROP_COLUMNS:
            if column in existing:
                conn.execute("ALTER TABLE plan_run DROP COLUMN %s" % column)
        print("plan_run：已删除 %d 个审批发布相关列" % len(DROP_COLUMNS))

        # 3) 删表
        for table in DROP_TABLES:
            conn.execute("DROP TABLE IF EXISTS %s" % table)
        print("已删除表：%s" % "、".join(DROP_TABLES))

        # 4) 校验：不应再有旧状态，也不应再有残留列/表
        left = conn.execute(
            "SELECT COUNT(*) FROM plan_run WHERE status IN ('reviewing','approved','published')"
        ).fetchone()[0]
        if left:
            raise RuntimeError("仍有 %d 个批次停在旧状态，迁移中止" % left)
        residue = _columns(conn, "plan_run") & set(DROP_COLUMNS)
        if residue:
            raise RuntimeError("plan_run 仍残留列 %s，迁移中止" % "、".join(sorted(residue)))
        for table in DROP_TABLES:
            if conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                raise RuntimeError("表 %s 未删除，迁移中止" % table)
        print("校验通过：无旧状态、无残留列与表")
    print("v14 升级完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
