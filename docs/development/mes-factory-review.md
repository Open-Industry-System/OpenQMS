# MES 工厂和产线复核

## 升级和隔离

在维护窗口验证备份能恢复，停止 MES 接入、同步、推送和归档任务，等待在途请求退出。按标准部署流程将 public 升至 `20261224_mes_scope`，使用租户迁移器将各租户升至 `tv028_mes_scope`。为唯一索引构建、表锁和历史扫描留出时间。

迁移禁用工厂与产线不匹配的连接，保留历史记录，按表名和主键登记 `MES_SCOPE_REVIEW`。复合外键立即检查新写入和键值变更。历史事实允许保留原有的空产线。回滚迁移只移除约束，连接保持禁用，审计保留。回滚期间继续暂停受影响的任务。

## 逐条核对

在每个业务 schema 的受控维护会话中分别执行。先确认 `current_schema()` 和搜索路径仅指向本次复核的业务 schema，避免在不同租户间复用查询结果。

```sql
SELECT current_schema(), current_setting('search_path');
SELECT table_name, record_id, factory_id, operated_at
FROM audit_logs
WHERE action = 'MES_SCOPE_REVIEW'
ORDER BY table_name, record_id;
```

| 表 | 主键 | 复核内容 |
| --- | --- | --- |
| mes_connections | connection_id | 对接系统、配置、凭据对应的实际工厂和产线 |
| mes_production_orders | order_id | 源系统工单号、生产时段和归档副本 |
| mes_equipment_status | record_id | 设备编号、采集时间和原始记录 |
| mes_scrap_records | scrap_id | 报废记录、缺陷分类和月度汇总 |
| mes_measurement_ingestions | ingestion_id | 量测来源及 batch_id 关联的采样批次、测量值和报警 |

按连接 ID 对照 MES 原始单据和工厂台账，复查每次绑定变更至停用期间的全部记录，包括已归档工单、月度汇总和待推送消息。已转存的数据可能不再出现在五张源表中。登记受影响的工厂、下游记录、修复依据和审批单。无法证明归属时保持隔离，禁止按连接当前产线批量改写历史。

## 按审批单纠正

下例仅适用于核实工厂无误、产线填写错误的单条记录。在 psql 中设置变量 `actor`（审核操作人 UUID）、`record`（记录 UUID）、`factory`（原工厂 UUID）、`old_line`、`line`（已核实的产线）和 `ticket`（审批单号）。以下命令默认回滚。演练确认仅返回一个预期 ID 后再执行一次并将末尾改为 `COMMIT`。

```sql
BEGIN;
WITH fixed AS (
  UPDATE mes_connections m SET product_line_code = p.code, updated_at = now()
  FROM product_lines p
  WHERE m.connection_id = :'record'::uuid AND NOT m.is_active
    AND m.factory_id = :'factory'::uuid AND m.product_line_code = :'old_line'
    AND p.factory_id = m.factory_id AND p.code = :'line' AND p.is_active
    AND p.code <> m.product_line_code
  RETURNING m.connection_id, m.factory_id
)
INSERT INTO audit_logs (log_id, table_name, record_id, factory_id, action,
                        operated_by, operated_at, changed_fields)
SELECT gen_random_uuid(), 'mes_connections', connection_id, factory_id,
       'MES_SCOPE_REPAIRED', :'actor'::uuid, now(),
       jsonb_build_object('old_line', :'old_line'::text, 'line', :'line'::text,
                          'ticket', :'ticket'::text)
FROM fixed RETURNING record_id;
ROLLBACK;
```

对核实无误的历史事实逐条使用同一事务模板。将两处表名换成上表中的事实表名，将三处 `connection_id` 换成该表主键，去掉 `, updated_at = now()` 和 `AND NOT m.is_active`，并追加与原连接 ID 匹配的条件。工厂本身有误、存在唯一键冲突或影响 SPC、归档、汇总时，保持停用，交由质量负责人核准单独的数据更正及重算方案并保留原始证据。

## 验收

在每个 schema 独立执行下面的只验证演练。全部成功后回滚验证状态，保持 public 与租户迁移定义一致。需要持久化验证状态时，安排后续配对迁移，同时覆盖存量和新建租户。

```sql
BEGIN;
ALTER TABLE mes_connections VALIDATE CONSTRAINT fk_mes_connections_factory_line;
ALTER TABLE mes_production_orders VALIDATE CONSTRAINT fk_mes_production_orders_factory_line;
ALTER TABLE mes_equipment_status VALIDATE CONSTRAINT fk_mes_equipment_status_factory_line;
ALTER TABLE mes_scrap_records VALIDATE CONSTRAINT fk_mes_scrap_records_factory_line;
ALTER TABLE mes_measurement_ingestions VALIDATE CONSTRAINT fk_mes_measurement_ingestions_factory_line;
ROLLBACK;
```

核对审计和修复单、复查历史工单及量测、确认待推送消息目的地和同步检查点后，由有权管理员在维护会话逐个启用已批准的连接。普通更新接口不接受已停用连接。复用上方连接事务，将 SET 子句替换为 `SET is_active = true, updated_at = now()`，将原产线条件改为 `m.product_line_code = :'line'`，移除 `p.code <> m.product_line_code`，审计动作改为 `MES_SCOPE_REENABLED`，记录本次审批单号。验证同厂同步成功、跨厂切换被拒绝、任务重试不重复写入，再恢复定时任务。仍有异常的连接保持停用。
