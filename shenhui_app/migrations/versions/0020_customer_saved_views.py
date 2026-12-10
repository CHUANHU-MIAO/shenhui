"""0020 customer saved views.

Persist each user's named customer-list filters in PostgreSQL. The migration is
PostgreSQL-only and idempotent because a ``create_all`` database may already
contain the table, unique constraint, and index before Alembic reaches head.

``downgrade()`` drops the table. All saved filter views are lost; customer and
user data are not modified.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0020_customer_saved_views"
down_revision: Union[str, None] = "0019_customer_transfer_requests"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TABLE_AND_INDEXES_SQL = """
CREATE TABLE IF NOT EXISTS customer_saved_views (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users (id),
    name VARCHAR(60) NOT NULL,
    params TEXT NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT uq_customer_saved_views_user_name UNIQUE (user_id, name)
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'uq_customer_saved_views_user_name'
          AND conrelid = 'customer_saved_views'::regclass
    ) THEN
        ALTER TABLE customer_saved_views
            ADD CONSTRAINT uq_customer_saved_views_user_name
            UNIQUE (user_id, name);
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS ix_customer_saved_views_user_updated
    ON customer_saved_views (user_id, updated_at);
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS customer_saved_views;
"""


def upgrade() -> None:
    op.get_bind().execute(sa.text(TABLE_AND_INDEXES_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
