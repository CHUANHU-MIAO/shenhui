"""0008 users: 会话纪元 + 冻结快照；离职交接批次快照（W6-A / R6-1/7/8、D72/D74）。

背景（V1.3 §九，表 9-1）
-----------------------
* **R6-1 / D72**：账号冻结/停用后会话必须**立即失效**，不是"下次登录才生效"。
  实现靠 ``users.session_epoch``：状态变更（启用↔冻结↔停用）时自增，登录时把当时
  的纪元写进 session，``load_user`` 逐请求回查 ``status`` 与纪元。
* **R6-8 / D74**：冻结可复核恢复，恢复时**角色与授权按冻结前快照复原**。快照列
  ``frozen_role_id`` / ``frozen_dept_id`` / ``frozen_grants`` / ``frozen_at`` 在冻结
  时刻写入，恢复时据此回写；``frozen_grants`` 存 JSON 授权点编码列表。
* **R6-7 / D74**：交接完成后在**批次内**生成交接清单快照（客户数/移交数/释放数/
  未处理数），部门经理确认归档 —— ``handover_batches`` + 逐条明细
  ``handover_batch_items``（R6-3「失败条目单独列出原因」的落库载体）。

DDL 为什么写成幂等（IF NOT EXISTS）
----------------------------------
``versioning.STAMP_ANCHOR_REVISION`` 仍是 **0006**：create_all / 旧 init_db 库的结构
已等于 head，走「stamp 0006 → upgrade head」，因此 0007（纯数据）**和本 0008** 都会
在 create_all 库上被执行。0007 是纯数据修订天然幂等；本 0008 是 DDL，必须幂等
（``ADD COLUMN IF NOT EXISTS`` / ``CREATE TABLE IF NOT EXISTS``）才能在
「结构已含这些列/表」的 create_all 库上重复执行而不报 ``DuplicateColumn`` /
``DuplicateTable``。锚点若前移到 0008，会永久跳过 0007 的存量清理（D85 回归），
所以锚点保持 0006、由本 revision 自己保证可重入。

守卫测试 ``tests/test_customer_release_dept_migration.py::TestMigrationContract
.test_06`` 扫描锚点之后到 head 的 revision：纯数据修订直接放行；本 revision 若出现
``op.add_column`` 等 Alembic DDL 调用，则必须列进
``versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS``。本文件改用**原生 SQL + IF NOT EXISTS**
（可重入），未调用 ``op.*`` DDL，故既不会触发重复 DDL，也通过守卫。

顺序（AGENTS §6.3：结构变更 → 数据回填 → 索引/约束 → 校验）
----------------------------------------------------------
1. ``users`` 加列（``session_epoch`` 非空默认 0；其余可空）→ 加外键；
2. 建两张新表与索引；
3. 无数据回填（新列对历史行取默认值 / NULL 即可），故无 post-validate 断言。

downgrade 说明（AGENTS §6.6）
---------------------------
对称删除本 revision 新增的列/表/索引。**数据丢失风险**：降级会丢失升级期间写入的
``session_epoch``（会话纪元，降级后所有会话回到"无纪元"、不再逐请求比对）与
``frozen_*`` 冻结快照（恢复时不能再按原角色/授权复原），以及全部交接批次与明细。
降级前应先确认没有"待恢复的冻结账号"与"未归档的交接批次"。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0008_user_session_handover"
down_revision: Union[str, None] = "0007_customer_release_dept"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 1) users 列：全部幂等。session_epoch 非空默认 0（与模型 server_default 一致）。
USERS_COLUMNS_SQL = """
ALTER TABLE users ADD COLUMN IF NOT EXISTS session_epoch INTEGER NOT NULL DEFAULT 0;
ALTER TABLE users ADD COLUMN IF NOT EXISTS frozen_role_id INTEGER;
ALTER TABLE users ADD COLUMN IF NOT EXISTS frozen_dept_id INTEGER;
ALTER TABLE users ADD COLUMN IF NOT EXISTS frozen_grants TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS frozen_at TIMESTAMP WITHOUT TIME ZONE;
"""

# 2) users 外键：约束名固定，先查 pg_constraint 再建（可重入）。
USERS_FK_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_users_frozen_role_id'
    ) THEN
        ALTER TABLE users ADD CONSTRAINT fk_users_frozen_role_id
            FOREIGN KEY (frozen_role_id) REFERENCES roles (id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'fk_users_frozen_dept_id'
    ) THEN
        ALTER TABLE users ADD CONSTRAINT fk_users_frozen_dept_id
            FOREIGN KEY (frozen_dept_id) REFERENCES depts (id);
    END IF;
END $$;
"""

# 3) 交接批次 + 逐条明细：表与索引全部 IF NOT EXISTS。
TABLES_SQL = """
CREATE TABLE IF NOT EXISTS handover_batches (
    id SERIAL PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users (id),
    owner_name VARCHAR(64),
    dept_id INTEGER REFERENCES depts (id),
    operator_id INTEGER REFERENCES users (id),
    operator_name VARCHAR(64),
    reason TEXT,
    customer_count INTEGER NOT NULL DEFAULT 0,
    transferred_count INTEGER NOT NULL DEFAULT 0,
    released_count INTEGER NOT NULL DEFAULT 0,
    unhandled_count INTEGER NOT NULL DEFAULT 0,
    status VARCHAR(16) NOT NULL DEFAULT 'draft',
    confirmed_by INTEGER REFERENCES users (id),
    confirmed_at TIMESTAMP WITHOUT TIME ZONE,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITHOUT TIME ZONE
);

CREATE TABLE IF NOT EXISTS handover_batch_items (
    id SERIAL PRIMARY KEY,
    batch_id INTEGER NOT NULL REFERENCES handover_batches (id),
    customer_id INTEGER REFERENCES customers (id),
    customer_no VARCHAR(32),
    customer_name VARCHAR(255),
    action VARCHAR(16) NOT NULL DEFAULT 'unhandled',
    result VARCHAR(16) NOT NULL DEFAULT 'failed',
    reason TEXT,
    to_user_id INTEGER REFERENCES users (id),
    to_user_name VARCHAR(64),
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_handover_batches_owner_created
    ON handover_batches (owner_id, created_at);
CREATE INDEX IF NOT EXISTS ix_handover_batches_status ON handover_batches (status);
CREATE INDEX IF NOT EXISTS ix_handover_batches_owner_id ON handover_batches (owner_id);
CREATE INDEX IF NOT EXISTS ix_handover_batch_items_batch
    ON handover_batch_items (batch_id, result);
CREATE INDEX IF NOT EXISTS ix_handover_batch_items_batch_id
    ON handover_batch_items (batch_id);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS handover_batch_items;
DROP TABLE IF EXISTS handover_batches;
ALTER TABLE users DROP CONSTRAINT IF EXISTS fk_users_frozen_role_id;
ALTER TABLE users DROP CONSTRAINT IF EXISTS fk_users_frozen_dept_id;
ALTER TABLE users DROP COLUMN IF EXISTS frozen_at;
ALTER TABLE users DROP COLUMN IF EXISTS frozen_grants;
ALTER TABLE users DROP COLUMN IF EXISTS frozen_dept_id;
ALTER TABLE users DROP COLUMN IF EXISTS frozen_role_id;
ALTER TABLE users DROP COLUMN IF EXISTS session_epoch;
"""


def _exec_raw(bind, sql: str) -> None:
    """逐条执行（psycopg3 下用 sa.text，避免多语句驱动的额外语义）。"""
    for statement in sql.split(";"):
        statement = statement.strip()
        if statement:
            bind.execute(sa.text(statement))


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(USERS_COLUMNS_SQL))
    bind.execute(sa.text(USERS_FK_SQL))
    bind.execute(sa.text(TABLES_SQL))
    print("[0008] users 会话纪元/冻结快照与 handover_batches(_items) 已就绪")


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(DOWNGRADE_SQL))
    print("[0008] downgrade：已删除会话纪元/冻结快照列与交接批次表（数据不可恢复）")
