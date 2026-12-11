"""0023 customer import jobs.

Adds the persistent state for asynchronous customer import commits. Every DDL
statement is idempotent native PostgreSQL SQL so a create_all database can
safely reach this revision through the stamp-anchor path.

``downgrade()`` drops the whole job table. Import task history and progress
details are lost; already imported customers, customer audit rows, and the
staged preview files managed by the service are not altered by this migration.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0023_customer_import_jobs"
down_revision: Union[str, None] = "0022_customer_health_scores"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


UPGRADE_SQL = """
CREATE TABLE IF NOT EXISTS customer_import_jobs (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    filename VARCHAR(255),
    status VARCHAR(16) NOT NULL DEFAULT 'queued',
    total_rows INTEGER NOT NULL DEFAULT 0,
    processed_rows INTEGER NOT NULL DEFAULT 0,
    success_rows INTEGER NOT NULL DEFAULT 0,
    failed_rows INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    started_at TIMESTAMP WITHOUT TIME ZONE,
    finished_at TIMESTAMP WITHOUT TIME ZONE
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'customer_import_jobs'::regclass
           AND conname = 'fk_customer_import_jobs_user_id'
           AND contype = 'f'
    ) THEN
        ALTER TABLE customer_import_jobs
            ADD CONSTRAINT fk_customer_import_jobs_user_id
            FOREIGN KEY (user_id) REFERENCES users (id);
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS ix_customer_import_jobs_user_created
    ON customer_import_jobs (user_id, created_at);

CREATE INDEX IF NOT EXISTS ix_customer_import_jobs_status_created
    ON customer_import_jobs (status, created_at);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS customer_import_jobs;
"""


def upgrade() -> None:
    op.get_bind().execute(sa.text(UPGRADE_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
