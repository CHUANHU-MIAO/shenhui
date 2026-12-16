"""0030: 物化主角色分配行（复审 P0-2 配套）。

背景：``role_of`` 改为由**生效角色集合**推导业务身份后，"只有主角色、
没有 user_roles 行"的账号回退主角色（兼容口径保留）；但一旦该账号被
授予任何分配行（如临时授权），原主角色即不再回退生效——复审探针确认
这是真实的权限丢失路径。

本迁移把**所有缺主角色分配行**的用户物化一条永久启用行，与建号入口的
``sync_primary_role`` 物化逻辑一致，从数据层消除该中间态。

幂等：NOT EXISTS 守卫，可重入。回滚：删除 assigned_by='迁移物化' 的行。
"""

import sqlalchemy as sa
from alembic import op

revision = "0030_materialize_primary_role"
down_revision = "0029_customer_market"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("""
        INSERT INTO user_roles (user_id, role_id, enabled, assigned_by, reason)
        SELECT u.id, u.role_id, TRUE, '迁移物化', NULL
        FROM users u
        WHERE u.role_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM user_roles ur
              WHERE ur.user_id = u.id AND ur.role_id = u.role_id
          )
    """))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "DELETE FROM user_roles WHERE assigned_by = '迁移物化'"
    ))
