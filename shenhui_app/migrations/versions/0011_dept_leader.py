"""0011 部门负责人：``depts.leader_id``（PK-03 / 施工包-权限与数据范围 §PK-03）。

背景
----
`depts` 一直没有负责人字段，`docs/archive/施工包-权限与数据范围-V1.3.md` §1.3 因此判定
「我负责的部门」这一数据范围档**无法实现**：

    class Dept(db.Model):
        id / name / parent_id / sort / status / dingtalk_dept_id / dept_type

本 revision 只加一列 + 一条外键 + 一个普通索引：

``depts.leader_id`` → ``users.id``，**可空、单值**。

- **单值**是客户 2026-12-08 的裁定：**一个部门一个负责人**，不做「多负责人」
  关联表；需要多人时由 PK-01 的授权点承接，而不是让部门负责人变复数。
- **可空**：未指派负责人 = 该部门不进入任何人的「我负责的部门」范围
  （fail-closed，不猜一个默认负责人）。因此本 revision **没有数据回填**：
  回到 NULL 是正确语义，不是漏填。
- 用途只有一个：「我负责的部门及子部门」档（PK-06）按 ``dept.leader_id`` 推导，
  **不是**按 ``user.dept_id`` 推导；树遍历由 `domain/dept_tree.py`（纯领域）承担。

DDL 为什么写成幂等（IF NOT EXISTS）
----------------------------------
``versioning.STAMP_ANCHOR_REVISION`` 仍是 **0006**：create_all / 旧 init_db 库的
结构已等于 head（``db.create_all()`` 已按 ``models.py`` 把 ``leader_id`` 列与
``ix_depts_leader_id`` 索引建出来），这类库走「stamp 0006 → upgrade head」，
因此 0007（纯数据）、0008、0009、0010 **和本 0011** 都会在 create_all 库上被执行。
锚点**不能**前移过 0007（否则永久跳过 0007 的存量清理，D85 回归），所以锚点保持
0006、由本 revision 自己保证可重入：

1. 列：``ADD COLUMN IF NOT EXISTS``；
2. 外键：**先查 pg_constraint 再建**，且不能只按约束名判重 —— create_all 建出的
   FK 由 PG 自动命名（``depts_leader_id_fkey``），只按名判重会在 create_all 库上
   重复挂一条外键。这里按「``depts.leader_id`` 上是否已有指向 ``users`` 的外键」
   判重（与 0009 的 ``sample_mails.customer_id`` 同一写法）；
3. 索引：``CREATE INDEX IF NOT EXISTS``（普通索引，**不是唯一索引**，
   ``versioning.HEAD_INDEXES`` 不变）；
4. 校验：``leader_id`` 不允许指向不存在的用户（悬空外键），fail-closed。

本 revision 登记进 ``versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS``；守卫测试
``tests/test_customer_release_dept_migration.py::TestMigrationContract.test_06``
会扫描锚点之后的 revision 并要求幂等 DDL 出现 ``IF NOT EXISTS``。本文件刻意不调用
``op.add_column`` 等 Alembic DDL，全部走原生 SQL（与 0008/0009/0010 一致）。

顺序（AGENTS §6.3：结构变更 → 数据回填 → 索引/约束 → 校验）
---------------------------------------------------------
1. 加列（可空，无默认值 —— 不回填，NULL 就是「未指派」）；
2. 外键（列上无 FK 才建）；
3. 普通索引（与模型 ``index=True`` 同名）；
4. 校验：悬空 ``leader_id`` 直接 ``RAISE EXCEPTION``，整事务回滚。

downgrade 说明（AGENTS §6.6）
----------------------------
对称删除索引、外键与列。**数据丢失风险**：降级会丢掉全部部门负责人指派，
重新升级后 ``leader_id`` 一律回到 NULL（没有回填来源，钉钉组织接口本期不带该字段），
需要人工按部门重新指派。降级前应先
``SELECT id, name, leader_id FROM depts WHERE leader_id IS NOT NULL`` 导出留档。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0011_dept_leader"
down_revision: Union[str, None] = "0010_dept_customer_segment"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 外键约束名：只有本 revision 自己建的 FK 用这个名字；create_all 库上已有的是
# PG 自动命名，靠下面的「列上是否已有外键」判重识别，不靠名字。
LEADER_FK_NAME = "fk_depts_leader_id_users"
LEADER_INDEX_NAME = "ix_depts_leader_id"

# 1) 加列：可空、单值。不回填（NULL = 未指派负责人，见模块 docstring）。
COLUMN_SQL = """
ALTER TABLE depts ADD COLUMN IF NOT EXISTS leader_id INTEGER;
"""

# 2) 外键：按「depts.leader_id 上是否已有指向 users 的外键」判重
#    （create_all 库上的 FK 是 PG 自动命名）。
FK_SQL = f"""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
        WHERE c.contype = 'f'
          AND c.conrelid = 'depts'::regclass
          AND c.confrelid = 'users'::regclass
          AND a.attname = 'leader_id'
    ) THEN
        ALTER TABLE depts ADD CONSTRAINT {LEADER_FK_NAME}
            FOREIGN KEY (leader_id) REFERENCES users (id);
    END IF;
END $$;
"""

# 3) 普通索引（与模型 index=True 同名）；非唯一，HEAD_INDEXES 不变。
INDEX_SQL = f"""
CREATE INDEX IF NOT EXISTS {LEADER_INDEX_NAME} ON depts (leader_id);
"""

# 4) 校验：悬空 leader_id 一律拒绝（fail-closed），整事务回滚。
POST_VALIDATE_SQL = """
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM depts d
         WHERE d.leader_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM users u WHERE u.id = d.leader_id)
    ) THEN
        RAISE EXCEPTION '0011 校验失败：depts.leader_id 指向不存在的用户';
    END IF;
END $$;
"""

STATS_SQL = """
SELECT count(*) FILTER (WHERE leader_id IS NOT NULL) AS assigned,
       count(*) AS total
  FROM depts;
"""

DOWNGRADE_SQL = f"""
DROP INDEX IF EXISTS {LEADER_INDEX_NAME};
ALTER TABLE depts DROP CONSTRAINT IF EXISTS {LEADER_FK_NAME};
ALTER TABLE depts DROP COLUMN IF EXISTS leader_id;
"""


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(COLUMN_SQL))
    bind.execute(sa.text(FK_SQL))
    bind.execute(sa.text(INDEX_SQL))
    bind.execute(sa.text(POST_VALIDATE_SQL))
    assigned, total = bind.execute(sa.text(STATS_SQL)).one()
    print(f"[0011] depts.leader_id 已就绪（外键 → users.id，可空单值，带索引）；"
          f"当前 {assigned}/{total} 个部门已指派负责人（NULL = 未指派，不猜）")


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(DOWNGRADE_SQL))
    print("[0011] downgrade：已删除 depts.leader_id 与索引（负责人指派不可恢复，"
          "重新升级后一律回到 NULL）")
