SELECT
    b.part_code AS 备件编码,
    b.part_name AS 备件名称,
    b.recv_no AS 收货单号,
    b.erp_wh_name AS ERP仓库名称,
    b.order_type AS 订单类型,
    b.batch_no AS 批次号,
    b.receiver AS 收货人,
    b.lpn AS LPN,
    b.qty_recv AS 收货量,
    b.recv_day AS 收货日期按天,
    b.recv_month AS 收货日期按月,
    b.recv_time AS 收货日期,
    b.qty_put AS 上架量,
    b.put_time AS 上架时间,
    b.put_date AS 上架日期,
    b.put_loc AS 上架库位,
    b.put_person AS 上架人,
    b.suggest_loc AS 推荐库位,
    b.pms_no AS PMS单号,
    b.supplier AS 发出单位,
    b.erp_state AS ERP回传状态,
    b.erp_resp AS ERP响应信息,
    b.erp_dt AS 回传ERP时间,
    b.ship_no AS 发运单号,
    b.invoice_no AS 发票号,
    b.ext_no AS 外部单号,
    b.zone_code AS 库区编码,
    b.zone_name AS 库区
FROM (
    SELECT
        q.*,
        ROW_NUMBER() OVER (
            PARTITION BY q.recv_no, q.batch_no, q.part_code, q.lpn, q.recv_time
            ORDER BY CASE WHEN q.erp_wh_name IS NULL THEN 1 ELSE 0 END,
                     q.erp_wh_name,
                     q.from_id,
                     CASE WHEN q.put_time IS NULL THEN 1 ELSE 0 END,
                     q.put_time DESC
        ) AS rn
    FROM (
        SELECT
            A.sku AS part_code,
            S.name AS part_name,
            A.ASN AS recv_no,
            PIR.USPSYS AS erp_wh_name,
            RC.description AS order_type,
            A.lot AS batch_no,
            E2.name AS receiver,
            A.toid AS lpn,
            A.qty1 AS qty_recv,
            TO_CHAR(A.date1, 'yyyy-mm-dd') AS recv_day,
            TO_CHAR(A.date1, 'yyyy-mm') AS recv_month,
            A.date1 AS recv_time,
            CASE
                WHEN NVL(C.qty3, 0) > A.qty1 THEN A.qty1
                ELSE NVL(C.qty3, 0)
            END AS qty_put,
            C.date3 AS put_time,
            C.DATE4 AS put_date,
            C.toloc AS put_loc,
            E1.name AS put_person,
            S.putawayloc AS suggest_loc,
            R.BUSINESSFIELD01 AS pms_no,
            R.SUPPLIERNAME AS supplier,
            ADR.erp_state AS erp_state,
            ADR.erp_resp AS erp_resp,
            ADR.erp_dt AS erp_dt,
            ADR.ship_no AS ship_no,
            ADR.invoice_no AS invoice_no,
            R.EXTERNASNNO AS ext_no,
            LZ.ZONE_CODE AS zone_code,
            LZ.ZONE_NAME AS zone_name,
            A.fromid AS from_id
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
                    {schema}.INVTRAN i
                WHERE
                    i.INVTRANTYPE = 'DP'
                    AND i.sourcetype = 'AsnDetailReceiptDetail'
                    AND i.ENTRYDT >= TO_DATE('{window_start}', 'yyyy-mm-dd hh24:mi:ss') - 360
                    AND i.ENTRYDT < TO_DATE('{window_end}', 'yyyy-mm-dd hh24:mi:ss')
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
                    {schema}.INVTRAN i
                WHERE
                    i.fromloc IN ('STAGE1', 'STAGE2', 'STAGE')
                    AND i.toloc NOT IN ('STAGE1', 'STAGE2', 'STAGE')
                    AND i.INVTRANTYPE = 'MV'
                    AND i.ENTRYDT >= TO_DATE('{window_start}', 'yyyy-mm-dd hh24:mi:ss') - 360
                    AND i.ENTRYDT < TO_DATE('{window_end}', 'yyyy-mm-dd hh24:mi:ss')
                GROUP BY
                    i.sku,
                    i.fromid,
                    i.lot
            ) C ON A.lot = C.lot
               AND A.toid = C.fromid
               AND A.sku = C.sku
            LEFT JOIN {schema}.ASN R ON R.ASNNO = A.ASN
            LEFT JOIN {schema}.CODES RC ON R.TYPE = RC.CODE
               AND RC.TYPENAME = 'RECEIPTYPE'
            LEFT JOIN {schema}.SKU S ON S.SKU = A.sku
            LEFT JOIN (
                SELECT LOCKEY, ZONEKEY AS ZONE_CODE, NAME AS ZONE_NAME
                FROM (
                    SELECT
                        L.LOCKEY,
                        Z.ZONEKEY,
                        Z.NAME,
                        ROW_NUMBER() OVER (
                            PARTITION BY L.LOCKEY
                            ORDER BY CASE WHEN Z.SECTIONKEY = L.SECTIONKEY THEN 0 ELSE 1 END,
                                     Z.SECTIONKEY, Z.ZONEKEY
                        ) AS RN
                    FROM {schema}.LOC L
                    JOIN {schema}.ZONE Z ON Z.ZONEKEY = L.ZONEKEY
                        AND (Z.SECTIONKEY = L.SECTIONKEY OR Z.SECTIONKEY = 'FACILITY')
                )
                WHERE RN = 1
            ) LZ ON LZ.LOCKEY = S.putawayloc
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
                    {schema}.ASNDETAILRECEIPT ADR
                    LEFT JOIN {schema}.PMS_INVOICE PI ON PI.WMSLINENO = ADR.ASNLINERECEIPTNO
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
            LEFT JOIN {schema}.LOTATTRIBUTE LA ON LA.LOT = A.LOT
               AND LA.SKU = A.SKU
            LEFT JOIN JLPLATFORM.PLAT_ISSUE_RELATION_WH PIR ON PIR.STORLOKEY = LA.LOTTABLE03
        WHERE
            (
                A.date1 >= TO_DATE('{window_start}', 'yyyy-mm-dd hh24:mi:ss')
                AND A.date1 < TO_DATE('{window_end}', 'yyyy-mm-dd hh24:mi:ss')
            )
            OR (
                C.date3 >= TO_DATE('{window_start}', 'yyyy-mm-dd hh24:mi:ss')
                AND C.date3 < TO_DATE('{window_end}', 'yyyy-mm-dd hh24:mi:ss')
            )
    ) q
) b
WHERE b.rn = 1
ORDER BY b.recv_time DESC, b.recv_no, b.batch_no, b.part_code, b.lpn
