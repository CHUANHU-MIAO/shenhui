"""0022 customer health daily score history.

Stores one immutable-by-date health score snapshot per customer. Re-running the
daily job updates the current date's row, while rows for earlier dates stay
untouched. Every DDL statement is idempotent native PostgreSQL SQL so a
``create_all`` database can safely reach this revision through the stamp path.

``downgrade()`` drops the whole history table. All daily health trend history is
lost; customer data and the current health-rule configuration are not changed.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0022_customer_health_scores"
down_revision: Union[str, None] = "0021_claim_reason_release_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TABLE_AND_INDEXES_SQL = """
CREATE TABLE IF NOT EXISTS customer_health_scores (
    id SERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    score INTEGER NOT NULL,
    level VARCHAR(16) NOT NULL,
    dimensions_json TEXT NOT NULL,
    config_json TEXT NOT NULL,
    calc_date DATE NOT NULL,
    calculated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT fk_customer_health_scores_customer_id
        FOREIGN KEY (customer_id) REFERENCES customers (id),
    CONSTRAINT uq_customer_health_scores_customer_date
        UNIQUE (customer_id, calc_date)
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'customer_health_scores'::regclass
           AND conname = 'fk_customer_health_scores_customer_id'
           AND contype = 'f'
    ) THEN
        ALTER TABLE customer_health_scores
            ADD CONSTRAINT fk_customer_health_scores_customer_id
            FOREIGN KEY (customer_id) REFERENCES customers (id);
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'customer_health_scores'::regclass
           AND conname = 'uq_customer_health_scores_customer_date'
           AND contype = 'u'
    ) THEN
        ALTER TABLE customer_health_scores
            ADD CONSTRAINT uq_customer_health_scores_customer_date
            UNIQUE (customer_id, calc_date);
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS ix_customer_health_scores_customer_date
    ON customer_health_scores (customer_id, calc_date);

CREATE INDEX IF NOT EXISTS ix_customer_health_scores_date_level
    ON customer_health_scores (calc_date, level);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS customer_health_scores;
"""


def upgrade() -> None:
    op.get_bind().execute(sa.text(TABLE_AND_INDEXES_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
