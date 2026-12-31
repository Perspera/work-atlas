"""结算账本状态机（施工版 §6.2）。

状态约定：
- settle_run：每次结算尝试一行，status = running → done | failed（superseded 预留给人工重开清理）。
- settle_state：每仓每日一行，指向 current_revision；status = pending | settled | finalized | reopened。
- 一次只允许一个 running 的结算尝试；failed 不改变 settle_state（旧 revision 仍可用）。
- finalized 后禁止自动重算；必须先 reopen_settle（必须给原因），再 begin_settle 生成新 revision。
- 业务条件（T+tail、连续两日无变更、对账零差异等）由结算引擎在 finalize 前检查；本模块只管账本不变量。

本模块不写任何 fact_* 表，也不管锁/调度；供结算引擎与运维 CLI 调用。
"""
import datetime
import json

from backend.core import db


class SettlementError(Exception):
    """结算账本状态不允许当前操作。"""


REOPEN_PERMISSION = "action.settle.reopen"


def authorize_reopen(conn, operator):
    """校验正式重开操作人：必须是启用用户且持有 action.settle.reopen 权限。"""
    from backend.core import auth

    username = str(operator or "").strip()
    if not username:
        raise SettlementError("正式重开必须指定有权限的操作人 --operator")
    user = auth.get_user_by_username(conn, username)
    if not user:
        raise SettlementError("正式重开操作人不存在：%s" % username)
    if (user["status"] or "") != "active":
        raise SettlementError("正式重开操作人已停用：%s" % username)
    if REOPEN_PERMISSION not in auth.effective_permissions(conn, user["id"]):
        raise SettlementError(
            "正式重开操作人 %s 缺少权限 %s" % (username, REOPEN_PERMISSION))
    return user


def _valid_date(biz_date):
    try:
        datetime.datetime.strptime(str(biz_date), "%Y-%m-%d")
    except (TypeError, ValueError):
        raise SettlementError("biz_date 必须是 YYYY-MM-DD：%r" % (biz_date,))
    return str(biz_date)


def _json_text(value):
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _audit(conn, operator, action, target, detail):
    """结算状态流转审计；失败不阻断账本事务（db.audit 自身也会吞掉异常）。"""
    try:
        db.audit(conn, {"id": None, "username": operator or "system"}, "", action, target,
                 json.dumps(detail, ensure_ascii=False, sort_keys=True))
    except Exception:
        pass


def _state(conn, warehouse_code, biz_date):
    row = conn.execute(
        "SELECT * FROM settle_state WHERE warehouse_code=? AND biz_date=?",
        (warehouse_code, biz_date),
    ).fetchone()
    return dict(row) if row else None


def begin_settle(conn, warehouse_code, biz_date, trigger="manual", operator="", note=None, now=None):
    """开始一次结算尝试，返回新 settle_run（status=running）。

    - 已有 running 的尝试 → SettlementError。
    - 状态已 finalized → SettlementError（先 reopen）。
    - 新 revision = max(settle_state.current_revision, 历史最大 revision) + 1。
    - 首次结算时补一行 pending 的 settle_state（current_revision=0），完成前不改变状态。
    """
    warehouse_code = (warehouse_code or "").strip()
    if not warehouse_code:
        raise SettlementError("warehouse_code 不能为空")
    biz_date = _valid_date(biz_date)
    trigger = trigger or "manual"
    ts = now or db.now_str()

    state = _state(conn, warehouse_code, biz_date)
    if state and state["status"] == "finalized":
        raise SettlementError(
            "仓库 %s 业务日 %s 已 finalized（revision=%s），重算需先 reopen"
            % (warehouse_code, biz_date, state["current_revision"])
        )
    running = conn.execute(
        "SELECT run_id, revision FROM settle_run "
        "WHERE warehouse_code=? AND biz_date=? AND status='running'",
        (warehouse_code, biz_date),
    ).fetchone()
    if running:
        raise SettlementError(
            "仓库 %s 业务日 %s 已有 running 的结算 run=%s rev=%s"
            % (warehouse_code, biz_date, running["run_id"], running["revision"])
        )
    max_rev = conn.execute(
        "SELECT COALESCE(MAX(revision), 0) FROM settle_run WHERE warehouse_code=? AND biz_date=?",
        (warehouse_code, biz_date),
    ).fetchone()[0]
    rev = max(int(max_rev or 0), int((state or {}).get("current_revision") or 0)) + 1
    run_id = "%s:%s:r%d" % (warehouse_code, biz_date, rev)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO settle_run(run_id, warehouse_code, biz_date, revision, stage, status, "
            "trigger, started_at, operator, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (run_id, warehouse_code, biz_date, rev, "fact", "running", trigger, ts, operator or None, note),
        )
        if state is None:
            conn.execute(
                "INSERT INTO settle_state(warehouse_code, biz_date, current_revision, status, updated_at) "
                "VALUES (?,?,?,?,?)",
                (warehouse_code, biz_date, 0, "pending", ts),
            )
    return get_settle_run(conn, run_id)


def get_settle_run(conn, run_id):
    row = conn.execute("SELECT * FROM settle_run WHERE run_id=?", (run_id,)).fetchone()
    return dict(row) if row else None


def finish_settle(conn, run_id, status="done", checks=None, source_counts=None,
                  source_watermark=None, note=None, now=None):
    """结束一次 running 的结算尝试。

    status=done：run 置 done，settle_state 推进到该 revision 并置 settled。
    status=failed：run 置 failed，settle_state 保持原样（旧 revision/状态仍可用）。
    checks/source_counts 可传 dict/list（存 JSON 文本）或已序列化字符串。
    """
    if status not in ("done", "failed"):
        raise SettlementError("finish_settle 的 status 只能是 done 或 failed")
    run = get_settle_run(conn, run_id)
    if not run:
        raise SettlementError("结算 run 不存在：%s" % (run_id,))
    if run["status"] != "running":
        raise SettlementError("结算 run=%s 当前状态为 %s，不能再结束" % (run_id, run["status"]))
    ts = now or db.now_str()
    checks_text = _json_text(checks) if checks is not None else run["checks"]
    counts_text = _json_text(source_counts) if source_counts is not None else run["source_counts"]
    watermark = source_watermark if source_watermark is not None else run["source_watermark"]
    note_text = note if note is not None else run["note"]

    with db.transaction(conn):
        conn.execute(
            "UPDATE settle_run SET status=?, finished_at=?, checks=?, source_counts=?, "
            "source_watermark=?, note=? WHERE run_id=?",
            (status, ts, checks_text, counts_text, watermark, note_text, run_id),
        )
        state = _state(conn, run["warehouse_code"], run["biz_date"])
        if status == "done":
            if state and state["status"] == "finalized":
                raise SettlementError(
                    "仓库 %s 业务日 %s 已 finalized，不允许被新 run 覆盖"
                    % (run["warehouse_code"], run["biz_date"])
                )
            if state is None:
                conn.execute(
                    "INSERT INTO settle_state(warehouse_code, biz_date, current_revision, status, "
                    "finalized_at, finalized_by, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (run["warehouse_code"], run["biz_date"], run["revision"], "settled", None, None, ts),
                )
            else:
                conn.execute(
                    "UPDATE settle_state SET current_revision=?, status='settled', finalized_at=NULL, "
                    "finalized_by=NULL, updated_at=? WHERE warehouse_code=? AND biz_date=?",
                    (run["revision"], ts, run["warehouse_code"], run["biz_date"]),
                )
        elif state is None:
            conn.execute(
                "INSERT OR IGNORE INTO settle_state(warehouse_code, biz_date, current_revision, status, updated_at) "
                "VALUES (?,?,?,?,?)",
                (run["warehouse_code"], run["biz_date"], 0, "pending", ts),
            )
    return {"run": get_settle_run(conn, run_id), "state": _state(conn, run["warehouse_code"], run["biz_date"])}


def finalize_settle(conn, warehouse_code, biz_date, operator="", now=None):
    """把 settled 状态固化为 finalized（调用方负责确认业务条件与对账已通过）。"""
    biz_date = _valid_date(biz_date)
    state = _state(conn, warehouse_code, biz_date)
    if not state:
        raise SettlementError("仓库 %s 业务日 %s 尚无结算记录" % (warehouse_code, biz_date))
    if state["status"] != "settled":
        raise SettlementError(
            "只有 settled 状态可以 finalize，当前为 %s（revision=%s）"
            % (state["status"], state["current_revision"])
        )
    # 注意：只看 settle_state 指向的 current_revision 对应的 run。
    # 之后若有过失败的更高 revision 尝试（failed 不推进状态），不影响旧 revision 的 finalize。
    cur_run = conn.execute(
        "SELECT status FROM settle_run WHERE warehouse_code=? AND biz_date=? AND revision=?",
        (warehouse_code, biz_date, state["current_revision"]),
    ).fetchone()
    if not cur_run or cur_run["status"] != "done":
        raise SettlementError("当前 revision 对应的结算 run 不是 done，不能 finalize")
    ts = now or db.now_str()
    with db.transaction(conn):
        conn.execute(
            "UPDATE settle_state SET status='finalized', finalized_at=?, finalized_by=?, updated_at=? "
            "WHERE warehouse_code=? AND biz_date=?",
            (ts, operator or None, ts, warehouse_code, biz_date),
        )
        _audit(conn, operator, "settle.finalize", "%s/%s" % (warehouse_code, biz_date),
               {"revision": state["current_revision"], "at": ts})
    return _state(conn, warehouse_code, biz_date)


def reopen_settle(conn, warehouse_code, biz_date, reason, operator="", now=None):
    """重开已 finalized 的仓日：状态改 reopened，必须给原因；下一次 begin 会生成新 revision。"""
    biz_date = _valid_date(biz_date)
    reason = (reason or "").strip()
    if not reason:
        raise SettlementError("重开 finalized 的仓日必须填写原因")
    state = _state(conn, warehouse_code, biz_date)
    if not state:
        raise SettlementError("仓库 %s 业务日 %s 尚无结算记录" % (warehouse_code, biz_date))
    if state["status"] != "finalized":
        raise SettlementError(
            "只有 finalized 状态可以 reopen，当前为 %s" % state["status"]
        )
    ts = now or db.now_str()
    with db.transaction(conn):
        conn.execute(
            "UPDATE settle_state SET status='reopened', finalized_at=NULL, finalized_by=NULL, "
            "reopen_reason=?, reopened_by=?, reopened_at=?, updated_at=? WHERE warehouse_code=? AND biz_date=?",
            (reason, operator or None, ts, ts, warehouse_code, biz_date),
        )
        _audit(conn, operator, "settle.reopen", "%s/%s" % (warehouse_code, biz_date),
               {"reason": reason, "previous_revision": state["current_revision"],
                "previous_finalized_at": state.get("finalized_at"),
                "previous_finalized_by": state.get("finalized_by"), "at": ts})
    return _state(conn, warehouse_code, biz_date)


def latest_settle_run(conn, warehouse_code, biz_date):
    row = conn.execute(
        "SELECT * FROM settle_run WHERE warehouse_code=? AND biz_date=? ORDER BY revision DESC LIMIT 1",
        (warehouse_code, biz_date),
    ).fetchone()
    return dict(row) if row else None


def get_settle_state(conn, warehouse_code, biz_date):
    return _state(conn, warehouse_code, _valid_date(biz_date))


def list_settle_states(conn, warehouse_code=None, biz_date=None, limit=200):
    sql = "SELECT * FROM settle_state"
    where, params = [], []
    if warehouse_code:
        where.append("warehouse_code=?")
        params.append(warehouse_code)
    if biz_date:
        where.append("biz_date=?")
        params.append(_valid_date(biz_date))
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY biz_date DESC, warehouse_code LIMIT ?"
    params.append(int(limit))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]
