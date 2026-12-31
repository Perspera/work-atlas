-- 03 箱状态（状态快照：在途 / 今日已到 / 在途超期未确认 / 已到未收） —— DataDrive 只读，ds_id=5
-- 源：BOX_LOAD（装载单：装载号/箱号/装载时间/车牌/到货确认状态/到货清点时间）+ JLPLATFORM.BARCODEINFO（箱×SKU 数量/已收数量）
-- 取数子集（否则整月/整表 50 万行+）：近期装载 OR 历史未确认 OR 已到 >48h 仍未收完
-- 注意：图稿的「在途超期未确认」来源车次里存在 C_ARRIVAL_CONFIRMATION_STATUS 为 NULL 且非 1 的情况（wmswh1 有 11 行 NULL），
--       判未确认请用 NVL(C_ARRIVAL_CONFIRMATION_STATUS, 0) <> 1，不要用 <> 1（会把 NULL 漏掉）。
-- 实测（wmswh1，窗口 2026-12-23 00:00 起，now=2026-12-28 12:00，未用 NVL 版本）7,150 行 1.0 秒。
-- 阈值（按仓可配）：在途超期未确认 = 装载日期距今 > 10 天且未确认；已到未收 = 到货确认 > 48h 且 SUM(QTYRECEIVED) < SUM(QTY)；
--                   今日已到 = 到货清点时间在今日；在途 = 未确认 且 装载时间近 3 天。
SELECT
    B.LOADID                          AS LOAD_ID,
    B.PACKNO                          AS BOX_NO,
    B.LOADTIME                        AS LOAD_TIME,
    B.PLATENO                         AS PLATE_NO,
    B.C_ARRIVAL_CONFIRMATION_STATUS   AS CONFIRM_STATUS,
    B.C_ARRIVAL_INVENTORY_TIME        AS ARRIVAL_TIME,
    BI.SKU                            AS SKU,
    BI.QTY                            AS QTY,
    BI.QTYRECEIVED                    AS QTY_RECEIVED
FROM {schema}.BOX_LOAD B
JOIN JLPLATFORM.BARCODEINFO BI ON BI.BOXNO = B.PACKNO
WHERE B.LOADTIME >= '{recent_start}'                                   -- 例：now - 7 天（图稿 3 天口径可改）
   OR NVL(B.C_ARRIVAL_CONFIRMATION_STATUS, 0) <> 1                      -- 历史未确认（量极小）
   OR ( B.C_ARRIVAL_INVENTORY_TIME IS NOT NULL
        AND B.C_ARRIVAL_INVENTORY_TIME <= '{cutoff_48h}'               -- 例：now - 48 小时
        AND B.C_ARRIVAL_INVENTORY_TIME >= '{arrival_floor}'            -- 例：now - 60 天
        AND BI.QTY > BI.QTYRECEIVED )                                  -- 只取未收完的 SKU 行
ORDER BY B.PACKNO, BI.SKU
