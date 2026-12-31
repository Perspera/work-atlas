# -*- coding: utf-8 -*-
"""M4 冷归档工具包。

入口：
    python -m tools.cold_archive export  --db ... --warehouse WMWHSE1 --table ship_lines --month 2026-12 --out-dir ...
    python -m tools.cold_archive.ack     --archive-id ... --copied-to "外接盘/路径" [--by 操作人]
    python -m tools.cold_archive list    --db ...
    python -m tools.cold_archive verify  --db ... --archive-id ... [--deep]

清理（cleanup）默认只读检查；真删需要该仓策略 enabled=1 且通过结算 finalized、盘外确认、
归档逐日对平（见 cleanup.py）。policy 子命令查看/设置策略（默认关闭）。
"""
from .core import (  # noqa: F401
    ALLOWED_TABLES,
    ColdArchiveError,
    ack_archive,
    export_month,
    list_archives,
    restore_month,
    verify_archive,
)
from .cleanup import (  # noqa: F401
    cleanup_days,
    get_policy,
    set_policy,
)
