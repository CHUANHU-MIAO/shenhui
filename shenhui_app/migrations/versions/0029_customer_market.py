"""0029: 客户市场维度——国内 / 国际客户 + 国家地区。

背景（2026-12-16 用户需求）：客户录入时填了地区（国内行政区划）但无法表达
国际客户。本次新增：

- ``customers.market``：市场维度，``国内`` / ``国际`` 二值（默认国内，
  存量客户全部回填国内——现行为零收窄）；
- ``customers.country``：国际客户的国家/地区（自由文本 + 表单 datalist
  常用国家，用于客户地图世界模式聚合）。

表单侧：录入时填了国内地区（区划编码）自动判为国内客户；同时提供
「登记为国际客户」勾选框，勾选后强制国际并可填写国家/地区。
"""

import sqlalchemy as sa
from alembic import op

revision = "0029_customer_market"
down_revision = "0028_module_set_expand"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS market VARCHAR(8) "
        "NOT NULL DEFAULT '国内'"
    ))
    bind.execute(sa.text(
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS country VARCHAR(64)"
    ))
    # 复审 P1-8：ADD CONSTRAINT 无 IF NOT EXISTS 语法，用 DO 块守卫——
    # 0029 在 STAMP_SAFE_IDEMPOTENT_REVISIONS 内，stamp 路径会重复执行
    bind.execute(sa.text("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_customers_market'
                  AND conrelid = 'customers'::regclass
            ) THEN
                ALTER TABLE customers ADD CONSTRAINT ck_customers_market
                    CHECK (market IN ('国内', '国际')) NOT VALID;
            END IF;
        END $$;
    """))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_customers_market ON customers (market)"
    ))
    # 回填：存量客户全部国内（幂等：非空不动）
    bind.execute(sa.text(
        "UPDATE customers SET market = '国内' WHERE market IS NULL OR market = ''"
    ))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "ALTER TABLE customers DROP CONSTRAINT IF EXISTS ck_customers_market"
    ))
    bind.execute(sa.text("DROP INDEX IF EXISTS ix_customers_market"))
    # 回滚保留列与数据（只删约束/索引），避免误删市场维度信息
