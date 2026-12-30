-- 02 未收结余（状态快照） —— DataDrive 只读，ds_id=5；每仓最新一份，整仓替换
-- 口径：ASNDETAIL 按 收货单号(ASNNO) + 备件(SKU) 汇总；未收 = SUM(QTYEXPECTED) - SUM(QTYRECEIVED)；只留 未收 > 0；
--       ASN.TYPE IN ('01','04')（常规订单入库 / SR订单入库）；当前 12 月口径要剔除自建 16 位 ASN（ASN1…）与 V 开头单。
--       不按 ASN 状态过滤（已完成/已关闭也可能没收完；状态只作明细列展示）。
-- 验证：2026-12-29 探针 wmswh2 → 7,306 行 2.0 秒；wmswh1 12-27 快照口径 3,991 行（2026-12-30 实时已降到 568 行，数据在推进）。
-- 参数：ENTRYDT 起始日 — 图稿数字是 2026-12-01（当月起）口径；跨月后按业务配置（如近 60 天）滚动，避免漏跨月超期单。
SELECT
    A.ASNNO                           AS ASN_NO,
    S.SKU                             AS SKU,
    MAX(A.TYPE)                       AS ASN_TYPE,     -- 01 / 04
    MAX(SUBSTR(A.EXTERNASNNO, 1, 2))  AS EXT_PREFIX,   -- 外部单号前 2 位（20 / W3 / 17 / 27 / 57 / 67 …）
    MAX(A.ENTRYDT)                    AS ENTRY_DT,     -- 订单日期
    SUM(S.QTYEXPECTED)                AS QTY_EXPECTED,
    SUM(S.QTYRECEIVED)                AS QTY_RECEIVED
FROM {schema}.ASNDETAIL S
JOIN {schema}.ASN A ON A.ASNNO = S.ASNNO
WHERE A.ENTRYDT >= '{entry_from}'          -- 例：'2026-12-01'
  AND A.TYPE IN ('01', '04')
  AND A.ASNNO NOT LIKE 'V%'
  AND A.ASNNO NOT LIKE 'ASN1%'             -- 自建 16 位 ASN（图稿 12-27 口径剔除 9 行 / 308 件）
GROUP BY A.ASNNO, S.SKU
HAVING SUM(S.QTYRECEIVED) < SUM(S.QTYEXPECTED)
ORDER BY A.ASNNO, S.SKU
-- 本地 qty_open = QTY_EXPECTED - QTY_RECEIVED；金额 = qty_open × part_master.price
