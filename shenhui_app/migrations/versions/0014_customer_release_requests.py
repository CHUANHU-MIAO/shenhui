"""0014 customer release requests.

PostgreSQL-only. Every DDL operation is guarded so the revision is safe on a
database whose structure was already created from the current ORM metadata.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0014_customer_release_requests"
down_revision: Union[str, None] = "0013_customer_created_by"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TABLE_SQL = """
CREATE TABLE IF NOT EXISTS customer_release_requests (
    id SERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    applicant_id INTEGER NOT NULL,
    reason_code VARCHAR(32) NOT NULL,
    note TEXT,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    approver_id INTEGER,
    opinion TEXT,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    decided_at TIMESTAMP WITHOUT TIME ZONE
);
"""

FOREIGN_KEY_SQL_TEMPLATE = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint c
          JOIN pg_attribute a
            ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.contype = 'f'
           AND c.conrelid = 'customer_release_requests'::regclass
           AND c.confrelid = '{target_table}'::regclass
           AND a.attname = '{column_name}'
    ) THEN
        ALTER TABLE customer_release_requests
            ADD CONSTRAINT {constraint_name}
            FOREIGN KEY ({column_name}) REFERENCES {target_table} (id);
    END IF;
END $$;
"""

INDEXES_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS ux_release_request_pending
    ON customer_release_requests (customer_id)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS ix_release_requests_customer_status
    ON customer_release_requests (customer_id, status);

CREATE INDEX IF NOT EXISTS ix_release_requests_applicant_status
    ON customer_release_requests (applicant_id, status);
"""

DOWNGRADE_SQL = """
DROP INDEX IF EXISTS ux_release_request_pending;
DROP INDEX IF EXISTS ix_release_requests_customer_status;
DROP INDEX IF EXISTS ix_release_requests_applicant_status;

DO $$
BEGIN
    IF to_regclass('public.customer_release_requests') IS NOT NULL THEN
        ALTER TABLE customer_release_requests
            DROP CONSTRAINT IF EXISTS
            fk_customer_release_requests_customer_id_customers;
        ALTER TABLE customer_release_requests
            DROP CONSTRAINT IF EXISTS
            fk_customer_release_requests_applicant_id_users;
        ALTER TABLE customer_release_requests
            DROP CONSTRAINT IF EXISTS
            fk_customer_release_requests_approver_id_users;
    END IF;
END $$;

DROP TABLE IF EXISTS customer_release_requests;
"""


def _add_foreign_key(column_name: str, target_table: str, constraint_name: str) -> None:
    op.get_bind().execute(sa.text(FOREIGN_KEY_SQL_TEMPLATE.format(
        column_name=column_name,
        target_table=target_table,
        constraint_name=constraint_name,
    )))


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(TABLE_SQL))
    _add_foreign_key(
        "customer_id",
        "customers",
        "fk_customer_release_requests_customer_id_customers",
    )
    _add_foreign_key(
        "applicant_id",
        "users",
        "fk_customer_release_requests_applicant_id_users",
    )
    _add_foreign_key(
        "approver_id",
        "users",
        "fk_customer_release_requests_approver_id_users",
    )
    bind.execute(sa.text(INDEXES_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
