# PostgreSQL 数据库基线与 Alembic 迁移

> 状态：所有环境统一使用 PostgreSQL 15 + psycopg3，不提供其他数据库方言或兼容分支。
> 表结构变更必须通过 Alembic revision 落库。

## 一、迁移基线

| Revision | 内容 |
| --- | --- |
| `0001_baseline_current_schema` | V1.3 改造前的 PostgreSQL 全量基线，包含 35 张表与两个报表视图 |
| `0002_customer_core_v13` | 客户核心字段、协办/阶段/回收/关联等新表、数据回填与普通索引 |
| `0003_customer_integrity` | 重复数据审计与 PostgreSQL 部分唯一索引 |

旧字段 `credit_code`、`pool`、`last_followup_date` 在第一阶段保留，由 ORM 监听器双写兼容，后续确认无调用方后再单独安排清理迁移。

## 二、新空库

```bash
export SHENHUI_DATABASE_URL="postgresql://shenhui:密码@127.0.0.1:5432/shenhui"
python -m alembic upgrade head
python app.py init-db
```

`init-db` 只负责基础数据、权限播种与视图，不再作为表结构变更入口。

## 三、已有生产库

1. 先完成 PostgreSQL 备份；
2. 确认现有结构对应 V1.3 改造前基线；
3. 标记基线后升级：

```bash
python -m alembic stamp 0001_baseline_current_schema
python -m alembic upgrade head
```

如果 `0003_customer_integrity` 报告重复 `std_name` 或 `tax_no`，迁移会整体回滚。必须由业务人员确认重复记录后手工合并或逻辑删除，禁止脚本自动删数据。

## 四、回滚

```bash
python -m alembic downgrade -1
python -m alembic downgrade 0001_baseline_current_schema
```

`0002` 与 `0003` 的回滚会删除 V1.3 新字段和新表；执行前必须备份，并停止旧代码继续写入新结构。

## 五、上线验证

```bash
python -m alembic current
python -m alembic heads
python -m alembic upgrade head --sql > /tmp/shenhui-upgrade.sql
python -m compileall shenhui_app
```

生产验证重点：

- `customers.std_name` 无空值；
- 有效客户名称与税号无重复；
- `last_followup_at` 已按历史跟进回填；
- 新表外键、检查约束、普通索引与部分唯一索引全部存在；
- 备份可恢复，应用只在迁移到 head 后启动。