"""0015 customers: enforce that non-private customers have no owning department.

This revision closes the D66 invariant at the database boundary:

1. clear historical ``dept_id`` values from every non-private customer, with a
   migration log count;
2. add ``ck_customers_pool_status_dept``, allowing a department only when
   ``pool_status = 'private'``.

PostgreSQL-only. The constraint addition is guarded by ``pg_constraint`` so the
revision is safe both on an empty database and on a current ORM ``create_all``
database where the named constraint already exists.

``downgrade()`` drops only the constraint. It deliberately does not restore
cleared department values: the original values cannot be reconstructed for all
rows, and restoring them would recreate the invalid state. Historical ownership
should be audited through ``customer_transfers.from_dept_id`` where available.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0015_customer_pool_dept_check"
down_revision: Union[str, None] = "0014_customer_release_requests"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


CONSTRAINT_NAME = "ck_customers_pool_status_dept"

CLEAR_STALE_DEPT_SQL = """
UPDATE customers
   SET dept_id = NULL
 WHERE pool_status <> 'private'
   AND dept_id IS NOT NULL
"""

COUNT_STALE_DEPT_SQL = """
SELECT count(*)
  FROM customers
 WHERE pool_status <> 'private'
   AND dept_id IS NOT NULL
"""

ADD_CONSTRAINT_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'customers'::regclass
           AND conname = 'ck_customers_pool_status_dept'
           AND contype = 'c'
    ) THEN
        ALTER TABLE customers
            ADD CONSTRAINT ck_customers_pool_status_dept
            CHECK (pool_status = 'private' OR dept_id IS NULL);
    END IF;
END
$$;
"""

DROP_CONSTRAINT_SQL = """
ALTER TABLE customers
    DROP CONSTRAINT IF EXISTS ck_customers_pool_status_dept
"""


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("SET LOCAL lock_timeout = '5s'"))

    stale = bind.execute(sa.text(COUNT_STALE_DEPT_SQL)).scalar_one()
    if stale:
        bind.execute(sa.text(CLEAR_STALE_DEPT_SQL))
    print(
        "[0015] 非私有客户归属部门清理：{} 条 dept_id 置空；"
        "随后建立 CHECK {}".format(stale, CONSTRAINT_NAME)
    )

    bind.execute(sa.text(ADD_CONSTRAINT_SQL))


def downgrade() -> None:
    """Drop the CHECK constraint; do not restore cleared department values."""
    op.get_bind().execute(sa.text(DROP_CONSTRAINT_SQL))
    print(
        "[0015] downgrade：已删除 {}；此前清空的 dept_id 不会自动恢复".format(
            CONSTRAINT_NAME
        )
    )
