# SQLite → PostgreSQL 迁移预案（已被正式切换取代）

> **状态更新（2026-11-30）**：系统已直接以 PostgreSQL 为主库，不再是"将来要迁"。
> 本文保留作两项用途：① 历史 SQLite 数据的搬库步骤；② 从 PG 回退到单机的参考。
> 新部署请直接看 `docs/PostgreSQL部署.md`。
>
> 原始定位：SQLAlchemy 已抽象 ORM，主要工作是连接串切换 + 并发写验证 +
> 视图方言适配。

## 一、ORM 层（无需改动）

- `models.py` 全部用 `db.Column` / `db.relationship`，无 SQLite 专有 SQL。
- `repositories/` 已收口所有数据存取，迁库时只改这一层 + 连接串。
- 唯一约束、索引由 ORM 定义，PostgreSQL 建表时自动带上。

## 二、需要适配的方言差异

| 位置 | SQLite 写法 | PostgreSQL 写法 |
| --- | --- | --- |
| `cli/db_init.py` | `PRAGMA table_info(...)` | `information_schema.columns` |
| `cli/db_init.py` | `sqlite_master` 查表/视图 | `pg_catalog.pg_tables` / `pg_views` |
| `cli/db_init.py` | `ALTER TABLE ... ADD COLUMN` | 相同，但类型名映射（BOOLEAN/TEXT/VARCHAR 通用） |
| `views/finance.py` | `CREATE VIEW IF NOT EXISTS` | PG 无 IF NOT EXISTS，改为先 DROP 再 CREATE |
| `views/finance.py` | `COALESCE(SUM(...),0)` | 相同，无需改 |
| `models.py` | `db.Float` 金额 | 建议迁库时改为 `db.Numeric(14,2)` 避免浮点误差 |

## 三、迁移步骤（预案）

1. **双写验证期**：新库建 PostgreSQL，保留 SQLite 作只读备份；应用配置加开关，
   写操作同时落两库，对比 1 周无差异。
2. **数据迁移**：用 Python 脚本按表顺序导出导入（先主数据后业务表）：
   depts → roles → users → permissions → dict_items → settings →
   customers → customer_contacts → customer_followups → contracts →
   contract_status_logs → expiry_items → attachments → op_logs → reminder_logs。
3. **ID 保持**：显式写入主键 id，不依赖自增重排；迁移后重置序列
   （`SELECT setval(pg_get_serial_sequence('contracts','id'), MAX(id))`）。
4. **视图重建**：执行 `views/finance.py` 的方言适配版，验证
   `v_contract_finance` / `v_customer_summary` 与手工汇总一致。
5. **并发写验证**：重点测合同登记 + 状态流转 + 附件上传同时发生，
   确认无 `database is locked`（迁库主要收益）且事务原子性成立。
6. **切换**：改 `config.py` 的 `SQLALCHEMY_DATABASE_URI`，灰度 1 周后下线双写。

## 四、金额精度红线（已落地，2026-11-30）

- 已落地：`models.Money` 类型 + `utils/money.py`，业务代码全部 `Decimal`，
  SQLite 分支落 REAL 存储、Python 侧量化为两位小数；迁移到 PG 时该分支自动走 `numeric(14,2)`，
  **不需要改业务代码**。
- 迁库时只需确认：`Money.load_dialect_impl` 在 PG 下返回 `Numeric(14,2)`（已是默认行为），
  并抽查历史数据是否都被 `to_decimal` 量化过（老库可能有 4 位小数的浮点尾巴，导入时统一 `to_decimal`）。

## 五、为什么不选 MySQL（备查）

若客户方已有 MySQL 8.0 实例，可改走 MySQL，但需额外处理：

| 点 | 说明 |
| --- | --- |
| `ONLY_FULL_GROUP_BY` | 默认开启，`views/finance.py` 里非聚合列的写法要逐个改 `CASE WHEN` 或 `MAX()` |
| `FILTER (WHERE ...)` | MySQL 不支持，报表改为 `SUM(CASE WHEN … THEN … END)` |
| `TEXT` 默认值 | MySQL 不允许 `TEXT` 带 DEFAULT，需改 `VARCHAR` 或代码侧兜底 |
| 表名大小写 | Linux 下 `lower_case_table_names=0`，代码里表名必须严格小写一致 |
| 版本下限 | 必须 8.0；5.7 缺窗口函数与 CTE，报表代码会退化 |

结论：新起库优先 PostgreSQL；客户强要求 MySQL 时按上表适配，工作量约半天。
