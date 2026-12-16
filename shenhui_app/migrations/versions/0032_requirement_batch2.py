"""0032: 客户答复口径批量落地（2026-12-16 第二批需求确认）。

- ``customer_contacts.wechat`` / ``other_contact``：联系人补微信与其他
  联系方式（答复 §三-9）；
- ``customers.product_category``：产品大类——客户答复 §三-10 明确为
  **客户分类筛分选项**（客户池/列表快速筛选），不作为成交统计口径；
- ``archives.visibility``：档案可见范围——``private`` 仅本人 / ``dept``
  本部门 / ``all`` 全公司 / ``specified`` 指定部门或人员；默认 ``baseline``
  与现行为零收窄。``visible_dept_ids`` / ``visible_user_ids`` 存指定范围
  （JSON 数组文本）；``perm_view/download/edit/delete/share`` 为各动作
  独立作用域（取 visibility 枚举或 ``inherit`` 继承可见范围），默认
  ``inherit`` 保持现有「能看到即可操作」口径；
- ``sample_mails.source``：样品记录来源标注（§三-2）——
  ``钉钉同步`` / ``手工添加``，存量回填钉钉同步；``followup_terminal``
  标记样品测试是否已终结（终结后停止状态提醒）；
- ``sample_communications``：样品沟通记录（§三-2 增加沟通记录）。

幂等：ADD COLUMN / CREATE TABLE IF NOT EXISTS，可重入；downgrade 只删对象，
列与数据保留（AGENTS §6.4 历史数据不删）。
"""

import sqlalchemy as sa
from alembic import op

revision = "0032_requirement_batch2"
down_revision = "0031_user_roles_fk_cascade"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "ALTER TABLE customer_contacts ADD COLUMN IF NOT EXISTS "
        "wechat VARCHAR(64)"
    ))
    bind.execute(sa.text(
        "ALTER TABLE customer_contacts ADD COLUMN IF NOT EXISTS "
        "other_contact VARCHAR(255)"
    ))
    bind.execute(sa.text(
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS "
        "product_category VARCHAR(64)"
    ))
    bind.execute(sa.text(
        "ALTER TABLE archives ADD COLUMN IF NOT EXISTS "
        "visibility VARCHAR(16) NOT NULL DEFAULT 'baseline'"
    ))
    for extra_col in ("visible_dept_ids", "visible_user_ids"):
        bind.execute(sa.text(
            f"ALTER TABLE archives ADD COLUMN IF NOT EXISTS {extra_col} TEXT"
        ))
    for action in ("view", "download", "edit", "delete", "share"):
        bind.execute(sa.text(
            "ALTER TABLE archives ADD COLUMN IF NOT EXISTS "
            f"perm_{action} VARCHAR(16) NOT NULL DEFAULT 'inherit'"
        ))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_archives_visibility "
        "ON archives (visibility)"
    ))
    bind.execute(sa.text(
        "ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS "
        "source VARCHAR(16) NOT NULL DEFAULT '钉钉同步'"
    ))
    bind.execute(sa.text(
        "ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS "
        "followup_terminal BOOLEAN NOT NULL DEFAULT false"
    ))
    bind.execute(sa.text(
        "CREATE TABLE IF NOT EXISTS sample_communications ("
        "id SERIAL PRIMARY KEY, "
        "sample_id INTEGER NOT NULL REFERENCES sample_mails(id) ON DELETE CASCADE, "
        "content TEXT NOT NULL, "
        "operator_id INTEGER REFERENCES users(id), "
        "operator_name VARCHAR(64), "
        "created_at TIMESTAMP NOT NULL DEFAULT now()"
        ")"
    ))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_sample_communications_sample "
        "ON sample_communications (sample_id, created_at)"
    ))
    # 存量回填（幂等）
    bind.execute(sa.text(
        "UPDATE sample_mails SET source = '钉钉同步' WHERE source IS NULL"
    ))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_customers_product_category "
        "ON customers (product_category)"
    ))


def downgrade() -> None:
    bind = op.get_bind()
    # 回滚只删索引与本次新建对象，列与数据保留（AGENTS §6.4 历史数据不删）
    bind.execute(sa.text(
        "DROP INDEX IF EXISTS ix_customers_product_category"
    ))
    bind.execute(sa.text(
        "DROP INDEX IF EXISTS ix_archives_visibility"
    ))
    bind.execute(sa.text(
        "DROP INDEX IF EXISTS ix_sample_communications_sample"
    ))
    bind.execute(sa.text("DROP TABLE IF EXISTS sample_communications"))
