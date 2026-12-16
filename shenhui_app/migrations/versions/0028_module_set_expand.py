"""0028: 模块闭集扩展——样品/档案/智能体纳入角色权限。

背景（2026-12-16 用户要求「界面开通覆盖全部功能模块」）：此前样品权限挂在
customer 上（V1.3 §11 只读接入口径）、档案管理与客户智能体仅登录即可用，
均不出现在「角色管理 / 界面开通」。本次将 MODULE_KEYS 扩至 7 个模块，
0028 给**所有角色**回填新增模块的绑定行，规则（宽松口径，现行为不收窄）：

- ``sample``：跟随该角色 customer 的绑定值（现状样品权限 = 客户权限同源）；
- ``archive``：全 TRUE（现行为 = 登录即可用，无模块闸）；
- ``assistant``：view TRUE / edit FALSE（入口可用；细粒度仍由
  ``agent.customer_agent`` 授权点控制，行为不变）。

同时各蓝图守卫迁移：samples 挂 sample、archives 接 archive、
crm 智能体接 assistant（customer 原守卫解除）。

幂等：NOT EXISTS 守卫，可重入。回滚：删除新增 3 模块的绑定行
（module IN (sample, archive, assistant)），守卫迁移在代码层由 git 回滚。
"""

import sqlalchemy as sa
from alembic import op

revision = "0028_module_set_expand"
down_revision = "0027_role_permission_model"
branch_labels = None
depends_on = None

NEW_MODULES = ("sample", "archive", "assistant")


def upgrade() -> None:
    bind = op.get_bind()
    pairs = [
        ("sample", "view"), ("sample", "edit"),
        ("archive", "view"), ("archive", "edit"),
        ("assistant", "view"), ("assistant", "edit"),
    ]
    values_sql = ", ".join(f"('{m}', '{a}')" for m, a in pairs)
    bind.execute(sa.text(f"""
        INSERT INTO role_permissions (role_id, module, action, allowed, updated_at, updated_by)
        SELECT r.id,
               p.module,
               p.action,
               CASE
                    WHEN p.module = 'archive' THEN TRUE
                    WHEN p.module = 'assistant' THEN (p.action = 'view')
                    ELSE EXISTS (
                        SELECT 1 FROM role_permissions rp
                        WHERE rp.role_id = r.id
                          AND rp.module = 'customer'
                          AND rp.action = p.action
                          AND rp.allowed = TRUE
                    )
               END,
               NOW(),
               '迁移回填'
        FROM roles r
        CROSS JOIN (VALUES {values_sql}) AS p(module, action)
        WHERE NOT EXISTS (
            SELECT 1 FROM role_permissions rp
            WHERE rp.role_id = r.id
              AND rp.module = p.module
              AND rp.action = p.action
        )
    """))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "DELETE FROM role_permissions WHERE module IN ('sample', 'archive', 'assistant')"
    ))
