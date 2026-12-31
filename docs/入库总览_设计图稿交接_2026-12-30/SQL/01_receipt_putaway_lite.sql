-- 01 收货上架跟踪（精简版） —— DataDrive 只读，ds_id=5，{schema} 换成 wmswhN
-- 用途：入库总览的「收货 / 上架」事件数据（今日已收/已上架、本月已收、每小时/每日、已收 vs 上架、已收货未上架/库区）。
-- 验证（2026-12-30 复测，wmswh1）：
--   窗口 2026-12-01 00:00:00 ~ 2026-12-28 00:00:00 → 33,411 行（4.8 秒，count 口径）
--   其中 订单类型 IN ('常规订单入库','SR订单入库') → 26,316 行
-- 与正式版 tools/dm_sync/queries/receipt_putaway/query.sql 的差别：
--   去掉了 ERP 回传（ASNDETAILRECEIPT / PMS_INVOICE）、人员（PLAT_LOGIN_USER / PLAT_EMPLOYEE）、
--   LOTATTRIBUTE / PLAT_ISSUE_RELATION_WH 等 join，仅保留图稿需要的列（+外部单号/ASN 类型/推荐库位）。
--   正式落账仍用仓库里的正式 query.sql；本文件用于口径核对、临时取数与页面验收对照。
SELECT
    A.sku                 AS SKU,             -- 备件编码
    S.name                AS PART_NAME,       -- 备件名称
    A.ASN                 AS RECV_NO,         -- 收货单号（= ASN.ASNNO；图稿「订单号」同此）
    R.EXTERNASNNO         AS EXT_NO,          -- 外部单号（来源库房按前 2 位映射，见 03_数据口径）
    RC.description        AS ORDER_TYPE,      -- 订单类型（常规订单入库 / SR订单入库 / …）
    A.lot                 AS LOT,             -- 批次号
    A.toid                AS LPN,
    A.qty1                AS QTY_RECV,        -- 收货量
    A.date1               AS RECV_TIME,       -- 收货日期（datetime）
    TO_CHAR(A.date1, 'yyyy-mm-dd') AS RECV_DATE,
    CASE WHEN NVL(C.qty3, 0) > A.qty1 THEN A.qty1 ELSE NVL(C.qty3, 0) END AS QTY_PUT,  -- 上架量（封顶 ≤ 收货量）
    C.date3               AS PUT_TIME,        -- 上架时间（NULL = 未上架）
    TO_CHAR(C.date3, 'yyyy-mm-dd') AS PUT_DATE,
    C.toloc               AS PUT_LOC,         -- 上架库位
    S.putawayloc          AS SUGGEST_LOC,     -- 推荐库位
    R.TYPE                AS ASN_TYPE         -- 01 常规订单入库 / 04 SR订单入库
FROM (
    SELECT i.sku, i.lot, i.toid, SUM(i.qty) AS qty1,
           SUBSTR(i.SOURCEKEY, 1, 10) AS ASN, MIN(i.ENTRYDT) AS date1, i.fromid
    FROM {schema}.INVTRAN i
    WHERE i.INVTRANTYPE = 'DP' AND i.sourcetype = 'AsnDetailReceiptDetail'
      AND i.ENTRYDT >= TO_DATE('{window_start}', 'yyyy-mm-dd hh24:mi:ss') - 360
      AND i.ENTRYDT <  TO_DATE('{window_end}',   'yyyy-mm-dd hh24:mi:ss')
    GROUP BY i.sku, i.lot, i.toid, SUBSTR(i.SOURCEKEY, 1, 10), i.fromid
) A
LEFT JOIN (
    SELECT i.sku, i.fromid, SUM(i.qty) AS qty3, i.lot,
           MAX(i.ENTRYDT) AS date3, MAX(i.toloc) AS toloc
    FROM {schema}.INVTRAN i
    WHERE i.fromloc IN ('STAGE1', 'STAGE2', 'STAGE')
      AND i.toloc NOT IN ('STAGE1', 'STAGE2', 'STAGE')
      AND i.INVTRANTYPE = 'MV'
      AND i.ENTRYDT >= TO_DATE('{window_start}', 'yyyy-mm-dd hh24:mi:ss') - 360
      AND i.ENTRYDT <  TO_DATE('{window_end}',   'yyyy-mm-dd hh24:mi:ss')
    GROUP BY i.sku, i.fromid, i.lot
) C ON A.lot = C.lot AND A.toid = C.fromid AND A.sku = C.sku
LEFT JOIN {schema}.ASN  R  ON R.ASNNO = A.ASN
LEFT JOIN {schema}.CODES RC ON R.TYPE = RC.CODE AND RC.TYPENAME = 'RECEIPTYPE'
LEFT JOIN {schema}.SKU  S  ON S.SKU = A.sku
WHERE (A.date1 >= TO_DATE('{window_start}', 'yyyy-mm-dd hh24:mi:ss') AND A.date1 < TO_DATE('{window_end}', 'yyyy-mm-dd hh24:mi:ss'))
   OR (C.date3 >= TO_DATE('{window_start}', 'yyyy-mm-dd hh24:mi:ss') AND C.date3 < TO_DATE('{window_end}', 'yyyy-mm-dd hh24:mi:ss'))
ORDER BY A.date1, A.ASN, A.sku
