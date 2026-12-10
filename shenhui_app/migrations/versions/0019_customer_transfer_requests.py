"""0019 customer transfer requests.

Adds the employee-initiated transfer request workflow. The migration is
PostgreSQL-only and idempotent because a ``create_all`` database may already
contain the table and indexes before it is stamped at the configured anchor.

``downgrade()`` drops the request table. All pending and historical request
rows are lost; customer ownership and ``customer_transfers`` history are not
modified.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0019_customer_transfer_requests"
down_revision: Union[str, None] = "0018_customer_followup_plans"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TABLE_AND_INDEXES_SQL = """
CREATE TABLE IF NOT EXISTS customer_transfer_requests (
    id SERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers (id),
    applicant_id INTEGER NOT NULL REFERENCES users (id),
    from_user_id INTEGER NOT NULL REFERENCES users (id),
    to_user_id INTEGER NOT NULL REFERENCES users (id),
    reason VARCHAR(32) NOT NULL,
    note TEXT,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    decided_by_id INTEGER REFERENCES users (id),
    decided_at TIMESTAMP WITHOUT TIME ZONE,
    decision_note TEXT,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_customer_transfer_requests_customer_status
    ON customer_transfer_requests (customer_id, status);

CREATE INDEX IF NOT EXISTS ix_customer_transfer_requests_status_created
    ON customer_transfer_requests (status, created_at);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS customer_transfer_requests;
"""


def _index_exists(index_name: str) -> bool:
    return bool(op.get_bind().execute(sa.text("""
        SELECT EXISTS (
            SELECT 1
            FROM pg_indexes
            WHERE schemaname = 'public'
              AND tablename = 'customer_transfer_requests'
              AND indexname = :index_name
        )
    """), {"index_name": index_name}).scalar())


def upgrade() -> None:
    op.get_bind().execute(sa.text(TABLE_AND_INDEXES_SQL))
    if not _index_exists("ux_customer_transfer_requests_pending"):
        op.create_index(
            "ux_customer_transfer_requests_pending",
            "customer_transfer_requests",
            ["customer_id"],
            unique=True,
            postgresql_where=sa.text("status = 'pending'"),
        )


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
