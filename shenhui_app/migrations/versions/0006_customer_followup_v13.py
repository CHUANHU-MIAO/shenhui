"""0006 customer_followups: V1.3 §14 target fields + (customer_id, created_at) index.

PostgreSQL-only revision（AGENTS §6.2）。对应缺陷 D50/D51/D52：

* D52：``customer_followups`` 模型与 §14 目标字段不符 —— 缺 ``user_id`` /
  ``next_at`` / ``corrected_from``，且**无** ``(customer_id, created_at)``
  联合索引（B-8.1 明列）。
* D50：进展「填写人」过去取表单 ``owner_id``（可任选他人），没有不可篡改的
  提交人列；本 revision 加 ``user_id`` 并**按旧 ``owner_id`` 回填**。
* D51：R5-5 要求更正保留原内容与更正原因，需要 ``corrected_from``（更正链）
  与 ``correction_reason``。

执行顺序（AGENTS §6.3：结构变更 → 数据回填 → 索引/约束 → 校验）
--------------------------------------------------------------
1. 加列（全部可空：老行没有新口径值，NOT NULL 会挡住在线迁移）；
2. 建外键与索引（含 §14 要求的 ``(customer_id, created_at)`` 联合索引）；
3. **Python 口径**回填（AGENTS §6.3/派单要求：不在 SQL 里复刻业务规则）：
   * ``user_id = owner_id``（旧「填写人」口径就是当时的实际录入人；
     历史行无法追溯真实提交人，只能按已有最接近的审计字段回填，
     并把这一点记在这里，避免被误读成"历史填写人可信"）；
   * ``next_at = next_date::timestamp``（旧 ``next_date`` 是 Date，补 00:00:00）；
   * ``corrected_from`` / ``correction_reason`` 保持 NULL（历史数据无更正链）。
4. fail-closed 校验：回填后若仍存在"旧字段有值、新字段为空"的行则 RAISE
   EXCEPTION，整个 revision 事务回滚（不静默放过半回填状态）。

downgrade 说明（AGENTS §6.6）
----------------------------
``downgrade`` 删掉外键、索引与 4 个新列。**数据丢失风险**：升级期间写入的
实际提交人（``user_id``）、下次跟进时间（``next_at``）、更正链
（``corrected_from`` / ``correction_reason``）都会永久丢失，且新代码写入的
更正记录在旧结构下退化成普通进展记录（无法再区分原记录与更正版本）。
旧字段（``follow_date`` / ``next_date`` / ``owner_id`` / ``owner_name``）
在升级期间一直被同步双写，因此降级后旧代码仍能正常读写。
"""
from datetime import datetime
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0006_customer_followup_v13"
down_revision: Union[str, None] = "0005_customer_name_key"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 一批一次往返；大表上内存保持平坦（与 0002/0005 的回填同一策略）。
BACKFILL_BATCH_SIZE = 500

CUSTOMER_CREATED_INDEX = "ix_customer_followups_customer_created"
USER_INDEX = "ix_customer_followups_user_id"
CORRECTED_FROM_INDEX = "ix_customer_followups_corrected_from"
USER_FK = "fk_customer_followups_user_id_users"
CORRECTED_FROM_FK = "fk_customer_followups_corrected_from_customer_followups"

# 回填后的失败审计：旧字段有值而新字段为空 = 回填漏行，fail-closed。
BACKFILL_AUDIT_SQL = r"""
DO $$
DECLARE
    missing_user integer;
    missing_next integer;
BEGIN
    SELECT count(*) INTO missing_user
      FROM customer_followups
     WHERE owner_id IS NOT NULL AND user_id IS NULL;

    IF missing_user > 0 THEN
        RAISE EXCEPTION USING
            ERRCODE = '23514',
            MESSAGE = '0006 回填未完成：仍有 ' || missing_user
                   || ' 行 owner_id 有值而 user_id 为空，已回滚，未改动任何数据。';
    END IF;

    SELECT count(*) INTO missing_next
      FROM customer_followups
     WHERE next_date IS NOT NULL AND next_at IS NULL;

    IF missing_next > 0 THEN
        RAISE EXCEPTION USING
            ERRCODE = '23514',
            MESSAGE = '0006 回填未完成：仍有 ' || missing_next
                   || ' 行 next_date 有值而 next_at 为空，已回滚，未改动任何数据。';
    END IF;
END
$$;
"""


def _midnight(value):
    """旧 ``next_date``（Date）→ 新 ``next_at``（DateTime，00:00:00）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return datetime(value.year, value.month, value.day)


def _backfill_followups(bind) -> int:
    """按批回填 ``user_id`` 与 ``next_at``（Python 口径，不在 SQL 里复刻规则）。"""
    last_id, total = 0, 0
    while True:
        rows = bind.execute(
            sa.text(
                "SELECT id, owner_id, next_date FROM customer_followups"
                " WHERE id > :last_id ORDER BY id LIMIT :limit"
            ),
            {"last_id": last_id, "limit": BACKFILL_BATCH_SIZE},
        ).all()
        if not rows:
            return total
        bind.execute(
            sa.text(
                "UPDATE customer_followups"
                " SET user_id = :user_id, next_at = :next_at WHERE id = :id"
            ),
            [
                {
                    "id": row.id,
                    "user_id": row.owner_id,
                    "next_at": _midnight(row.next_date),
                }
                for row in rows
            ],
        )
        total += len(rows)
        last_id = rows[-1].id


def upgrade() -> None:
    # 1) 结构：加列（可空，旧行先留空，随后回填）
    op.add_column("customer_followups", sa.Column("user_id", sa.Integer()))
    op.add_column("customer_followups", sa.Column("next_at", sa.DateTime()))
    op.add_column("customer_followups", sa.Column("corrected_from", sa.Integer()))
    op.add_column("customer_followups", sa.Column("correction_reason", sa.Text()))

    # 2) 约束与索引（含 §14 的联合索引 B-8.1）
    op.create_foreign_key(USER_FK, "customer_followups", "users", ["user_id"], ["id"])
    op.create_foreign_key(
        CORRECTED_FROM_FK,
        "customer_followups",
        "customer_followups",
        ["corrected_from"],
        ["id"],
    )
    op.create_index(USER_INDEX, "customer_followups", ["user_id"])
    op.create_index(CORRECTED_FROM_INDEX, "customer_followups", ["corrected_from"])
    op.create_index(
        CUSTOMER_CREATED_INDEX, "customer_followups", ["customer_id", "created_at"]
    )

    # 3) 数据回填 + 4) fail-closed 审计
    bind = op.get_bind()
    _backfill_followups(bind)
    bind.execute(sa.text(BACKFILL_AUDIT_SQL))


def downgrade() -> None:
    op.drop_index(CUSTOMER_CREATED_INDEX, table_name="customer_followups")
    op.drop_index(CORRECTED_FROM_INDEX, table_name="customer_followups")
    op.drop_index(USER_INDEX, table_name="customer_followups")
    op.drop_constraint(CORRECTED_FROM_FK, "customer_followups", type_="foreignkey")
    op.drop_constraint(USER_FK, "customer_followups", type_="foreignkey")
    op.drop_column("customer_followups", "correction_reason")
    op.drop_column("customer_followups", "corrected_from")
    op.drop_column("customer_followups", "next_at")
    op.drop_column("customer_followups", "user_id")
