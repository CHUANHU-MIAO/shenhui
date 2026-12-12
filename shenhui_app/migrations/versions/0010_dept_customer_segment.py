"""0010 业务板块（国内/国外）：depts.segment + customers.segment（C1 / 施工单 0010）。

背景（客户 2026-12-08 11:10 口头裁定，逐字见
`docs/archive/施工单-0010-业务板块与公共池分区.md`）
------------------------------------------------------------------
「板块从各个部门的数据里来，销售部添加国内、国外的标签，分类统计就行了。另外
公共池里的客户其实也可以分为国内客户和国外客户，国内销售部门开放国内客户的查看，
国外销售部门开放国外客户的查看。」

因此本 revision 只做三件事：

1. **板块挂在部门上**：``depts.segment``（国内 / 国外 / 未分类，非空默认未分类，
   带索引）—— 唯一可维护的板块来源，只有 ``dept_type='sales'`` 的部门能打标签
   （入口在 CRM 设置页，写 ``op_logs``）。
2. **客户冗余一份**：``customers.segment``（同上约束+索引）—— 分类统计要按板块
   聚合、公共池要按板块过滤，冗余列才能高效命中；它由服务层在**改 dept_id 的
   同一事务**里同步（``models.sync_customer_segment``），不接受手工录入。
3. **回填**：私有客户取当前归属部门的板块；公共池/锁定客户因 ``dept_id`` 已清空
   （D66 口径）而保持「未分类」—— **这是预期，不猜**（施工单 §二.2、待确认项 3）。

DDL 为什么写成幂等（IF NOT EXISTS）
----------------------------------
``versioning.STAMP_ANCHOR_REVISION`` 仍是 **0006**：create_all / 旧 init_db 库的
结构已等于 head（``db.create_all()`` 已按 ``models.py`` 把 segment 两列与两个索引
建出来），这类库走「stamp 0006 → upgrade head」，因此 0007（纯数据）、0008、
0009 **和本 0010** 都会在 create_all 库上被执行。本 revision 是 DDL，必须可重入：
``ADD COLUMN IF NOT EXISTS`` / ``CREATE INDEX IF NOT EXISTS``；回填用
``IS DISTINCT FROM`` 收敛（重复执行是 0 行更新）。锚点**不能**前移过 0007
（否则永久跳过 0007 的存量清理，D85 回归），所以锚点保持 0006、由本 revision
自己保证可重入。本 revision 登记进
``versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS``，守卫测试
``tests/test_customer_release_dept_migration.py::TestMigrationContract.test_06``
据此放行；本文件刻意不调用 ``op.add_column`` 等 Alembic DDL，全部走原生 SQL。

顺序（AGENTS §6.3：结构变更 → 数据回填 → 索引/约束 → 校验）
---------------------------------------------------------
1. 两列（非空 + server_default「未分类」，与模型 ``server_default`` 一致）；
2. 回填：先补 NULL，再让私有客户跟随归属部门；
3. 两个普通索引（都**不是唯一索引**，`versioning.HEAD_INDEXES` 不变）；
4. 校验：仍存在空板块就 ``RAISE EXCEPTION``（fail-closed），并打印升级后的板块分布。

downgrade 说明（AGENTS §6.6）
---------------------------
对称删除两个索引与两列。**数据丢失风险**：降级会丢失升级期间人工给部门打的
板块标签、以及全部客户行的板块副本；重新升级只能从部门标签重新推导私有客户，
公共池/锁定客户（dept_id 已空）会永久回到「未分类」，需要人工重新批量打标。
降级前应先把 ``SELECT id, name, segment FROM depts`` 与按板块的客户计数导出留档。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0010_dept_customer_segment"
down_revision: Union[str, None] = "0009_sample_express_ledger"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 板块取值（与 models.SEGMENT_* 同值；迁移不 import 应用代码，故此处复制一份字面量，
# 由 tests/test_customer_segment.py 做「迁移字面量 == 模型常量」的守卫断言）。
SEGMENT_UNCLASSIFIED = "未分类"
SEGMENT_VALUES = ("国内", "国外", "未分类")

# 1) 两列：全部幂等。非空 + 默认「未分类」——历史行直接落到兜底值（不猜）。
COLUMNS_SQL = """
ALTER TABLE depts ADD COLUMN IF NOT EXISTS segment VARCHAR(16) NOT NULL DEFAULT '未分类';
ALTER TABLE customers ADD COLUMN IF NOT EXISTS segment VARCHAR(16) NOT NULL DEFAULT '未分类';
"""

# 2) 回填：私有客户跟随**当前归属部门**；公共池/锁定客户 dept_id 已空，保持未分类。
#    ``IS DISTINCT FROM`` 让重复执行变成 0 行更新（stamp 路径可重入）。
BACKFILL_SQL = """
UPDATE depts SET segment = '未分类' WHERE segment IS NULL;
UPDATE customers SET segment = '未分类' WHERE segment IS NULL;

UPDATE customers AS c
   SET segment = d.segment
  FROM depts AS d
 WHERE c.dept_id = d.id
   AND c.pool_status = 'private'
   AND c.segment IS DISTINCT FROM d.segment;
"""

# 3) 索引：普通索引（按板块聚合/过滤），与模型 index=True 同名。
INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS ix_depts_segment ON depts (segment);
CREATE INDEX IF NOT EXISTS ix_customers_segment ON customers (segment);
"""

# 4) 校验：两列都不允许空；任何空值都是回填失败，整事务回滚（fail-closed）。
POST_VALIDATE_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM depts WHERE segment IS NULL)
       OR EXISTS (SELECT 1 FROM customers WHERE segment IS NULL) THEN
        RAISE EXCEPTION '0010 回填失败：depts/customers 仍有 segment 为空的行';
    END IF;
    IF EXISTS (SELECT 1 FROM customers WHERE segment NOT IN ('国内', '国外', '未分类')) THEN
        RAISE EXCEPTION '0010 回填失败：customers.segment 出现字典外取值';
    END IF;
END $$;
"""

STATS_SQL = """
SELECT segment, count(*) FROM customers GROUP BY segment ORDER BY segment;
"""

DOWNGRADE_SQL = """
DROP INDEX IF EXISTS ix_customers_segment;
DROP INDEX IF EXISTS ix_depts_segment;
ALTER TABLE customers DROP COLUMN IF EXISTS segment;
ALTER TABLE depts DROP COLUMN IF EXISTS segment;
"""


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(COLUMNS_SQL))
    bind.execute(sa.text(BACKFILL_SQL))
    bind.execute(sa.text(INDEXES_SQL))
    bind.execute(sa.text(POST_VALIDATE_SQL))
    stats = ", ".join(f"{seg}={n}" for seg, n in bind.execute(sa.text(STATS_SQL)))
    print(f"[0010] depts/customers.segment 已就绪（国内/国外/未分类，带索引）；"
          f"升级后客户板块分布：{stats or '无客户行'}")


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(DOWNGRADE_SQL))
    print("[0010] downgrade：已删除 depts/customers.segment 与两个索引（板块标签不可恢复）")
