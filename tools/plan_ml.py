# -*- coding: utf-8 -*-
"""可选 ML 训练脚本。由 Web 进程通过独立 venv 子进程调用。

用法：python tools/plan_ml.py train <db_path> <period>
输出最后一行 JSON：{"name","version","path","metrics"}
"""
import calendar
import json
import os
import sqlite3
import sys

try:
    import numpy as np
    import pandas as pd
    import lightgbm as lgb
except Exception as exc:  # noqa: BLE001
    print("missing ML dependency: %s" % exc, file=sys.stderr)
    sys.exit(3)


def _months_before(period, count):
    year, month = [int(x) for x in period.split("-")[:2]]
    out = []
    for _ in range(count):
        month -= 1
        if month == 0:
            month = 12
            year -= 1
        out.append("%04d-%02d" % (year, month))
    return list(reversed(out))


def build(db_path, period):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    months = _months_before(period, 18)
    rows = conn.execute(
        "SELECT warehouse, month, part_code, qty, order_count FROM plan_sales_month "
        "WHERE month IN (%s)" % ",".join("?" * len(months)),
        months,
    ).fetchall()
    conn.close()
    if not rows:
        raise SystemExit("no sales history")
    df = pd.DataFrame([dict(row) for row in rows])
    df["month_no"] = df["month"].str[5:].astype(int)
    df["t"] = df["month"].map({month: index for index, month in enumerate(months)})
    df["lag1"] = df.groupby(["warehouse", "part_code"])["qty"].shift(1)
    df["lag2"] = df.groupby(["warehouse", "part_code"])["qty"].shift(2)
    df["lag3"] = df.groupby(["warehouse", "part_code"])["qty"].shift(3)
    df["roll3"] = df.groupby(["warehouse", "part_code"])["qty"].transform(lambda s: s.shift(1).rolling(3).mean())
    df["roll6"] = df.groupby(["warehouse", "part_code"])["qty"].transform(lambda s: s.shift(1).rolling(6).mean())
    df["month_sin"] = np.sin(2 * np.pi * df["month_no"] / 12)
    df["month_cos"] = np.cos(2 * np.pi * df["month_no"] / 12)
    df = df.dropna(subset=["lag1", "lag2", "lag3", "roll3"])
    if len(df) < 200:
        raise SystemExit("not enough rows: %d" % len(df))
    return df


def main():
    if len(sys.argv) < 4 or sys.argv[1] != "train":
        print("usage: plan_ml.py train <db_path> <period>", file=sys.stderr)
        return 2
    db_path, period = sys.argv[2], sys.argv[3]
    df = build(db_path, period)
    order = np.arange(len(df))
    cut = int(len(df) * 0.8)
    train, valid = df.iloc[:cut], df.iloc[cut:]
    features = ["warehouse", "part_code", "t", "lag1", "lag2", "lag3", "roll3", "roll6", "month_sin", "month_cos"]
    for col in ("warehouse", "part_code"):
        train[col] = train[col].astype("category")
        valid[col] = valid[col].astype("category")
    model = lgb.LGBMRegressor(
        objective="tweedie", tweedie_variance_power=1.3, n_estimators=400,
        learning_rate=0.05, num_leaves=63, min_child_samples=30, subsample=0.8,
        colsample_bytree=0.8, random_state=42,
    )
    model.fit(train[features], train["qty"])
    pred = np.maximum(0, model.predict(valid[features]))
    actual = valid["qty"].to_numpy()
    wape = float(np.abs(pred - actual).sum() / max(1.0, actual.sum()))
    bias = float((pred - actual).sum() / max(1.0, actual.sum()))
    out_dir = os.environ.get("PLAN_MODEL_DIR") or os.path.join(os.path.dirname(db_path), "plan_models")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "lgbm_%s.txt" % period.replace("-", ""))
    model.booster_.save_model(path)
    print(json.dumps({
        "name": "lgbm_tweedie", "version": period, "path": path,
        "metrics": {"wape": round(wape, 4), "bias": round(bias, 4), "rows": int(len(df))},
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
