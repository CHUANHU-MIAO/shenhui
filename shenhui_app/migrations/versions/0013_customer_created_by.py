"""0013 customer creator: track the user who created/imported a customer.

The column is nullable and intentionally has no data backfill.  It records the
account that performed manual creation or Excel import and is never repurposed
as the current owner.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0013_customer_created_by"
down_revision: Union[str, None] = "0012_permission_code_unique"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FK_NAME = "fk_customers_created_by_id_users"
INDEX_NAME = "ix_customers_created_by_id"

COLUMN_SQL = """
ALTER TABLE customers
    ADD COLUMN IF NOT EXISTS created_by_id INTEGER;
"""

FK_SQL = f"""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint c
          JOIN pg_attribute a
            ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.contype = 'f'
           AND c.conrelid = 'customers'::regclass
           AND c.confrelid = 'users'::regclass
           AND a.attname = 'created_by_id'
    ) THEN
        ALTER TABLE customers
            ADD CONSTRAINT {FK_NAME}
            FOREIGN KEY (created_by_id) REFERENCES users (id);
    END IF;
END $$;
"""

INDEX_SQL = f"""
CREATE INDEX IF NOT EXISTS {INDEX_NAME}
    ON customers (created_by_id);
"""

DOWNGRADE_SQL = f"""
DROP INDEX IF EXISTS {INDEX_NAME};
ALTER TABLE customers
    DROP CONSTRAINT IF EXISTS {FK_NAME};
ALTER TABLE customers
    DROP COLUMN IF EXISTS created_by_id;
"""


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(COLUMN_SQL))
    bind.execute(sa.text(FK_SQL))
    bind.execute(sa.text(INDEX_SQL))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(DOWNGRADE_SQL))
