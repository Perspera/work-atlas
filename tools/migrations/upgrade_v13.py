# -*- coding: utf-8 -*-
"""v13 升级：回填 plan_line.warehouse 与 plan_run.strategy。

两条都是历史遗留的写入缺口，不改任何数值：

1. `plan_line.warehouse` —— V1 的 INSERT（现 strategies/legacy_v1.py）没有 warehouse 列，
   所以 V1 批次的明细 warehouse 恒为空，按仓筛选和导出拆 sheet 会退化。
   回填来源 `plan_run.warehouse`（V1 是单仓，缺省「华南分仓」）。
2. `plan_run.strategy` —— 字段已存在但多数批次为空，导致策略注册表只能回退到
   plan_version。按 plan_version 推导出策略键。

可重复执行（幂等）。执行前自动备份数据库。

用法：
    python tools/migrations/upgrade_v13.py              # 生产库
    python tools/migrations/upgrade_v13.py --db 副本.db  # 先在副本上验证
"""
import os
import shutil
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

VERSION_TO_STRATEGY = {"v1.0": "legacy", "v1.5": "forecast", "v2.0": "coverage"}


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
        backup_dir, "pre_upgrade_v13_%s.db" % datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    # 必须用 sqlite3.backup()：库是 WAL 模式且服务可能在写，只复制主文件会拿到
    # 撕裂的副本（丢掉 -wal 里未 checkpoint 的事务），备份就不可用了。
    import sqlite3

    src = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
    dst = sqlite3.connect(backup)
    src.backup(dst)
    dst.close()
    src.close()
    print("已备份：", backup)

    conn = db.connect()
    if os.path.abspath(conn.execute("PRAGMA database_list").fetchone()[2]) != db_path:
        # --db 指向副本时，db.connect() 的线程连接仍是生产库，必须自己开
        import sqlite3

        conn.close()
        conn = sqlite3.connect(db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
    with db.transaction(conn):
        # 1) 明细 warehouse：取所属批次的 warehouse；批次也没填时按 V1 缺省补「华南分仓」
        empty = conn.execute(
            "SELECT COUNT(*) FROM plan_line WHERE warehouse IS NULL OR TRIM(warehouse)=''"
        ).fetchone()[0]
        cur = conn.execute(
            "UPDATE plan_line SET warehouse = COALESCE(NULLIF(TRIM("
            "  (SELECT r.warehouse FROM plan_run r WHERE r.id = plan_line.run_id)), ''), '华南分仓') "
            "WHERE warehouse IS NULL OR TRIM(warehouse)=''"
        )
        print("plan_line.warehouse：回填 %d 行（原本为空 %d 行）" % (cur.rowcount, empty))

        # 2) 批次 strategy：只补空值，已有值不动
        filled = 0
        for version, strategy in VERSION_TO_STRATEGY.items():
            cur = conn.execute(
                "UPDATE plan_run SET strategy=? "
                "WHERE (strategy IS NULL OR TRIM(strategy)='') AND plan_version=?",
                (strategy, version),
            )
            filled += cur.rowcount
        rest = conn.execute(
            "SELECT COUNT(*) FROM plan_run WHERE strategy IS NULL OR TRIM(strategy)=''"
        ).fetchone()[0]
        print("plan_run.strategy：回填 %d 行（仍为空 %d 行，plan_version 未知）" % (filled, rest))

        # 3) 校验
        left = conn.execute(
            "SELECT COUNT(*) FROM plan_line WHERE warehouse IS NULL OR TRIM(warehouse)=''"
        ).fetchone()[0]
        if left:
            raise RuntimeError("仍有 %d 行 warehouse 为空，迁移中止" % left)
        print("校验通过：plan_line.warehouse 无空值")
    print("v13 升级完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
