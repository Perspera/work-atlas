-- =====================================================================================
-- 06 页面聚合示例（SQLite；按本地库表：inbound_lines / part_master / dm_unreceived_balance /
--    dm_box_status / dm_box_unshipped / dm_alert_config —— 列名以 repo 当前实现为准）
-- 说明：图稿上的每个数字都可以由下面这些聚合出来；页面接口应做成「批量 + 按仓缓存」。
--       :codes 为当前账号可见仓 code 列表；days 等按页面日期参数替换。
-- =====================================================================================

-- ① 今日已收 / 今日已上架 / 本月已收  —— KPI 卡（行数、金额、件数）
--   口径：收货按 recv_date；上架按 put_date；金额 = 数量 × part_master.price（调拨价，元 → /10000 万元）
--   订单类型只含 常规订单入库 / SR订单入库（常规里的重庆长安也要算，图稿已不排除）
SELECT COUNT(*)                                              AS lines,
       SUM(l.qty_recv)                                       AS qty,
       ROUND(SUM(l.qty_recv * IFNULL(p.price, 0)) / 10000.0, 2) AS amount_wan
FROM inbound_lines l
LEFT JOIN part_master p ON p.sku = l.part_code
WHERE l.warehouse_code IN (:codes)
  AND l.recv_date = :today
  AND l.order_type IN ('常规订单入库', 'SR订单入库');

SELECT COUNT(*)                                              AS lines,
       SUM(l.qty_put)                                        AS qty,
       ROUND(SUM(l.qty_put * IFNULL(p.price, 0)) / 10000.0, 2)  AS amount_wan
FROM inbound_lines l
LEFT JOIN part_master p ON p.sku = l.part_code
WHERE l.warehouse_code IN (:codes)
  AND l.put_date = :today
  AND l.order_type IN ('常规订单入库', 'SR订单入库');

-- 今日上架率（件数口径）= 今日上架量合计 / 今日收货量合计（图稿样例 2,103 / 3,366 = 62.48%）
-- 注意：与「已收 vs 上架 · 按来源库房」里的 99.58% 不是一回事：
--       99.58% = 本月收货量中已上架的量（421,008 / 422,800，按当月收货逐行 上架量/收货量 汇总）；
--       62.48% = 今日上架量 / 今日收货量（当天两个口径的量之比，跨日会不同）。
SELECT ROUND(100.0 * (SELECT IFNULL(SUM(qty_put), 0)   FROM inbound_lines WHERE warehouse_code IN (:codes) AND put_date  = :today AND order_type IN ('常规订单入库','SR订单入库'))
                  / NULLIF((SELECT IFNULL(SUM(qty_recv),0) FROM inbound_lines WHERE warehouse_code IN (:codes) AND recv_date = :today AND order_type IN ('常规订单入库','SR订单入库')), 0), 2) AS putaway_rate_today;

-- 本月已收：recv_date >= :month_start AND recv_date <= :today

-- ② 当天每小时 / 每日：收货行、上架行（行数/金额） —— 折线图
--   行数：按 收货时间/上架时间 的小时/日期分组计行（≠0）；金额：Σ 数量×价
SELECT substr(l.recv_time, 12, 2) AS hour, COUNT(*) AS lines,
       ROUND(SUM(l.qty_recv * IFNULL(p.price, 0)) / 10000.0, 2) AS amount_wan
FROM inbound_lines l LEFT JOIN part_master p ON p.sku = l.part_code
WHERE l.warehouse_code IN (:codes) AND l.recv_date = :today AND l.order_type IN ('常规订单入库','SR订单入库')
GROUP BY 1 ORDER BY 1;

SELECT l.put_time IS NOT NULL AS x, substr(l.put_time, 12, 2) AS hour, COUNT(*) AS lines, ...
FROM inbound_lines l ...
WHERE l.warehouse_code IN (:codes) AND l.put_date = :today AND l.order_type IN ('常规订单入库','SR订单入库')
GROUP BY 2 ORDER BY 2;

-- 每日：substr(recv_time,1,10) / substr(put_time,1,10) 分组（12-01 ~ today），行数 & 金额同理

-- ③ 已收 vs 上架 · 按来源库房（收货量 / 已上架量 / 未上架量 / 上架率 / 金额）
--   需要 来源库房：由 外部单号前缀 + 订单类型 映射（见 03_数据口径 §2）。
--   ⚠ 当前 repo receipt_putaway 的 25 列 manifest 没有 外部单号 列（lite SQL 里有 R.EXTERNASNNO），
--     要在 manifest/落库中补 ext_no（或本地按 收货单号 关联 ASN 维表）才能出这个分组。
SELECT source,
       SUM(qty_recv) AS recv_qty,
       SUM(qty_put)  AS put_qty,
       SUM(qty_recv - qty_put) AS unput_qty,
       ROUND(100.0 * SUM(qty_put) / NULLIF(SUM(qty_recv), 0), 2) AS putaway_rate,
       ROUND(SUM(qty_recv * price) / 10000.0, 2) AS amount_wan
FROM (SELECT l.*, IFNULL(p.price, 0) AS price,
             CASE WHEN l.order_type = 'SR订单入库' THEN '重庆长安（SR订单入库）'
                  WHEN l.ext_prefix = 'W3' THEN '重庆中心仓'
                  WHEN l.ext_prefix = '17' THEN '南京中心仓'
                  WHEN l.ext_prefix = '27' THEN '河北中心仓'
                  WHEN l.ext_prefix = '57' THEN '合肥中心仓'
                  WHEN l.ext_prefix = '67' THEN '南昌中心仓'
                  ELSE '其他' END AS source
      FROM inbound_lines l LEFT JOIN part_master p ON p.sku = l.part_code
      WHERE l.warehouse_code IN (:codes) AND l.recv_date >= :month_start AND l.recv_date <= :today
        AND l.order_type IN ('常规订单入库','SR订单入库'))
GROUP BY source ORDER BY recv_qty DESC;
-- 注：按 收货日期（recv_date 在当月）归属；未上架量 = 该行 收货量 − 上架量（上架可能在之后发生，按当前快照值）。

-- ④ 已收货未上架 · 按库区 / 按收货日期×库区 / 超期（>2 天）
--   口径：行 = 收货行（有 qty_recv）；未上架量 = qty_recv − qty_put > 0；库区 = 推荐库位(suggest_loc) → 库区主数据（zone_names）。
--   图稿 12-27 快照：235 行 / 1,792 件 / 78.12 万元（F 散件区 111 行、D 保险杠区 76、E B21 阁楼区 17、B 玻璃区 23、未知 8）。
SELECT zone, COUNT(*) AS lines, SUM(qty_recv - qty_put) AS unput_qty,
       ROUND(SUM((qty_recv - qty_put) * price) / 10000.0, 2) AS amount_wan
FROM (SELECT l.*, IFNULL(p.price,0) AS price, ... zone mapping ... AS zone
      FROM inbound_lines l LEFT JOIN part_master p ON p.sku = l.part_code
      WHERE l.warehouse_code IN (:codes) AND l.qty_recv > l.qty_put
        AND l.recv_date <= :today)
GROUP BY zone ORDER BY lines DESC;

-- 已收未上架超期（> 2 天仍未上架）：在 ④ 基础上 recv_date <= date(:today,'-2 day')；图稿 5 行 / 43 件 / 0.56 万元，全部 12-25 收货。
-- 按收货日期×库区（簇状柱）：按 recv_date（近 3 天） × zone 计行数。

-- ⑤ 未收 · 按来源库房 / 按订单日期（dm_unreceived_balance，qty_open = qty_expected - qty_received）
SELECT CASE WHEN asn_type = '04' THEN '重庆长安（SR订单入库）'
            WHEN asn_type = '01' AND ext_prefix = '20' THEN '重庆长安（订单入库）'
            WHEN ext_prefix = 'W3' THEN '重庆中心仓'
            WHEN ext_prefix = '17' THEN '南京中心仓'
            WHEN ext_prefix = '27' THEN '河北中心仓'
            WHEN ext_prefix = '57' THEN '合肥中心仓'
            WHEN ext_prefix = '67' THEN '南昌中心仓'
            ELSE '其他' END AS source,
       COUNT(DISTINCT asn_no) AS asn_cnt, COUNT(*) AS lines, COUNT(DISTINCT sku) AS sku_cnt,
       SUM(qty_open) AS qty_open,
       ROUND(SUM(qty_open * IFNULL(p.price,0)) / 10000.0, 2) AS amount_wan
FROM dm_unreceived_balance u
LEFT JOIN part_master p ON p.sku = u.sku
WHERE u.warehouse_code IN (:codes) AND u.snapshot_at = (SELECT MAX(snapshot_at) FROM dm_unreceived_balance WHERE warehouse_code = u.warehouse_code)
GROUP BY source;

-- 按订单日期（entry_dt 前 10 位）；超期 = entry_dt 距今 > 15 天（样例超期日期 12-05 / 12-10 / 12-11 / 12-12）
-- 图稿「订单号」= 该日 ASNNO 去重后 ", " 拼接（GROUP_CONCAT(DISTINCT asn_no)）
-- 未收箱/未收装载单 两列：仅 5 个中心仓有（见 03_数据口径 §2.4），需要 V_BOX_DETAIL/装载 按 外部单号 匹配未收单号（当前快照表未含）。

-- ⑥ 箱状态：在途 / 今日已到 / 在途超期未确认 / 已到未收（dm_box_status，阈值在 SQL 里算；阈值取 dm_alert_config）
--   在途 = 未确认（NVL(confirm_status,0) <> 1；快照里的 confirm_status 可能为 NULL/'' ）且 装载时间在近 3 天
--   在途超期未确认 = 未确认 且 装载时间距今 > 10 天
--   今日已到 = substr(arrival_time,1,10) = :today
--   已到未收 = arrival_time <= now-48h 且 箱未收完（SUM(qty_received) < SUM(qty)，按 box_no 汇总）
--   车次 = 装载单数 − 单箱补录（规则见 03_数据口径 §3）；中心仓 = substr(load_id,1,2) 映射（00 南昌/01 南京/02 河北/03 重庆/05 合肥）。

-- ⑦ 已装箱未发运（dm_box_unshipped）：按 来源库房（external_no 前缀）/ 最早装箱日期（biz_date）/ 超期未装载（biz_date 距今 > 4 天）
SELECT CASE WHEN substr(external_no,1,2) = 'W3' THEN '重庆中心仓' ... END AS source,
       COUNT(DISTINCT box_no) AS boxes, COUNT(*) AS lines, COUNT(DISTINCT sku) AS sku_cnt,
       SUM(qty) AS qty, ROUND(SUM(qty * IFNULL(p.price,0))/10000.0, 2) AS amount_wan,
       MIN(biz_date) AS first_box_date
FROM dm_box_unshipped u LEFT JOIN part_master p ON p.sku = u.sku
WHERE u.warehouse_code IN (:codes)
GROUP BY source;
