# -*- coding: utf-8 -*-
"""计划源文件的落盘、哈希与历史目录发现。"""
import hashlib
import os
import re
import time

from backend import paths

KINDS = {
    "asn": "ASN 在途",
    "stock": "供应链库存",
    "orders": "出库订单池明细",
    "supply": "货品供应信息",
    "price": "销售价格表",
    "master": "备件主数据",
    "substitution": "替换件管理",
}

REQUIRED_KINDS = ("asn", "stock", "orders", "supply", "price")
OPTIONAL_KINDS = ("master", "substitution")


def upload_dir(config):
    raw = (config or {}).get("plan_upload_dir") or os.path.join(paths.DATA_DIR, "plan_upload")
    return os.path.normpath(raw)


def history_root(config):
    return os.path.normpath(
        (config or {}).get("plan_history_root")
        or r"Z:\阿维塔\阿维塔计划\历史订单池明细"
    )


def history_upload_dir(config):
    """历史订单池上传目录：和 plan_upload 同级的 data/plan_history。"""
    return os.path.join(os.path.dirname(upload_dir(config)), "plan_history")


def history_dirs(config):
    result = []
    for path in (history_root(config), history_upload_dir(config)):
        if path and path not in result:
            result.append(path)
    return result


def plan_root(config):
    return os.path.normpath(
        (config or {}).get("plan_root")
        or r"Z:\阿维塔\阿维塔计划\计划草稿"
    )


def safe_name(name):
    base = os.path.basename(str(name or "upload.xlsx"))
    base = re.sub(r"[\\/:*?\"<>|\r\n]+", "_", base).strip(" .")
    return base[:120] or "upload.xlsx"


def save_upload(config, kind, raw, filename):
    """把上传的 xlsx 存到 data/plan_upload/<kind>/，返回路径与哈希。"""
    folder = os.path.join(upload_dir(config), kind)
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = "%s_%s" % (stamp, safe_name(filename))
    path = os.path.join(folder, name)
    # 同一秒同名时加序号，避免覆盖
    if os.path.exists(path):
        root, ext = os.path.splitext(path)
        seq = 1
        while os.path.exists("%s_%d%s" % (root, seq, ext)):
            seq += 1
        path = "%s_%d%s" % (root, seq, ext)
    with open(path, "wb") as fh:
        fh.write(raw)
    return {
        "path": path,
        "name": os.path.basename(path),
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def save_history(config, raw, filename):
    """保存历史订单池文件；与源文件分开目录，避免和当期 orders 混在一起。"""
    folder = history_upload_dir(config)
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = "%s_%s" % (stamp, safe_name(filename))
    path = os.path.join(folder, name)
    if os.path.exists(path):
        root, ext = os.path.splitext(path)
        seq = 1
        while os.path.exists("%s_%d%s" % (root, seq, ext)):
            seq += 1
        path = "%s_%d%s" % (root, seq, ext)
    with open(path, "wb") as fh:
        fh.write(raw)
    return {"path": path, "name": os.path.basename(path), "size": len(raw)}


def all_history_files(config):
    seen = set()
    result = []
    for root in history_dirs(config):
        for path in history_files(root):
            key = os.path.basename(path).lower()
            if key in seen:
                continue
            seen.add(key)
            result.append(path)
    result.sort()
    return result


def history_files(root):
    root = os.path.normpath(root or "")
    if not root or not os.path.isdir(root):
        return []
    result = []
    for name in os.listdir(root):
        if not name.lower().endswith((".xlsx", ".xlsm")):
            continue
        if name.startswith("~$"):
            continue
        path = os.path.join(root, name)
        if os.path.isfile(path):
            result.append(path)
    result.sort()
    return result
