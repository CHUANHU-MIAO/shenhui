"""0034: 产品大类选项目录（2026-12-18）。

- ``product_categories``：字段管理 → 产品大类 页签的选项列表；
  记录 status / source / created_by_id / created_by_name / created_at，
  业务员登记客户时确认新增的来源与添加人可追溯；
- 存量客户的 ``customers.product_category`` 去重后回填为「存量数据」；
- ``customers.product_category`` 继续保存名称文本，旧列表/公共池筛选不改。

幂等：CREATE TABLE / CREATE INDEX IF NOT EXISTS，回填 ON CONFLICT DO NOTHING；
downgrade 仅删除本次新建的表（选项目录数据随之丢失，客户已填产品大类文本保留）。
"""

import sqlalchemy as sa
from alembic import op

revision = "0034_product_categories"
down_revision = "0033_ai_chat_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "CREATE TABLE IF NOT EXISTS product_categories ("
        "id SERIAL PRIMARY KEY, "
        "name VARCHAR(64) NOT NULL, "
        "status VARCHAR(16) NOT NULL DEFAULT '启用', "
        "source VARCHAR(16) NOT NULL DEFAULT '管理员维护', "
        "created_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL, "
        "created_by_name VARCHAR(64), "
        "created_at TIMESTAMP NOT NULL DEFAULT now(), "
        "updated_at TIMESTAMP NOT NULL DEFAULT now()"
        ")"
    ))
    bind.execute(sa.text(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_product_categories_name "
        "ON product_categories (name)"
    ))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_product_categories_status "
        "ON product_categories (status)"
    ))
    # 存量产品大类去重回填；同名的保留已有行
    bind.execute(sa.text(
        "INSERT INTO product_categories "
        "(name, status, source, created_by_name, created_at, updated_at) "
        "SELECT DISTINCT btrim(product_category), '启用', '存量数据', '存量数据', "
        "now(), now() FROM customers "
        "WHERE product_category IS NOT NULL AND btrim(product_category) <> '' "
        "ON CONFLICT (name) DO NOTHING"
    ))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("DROP TABLE IF EXISTS product_categories"))
