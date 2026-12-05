"""0004 customer pool semantics: legacy lock cleanup + claim concurrency guard.

PostgreSQL-only revision（AGENTS §6.2）。本 revision 做两件事：

1. **数据清理（Python 口径）**：历史行把「总经理锁定」写在 ``claim_status``
   上（D5）——V1.3 §5.5 起 ``claim_status`` 只表达认领审批状态。这里按
   ``domain.customer_pool`` 的口径逐批转写：``claim_status='总经理锁定'`` →
   ``pool_status='locked'`` 且 ``claim_status=''``；同时把失去信息的历史值
   （``pool_status`` 为空/非法、旧 ``pool`` 为空）按同一口径补上。
   **回填一律走 Python 函数**，不在 SQL 里复刻归一逻辑（D15 的教训：SQL 与
   ``domain`` 口径不可能长期等价）。

2. **结构/约束**：``customer_claims`` 上的部分唯一索引
   ``ux_customer_claims_pending``（``WHERE status='pending'``），把 R2-2
   「同一条客户同一时间只允许一个有效认领申请」下沉到数据库层；并发窗口靠
   它拦，服务层负责把冲突转成业务提示。建索引前先 fail-closed 审计同客户多
   条 pending（与 0003 的重复审计同一风格：不自动合并业务数据）。

downgrade 说明与数据影响（AGENTS §6.6）
--------------------------------------
``downgrade`` 只删索引，**不回填** ``claim_status='总经理锁定'``。回滚后必须知道的
数据影响：

* **不可逆的语义丢失**：升级时被转写的行，其旧字面量不会恢复（旧字面量与
  ``pool_status='locked'`` 不是一对一关系——升级后新产生的锁定客户不该被标成
  老字面量，自动回填必然误标）。
* **锁定客户降级为"公共池可见"**：旧代码不认 ``pool_status`` 的 locked 语义，
  只读 ``pool``（``legacy_pool_value(locked) == 'public'``），因此回滚后这些客户
  在旧界面里表现为**普通公共池客户**（可被认领），锁定保护失效。
* 认领并发保护同时失效（索引被删，R2-2 只剩服务层检查）。
* 必要时人工回填的口径是
  ``UPDATE customers SET claim_status='总经理锁定' WHERE pool_status='locked'
  AND claim_status=''``——本迁移不自动做，避免误标升级后新锁定的客户。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0004_customer_pool_semantics"
down_revision: Union[str, None] = "0003_customer_integrity"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PENDING_CLAIM_INDEX = "ux_customer_claims_pending"

# One round-trip per batch; keeps memory bounded on large legacy databases.
BACKFILL_BATCH_SIZE = 500

# 同一客户多条 pending 认领的 fail-closed 审计（谓词与索引逐字一致）。
DUPLICATE_PENDING_AUDIT_SQL = r"""
DO $$
DECLARE
    duplicate_claims text;
BEGIN
    SELECT string_agg(
               format('customer_id=%s (%s 条)', customer_id, duplicate_count),
               '; ' ORDER BY customer_id
           )
      INTO duplicate_claims
      FROM (
          SELECT customer_id, count(*) AS duplicate_count
            FROM customer_claims
           WHERE status = 'pending'
           GROUP BY customer_id
          HAVING count(*) > 1
      ) AS duplicates;

    IF duplicate_claims IS NOT NULL THEN
        RAISE EXCEPTION USING
            ERRCODE = '23505',
            MESSAGE = 'customer_claims 存在同一客户多条 pending 认领申请，0004 已停止。请人工确认保留哪一条（其余改为 rejected）后重试：' || duplicate_claims;
    END IF;
END
$$;
"""

# 迁移后的校验（AGENTS §6.3 第 4 步）：谓词与新口径同源。
POST_VALIDATE_SQL = r"""
DO $$
DECLARE
    offending text;
BEGIN
    SELECT string_agg(id::text, ', ' ORDER BY id)
      INTO offending
      FROM customers
     WHERE claim_status = '总经理锁定';

    IF offending IS NOT NULL THEN
        RAISE EXCEPTION USING
            ERRCODE = '23514',
            MESSAGE = '0004 完成后仍有 claim_status=''总经理锁定'' 的客户（id: ' || offending || '），池状态语义未收敛。';
    END IF;

    SELECT string_agg(DISTINCT COALESCE(pool_status, '<null>'), ', ')
      INTO offending
      FROM customers
     WHERE pool_status IS NULL
        OR pool_status NOT IN ('private', 'public', 'locked');

    IF offending IS NOT NULL THEN
        RAISE EXCEPTION USING
            ERRCODE = '23514',
            MESSAGE = '0004 完成后存在非法 pool_status 值（' || offending || '），请人工确认这些行的池状态。';
    END IF;
END
$$;
"""


def _cleanup_pool_state(bind) -> None:
    """逐批把历史池状态收敛到 V1.3 口径（Python 回填，口径来自 domain）。

    每一行的判定顺序：

    * ``claim_status='总经理锁定'`` → ``pool_status='locked'``、``claim_status=''``；
    * ``pool_status`` 为空/非法（没有可用权威信息）→ 按
      ``legacy_pool_status(pool, claim_status)`` 换算；
    * 旧 ``pool`` 为空/非法 → 按 ``legacy_pool_value(pool_status)`` 反向补上
      （locked 归入 public，保持老读代码语义）。

    两边都有值且互不一致的旧行**不自动判方向**（无法区分"老代码只写 pool"还是
    "新代码只写 pool_status"），保留原值并统计条数打印出来，由后续割接按业务确认。
    """
    from domain.customer_pool import (legacy_pool_status, legacy_pool_value,
                                      normalize_claim_status,
                                      normalize_pool_status)

    converted_locks = 0
    status_backfilled = 0
    pool_backfilled = 0
    divergent = 0
    last_id = 0
    while True:
        rows = bind.execute(
            sa.text(
                "SELECT id, pool, pool_status, claim_status FROM customers"
                " WHERE id > :last_id ORDER BY id LIMIT :limit"
            ),
            {"last_id": last_id, "limit": BACKFILL_BATCH_SIZE},
        ).all()
        if not rows:
            break

        updates = []
        for row in rows:
            raw_claim = row.claim_status
            clean_claim, forced_status = normalize_claim_status(raw_claim)
            status = normalize_pool_status(row.pool_status)
            pool = (row.pool or "").strip().lower()
            if forced_status is not None:
                converted_locks += 1
                status = forced_status
            elif status is None:
                status_backfilled += 1
                status = legacy_pool_status(row.pool, clean_claim)
            elif pool in ("private", "public") and legacy_pool_value(status) != pool:
                # 两向不一致且两边都有值：不自动判方向
                divergent += 1
            if pool not in ("private", "public"):
                pool_backfilled += 1
                pool = legacy_pool_value(status)
            if (status, pool, clean_claim) != (row.pool_status, row.pool, raw_claim):
                updates.append(
                    {
                        "id": row.id,
                        "pool_status": status,
                        "pool": pool,
                        "claim_status": clean_claim,
                    }
                )
        if updates:
            bind.execute(
                sa.text(
                    "UPDATE customers"
                    " SET pool_status = :pool_status,"
                    "     pool = :pool,"
                    "     claim_status = :claim_status"
                    " WHERE id = :id"
                ),
                updates,
            )
        last_id = rows[-1].id

    print(
        "[0004] 池状态收敛：claim_status='总经理锁定' 转写 {} 条；"
        "pool_status 回填 {} 条；旧 pool 回填 {} 条；"
        "两向不一致（保留原值、待人工确认）{} 条".format(
            converted_locks, status_backfilled, pool_backfilled, divergent
        )
    )


def upgrade() -> None:
    # 1) Fail closed on legacy duplicate pending claims before the index.
    # sa.text()（而非 exec_driver_sql）理由同 0003：psycopg3 会把 "%s" 改写成
    # "$1"，破坏 format() 占位符。
    bind = op.get_bind()
    bind.execute(sa.text(DUPLICATE_PENDING_AUDIT_SQL))

    # 2) Data cleanup: legacy lock literal / lost pool state (Python口径).
    _cleanup_pool_state(bind)

    # 3) Constraint: one pending claim per customer (R2-2).
    op.create_index(
        PENDING_CLAIM_INDEX,
        "customer_claims",
        ["customer_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    # 4) Validate the converged semantics.
    bind.execute(sa.text(POST_VALIDATE_SQL))


def downgrade() -> None:
    """Drop the concurrency guard. Data migration is intentionally not reverted.

    See the module docstring: restoring ``claim_status='总经理锁定'`` is a
    lossy, business-visible guess, so the operator must decide (the manual
    recipe is documented there).
    """
    op.drop_index(PENDING_CLAIM_INDEX, table_name="customer_claims")
