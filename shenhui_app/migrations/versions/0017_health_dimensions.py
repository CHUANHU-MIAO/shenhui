"""0017 configurable health dimensions.

The original four fixed health rows remain in place and keep their legacy
``threshold`` / ``level_boundary`` values. New metadata columns make the same
rows editable and allow additional dimensions to use one of the four supported
scoring metrics.

PostgreSQL-only and idempotent: every column is added with ``IF NOT EXISTS`` so
the create_all/stamp path can safely re-run this revision. Backfill only fills
missing metadata and does not overwrite values already maintained after 0017.

``downgrade()`` removes the new columns. Any custom dimensions, labels,
per-dimension parameters and enabled flags are then lost; the legacy four rows
and their legacy columns remain.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0017_health_dimensions"
down_revision: Union[str, None] = "0016_notification_read_at"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


COLUMN_SQL = """
ALTER TABLE health_rule_config
    ADD COLUMN IF NOT EXISTS label VARCHAR(64),
    ADD COLUMN IF NOT EXISTS metric VARCHAR(32),
    ADD COLUMN IF NOT EXISTS params TEXT,
    ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS sort INTEGER NOT NULL DEFAULT 0;
"""

# Sort is backfilled in the same guarded statement as label/metric. The guard
#
#   metric IS NULL OR label IS NULL OR btrim(label) = ''
#
# is true for every row created before 0017 and false after the service has
# written a dimension, so an idempotent re-run cannot overwrite a later user
# reorder.
BACKFILL_SQL = """
UPDATE health_rule_config
   SET label = CASE dimension
                   WHEN 'followup_freq' THEN '跟进频次'
                   WHEN 'stale_days' THEN '停滞天数'
                   WHEN 'stage' THEN '阶段'
                   WHEN 'deal' THEN '成交情况'
                   ELSE label
               END,
       metric = CASE
                    WHEN dimension = 'level' THEN 'level'
                    WHEN dimension IN ('followup_freq', 'stale_days', 'stage', 'deal')
                        THEN dimension
                    ELSE metric
                END,
       sort = CASE dimension
                  WHEN 'followup_freq' THEN 0
                  WHEN 'stale_days' THEN 1
                  WHEN 'stage' THEN 2
                  WHEN 'deal' THEN 3
                  WHEN 'level' THEN 99
                  ELSE sort
              END
 WHERE dimension IN ('followup_freq', 'stale_days', 'stage', 'deal', 'level')
   AND (
       metric IS NULL
       OR (dimension <> 'level' AND (label IS NULL OR btrim(label) = ''))
   );
"""

DOWNGRADE_SQL = """
ALTER TABLE health_rule_config
    DROP COLUMN IF EXISTS sort,
    DROP COLUMN IF EXISTS enabled,
    DROP COLUMN IF EXISTS params,
    DROP COLUMN IF EXISTS metric,
    DROP COLUMN IF EXISTS label;
"""


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(COLUMN_SQL))
    bind.execute(sa.text(BACKFILL_SQL))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(DOWNGRADE_SQL))
