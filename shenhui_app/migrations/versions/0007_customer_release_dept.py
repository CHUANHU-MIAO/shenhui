"""0007 customers: 释放到公共池即「无归属」——清理存量残留的 dept_id（D66）。

背景（D66）
-----------
``release()`` / ``batch_release()`` 过去只清 ``owner_id`` / ``owner_name`` 并把
``pool_status`` 置 ``public``，**保留原归属部门** ``dept_id``。后果：

1. ``can_edit_customer`` 的经理分支按 ``dept_id`` 匹配，于是**原部门经理仍能编辑
   公共池客户**（D63 已在中央用「公共池一律不可编辑」堵住，但字段本身仍不自洽）；
2. 「公共池 = 无归属」（§5.1）在库里留下「无主负责人却有归属部门」的行，任何按
   ``dept_id`` 聚合 / 分部门统计的口径都会把公共池客户算进某个部门的业绩。

服务层已在同一次提交里收敛成一条不变量——**只有私有客户才有归属部门**：
单条 ``release`` / ``batch_release`` 清 ``dept_id``；``unlock`` 回公共池时清
``dept_id``；``approve_claim`` 只取认领人部门、``transfer`` / ``batch_transfer``
无条件取接收人部门（R3-3：主负责人与归属部门同事务更新；V1.3:511/662）。
本 revision 负责**存量数据**：把非私有（``public`` / ``locked``）且
``dept_id IS NOT NULL`` 的历史行清成 NULL。

边界：为什么同时处理 locked
--------------------------
``locked`` 不是独立的归属态，而是「在公共池里但员工不可见」的子状态：状态机
``ALLOWED_TRANSITIONS`` 明确 ``private → locked`` 非法（锁定只能对公共客户），
``locked → private`` 也非法（必须先解锁）。所以锁定客户同样**没有归属**，
留着 ``dept_id`` 只会在 ``unlock()`` 之后又变回「public + 有部门」。
（服务层已同步让 ``unlock()`` 清 ``dept_id``；本 revision 清理历史残留。）

审计不丢
--------
释放动作的原始部门一直写在归属流水 ``customer_transfers.from_dept_id``
（``release`` / ``batch_release`` 调 ``_log(..., old_dept_id, None)``）。本 revision
**不删除也不改写**任何流水，因此「某客户何时属于哪个部门」仍可完整回溯；这也正是
「按部门统计释放原因分布」应读的口径（W5c / 待确认项 C5）。

顺序（AGENTS §6.3：结构变更 → 数据回填 → 索引/约束 → 校验）
----------------------------------------------------------
本 revision 是**纯数据修订**，没有 DDL、没有新索引/约束：

1. 统计并清理（``dept_id := NULL``，并打印条数）；
2. fail-closed 校验：清理后仍存在非私有 + ``dept_id`` 非空的行就 RAISE
   EXCEPTION，整个 revision 事务回滚（不静默放过半清理状态）。

downgrade 说明（AGENTS §6.6）
---------------------------
本 revision **没有可自动执行的数据回滚**：结构不变，被清掉的部门值**大部分**留在
``customer_transfers.from_dept_id``——但那只有走过 ``release`` / ``batch_release``
的行才有（这两条路径显式把原部门写进流水）。``lock`` 路径的流水不记部门，演示数据
（``scripts/seed_demo.py``）与 ``handover_service`` 也不写归属流水，**这些行无法从
流水还原**。加上新口径下公共池/锁定客户本就不该有部门，把旧值无条件写回等于复活
缺陷，因此 ``downgrade()`` 是**显式空操作**——不删列、不改数据，只说明这一事实。
确需还原某一批时，按下面的口径人工回填（同一客户多次释放取最近一条 ``release``
流水，且只能覆盖有该流水的行）::

    UPDATE customers c
       SET dept_id = t.from_dept_id
      FROM (
            SELECT DISTINCT ON (customer_id) customer_id, from_dept_id
              FROM customer_transfers
             WHERE action = 'release' AND from_dept_id IS NOT NULL
             ORDER BY customer_id, id DESC
           ) t
     WHERE c.id = t.customer_id
       AND c.pool_status IN ('public', 'locked')
       AND c.dept_id IS NULL;
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
# 注意：alembic 默认 ``alembic_version.version_num`` 是 VARCHAR(32)，revision id
# 必须 ≤ 32 字符（``0007_customer_release_clears_dept`` 有 33 个字符，会在
# stamp 时抛 StringDataRightTruncation，因此这里用短名）。
revision: str = "0007_customer_release_dept"
down_revision: Union[str, None] = "0006_customer_followup_v13"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 「无归属」的池状态集合：public（可认领/无效区）与 locked（公共池内被总经理锁定）。
# 必须与 ``domain.customer_pool.PUBLIC`` / ``LOCKED`` 同值——Alembic 的 DO 块无法
# 绑定 SQL 参数，只能写字面量，因此这里把值集中成一个元组；守卫测试
# ``tests/test_customer_release_dept_migration.py::TestMigrationContract`` 会与
# domain 比对，改口径时漏改这里会当场红，而不是悄悄留下口径分叉。
NO_OWNER_POOL_STATUSES = ("public", "locked")

# 逐字复用的谓词：清理、计数、校验三处必须完全同源（D15 的教训）。
_NO_OWNER_PREDICATE = "pool_status IN ({}) AND dept_id IS NOT NULL".format(
    ", ".join("'%s'" % status for status in NO_OWNER_POOL_STATUSES)
)

CLEAR_STALE_DEPT_SQL = (
    "UPDATE customers SET dept_id = NULL WHERE " + _NO_OWNER_PREDICATE
)

COUNT_STALE_DEPT_SQL = "SELECT count(*) FROM customers WHERE " + _NO_OWNER_PREDICATE

# 迁移后的 fail-closed 校验（AGENTS §6.3 第 4 步）：谓词与清理语句同源。
POST_VALIDATE_SQL = """
DO $$
DECLARE
    offending text;
BEGIN
    SELECT string_agg(id::text, ', ' ORDER BY id)
      INTO offending
      FROM customers
     WHERE %s;

    IF offending IS NOT NULL THEN
        RAISE EXCEPTION USING
            ERRCODE = '23514',
            MESSAGE = '0007 完成后仍有非私有客户带归属部门（id: ' || offending
                   || '），D66 口径未收敛，已回滚。';
    END IF;
END
$$;
""" % _NO_OWNER_PREDICATE


def upgrade() -> None:
    bind = op.get_bind()

    # 只锁命中行（pool_status 有索引），但仍先给一个锁等待上限：公共池行多时
    # 在线割接不应无限期排队。锁超时会让整个 revision 回滚，可重入重试。
    bind.execute(sa.text("SET LOCAL lock_timeout = '5s'"))

    stale = bind.execute(sa.text(COUNT_STALE_DEPT_SQL)).scalar_one()
    if stale:
        bind.execute(sa.text(CLEAR_STALE_DEPT_SQL))
    print(
        "[0007] 非私有客户归属部门清理：{} 条 dept_id 置空"
        "（原值保留在 customer_transfers.from_dept_id）".format(stale)
    )

    bind.execute(sa.text(POST_VALIDATE_SQL))


def downgrade() -> None:
    """Schema 无变化；数据修订不可自动回滚（详见模块 docstring）。

    这里故意不写任何 DDL/DML：清掉的部门值只能按 ``customer_transfers``
    人工还原，且公共池/锁定客户在新口径下本就不该有部门。
    """
    print(
        "[0007] downgrade：schema 无变化；已清空的 dept_id 不会自动恢复"
        "（人工还原口径见 revision docstring）"
    )
