# -*- coding: utf-8 -*-
"""M4 预检：业务确认口径应用逻辑（纯函数）测试。

不连接 DataDrive、不改正式库；只验证：
- 发运：仅剔除“业务已结束”的旧行 id，其余（继续跟进）保留；
- 收货：仅把与被 DM 命中旧行同五元键的未匹配旧行视为已确认旧重复；
- 未传确认配置时原清单不变。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import m4_cutover as c  # noqa: E402

PASSED = 0
FAILED = 0


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print("OK   " + name)
    else:
        FAILED += 1
        print("FAIL " + name + ((" :: " + str(detail)) if detail else ""))


def inbound_row(no, batch="B1", part="P1", lpn="L1", time="2026-12-20 10:00:00"):
    return {"recv_no": no, "batch_no": batch, "part_code": part, "lpn": lpn, "recv_time": time}


def main():
    # 1) 未传确认：原样返回
    rem, det = c.apply_business_confirmations(c.Q_SHIP, [3, 1, 2], {}, {}, None)
    check("no confirmations keeps ids", rem == [3, 1, 2], rem)
    check("no confirmations disabled", det["enabled"] is False and det["resolved"] == 0, det)

    # 2) 发运：82 类业务已结束中命中的剔除；4 类继续跟进保留
    conf = {"ship_tracking": {"closed_ids": [2, 4], "follow_up_ids": [1, 3, 5]}}
    rem, det = c.apply_business_confirmations(c.Q_SHIP, [1, 2, 3, 4, 5], {}, {}, conf)
    check("ship removes only closed ids", rem == [1, 3, 5], rem)
    check("ship detail counts", det["enabled"] and det["resolved"] == 2 and det["remaining"] == 3, det)
    check("ship detail remaining ids", det.get("remaining_ids") == [1, 3, 5], det)
    check("ship detail follow-up count", det.get("follow_up_count") == 3, det)

    # 3) 发运：确认列表里但不属于本次未匹配的 id 不影响其它清单
    rem, det = c.apply_business_confirmations(c.Q_SHIP, [7, 8], {}, {}, {"ship_tracking": {"closed_ids": [1, 2]}})
    check("ship unrelated closed ids ignored", rem == [7, 8] and det["resolved"] == 0, (rem, det))

    # 4) 收货：同五元键的旧重复行剔除；新键/不同键保留
    same = inbound_row("R1")
    other = inbound_row("R9")
    window = {1: dict(same), 2: dict(same), 3: dict(other)}
    matched = {1001: dict(same)}
    conf = {"receipt_putaway": {"readonly_duplicates": True}}
    rem, det = c.apply_business_confirmations(c.Q_INBOUND, [1, 2, 3], window, matched, conf)
    check("receipt removes confirmed duplicate five-key rows", rem == [3], rem)
    check("receipt detail counts", det["enabled"] and det["resolved"] == 2 and det["remaining"] == 1, det)
    check("receipt detail hash deterministic", bool(det.get("resolved_ids_sha256")), det)

    # 5) 收货：不同五元键不能误删
    window2 = {1: inbound_row("R1"), 2: inbound_row("R2")}
    rem, det = c.apply_business_confirmations(c.Q_INBOUND, [1, 2], window2, {1001: inbound_row("R1")}, conf)
    check("receipt keeps different keys", rem == [2] and det["resolved"] == 1, (rem, det))

    # 6) 收货：同五元键但无任何 matched 旧行时，不能当作重复剔除
    window3 = {1: inbound_row("R1"), 2: inbound_row("R1")}
    rem, det = c.apply_business_confirmations(c.Q_INBOUND, [1, 2], window3, {}, conf)
    check("receipt requires a matched sibling", rem == [1, 2] and det["resolved"] == 0, (rem, det))

    # 7) 收货：策略未开启时原样返回
    rem, det = c.apply_business_confirmations(c.Q_INBOUND, [1, 2, 3], window, matched, {"receipt_putaway": {}})
    check("receipt policy off keeps ids", rem == [1, 2, 3] and not det["enabled"], (rem, det))

    print("\n%d passed, %d failed" % (PASSED, FAILED))
    if FAILED:
        print("存在未通过项。")
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
