"""0031: user_roles 外键改为 ON DELETE CASCADE（复审 P0/P1 配套）。

背景：删除账号撞 user_roles 外键的问题已在 delete_user 显式清理一次，
但**其余删除账号的路径**（测试清理、未来逻辑删除联动）反复复发。删除
账号在业务上等价于"撤销其全部角色分配"（分配行无独立存在价值），级联
删除语义正确且根治。

幂等：DO 块守卫（drop + add 均可重入）。
"""

import sqlalchemy as sa
from alembic import op

revision = "0031_user_roles_fk_cascade"
down_revision = "0030_materialize_primary_role"
branch_labels = None
depends_on = None

FK_NAME = "user_roles_user_id_fkey"


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{FK_NAME}'
                  AND conrelid = 'user_roles'::regclass
                  AND NOT EXISTS (
                      SELECT 1 FROM pg_constraint
                      WHERE conname = '{FK_NAME}'
                        AND conrelid = 'user_roles'::regclass
                        AND pg_get_constraintdef(oid) LIKE '%ON DELETE CASCADE%'
                  )
            ) THEN
                ALTER TABLE user_roles DROP CONSTRAINT {FK_NAME};
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{FK_NAME}'
                  AND conrelid = 'user_roles'::regclass
                  AND pg_get_constraintdef(oid) LIKE '%ON DELETE CASCADE%'
            ) THEN
                ALTER TABLE user_roles ADD CONSTRAINT {FK_NAME}
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE;
            END IF;
        END $$;
    """))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{FK_NAME}'
                  AND conrelid = 'user_roles'::regclass
            ) THEN
                ALTER TABLE user_roles DROP CONSTRAINT {FK_NAME};
            END IF;
            ALTER TABLE user_roles ADD CONSTRAINT {FK_NAME}
                FOREIGN KEY (user_id) REFERENCES users(id);
        END $$;
    """))
