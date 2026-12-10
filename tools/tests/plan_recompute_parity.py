# -*- coding: utf-8 -*-
"""分仓调拨计划 · 重算快照比对。

阶段 1「只重构结构，不改任何计算口径」需要一个能隔离重构本身的闸门。
直接比「库内存量 vs 重算」不行 —— 存量数据陈旧（V1 批次存于 reason_code 特性之前、
人工调整会被重算覆盖、draft 批次从未算过），差异与重构无关。

所以本工具比的是**同一份输入在两个代码版本下的重算结果**：

    python tools/tests/plan_recompute_parity.py snapshot   # 重构前：重算全部批次并存快照
    python tools/tests/plan_recompute_parity.py verify     # 重构后：重算并与快照比对

只读生产库：复制到临时文件再操作，原库不动。
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import paths
from backend.planning import engine, repo

SNAPSHOT = os.path.join(tempfile.gettempdir(), "plan_recompute_snapshot.json")

#: 参与比对的业务列（不含 id / run_id / updated_at / 人工调整留痕列）。
COLUMNS = [
    "warehouse", "part_code", "part_name",
    "m1", "m2", "m3", "m4", "m5", "m6",
    "i_order", "j_avg", "k_sub", "l_count", "m_nat_count", "n_nat_qty",
    "o_hb", "p_hd", "q_hn", "r_ec", "s_ec_shop", "t_air",
    "u_intransit", "v_bo", "w_dealer", "x_months", "y_std", "z_std",
    "aa_suggest", "ab_final", "ac_pack", "ad_cartons", "ae_volume",
    "af_volume_total", "ag_no_transfer", "ah_prev", "ai_prev_stock",
    "aj_prev_count", "ak_price", "al_gap", "am_avg", "an_amount",
    "j6_avg", "current_est",
    "forecast_demand", "safety_stock", "target_stock",
    "forecast_method", "forecast_wape", "demand_class",
    "alloc_priority", "dc_source", "network_gap", "reason_code",
]

FLOAT_TOL = 1e-9


def _same(a, b):
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a or 0) - float(b or 0)) <= FLOAT_TOL
        except (TypeError, ValueError):
            return a == b
    return a == b


def _recompute_all(conn):
    """重算全部批次，返回 {run_id: {(warehouse, part_code): {列: 值}}}。"""
    out = {}
    runs = conn.execute("SELECT id FROM plan_run ORDER BY id").fetchall()
    for run in runs:
        rid = run["id"]
        # 每次重算前清掉明细，保证结果是本轮算法独立算出来的
        conn.execute("DELETE FROM plan_line WHERE run_id=?", (rid,))
        engine.compute_run(conn, repo.get_run(conn, rid), {}, progress=None)
        rows = conn.execute(
            "SELECT %s FROM plan_line WHERE run_id=?" % ",".join(COLUMNS), (rid,)
        ).fetchall()
        out[str(rid)] = {"%s\x1f%s" % (r["warehouse"], r["part_code"]): dict(r) for r in rows}
    return out


def _diff(before, after):
    problems = []
    for rid in sorted(set(before) | set(after), key=int):
        b, a = before.get(rid, {}), after.get(rid, {})
        missing = set(b) - set(a)
        extra = set(a) - set(b)
        if missing:
            problems.append("run#%s 重算后少 %d 行：%s" % (rid, len(missing), sorted(missing)[:3]))
        if extra:
            problems.append("run#%s 重算后多 %d 行：%s" % (rid, len(extra), sorted(extra)[:3]))
        for key in sorted(set(b) & set(a)):
            for col in COLUMNS:
                if not _same(b[key][col], a[key][col]):
                    problems.append("run#%s %s %s: 前=%r 后=%r" % (
                        rid, key.replace("\x1f", "/"), col, b[key][col], a[key][col]))
    return problems


def _fingerprint(conn):
    """记录重算依赖的输入状态。

    参数/主数据/月度面板/源文件任一变化都会让重算结果不同，但与代码无关。
    没有指纹的话，verify 失败时无法区分「输入变了」和「重构改坏了口径」。
    """
    def _max(sql):
        row = conn.execute(sql).fetchone()
        return row[0] if row else None

    sources = []
    for row in conn.execute(
        "SELECT kind, path FROM plan_source ORDER BY kind"
    ).fetchall():
        path = row["path"]
        mtime = None
        if path and os.path.isfile(path):
            mtime = int(os.path.getmtime(path))
        sources.append([row["kind"], mtime])

    return {
        "param": _max("SELECT MAX(updated_at) FROM plan_param"),
        "part": _max("SELECT MAX(updated_at) FROM plan_part"),
        "sales_month": _max("SELECT MAX(updated_at) FROM plan_sales_month"),
        # plan_warehouse 没有 updated_at，用内容指纹代替
        "warehouse": _max(
            "SELECT GROUP_CONCAT(code || ':' || kind || ':' || active) FROM plan_warehouse"
        ),
        "sources": sources,
    }


def _fingerprint_diff(before, after):
    out = []
    for key in ("param", "part", "sales_month", "warehouse"):
        if before.get(key) != after.get(key):
            out.append("%s: 快照时=%s 现在=%s" % (key, before.get(key), after.get(key)))
    old = {k: m for k, m in (before.get("sources") or [])}
    new = {k: m for k, m in (after.get("sources") or [])}
    for kind in sorted(set(old) | set(new)):
        if old.get(kind) != new.get(kind):
            out.append("源文件 %s: 快照时 mtime=%s 现在=%s" % (kind, old.get(kind), new.get(kind)))
    return out


def _consistent_copy(src_path, dst_path):
    """用 sqlite3.backup() 生成一致性副本。

    库是 WAL 模式且服务可能在写，shutil.copy2 只复制主文件会拿到撕裂的副本
    （丢掉 -wal 里未 checkpoint 的事务），重算结果不可信。
    """
    if os.path.exists(dst_path):
        os.remove(dst_path)
    src = sqlite3.connect("file:%s?mode=ro" % src_path.replace("\\", "/"), uri=True)
    dst = sqlite3.connect(dst_path)
    src.backup(dst)
    dst.close()
    src.close()


def main(argv):
    mode = (argv or ["verify"])[0]
    tmp = os.path.join(tempfile.gettempdir(), "plan_parity.db")
    _consistent_copy(paths.DB_PATH, tmp)
    conn = sqlite3.connect(tmp, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        fingerprint = _fingerprint(conn)
        current = _recompute_all(conn)
        total = sum(len(v) for v in current.values())
        if mode == "snapshot":
            with open(SNAPSHOT, "w", encoding="utf-8") as fh:
                json.dump({"fingerprint": fingerprint, "runs": current}, fh, ensure_ascii=False)
            print("已存快照：%d 个批次 / %d 行 -> %s" % (len(current), total, SNAPSHOT))
            return 0
        if not os.path.isfile(SNAPSHOT):
            print("没有快照，先跑：python tools/tests/plan_recompute_parity.py snapshot")
            return 2
        with open(SNAPSHOT, encoding="utf-8") as fh:
            payload = json.load(fh)
        # 兼容旧格式（直接是 {run_id: rows}）
        before = payload.get("runs", payload)
        changed = _fingerprint_diff(payload.get("fingerprint") or {}, fingerprint)
        if changed:
            print("!! 输入已变化（与快照时不同），下面的差异很可能不是代码造成的：")
            for item in changed:
                print("   %s" % item)
            print()
        problems = _diff(before, current)
        print("比对：%d 个批次 / %d 行" % (len(current), total))
        if problems:
            print("不一致 %d 处：" % len(problems))
            for item in problems[:20]:
                print("   %s" % item)
            if len(problems) > 20:
                print("   ... 另有 %d 处" % (len(problems) - 20))
            return 1
        print("结论：重算结果与快照逐行逐列完全一致")
        return 0
    finally:
        conn.close()
        os.remove(tmp)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
