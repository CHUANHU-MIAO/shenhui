"""0018 customer follow-up plans.

Adds ``customer_followup_plans`` as the explicit plan object for the
plan -> completion -> result -> next action loop. PostgreSQL-only and
idempotent so a ``create_all`` database can safely run this revision after
being stamped at the configured migration anchor.

``downgrade()`` drops the table. All plan rows and their stored completion
results/next actions are lost; the linked legacy ``customer_followups`` rows
remain because this revision never modifies that table.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0018_customer_followup_plans"
down_revision: Union[str, None] = "0017_health_dimensions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TABLE_AND_INDEXES_SQL = """
CREATE TABLE IF NOT EXISTS customer_followup_plans (
    id SERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers (id),
    plan_date DATE NOT NULL,
    way VARCHAR(32),
    note TEXT,
    owner_id INTEGER NOT NULL REFERENCES users (id),
    status VARCHAR(16) NOT NULL DEFAULT 'planned',
    completed_at TIMESTAMP WITHOUT TIME ZONE,
    result TEXT,
    next_action TEXT,
    created_by_id INTEGER NOT NULL REFERENCES users (id),
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_customer_followup_plans_customer_status
    ON customer_followup_plans (customer_id, status);

CREATE INDEX IF NOT EXISTS ix_customer_followup_plans_owner_plan_date
    ON customer_followup_plans (owner_id, plan_date);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS customer_followup_plans;
"""


def upgrade() -> None:
    op.get_bind().execute(sa.text(TABLE_AND_INDEXES_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
