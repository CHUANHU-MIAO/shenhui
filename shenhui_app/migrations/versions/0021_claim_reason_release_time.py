"""0021 claim reason and release time.

Adds the applicant's claim reason / expected follow-up plan and the customer's
latest pool-release timestamp. Columns are nullable so all historical rows stay
valid without guessed backfills.

Every DDL statement is idempotent native PostgreSQL SQL because a create_all
database may already contain the columns before Alembic reaches this revision.

``downgrade()`` drops the three columns. Claim reasons, follow-up plans, and
release timestamps created after this revision are lost; customer ownership,
claim decisions, transfer history, and release reasons are not modified.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0021_claim_reason_release_time"
down_revision: Union[str, None] = "0020_customer_saved_views"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


UPGRADE_SQL = """
ALTER TABLE customer_claims
    ADD COLUMN IF NOT EXISTS reason TEXT;
ALTER TABLE customer_claims
    ADD COLUMN IF NOT EXISTS followup_plan TEXT;
ALTER TABLE customers
    ADD COLUMN IF NOT EXISTS released_at TIMESTAMP WITHOUT TIME ZONE;
"""

DOWNGRADE_SQL = """
ALTER TABLE customers
    DROP COLUMN IF EXISTS released_at;
ALTER TABLE customer_claims
    DROP COLUMN IF EXISTS followup_plan;
ALTER TABLE customer_claims
    DROP COLUMN IF EXISTS reason;
"""


def upgrade() -> None:
    op.get_bind().execute(sa.text(UPGRADE_SQL))


def downgrade() -> None:
    op.get_bind().execute(sa.text(DOWNGRADE_SQL))
