-- 04 已装箱未发运（状态快照：已装箱未发运 / 超期未装载） —— DataDrive 只读，ds_id=5
-- 源：V_BOX_DETAIL WHERE 装载号 IS NULL（未进 BOX_LOAD）；中心仓名称为 NULL，来源库房按 外部单号 前缀推。
-- 实测：wmswh1 209 行 / wmswh2 322 行（<2 秒）。
-- 阈值：超期未装载 = 装箱日期（日期列）距今 > 4 天。
SELECT
    日期     AS BIZ_DATE,      -- 装箱日期（YYYY-MM-DD）
    箱号     AS BOX_NO,
    装载号   AS LOAD_NO,       -- 恒为 NULL
    备件编码 AS SKU,
    备件名称 AS SKU_NAME,
    外部单号 AS EXT_NO,
    数量     AS QTY,
    装载时间 AS LOAD_TIME,     -- 恒为 NULL
    中心仓名称 AS CENTER_NAME  -- 恒为 NULL
FROM {schema}.V_BOX_DETAIL
WHERE 装载号 IS NULL
ORDER BY 箱号, 备件编码
