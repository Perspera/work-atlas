-- 收货上架跟踪：DataDrive / DM 冒烟验证版（2026-12-22）
-- 来源：需求方提供的 SELECT；经 WMSWH1 schema 补全、当日窗口、别名与 FETCH FIRST 50 适配后，在 WMSDB（ds_id=5）跑通。
-- 注意：本文件硬编码当天与 50 行限制，仅用于验证取数；正式同步版必须参数化日期窗口、移除 50 行上限并走拆批完整性校验。
SELECT
    A.sku AS 备件编码,
    S.name AS 备件名称,
    A.ASN AS 收货单号,
    PIR.USPSYS AS ERP仓库名称,
    RC.description AS 订单类型,
    A.lot AS 批次号,
    E2.name AS 收货人,
    A.toid AS LPN,
    A.qty1 AS 收货量,
    TO_CHAR(A.date1, 'yyyy-mm-dd') AS 收货日期按天,
    TO_CHAR(A.date1, 'yyyy-mm') AS 收货日期按月,
    A.date1 AS 收货日期,
    CASE
        WHEN NVL(C.qty3, 0) > A.qty1 THEN A.qty1
        ELSE NVL(C.qty3, 0)
    END AS 上架量,
    C.date3 AS 上架时间,
    C.DATE4 AS 上架日期,
    C.toloc AS 上架库位,
    E1.name AS 上架人,
    S.putawayloc AS 推荐库位,
    R.BUSINESSFIELD01 AS PMS单号,
    R.SUPPLIERNAME AS 发出单位,
    ADR.erp_state AS ERP回传状态,
    ADR.erp_resp AS ERP响应信息,
    ADR.erp_dt AS 回传ERP时间,
    ADR.ship_no AS 发运单号,
    ADR.invoice_no AS 发票号
FROM
    (
        SELECT
            i.sku,
            i.lot,
            i.toid,
            SUM(i.qty) AS qty1,
            SUBSTR(i.SOURCEKEY, 1, 10) AS ASN,
            MIN(i.ENTRYDT) AS date1,
            MAX(i.ENTRYID) AS ENTRYID,
            i.fromid
        FROM
            WMSWH1.INVTRAN i
        WHERE
            i.INVTRANTYPE = 'DP'
            AND i.sourcetype = 'AsnDetailReceiptDetail'
            AND i.ENTRYDT >= TRUNC(SYSDATE)
            AND i.ENTRYDT < TRUNC(SYSDATE) + 1
        GROUP BY
            i.sku,
            i.lot,
            i.toid,
            SUBSTR(i.SOURCEKEY, 1, 10),
            i.fromid
    ) A
    LEFT JOIN (
        SELECT
            i.sku,
            i.fromid,
            SUM(i.qty) AS qty3,
            i.lot,
            MAX(i.ENTRYDT) AS date3,
            TO_CHAR(MAX(i.ENTRYDT), 'yyyy-mm-dd') AS DATE4,
            MAX(i.toloc) AS toloc,
            MAX(i.ENTRYID) AS ENTRYID
        FROM
            WMSWH1.INVTRAN i
        WHERE
            i.fromloc IN ('STAGE1', 'STAGE2', 'STAGE')
            AND i.toloc NOT IN ('STAGE1', 'STAGE2', 'STAGE')
            AND i.INVTRANTYPE = 'MV'
            AND i.ENTRYDT > SYSDATE - 360
        GROUP BY
            i.sku,
            i.fromid,
            i.lot
    ) C ON A.lot = C.lot
       AND A.toid = C.fromid
       AND A.sku = C.sku
    LEFT JOIN WMSWH1.ASN R ON R.ASNNO = A.ASN
    LEFT JOIN WMSWH1.CODES RC ON R.TYPE = RC.CODE
       AND RC.TYPENAME = 'RECEIPTYPE'
    LEFT JOIN WMSWH1.SKU S ON S.SKU = A.sku
    LEFT JOIN (
        SELECT
            ADR.ASNNO,
            ADR.SKU,
            ADR.LOT,
            CASE
                WHEN SUM(CASE WHEN ADR.ERP_STATUS = 2 THEN 1 ELSE 0 END) = COUNT(ADR.ASNNO)
                     AND COUNT(ADR.ASNNO) > 0
                THEN '全部成功'
                WHEN SUM(CASE WHEN ADR.ERP_STATUS IN (2, 3) THEN 1 ELSE 0 END) > 0
                THEN '部分回传'
                ELSE '新建'
            END AS erp_state,
            CASE
                WHEN SUM(CASE WHEN ADR.ERP_STATUS = 2 THEN 1 ELSE 0 END) = COUNT(ADR.ASNNO)
                     AND COUNT(ADR.ASNNO) > 0
                THEN NULL
                ELSE REPLACE(
                    TO_CHAR(WM_CONCAT(CASE WHEN ADR.ERP_STATUS = 3 THEN ADR.ERP_MESSAGE END)),
                    ',',
                    '; '
                )
            END AS erp_resp,
            MAX(ADR.ERP_DATE) AS erp_dt,
            MAX(PI.SHIP_NO) AS ship_no,
            MAX(PI.INV_NO) AS invoice_no
        FROM
            WMSWH1.ASNDETAILRECEIPT ADR
            LEFT JOIN WMSWH1.PMS_INVOICE PI ON PI.WMSLINENO = ADR.ASNLINERECEIPTNO
        GROUP BY
            ADR.ASNNO,
            ADR.SKU,
            ADR.LOT
    ) ADR ON ADR.ASNNO = A.ASN
       AND ADR.SKU = A.SKU
       AND ADR.LOT = A.LOT
    LEFT JOIN JLPLATFORM.PLAT_LOGIN_USER U1 ON U1.LOGIN_NAME = C.ENTRYID
    LEFT JOIN JLPLATFORM.PLAT_LOGIN_USER U2 ON U2.LOGIN_NAME = A.ENTRYID
    LEFT JOIN JLPLATFORM.PLAT_EMPLOYEE E1 ON U1.EMPLOYEE_ID = E1.ID
    LEFT JOIN JLPLATFORM.PLAT_EMPLOYEE E2 ON U2.EMPLOYEE_ID = E2.ID
    LEFT JOIN WMSWH1.LOTATTRIBUTE LA ON LA.LOT = A.LOT
       AND LA.SKU = A.SKU
    LEFT JOIN JLPLATFORM.PLAT_ISSUE_RELATION_WH PIR ON PIR.STORLOKEY = LA.LOTTABLE03
ORDER BY
    A.date1 DESC
FETCH FIRST 50 ROWS ONLY
