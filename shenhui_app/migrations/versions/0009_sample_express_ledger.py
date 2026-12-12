"""0009 sample_mails 补齐客户关联/申请人/起止时间；新增样品明细与对账子表（W6-B / D78、D79）。

背景（V1.3 第十一章，逐字行号见 docs/archive/审计-钉钉同步与样品快递.md 第二节）
--------------------------------------------------------------------
* **L885-899 表 11-2 / L903**：样品快递字段映射要覆盖申请人/部门、客户名称、
  样品名称与数量（多行明细）、收件人/电话/地址、快递单号与承运商、审批状态、
  发起与完成时间；字段缺失留空并标注，不阻断落库。旧表只有 5 个字段映射进来，
  且**起止时间从不写入**（D78）。
* **L904-905 / L911-912**：客户关联字段存**客户 ID + 冗余名称**，未匹配时允许
  落库并标「未关联」，由业务在台账中人工关联。
* **L909**：重复事件「以实例 ID 与更新时间做幂等」→ 需要一列来源更新时间。
* **L911-913 / §14（L1140-1143）**：明细行单独建子表（``sample_express_items``：
  express_id / product_name / qty / unit），台账页与客户详情页两个入口。
* **L873-876**：每日对比最近 7 天完整性，差异写补数日志、人工可查看与重试 →
  ``sample_reconcile_logs``。

DDL 为什么写成幂等（IF NOT EXISTS）
----------------------------------
``versioning.STAMP_ANCHOR_REVISION`` 仍是 **0006**：create_all / 旧 init_db 库的结构
已等于 head（``db.create_all()`` 会按 ``models.py`` 直接把本 revision 的新列与新表建出来），
这类库走「stamp 0006 → upgrade head」，因此 0007（纯数据）、0008、**本 0009**
都会在 create_all 库上被执行。0009 是 DDL，必须可重入：
``ADD COLUMN IF NOT EXISTS`` / ``CREATE TABLE IF NOT EXISTS`` / ``CREATE INDEX IF NOT EXISTS``，
外键则**先查 pg_constraint 再建**——注意不能只按约束名判重：create_all 建出的 FK 是
PG 自动命名（``sample_mails_customer_id_fkey``），与迁移里的固定名不同，只查名字会在
create_all 库上重复挂一条外键。因此这里按「sample_mails.customer_id 上是否已有外键」
判定（与 0008 的写法同源，但更严）。

本 revision 登记进 ``versioning.STAMP_SAFE_IDEMPOTENT_REVISIONS``，守卫测试
``tests/test_customer_release_dept_migration.py::TestMigrationContract.test_06``
据此放行；锚点**不能**前移过 0007（否则永久跳过 0007 的存量清理，D85 回归）。

顺序（AGENTS §6.3：结构变更 → 数据回填 → 索引/约束 → 校验）
----------------------------------------------------------
1. ``sample_mails`` 加列（``link_status`` 非空默认「未关联」，与模型 server_default 一致）；
2. 外键（幂等）；
3. 建明细子表与对账日志表、索引；
4. 无数据回填：新列对历史行取 NULL/默认值即可，故无 post-validate 断言。

downgrade 说明（AGENTS §6.6）
---------------------------
对称删除本 revision 新增的表/索引/外键/列。**数据丢失风险**：降级会丢失升级期间
写入的样品明细行、客户人工关联（``customer_id``/``customer_name``/``link_status``）、
起止与审批状态、来源更新时间与全部对账补数记录；降级前应先导出
``sample_express_items`` 与 ``sample_reconcile_logs``，并确认没有未关联记录待处理。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0009_sample_express_ledger"
down_revision: Union[str, None] = "0008_user_session_handover"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 1) sample_mails 扩列：全部幂等。link_status 非空默认「未关联」（与模型一致）。
MAIL_COLUMNS_SQL = """
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS customer_id INTEGER;
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS customer_name VARCHAR(255);
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS applicant_name VARCHAR(64);
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS applicant_dept VARCHAR(64);
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS approval_status VARCHAR(16);
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS link_status VARCHAR(16) NOT NULL DEFAULT '未关联';
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS field_missing TEXT;
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS started_at TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS finished_at TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITHOUT TIME ZONE;
"""

# 2) customer_id 外键：按「该列上是否已有外键」判重（create_all 库上的 FK 是 PG 自动命名）。
MAIL_FK_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
        WHERE c.contype = 'f'
          AND c.conrelid = 'sample_mails'::regclass
          AND a.attname = 'customer_id'
    ) THEN
        ALTER TABLE sample_mails ADD CONSTRAINT fk_sample_mails_customer_id
            FOREIGN KEY (customer_id) REFERENCES customers (id);
    END IF;
END $$;
"""

# 3) 明细子表 + 对账日志表：表与索引全部 IF NOT EXISTS。
TABLES_SQL = """
CREATE TABLE IF NOT EXISTS sample_express_items (
    id SERIAL PRIMARY KEY,
    express_id INTEGER NOT NULL REFERENCES sample_mails (id),
    product_name VARCHAR(255),
    qty NUMERIC(12, 2),
    unit VARCHAR(16),
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sample_reconcile_logs (
    id SERIAL PRIMARY KEY,
    window_start TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    window_end TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    days INTEGER NOT NULL DEFAULT 7,
    remote_count INTEGER NOT NULL DEFAULT 0,
    local_count INTEGER NOT NULL DEFAULT 0,
    filled_count INTEGER NOT NULL DEFAULT 0,
    missing_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    unmatched_count INTEGER NOT NULL DEFAULT 0,
    missing_field_count INTEGER NOT NULL DEFAULT 0,
    missing_ids TEXT,
    status VARCHAR(16) NOT NULL DEFAULT '成功',
    detail TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    retried_at TIMESTAMP WITHOUT TIME ZONE,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_sample_express_items_express_id
    ON sample_express_items (express_id);
CREATE INDEX IF NOT EXISTS ix_sample_mails_customer_id
    ON sample_mails (customer_id);
CREATE INDEX IF NOT EXISTS ix_sample_mails_approval_status
    ON sample_mails (approval_status);
CREATE INDEX IF NOT EXISTS ix_sample_mails_link_status
    ON sample_mails (link_status);
CREATE INDEX IF NOT EXISTS ix_sample_mails_started_at
    ON sample_mails (started_at);
CREATE INDEX IF NOT EXISTS ix_sample_mails_source_updated_at
    ON sample_mails (source_updated_at);
CREATE INDEX IF NOT EXISTS ix_sample_reconcile_logs_created_at
    ON sample_reconcile_logs (created_at);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS sample_reconcile_logs;
DROP TABLE IF EXISTS sample_express_items;
DROP INDEX IF EXISTS ix_sample_mails_source_updated_at;
DROP INDEX IF EXISTS ix_sample_mails_started_at;
DROP INDEX IF EXISTS ix_sample_mails_link_status;
DROP INDEX IF EXISTS ix_sample_mails_approval_status;
DROP INDEX IF EXISTS ix_sample_mails_customer_id;
ALTER TABLE sample_mails DROP CONSTRAINT IF EXISTS fk_sample_mails_customer_id;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS updated_at;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS source_updated_at;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS finished_at;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS started_at;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS field_missing;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS link_status;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS approval_status;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS applicant_dept;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS applicant_name;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS customer_name;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS customer_id;
"""


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(MAIL_COLUMNS_SQL))
    bind.execute(sa.text(MAIL_FK_SQL))
    bind.execute(sa.text(TABLES_SQL))
    print("[0009] sample_mails 客户关联/申请人/起止时间/审批状态已就绪，"
          "sample_express_items 与 sample_reconcile_logs 已建立")


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(DOWNGRADE_SQL))
    print("[0009] downgrade：已删除样品明细/对账表与客户关联等列（数据不可恢复）")
