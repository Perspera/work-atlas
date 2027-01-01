SELECT
    to_char(max(o.ENTRYDT), 'yyyy-mm-dd') 订单日期,
    O.EXTERNSONO 外部单号,
    O.OMS_ORDER_NO 外部单号2,
    OD.EXTERNLINENO 外部行号,
    o.CONSIGNEEKEY 客户编码,
    (case when o.businessfield14 = '10041001' then '免' when o.businessfield14='10041002' then '不免' else '' end) 是否免运费,
    pc.name 客户类型,
    max(od.sono) WMS单号,
    max(td.s_waveshopkey) 订单组号,
    max(td.putawayzone) 区,
    max(od.SOLINENUMBER) WMS单行号,
    max(o.c_company) 交货地,
    CASE
        WHEN MAX(CASE WHEN od.status IN ('00','02','04','08','09','10','100','11','12','13','130','14','17','18','19') THEN 0 ELSE 1 END) = 0
         AND MIN(CASE WHEN o.status IN ('120','125','98','99') THEN 1 ELSE 0 END) = 1
        THEN MAX(CASE WHEN o.status IN ('120','125','98','99') THEN hst.description END)
        ELSE MAX(ost.description)
    END 状态,
    max(od.ENTRYDT) 订单生成日期,
    MAX(od.sku) 备件编码,
    max(s.NAME) 备件名称,
    max(CK.DESCRIPTION) 订单类型,
    max(OD.ORIGINALQTY) 订单数量,
    max(o.wavekey) 波次号,
    to_char(max(td.ENTRYDT), 'yyyy-MM-dd HH24:mi:ss') 波次号生成时间,
    decode(max(td.status), 0, NULL, to_char(max(pk.PICKDATE), 'yyyy-MM-dd HH24:mi:ss')) 拣货时间,
    decode(max(td.status), 0, 0, max(OD.ORIGINALQTY)) 拣货数量,
    decode(max(td.status), 0, NULL, max(pe.name) KEEP (DENSE_RANK LAST ORDER BY td.status)) 拣货人,
    pk.REVIEWDT 复核时间,
    (
        SELECT e.name
        FROM jlplatform.plat_login_user u
        JOIN jlplatform.plat_employee e ON u.employee_id = e.id
        WHERE u.id = pk.REVIEWID
    ) 复核人,
    max(o.actualshipdate) 出库时间,
    max(od.shippedqty) 出库数量,
    (CASE WHEN max(o.status) = '95' AND max(od.shippedqty) = 0 THEN 'BO' ELSE '否' END) 是否BO,
    max(o.businessfield17) 发运方式,
    round(max(od.unitprice) * max(od.originalqty), 2) 金额,
    la.LOTTABLE03 出库仓库编码,
    pr.USPSYS 出库仓库名称,
    (CASE WHEN o.SEND_FLG_PMS = '1' THEN '是' ELSE '否' END) 是否需要回传ERP,
    (CASE WHEN o.businessfield21 = '1' THEN '是' ELSE '否' END) 是否托管库例外,
    e.name AS 组波人,
    (CASE WHEN o.b_vat IS NOT NULL THEN '是' ELSE '否' END) 是否调整,
    CASE
        WHEN od.send_erp_status = 1 THEN '回传ERP成功'
        WHEN od.send_erp_status = 2 THEN '回传ERP失败'
        ELSE '未回传ERP'
        END 回传ERP状态,
    od.SEND_ERP_MSG 回传ERP信息,
    od.SEND_ERP_ADDDATE 回传ERP时间
FROM {schema}.SODETAIL OD
    LEFT JOIN {schema}.SKU S ON od.OWNERKEY = s.OWNERKEY AND s.sku = od.sku
    LEFT JOIN {schema}.SO O ON od.SONO = o.SONO
    LEFT JOIN {schema}.CODES CK ON ck.TYPENAME = 'ORDERTYPE' AND CK.CODE = O.TYPE
    LEFT JOIN {schema}.SOSTATUSSETUP OST ON od.status = ost.code
    LEFT JOIN {schema}.SOSTATUSSETUP HST ON o.status = hst.code
    LEFT JOIN {schema}.TASKDETAIL TD ON td.orderkey = od.SONO AND td.orderlinenumber = od.SOLINENUMBER
    LEFT JOIN {schema}.PICKDETAIL PK ON pk.ORDERKEY = od.SONO AND pk.orderlinenumber = od.SOLINENUMBER
    LEFT JOIN {schema}.LOTATTRIBUTE LA ON la.lot = pk.lot
    LEFT JOIN jlplatform.plat_issue_relation_wh PR ON pr.STORLOKEY = la.LOTTABLE03 AND o.whkey = pr.whkey
    LEFT JOIN {schema}.WAVE W ON w.wavekey = o.wavekey
    LEFT JOIN jlplatform.plat_login_user u ON u.LOGIN_NAME = w.entryid
    LEFT JOIN jlplatform.plat_employee e ON u.employee_id = e.id
    LEFT JOIN jlplatform.plat_login_user pu ON pu.LOGIN_NAME = td.USERKEY
    LEFT JOIN jlplatform.plat_employee pe ON pu.employee_id = pe.id
    LEFT JOIN {schema}.CUSTOMER C ON c.customerkey = o.CONSIGNEEKEY
    LEFT JOIN jlplatform.plat_code pc ON c.businessfield01 = pc.code AND pc.typename = 'CUSTYPE'
WHERE
    o.ENTRYDT >= TO_DATE('{window_start}', 'yyyy-mm-dd hh24:mi:ss')
    AND o.ENTRYDT < TO_DATE('{window_end}', 'yyyy-mm-dd hh24:mi:ss')
    AND (
        td.status = 9
        OR NOT EXISTS (
            SELECT 1
            FROM {schema}.TASKDETAIL TD9
            WHERE TD9.ORDERKEY = od.SONO
              AND TD9.ORDERLINENUMBER = od.SOLINENUMBER
              AND TD9.status = 9
        )
    )
GROUP BY
    O.EXTERNSONO,
    OD.EXTERNLINENO
ORDER BY
    max(od.sono),
    max(od.SOLINENUMBER),
    O.EXTERNSONO,
    OD.EXTERNLINENO,
    max(td.status)
