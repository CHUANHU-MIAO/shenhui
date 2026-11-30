# SQLite → PostgreSQL 迁移预案

> 规划阶段 5 交付物。SQLAlchemy 已抽象 ORM，主要工作是连接串切换 + 并发写验证 +
> 视图方言适配。现阶段不执行，等客户规模上来（并发写冲突 / 数据量增长）再启动。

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

## 四、金额精度红线

现阶段 `Contract.amount` 用 `Float`，规划明确"不算错账"。
迁库时一并改 `Numeric(14,2)`，同时把服务层 `_to_float` 改为 `Decimal` 解析，
避免 0.1 + 0.2 类误差进入应收账龄计算（M1 上线前必须完成）。
