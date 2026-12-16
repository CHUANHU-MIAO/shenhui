"""0027: 角色权限模型（多角色分配 + 角色判定基座）。

结构（全部幂等 IF NOT EXISTS，与 0024/0025/0026 同风格，可重入）：
- ``role_permissions``：角色 × 模块 × 动作 绑定，``User.has_permission`` 的新判定源；
- ``user_roles``：成员 ↔ 角色多对多分配（GoodJob 式成员授权，临时授权带原因与截止时间）。

回填（同样幂等，NOT EXISTS 守卫）：
- ``user_roles``：所有有主角色（users.role_id）的成员插入一行启用记录；
- ``role_permissions``：按「角色成员所在部门的矩阵并集」投影（宽松口径，
  生产切换后权限不收窄，如销售部门员工保留客户编辑权）：
  * 超级管理员 / 总经理：全模块可查可改；
  * 其他角色：其成员所在部门矩阵中任一放行的 (module, action) 即 True；
  * 无成员角色：全模块只读兜底。

回滚：drop 两张表（回填数据随表删除；users.role_id / permissions 原样未动，判定
回退到旧部门矩阵口径，无数据丢失风险）。
"""

import sqlalchemy as sa
from alembic import op

revision = "0027_role_permission_model"
down_revision = "0026_phase2_shared_fields"
branch_labels = None
depends_on = None

# 预设角色 → (module, action) → allowed 基线。与 config.DEPPT 模板口径一致：
# general=全 True；sales={customer:(T,T), supplier:(T,F), employee:(T,F), dept:(T,T)}；
# other=全 (T,F)。未列出的角色一律 other。
PRESET_BASELINES = {
    "超级管理员": {
        ("customer", "view"), ("customer", "edit"),
        ("supplier", "view"), ("supplier", "edit"),
        ("employee", "view"), ("employee", "edit"),
        ("dept", "view"), ("dept", "edit"),
    },
    "总经理": {
        ("customer", "view"), ("customer", "edit"),
        ("supplier", "view"), ("supplier", "edit"),
        ("employee", "view"), ("employee", "edit"),
        ("dept", "view"), ("dept", "edit"),
    },
    "部门经理": {
        ("customer", "view"), ("customer", "edit"),
        ("supplier", "view"),
        ("employee", "view"),
        ("dept", "view"), ("dept", "edit"),
    },
}
OTHER_BASELINE = {
    ("customer", "view"),
    ("supplier", "view"),
    ("employee", "view"),
    ("dept", "view"),
}


def upgrade() -> None:
    bind = op.get_bind()

    bind.execute(sa.text("""
        CREATE TABLE IF NOT EXISTS role_permissions (
            id SERIAL PRIMARY KEY,
            role_id INTEGER NOT NULL REFERENCES roles(id),
            module VARCHAR(32) NOT NULL,
            action VARCHAR(16) NOT NULL,
            allowed BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at TIMESTAMP,
            updated_by VARCHAR(64),
            CONSTRAINT uq_role_module_action UNIQUE (role_id, module, action)
        )
    """))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_role_permissions_role_id "
        "ON role_permissions (role_id)"
    ))
    bind.execute(sa.text("""
        CREATE TABLE IF NOT EXISTS user_roles (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            role_id INTEGER NOT NULL REFERENCES roles(id),
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            reason VARCHAR(128),
            expires_at TIMESTAMP,
            assigned_by VARCHAR(64),
            created_at TIMESTAMP,
            CONSTRAINT uq_user_roles_user_role UNIQUE (user_id, role_id)
        )
    """))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_user_roles_user_id ON user_roles (user_id)"
    ))
    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_user_roles_role_id ON user_roles (role_id)"
    ))

    # ---- 回填 user_roles：有主角色的成员各插一行启用记录（NOT EXISTS 幂等） ----
    bind.execute(sa.text("""
        INSERT INTO user_roles (user_id, role_id, enabled, assigned_by, created_at)
        SELECT u.id, u.role_id, TRUE, '迁移回填', NOW()
        FROM users u
        WHERE u.role_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM user_roles ur
              WHERE ur.user_id = u.id AND ur.role_id = u.role_id
          )
    """))

    # ---- 回填 role_permissions：按角色成员所在部门的矩阵并集投影（NOT EXISTS 幂等） ----
    # 并集口径（宽松）：该角色任一成员所在部门对 (module, action) 放行 → True。
    # 保证生产切换后权限不收窄（如销售部门员工保留客户编辑权）；无成员的角色
    # 落 other 模板（全模块只读）。超管/总经理恒全 True。
    all_pairs = [
        ("customer", "view"), ("customer", "edit"),
        ("supplier", "view"), ("supplier", "edit"),
        ("employee", "view"), ("employee", "edit"),
        ("dept", "view"), ("dept", "edit"),
    ]
    values_sql = ", ".join(
        f"('{module}', '{action}')" for module, action in all_pairs
    )
    bind.execute(sa.text(f"""
        INSERT INTO role_permissions (role_id, module, action, allowed, updated_at, updated_by)
        SELECT r.id,
               p.module,
               p.action,
               CASE WHEN r.name IN ('超级管理员', '总经理') THEN TRUE
                    WHEN EXISTS (
                        SELECT 1 FROM users u
                        JOIN permissions pp
                          ON pp.dept_id = u.dept_id
                         AND pp.module = p.module
                         AND pp.action = p.action
                         AND pp.allowed = TRUE
                        WHERE u.role_id = r.id
                    ) THEN TRUE
                    ELSE FALSE END,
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
    bind.execute(sa.text("DROP TABLE IF EXISTS user_roles"))
    bind.execute(sa.text("DROP TABLE IF EXISTS role_permissions"))
