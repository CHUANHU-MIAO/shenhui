"""0024 user login lock.

Adds the per-user consecutive failure counter and temporary lock deadline used
by V1.3 section 2.5. Both columns are added with idempotent native PostgreSQL
DDL so databases stamped at the create_all anchor can safely reach this
revision.

``downgrade()`` removes both columns. Login lock state and failure counts are
lost; user accounts and operation logs are not altered.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0024_user_login_lock"
down_revision: Union[str, None] = "0023_customer_import_jobs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


UPGRADE_SQL = """
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS failed_login_count INTEGER NOT NULL DEFAULT 0;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS locked_until TIMESTAMP WITHOUT TIME ZONE;
"""

DOWNGRADE_SQL = """
ALTER TABLE users DROP COLUMN IF EXISTS locked_until;
ALTER TABLE users DROP COLUMN IF EXISTS failed_login_count;
"""


def upgrade() -> None:
    op.get_bind().execute(sa.text(UPGRADE_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
