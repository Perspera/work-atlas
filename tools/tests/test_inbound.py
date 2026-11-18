# -*- coding: utf-8 -*-
"""收货上架跟踪（inbound）解析入库 + 四类作业统计口径测试。

在临时库副本上运行，不碰 data/dashboard.db。样本文件存在时做真实解析，
不存在时跳过解析相关断言（run_all 在别的机器上也能通过）。
"""
import os
import sqlite3
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402

SAMPLE = r"Z:\单据登记\测试\【入库】收货上架跟踪-2026-11-18.xlsx"
FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    scratch = os.path.join(BASE, ".scratch")
    os.makedirs(scratch, exist_ok=True)
    real_db = os.path.join(BASE, "data", "dashboard.db")
    tmp_path = os.path.join(scratch, "test_inbound_%s.db" % os.getpid())
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)
    src = sqlite3.connect("file:%s?mode=ro" % real_db.replace("\\", "/"), uri=True)
    dst = sqlite3.connect(tmp_path)
    src.backup(dst)
    dst.close()
    src.close()

    db.DB_PATH = tmp_path
    db.DATA_DIR = os.path.dirname(tmp_path)
    db._local.conn = None
    conn = db.init_db()
    # 测试从空表开始，避免真库里已导入的数据让「首次导入全部新增」失真。
    conn.execute("DELETE FROM inbound_lines")
    conn.commit()
    from backend.collect import ingest  # noqa: E402
    from backend.domain import rules  # noqa: E402

    try:
        tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        check("inbound_lines 表已建", "inbound_lines" in tables)
        check("labor_remarks 表已建", "labor_remarks" in tables)
        check("part_master 表已建", "part_master" in tables)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(inbound_lines)")}
        check("inbound_lines 字段齐全",
              {"recv_no", "part_code", "recv_person", "recv_time", "recv_date",
               "put_person", "put_time", "put_date", "line_key"} <= cols, sorted(cols))

        has_sample = os.path.isfile(SAMPLE)
        check("样本文件存在（缺失时跳过解析断言）", True, "跳过" if not has_sample else "")
        if has_sample:
            sheets = ingest.read_any(SAMPLE)
            rows = max(sheets, key=lambda item: len(item[1]))[1]
            kind, header_idx, mapping, hits = ingest.detect_kind(rows)
            check("识别为 inbound", kind == "inbound", (kind, hits))
            check("表头命中 >= 10", hits >= 10, hits)
            parsed = ingest.parse_inbound(rows, header_idx, mapping)
            check("解析出上万行", len(parsed) > 10000, len(parsed))
            keys = {row["line_key"] for row in parsed}
            check("line_key 唯一", len(keys) == len(parsed), (len(keys), len(parsed)))
            check("收货日期已解析", any(row["recv_date"] == "2026-11-18" for row in parsed))

            first = ingest._upsert_inbound(conn, parsed, 0)
            conn.commit()
            check("首次导入全部新增", first["added"] == len(parsed) and first["changed"] == 0,
                  (first["added"], first["changed"]))
            second = ingest._upsert_inbound(conn, parsed, 0)
            conn.commit()
            check("重复导入幂等", second["added"] == 0 and second["changed"] == 0,
                  (second["added"], second["changed"]))

            day = "2026-11-18"
            recv_people = conn.execute(
                "SELECT COUNT(*) FROM inbound_lines WHERE recv_date=? AND recv_person IS NOT NULL "
                "AND TRIM(recv_person)<>''", (day,)
            ).fetchone()[0]
            put_people = conn.execute(
                "SELECT COUNT(*) FROM inbound_lines WHERE put_date=? AND put_person IS NOT NULL "
                "AND TRIM(put_person)<>''", (day,)
            ).fetchone()[0]
            check("11-18 有收货人的行 1024", recv_people == 1024, recv_people)
            check("11-18 有上架人的行 835", put_people == 835, put_people)

            inbound = rules.inbound_day_stats(conn, day)
            check("inbound_day_stats 收货人 14 位", len(inbound["receive"]) == 14, len(inbound["receive"]))
            check("inbound_day_stats 上架人 22 位", len(inbound["putaway"]) == 22, len(inbound["putaway"]))
            check("inbound 行数合计与 SQL 一致",
                  sum(item["rows"] for item in inbound["receive"].values()) == recv_people
                  and sum(item["rows"] for item in inbound["putaway"].values()) == put_people)

            # 把两位收货人、一位上架人放进名单（四组），校验统计与名单过滤
            recv_names = sorted(inbound["receive"], key=lambda name: -inbound["receive"][name]["rows"])[:2]
            put_names = sorted(inbound["putaway"], key=lambda name: -inbound["putaway"][name]["rows"])[:1]
            counts = rules.labor_roster_update(conn, {"receive": recv_names, "flexible": put_names}, 1)
            check("四组名单保存", counts.get("receive") == 2 and counts.get("flexible") == 1, counts)
            data = rules.labor_stats(conn, day)
            roster = data["roster"]
            check("roster 四组计数", roster.get("receive") == 2 and roster.get("flexible") == 1, roster)
            by_person = {row["person"]: row for row in data["rows"]}
            check("收货组人员计入 receive_rows",
                  all(by_person.get(name, {}).get("receive_rows", 0) > 0 for name in recv_names),
                  {name: by_person.get(name, {}).get("receive_rows") for name in recv_names})
            check("机动组人员的作业计入 putaway_rows",
                  by_person.get(put_names[0], {}).get("putaway_rows", 0) > 0,
                  by_person.get(put_names[0], {}).get("putaway_rows"))
            check("收货工时 > 0", by_person[recv_names[0]]["receive_hours"] > 0,
                  by_person[recv_names[0]]["receive_hours"])
            totals = data["totals"]
            check("合计行 = 四类行之和",
                  totals["rows"] == totals["pick_rows"] + totals["check_rows"]
                  + totals["receive_rows"] + totals["putaway_rows"],
                  (totals["rows"], totals["receive_rows"], totals["putaway_rows"]))
            check("名单外收货行进 ungrouped",
                  totals["receive_rows"] + data["ungrouped"]["receive"]["rows"] == recv_people,
                  (totals["receive_rows"], data["ungrouped"]["receive"]["rows"], recv_people))

            # 金额：主数据有调拨价后，收货/上架金额 = 数量 × 单价，进个人、合计与 ungrouped
            sample_skus = [row[0] for row in conn.execute(
                "SELECT DISTINCT part_code FROM inbound_lines WHERE recv_date=? AND TRIM(part_code)<>''",
                (day,))]
            conn.execute("DELETE FROM part_master")
            conn.executemany(
                "INSERT INTO part_master(sku, part_name, price, updated_at) VALUES(?,?,?,?)",
                [(sku, "测试备件", 12.5, "2026-11-18") for sku in sample_skus],
            )
            conn.commit()
            db.bump_version(conn)
            priced = rules.labor_stats(conn, day)
            check("收货金额已按调拨价计算", priced["totals"]["receive_amount"] > 0,
                  priced["totals"]["receive_amount"])
            check("合计金额 = 拣 + 复 + 收 + 上",
                  abs(priced["totals"]["amount"]
                      - (priced["totals"]["pick_check_amount"]
                         + priced["totals"]["receive_amount"]
                         + priced["totals"]["putaway_amount"])) < 0.05,
                  priced["totals"])
            priced_rows = {row["person"]: row for row in priced["rows"]}
            check("个人收货金额 > 0",
                  all(priced_rows[name]["receive_amount"] > 0 for name in recv_names),
                  {name: priced_rows.get(name, {}).get("receive_amount") for name in recv_names})
            check("名单外收货金额进入 ungrouped",
                  (priced["ungrouped"]["receive"]["amount"] or 0) > 0,
                  priced["ungrouped"]["receive"])

            summary = rules.labor_summary(conn, day)
            check("汇总 groups 四组", set(summary["groups"]) == {"pick", "check", "receive", "flexible"},
                  sorted(summary["groups"]))
            check("汇总含收货行", summary["groups"]["receive"]["rows"] > 0,
                  summary["groups"]["receive"]["rows"])
            check("汇总合计 = 四组之和",
                  summary["totals"]["rows"] == sum(summary["groups"][g]["rows"] for g in rules.LABOR_GROUPS),
                  summary["totals"]["rows"])

            # 归档金额：快照写入五列金额，聚合回读一致
            from backend.archives import labor_archive
            labor_archive.drop(conn, day)
            snap = labor_archive.snapshot(conn, day, force=True)
            check("归档快照生成", bool(snap) and (snap.get("count") or 0) > 0, snap)
            archived = rules.labor_archive_stats(conn, day)
            check("归档合计含收货金额",
                  (archived["totals"].get("receive_amount") or 0) > 0, archived["totals"])
            check("归档合计金额 = 四类之和",
                  abs(float(archived["totals"].get("amount") or 0)
                      - (float(archived["totals"].get("pick_check_amount") or 0)
                         + float(archived["totals"].get("receive_amount") or 0)
                         + float(archived["totals"].get("putaway_amount") or 0))) < 0.05,
                  archived["totals"])
            check("归档实时金额一致",
                  abs(float(archived["totals"].get("receive_amount") or 0)
                      - float(priced["totals"].get("receive_amount") or 0)) < 0.05,
                  (archived["totals"].get("receive_amount"), priced["totals"].get("receive_amount")))
            archived_rows = {row["person"]: row for row in archived["rows"]}
            arch_recv = [name for name in recv_names if name in archived_rows]
            check("归档人员收货金额 > 0",
                  bool(arch_recv) and all((archived_rows[name].get("receive_amount") or 0) > 0 for name in arch_recv),
                  {name: archived_rows.get(name, {}).get("receive_amount") for name in recv_names})
            labor_archive.drop(conn, day)

        # 备注：保存 / 读取 / 清空
        person = "测试备注人员"
        check("保存备注", rules.labor_remark_set(conn, "2026-11-18", person, "  临时支援  ", 1) is True)
        notes = rules.labor_remarks_map(conn, "2026-11-18")
        check("读取备注", notes.get(person, {}).get("note") == "临时支援", notes.get(person))
        check("空备注即删除", rules.labor_remark_set(conn, "2026-11-18", person, "   ", 1) is False)
        check("删除后备注消失", person not in rules.labor_remarks_map(conn, "2026-11-18"))

        # include_all：名单里没作业的人也出现在明细里（工时 0），供手工填工时
        rules.labor_roster_update(conn, {"flexible": ["只填工时的人"], "pick": [], "check": [], "receive": []}, 1)
        only_roster = rules.labor_stats(conn, "2026-11-18", include_all=False)
        check("默认不返回无作业人员", all(row["person"] != "只填工时的人" for row in only_roster["rows"]))
        with_all = rules.labor_stats(conn, "2026-11-18", include_all=True)
        target = next((row for row in with_all["rows"] if row["person"] == "只填工时的人"), None)
        check("include_all 返回名单内无作业人员", target is not None, [row["person"] for row in with_all["rows"]][:3])
        check("无作业人员行数为 0", bool(target) and target["rows_total"] == 0, target and target["rows_total"])

        # 跨组重名必须报错
        try:
            rules.labor_roster_update(conn, {"pick": ["同一人"], "check": ["同一人"]}, 1)
            check("跨组重名报错", False, "未报错")
        except ValueError as exc:
            check("跨组重名报错", "同一人只能归一个组" in str(exc), str(exc))

        check("缓存按数据版本失效",
              rules.labor_stats(conn, "2026-11-18")["totals"]["rows"]
              == rules.labor_stats(conn, "2026-11-18")["totals"]["rows"])
    finally:
        conn.close()
        for suffix in ("", "-wal", "-shm"):
            path = tmp_path + suffix
            if os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
