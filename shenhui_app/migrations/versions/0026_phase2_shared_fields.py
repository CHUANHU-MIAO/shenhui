"""0026 phase 2 shared fields.

为二阶段（P2）预留共享底座列，全部可空、无 server_default、无数据回填：

1. depts.function_desc            TEXT        (P2-01 部门职能简介)
2. users.employee_no              VARCHAR(32) (P2-06 工号) + ix_users_employee_no
3. attachments.short_label        VARCHAR(64) (P2-12 附件简称)
4. sample_mails.customer_tax_no   VARCHAR(64) (P2-02 客户税号)
5. sample_mails.followup_status   VARCHAR(32) (P2-03 跟单状态)
6. sample_mails.followup_note     TEXT        (P2-03 跟单备注)
7. custom_field_values.value_json TEXT        (P2-14 结构化值，与旧 value 共存)

**为什么不用 op.add_column/drop_column**：本库所有 create_all / 旧 init_db 建的
库都先 stamp 到 0006 锚点再 upgrade head（见 migrations/versioning.py）。锚点
之后的 DDL revision 必须可重入，否则会 DuplicateColumn；守卫测试
tests/test_customer_release_dept_migration.py 也会拦下未登记为幂等的 op.* DDL。
因此与 0024/0025 一致，全部写成原生 PostgreSQL SQL + IF NOT EXISTS，
不调用任何 op.* DDL。

旧字段一律保留（AGENTS §6.4）；本批无可回填历史数据（AGENTS §6.3）。
downgrade() 反向删列与索引，列上数据随列丢失，旧列不受影响。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0026_phase2_shared_fields"
down_revision: Union[str, None] = "0025_archive_management"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


UPGRADE_SQL = """
ALTER TABLE depts ADD COLUMN IF NOT EXISTS function_desc TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS employee_no VARCHAR(32);
CREATE INDEX IF NOT EXISTS ix_users_employee_no ON users (employee_no);
ALTER TABLE attachments ADD COLUMN IF NOT EXISTS short_label VARCHAR(64);
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS customer_tax_no VARCHAR(64);
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS followup_status VARCHAR(32);
ALTER TABLE sample_mails ADD COLUMN IF NOT EXISTS followup_note TEXT;
ALTER TABLE custom_field_values ADD COLUMN IF NOT EXISTS value_json TEXT;
"""

DOWNGRADE_SQL = """
DROP INDEX IF EXISTS ix_users_employee_no;
ALTER TABLE custom_field_values DROP COLUMN IF EXISTS value_json;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS followup_note;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS followup_status;
ALTER TABLE sample_mails DROP COLUMN IF EXISTS customer_tax_no;
ALTER TABLE attachments DROP COLUMN IF EXISTS short_label;
ALTER TABLE users DROP COLUMN IF EXISTS employee_no;
ALTER TABLE depts DROP COLUMN IF EXISTS function_desc;
"""


def upgrade() -> None:
    op.get_bind().execute(sa.text(UPGRADE_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
