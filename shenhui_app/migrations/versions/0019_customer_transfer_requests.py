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

CREATE UNIQUE INDEX IF NOT EXISTS ux_customer_transfer_requests_pending
    ON customer_transfer_requests (customer_id)
    WHERE status = 'pending';
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS customer_transfer_requests;
"""


def upgrade() -> None:
    # 全部走原生幂等 SQL（versioning 守卫要求 HEAD 迁移不用 op.* DDL）。
    op.get_bind().execute(sa.text(TABLE_AND_INDEXES_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
